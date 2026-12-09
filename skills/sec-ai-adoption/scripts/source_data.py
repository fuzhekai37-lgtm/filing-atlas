"""Prepare same-period, product-specific excerpts from a complete catalog and verified SEC filings."""

import csv
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
import re

from business import load_filings


CATALOG = "产品逐年清单.csv"
ANNUAL = "年度业务增长.csv"
REQUIRED = ("报告期末", "产品或服务名称", "产品家族", "用途说明", "本年原文段号", "本年清单证据", "本年SEC年报", "本年备案编号")
QUOTES = (("本年原文段号", "本年清单证据"), ("本年对比证据段号", "本年对比证据"),
          ("本年补充段号", "本年补充证据"), ("升级证据段号", "升级证据"))


def _csv(path, required):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        fields = reader.fieldnames or []
        if len(set(fields)) != len(fields) or not set(required) <= set(fields):
            raise ValueError(f"{path}: duplicate headers or missing columns {set(required)-set(fields)}")
        rows = list(reader)
        if any(None in row or None in row.values() for row in rows):
            raise ValueError(f"{path}: a row has a different number of columns than the header")
        return rows


def _spell(name):
    # Exact case for single plain words (e.g. 'Learning' can be a proper name).
    # Mixed-case brands and longer names have more context for case-insensitive matching.
    single_word = name.isalpha() and (name.istitle() or name.islower() or len(name) <= 3)
    literal = r"\s+".join(re.escape(word) for word in name.split())
    return re.compile(r"(?<!\w)" + literal + r"(?!\w)", 0 if single_word else re.I)


def _sentences(text):
    cuts = [0]
    for m in re.finditer(r'(?<=[.!?])\s+(?=[A-Z“"(])', text):
        if not re.search(r'\b(?:Inc|Corp|U\.S|e\.g|i\.e|Mr|Dr)\.$', text[:m.start()]):
            cuts.append(m.end())
    return list(zip(cuts, cuts[1:] + [len(text)]))


def _anchors(row, paragraphs):
    result = defaultdict(list)
    for number_field, quote_field in QUOTES:
        raw, quote = row.get(number_field, ""), row.get(quote_field, "")
        if not raw and not quote and quote_field != "本年清单证据":
            continue
        if not re.fullmatch(r"[1-9]\d*", raw) or not quote.strip() or int(raw) > len(paragraphs):
            raise ValueError(f"{row['报告期末']}, {row['产品或服务名称']}: invalid {number_field}/{quote_field}")
        n = int(raw)
        start = paragraphs[n - 1].find(quote)
        if start < 0:
            raise ValueError(f"{row['报告期末']}, {row['产品或服务名称']}: {quote_field} absent from Item 1 paragraph {n}")
        result[n].append((start, start + len(quote)))
    return result


def _year_evidence(group, filing, key):
    paragraphs = filing["paragraphs"]
    name_field = "产品或服务名称"
    names = [r[name_field] for r in group]
    if any(not n.strip() or n != n.strip() for n in names) or len({n.casefold() for n in names}) != len(names):
        raise ValueError(f"{filing['report_date']}: empty or duplicate product name")
    forms = {}
    owners = defaultdict(set)
    for row in group:
        name = row[name_field]
        aliases = [a.strip() for a in row.get("同年有据别名", "").split(" | ") if len(a.strip()) > 2]
        forms[name] = list(dict.fromkeys([name, *aliases]))
        for form in forms[name]:
            owners[form.casefold()].add(name)
    # If a shorthand has multiple owners, only the actual canonical name or a validated
    # row-specific quotation can provide an anchor. No cross-year aliases are used.
    forms = {n: [f for f in spellings if f == n or len(owners[f.casefold()]) == 1] for n, spellings in forms.items()}
    lookup = {f: _spell(f) for group_forms in forms.values() for f in group_forms}
    for row in group:
        name = row[name_field]
        if name.isalpha() and name.islower():
            # Align a lowercased catalog label with the spelling in its own verified
            # passage (e.g. the proper name "Learning" versus the ordinary verb).
            found = re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", row["本年清单证据"], re.I)
            if found:
                lookup[name] = _spell(found[0])
    spans = [{f: [m.span() for m in pat.finditer(para)] for f, pat in lookup.items()} for para in paragraphs]
    bounds = [_sentences(p) for p in paragraphs]
    biographies = [bool(re.search(r"\b(?:Mr|Ms|Mrs)\.\s+\w", p))
                   and any(word in p.casefold() for word in ("president", "officer", "director", "appointed"))
                   for p in paragraphs]
    # Issuer prefixes add no information to the continuation check. Address older and newer corporate names safely.
    skip = set(re.findall(r"[a-z0-9]+", filing["company"].casefold())) | {
        "for", "the", "and", "services", "service", "product", "products"}
    result = []
    for i, row in enumerate(group, 1):
        name = row[name_field]
        if (row["本年SEC年报"], row["本年备案编号"]) != (filing["source_url"], filing["accession"]):
            raise ValueError(f"{filing['report_date']}, {name}: catalog URL/accession differs from SEC manifest")
        anchors = _anchors(row, paragraphs)
        other_forms = {f for k, variants in forms.items() if k != name for f in variants}
        longer = {f for f in other_forms if any(v.casefold() in f.casefold() and len(v) < len(f) for v in forms[name])}
        keywords = {v for v in re.findall(r"[a-z0-9]+", name.casefold()) if not v.isdecimal()} - skip
        excerpts = []
        for n, (para, sentences, all_spans) in enumerate(zip(paragraphs, bounds, spans), 1):
            if biographies[n - 1] and n not in anchors:
                continue
            protected = [s for f in longer for s in all_spans[f]]
            candidates = [s for f in forms[name] for s in all_spans[f]]
            matches = [(a, b) for a, b in candidates if not any(c <= a and b <= d for c, d in protected)]
            matches.extend(anchors.get(n, ()))
            if not matches:
                continue
            indices = [k for k, (a, b) in enumerate(sentences) if any(c < b and a < d for c, d in matches)]
            lo, hi = min(indices), max(indices)
            if hi + 1 < len(sentences):
                a, b = sentences[hi + 1]
                extra = para[a:b]
                previous = para[sentences[hi][0]:sentences[hi][1]].strip()
                continued = (re.match(r"We (?:also )?(?:offer|provide|deliver)\b", extra)
                             and any(re.match(r"(?:Our |The )?" + re.escape(v) + r"\b", previous, re.I) for v in forms[name])
                             and keywords.intersection(re.findall(r"[a-z0-9]+", extra.casefold())))
                if re.match(r"(?:It |Its |This (?:service|product|platform|tool|model|system|application|offering|feature)\b)", extra) or continued:
                    hi += 1
            excerpts.append({"n": n, "text": para[sentences[lo][0]:sentences[hi][1]].strip()})
        result.append({"id": f"{key}-{i:03d}", "year": key, "report_date": filing["report_date"], "name": name,
                       "family": row["产品家族"], "description": row["用途说明"], "source_url": filing["source_url"],
                       "paragraphs": excerpts, "main_paragraph": int(row["本年原文段号"]),
                       "original_quote": row["本年清单证据"], "description_en": "\n".join(dict.fromkeys(e["text"] for e in excerpts))})
    return result


def load_inputs(catalog_file_or_dir, manifest, annual_file=None):
    """Return the complete product population, and chronological period metadata including verified zeroes."""
    catalog = Path(catalog_file_or_dir)
    catalog = catalog / CATALOG if catalog.is_dir() else catalog
    if catalog.name == "新品与升级明细.csv":
        raise ValueError(f"Use the full {CATALOG}, which includes established products and the first fiscal year.")
    manifest = Path(manifest)
    manifest = manifest / "manifest.csv" if manifest.is_dir() else manifest
    filings = load_filings(manifest)
    by_date = {f["report_date"]: f for f in filings}
    annual = Path(annual_file) if annual_file is not None else catalog.with_name(ANNUAL)
    rows = _csv(catalog, REQUIRED)
    groups = defaultdict(list)
    for row in rows:
        if row["报告期末"] not in by_date:
            raise ValueError(f"Catalog period {row['报告期末']} absent from the supplied filing manifest")
        groups[row["报告期末"]].append(row)
    have_counts = annual.exists() or annual_file is not None
    if have_counts:
        totals = _csv(annual, ("报告期末", "披露产品数", "SEC年报"))
        dates = [r["报告期末"] for r in totals]
        if len(set(dates)) != len(dates) or set(dates) != set(by_date):
            raise ValueError("Annual product counts and verified manifest must cover the same periods exactly once")
        for r in totals:
            d = r["报告期末"]
            if (r["SEC年报"] != by_date[d]["source_url"] or not re.fullmatch(r"\d+", r["披露产品数"])
                    or int(r["披露产品数"]) != len(groups[d])):
                raise ValueError(f"{d}: source or disclosed product count differs from annual file")
    elif set(groups) != set(by_date):
        raise ValueError(f"Catalog has missing periods {set(by_date)-set(groups)}; provide {ANNUAL} to confirm a zero-product period")
    end_years = Counter(date.fromisoformat(d).year for d in by_date)
    use_dates = any(v > 1 for v in end_years.values())
    products, periods = [], []
    for f in filings:
        d = f["report_date"]
        key = d if use_dates else date.fromisoformat(d).year
        periods.append({"year": key, "report_date": d, "source_url": f["source_url"], "accession": f["accession"],
                        "products": len(groups[d])})
        products.extend(_year_evidence(groups[d], f, key))
    meta = {"company": filings[-1]["company"], "cik": filings[-1]["cik"], "periods": periods,
            "period_key_mode": "report_date" if use_dates else "period_end_year",
            "annual_counts_verified": have_counts, "product_count": len(products),
            "period_gaps": [(a["report_date"], b["report_date"]) for a, b in zip(periods, periods[1:])
                            if (date.fromisoformat(b["report_date"]) - date.fromisoformat(a["report_date"])).days > 400]}
    return products, meta
