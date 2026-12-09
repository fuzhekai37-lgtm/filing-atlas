"""Build ten preregisterable annual signals from one issuer's SEC analysis outputs."""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import date, datetime
import hashlib
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from openpyxl import load_workbook


NAMES = {
    "F01": "实质创新强度", "F02": "净产品广度增长", "F03": "新名称实质转化率",
    "F04": "风险披露分散度", "F05": "风险结构稳定度", "F06": "风险披露扩张反向信号",
    "F07": "严格AI产品渗透率", "F08": "AI采用动量", "F09": "新品净风险缓释",
    "F10": "风险调整后实质创新强度",
}
VERSION = "filing-factor-v1"
WORD = re.compile(r"[\w]+(?:[’'-][\w]+)*")
MIN_COVERAGE = 0.5


def check(condition, message):
    if not condition:
        raise ValueError(message)


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        fields = reader.fieldnames or []
        check(fields and len(set(fields)) == len(fields), f"CSV headers: {path}")
        rows = list(reader)
        check(all(None not in row and None not in row.values() for row in rows), f"CSV width: {path}")
        return rows


def unique(rows, field):
    values = {r[field]: r for r in rows}
    check(len(values) == len(rows), f"Duplicate {field}")
    return values


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def iso(value):
    if isinstance(value, datetime):
        value = value.date()
    return date.fromisoformat(str(value)).isoformat()


def count(value):
    if value in (None, ""):
        return None
    check(re.fullmatch(r"\d+", str(value)), f"Invalid nonnegative count: {value}")
    return int(value)


def ratio(a, b):
    return a / b if a is not None and b else None


def adjacent(previous, current):
    if not previous:
        return False
    before, after = date.fromisoformat(previous), date.fromisoformat(current)
    try:
        anniversary = before.replace(year=before.year + 1)
    except ValueError:
        anniversary = before.replace(year=before.year + 1, day=28)
    return abs((anniversary - after).days) <= 7


def load_manifest(path):
    periods = unique(read_csv(path), "report_date")
    check(periods, "Empty filing manifest")
    ciks, accessions = set(), set()
    for d, filing in periods.items():
        filed = iso(filing["filing_date"])
        cik = str(int(filing["cik"])).zfill(10)
        acc = filing["accession"]
        check(iso(d) == d and d <= filed and filing["form"] == "10-K", f"Invalid filing {d}")
        check(re.fullmatch(r"\d{10}-\d{2}-\d{6}", acc) and acc not in accessions, f"Invalid accession {acc}")
        url = rf"https://(?:www\.)?sec\.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/[^?#]+"
        check(re.fullmatch(url, filing["url"]), f"SEC URL/CIK/accession mismatch {d}")
        ciks.add(cik)
        accessions.add(acc)
    check(len(ciks) == 1, "Expected one issuer in manifest")
    return periods, ciks.pop()


def load_growth(files, filings):
    annual = unique(read_csv(files["growth"]), "报告期末")
    check(annual.keys() == filings.keys(), "Growth periods differ from manifest")
    grouped = defaultdict(list)
    for row in read_csv(files["catalog"]):
        d = row["报告期末"]
        check(row["本年备案编号"] == filings[d]["accession"] and row["本年SEC年报"] == filings[d]["url"],
              f"Catalog filing mismatch {d}")
        grouped[d].append(row)
    previous = None
    for d in sorted(annual):
        row = annual[d]
        catalog = grouped[d]
        unique(catalog, "产品或服务名称")
        check(row["SEC年报"] == filings[d]["url"] and count(row["披露产品数"]) == len(catalog), f"Growth denominator {d}")
        base = row["比较基期"]
        if base:
            check(base == previous, f"Growth base period mismatch {d}")
            additions = [p for p in catalog if p["新名称"] == "1"]
            check(len(additions) == count(row["新名称数"]) and
                  sum(p["差异等级"] == "实质差异" for p in additions) == count(row["实质差异新增"]),
                  f"Growth counts differ from catalog {d}")
        else:
            check(row["新名称数"] == row["实质差异新增"] == "", f"New-product counts lack a comparison year {d}")
        previous = d
    return annual, grouped


def load_risks(files, filings):
    topics = unique(read_csv(files["taxonomy"]), "类别编号")
    risks = unique(read_csv(files["risks"]), "id")
    words = defaultdict(Counter)
    for key, row in risks.items():
        d = row["report_date"]
        topic = row["category_id"]
        n = count(row["body_word_count"])
        check(row["accession"] == filings[d]["accession"] and row["source_url"] == filings[d]["url"], f"Risk filing {key}")
        check(topic in topics or topic == "REVIEW", f"Unknown category {topic}")
        check(n == len(WORD.findall(row["body"])), f"Risk word count differs {key}")
        words[d][topic] += n
    return set(topics), words


def check_trends(path, filings, topics, words):
    """Verify published shares or counts against Item 1A classified evidence."""
    groups = topics | {"REVIEW"}
    if path.suffix == ".csv":
        rows = read_csv(path)
        observed = {(r["report_date"], r["category_id"]): r for r in rows}
        check(len(observed) == len(rows), "Duplicate row in risk trend data")
        check(set(observed) == {(d, k) for d in filings for k in groups}, "Risk-trend coverage differs")
        for (d, k), row in observed.items():
            check(count(row["words"]) == words[d][k] and count(row["total_words"]) == sum(words[d].values()),
                  f"Risk-trend words differ at {d} {k}")
        return
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        rows = iter(wb["年度占比"].values)
        header = next((r for r in rows if "财年" in r and groups.issubset(r)), None)
        check(header is not None, "Risk-trend workbook lacks fiscal years and complete category columns")
        seen = set()
        for row in rows:
            value = row[header.index("财年")]
            if not isinstance(value, (date, datetime)) and str(value) not in filings:
                continue
            d = iso(value)
            check(d in filings and d not in seen, f"Unexpected risk-trend period {d}")
            total = sum(words[d].values())
            for topic in groups:
                share = row[header.index(topic)]
                check(total and isinstance(share, (float, int)) and math.isclose(share, words[d][topic]/total, abs_tol=1e-7),
                      f"Risk-trend share differs at {d} {topic}")
            seen.add(d)
        check(seen == set(filings), "Risk-trend workbook coverage differs")
    finally:
        wb.close()


def load_ai(files, filings, cik, growth):
    snap = load_json(files["ai_audit"])
    binding = snap["binding"]
    check(str(binding["cik"]).zfill(10) == cik, "AI audit issuer mismatch")
    periods = unique(binding["periods"], "report_date")
    check(periods.keys() == filings.keys(), "AI filing periods differ")
    years = {str(p["year"]): d for d, p in periods.items()}
    check(len(years) == len(periods), "AI fiscal period keys are ambiguous")
    canonical = json.dumps(snap["labels"], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    check(hashlib.sha256(canonical).hexdigest() == snap["labels_sha256"], "AI labels checksum mismatch")
    decisions = defaultdict(Counter)
    for key, row in unique(snap["labels"], "id").items():
        year = key.rsplit("-", 1)[0]
        check(year in years, f"Unmatched AI label {key}")
        a, s = row["label"], row["strict_label"]
        check(type(a) is int and type(s) is int and 0 <= s <= a <= 1, f"Invalid label {key}")
        decisions[years[year]].update(total=1, main=a, strict=s)
    output = {}
    annual = unique(read_csv(files["ai"]), "财年")
    check(annual.keys() == years.keys(), "AI annual table coverage differs")
    for year, d in years.items():
        check((periods[d]["accession"], periods[d]["source_url"]) == (filings[d]["accession"], filings[d]["url"]),
              f"AI filing identity {d}")
        row = annual[year]
        n, a, s = (count(row[k]) for k in ("全部披露产品服务数", "AI产品数_语义", "严格口径AI产品数"))
        check(n == count(growth[d]["披露产品数"]) and [n, a, s] == [decisions[d][k] for k in ("total","main","strict")],
              f"AI audit or complete product denominator differs {d}")
        output[d] = (a, s)
    return output


def load_exposures(files, cik, catalog, topics, filings):
    audit = load_json(files["exposure_audit"])
    provenance = audit["provenance"]
    check(str(provenance["cik"]).zfill(10) == cik and set(provenance["report_dates"]) == set(filings),
          "Product-risk audit issuer/periods differ")
    for key in ("catalog", "taxonomy", "risks", "manifest"):
        path = files[key]
        expected = provenance["source_files"].get(path.name)
        if expected:
            check(file_hash(path) == expected, f"Product-risk audit used a different {path.name}")
    products = unique(audit["products"], "pid")
    additions = {(d, p["产品或服务名称"], p["差异等级"]) for d, rows in catalog.items() for p in rows if p["新名称"] == "1"}
    check(len(products) == len(additions) and
          {(p["报告期末"], p["产品或服务名称"], p["差异等级"]) for p in products.values()} == additions,
          "Product-risk product population differs from growth catalog")
    check({r["类别编号"] for r in audit["topics"]} == topics, "Product-risk taxonomy mismatch")
    pairs = {(r["pid"], r["topic"]): r for r in audit["model_details"]}
    check(len(pairs) == len(audit["model_details"]) and set(pairs) == {(p,t) for p in products for t in topics},
          "Incomplete or duplicated product-risk model grid")
    humans = {(r["pid"],r["topic"]): r for r in audit["human_decisions"]}
    check(len(humans) == len(audit["human_decisions"]) and set(humans) <= set(pairs), "Invalid human decisions")
    wb = load_workbook(files["exposure"], read_only=True, data_only=True)
    counters = defaultdict(Counter)
    try:
        rows = iter(wb["逐项证据"].values)
        headings = next((r for r in rows if "当前工作分" in r and "产品编号" in r), None)
        check(headings is not None, "Missing published working-score grid")
        seen = set()
        for cells in rows:
            r = dict(zip(headings, cells))
            pid, topic = r["产品编号"], r["风险编号"]
            if not pid and not topic:
                continue
            k = (pid, topic)
            check(k in pairs and k not in seen, f"Unexpected or duplicate exposure pair {k}")
            seen.add(k)
            p, model = products[pid], pairs[k]
            d = iso(r["报告期末"])
            check(d == p["报告期末"] and r["产品或服务名称"] == p["产品或服务名称"] and r["差异等级"] == p["差异等级"],
                  f"Product-risk row disagrees with audit {k}")
            check(r["模型初判"] == model.get("initial_score", model["score"]), f"Model-score mismatch {k}")
            score, human = r["当前工作分"], humans.get(k)
            if human:
                status = {"confirm": "人工确认", "override": "人工改判", "defer": "人工暂缓"}[human["decision"]]
                check(r["复核状态"] == status and r["复核人"] == human["human_reviewer"]
                      and score == human["human_score"], f"Working vs signed human score {k}")
            else:
                check(r["复核状态"] in ("待人工复核", "模型暂定"), f"Unknown/unattributed score {k}")
                expected = None if r["复核状态"] == "待人工复核" else model["score"]
                check(score == expected and r["人工终分"] is None, f"Working score disagrees with audit {k}")
            check(score is None or (type(score) is int and score in (-1,0,1)), f"Invalid working score {k}")
            check(score != -1 or (human and human["decision"] in ("confirm","override") and human["human_reviewer"]),
                  f"Unsigned risk relief {k}")
            key = {None:"missing", -1:"decrease", 0:"zero", 1:"increase"}[score]
            for group in ["all", "substantial"] if p["差异等级"] == "实质差异" else ["all"]:
                counters[d, group][key] += 1
        check(seen == set(pairs), "Working-score coverage differs from audit")
    finally:
        wb.close()
    return counters


def risk_shares(counts):
    assigned = sum(n for k,n in counts.items() if k != "REVIEW")
    return {k: n/assigned for k,n in counts.items() if k != "REVIEW"} if assigned else {}


def exposure_counts(scores):
    total = sum(scores.values())
    known = total - scores["missing"]
    return {"possible": total, "known": known, "unknown": scores["missing"], "increase": scores["increase"],
            "decrease": scores["decrease"], "zero": scores["zero"], "coverage": ratio(known,total)}


def calculate(d, prev, growth, words, ai, exposures):
    current = growth[d]
    p = count(current["披露产品数"])
    n, s = count(current["新名称数"]), count(current["实质差异新增"])
    adjacent_period = adjacent(prev, d)
    valid_base = adjacent_period and current["比较基期"] == prev
    old_p = count(growth[prev]["披露产品数"]) if adjacent_period else None
    f1 = ratio(s, old_p) if valid_base else None
    w = words[d]
    shares = risk_shares(w)
    prior_shares = risk_shares(words[prev]) if adjacent_period else {}
    total_words = sum(w.values())
    prior_words = sum(words[prev].values()) if adjacent_period else None
    a, strict = ai[d]
    main_share = ratio(a,p)
    prior_main = ratio(ai[prev][0],old_p) if adjacent_period else None
    all_scores = exposure_counts(exposures[d, "all"])
    core_scores = exposure_counts(exposures[d, "substantial"])
    if not adjacent_period:
        comparison_reason = "没有相邻且可比的上一财年"
    elif not valid_base:
        comparison_reason = "业务增长表未确认相邻比较基期"
    else:
        comparison_reason = ""
    period_reason = "没有相邻且可比的上一财年" if not adjacent_period else ""
    def exposure_reason(scores):
        if comparison_reason:
            return comparison_reason
        if not scores["possible"]:
            return "该组没有新品与风险类别组合"
        return f"有工作分的组合为 {scores['known']}/{scores['possible']}，低于预设的 50% 覆盖率"
    risk_evidence = dict(total_words=total_words, unknown_words=w["REVIEW"], category_word_counts=dict(w))
    change_evidence = dict(**risk_evidence, previous_category_word_counts=dict(words[prev]) if adjacent_period else None)
    f9 = None
    if valid_base and all_scores["coverage"] is not None and all_scores["coverage"] >= MIN_COVERAGE:
        f9 = (all_scores["decrease"] - all_scores["increase"]) / all_scores["known"]
    f10 = None
    if f1 is not None and s == 0:
        f10 = 0.0
    elif f1 is not None and (core_scores["coverage"] or 0) >= MIN_COVERAGE:
        f10 = f1 * (1 - core_scores["increase"] / core_scores["known"])
    return {
        "F01": (f1, {"substantial":s, "previous_products":old_p}, comparison_reason or "上期披露产品为零"),
        "F02": (ratio(p-old_p,old_p) if old_p else None, {"products":p, "previous_products":old_p}, period_reason or "上期披露产品为零"),
        "F03": (ratio(s,n) if valid_base else None, {"substantial":s,"new_names":n,"unresolved_difference":count(current["待复核"])}, comparison_reason or "本期没有新名称"),
        "F04": (1-sum(p_i*p_i for p_i in shares.values()) if shares else None, risk_evidence, "当期没有可归类的风险正文词数"),
        "F05": (-sum(abs(shares.get(k,0)-prior_shares.get(k,0)) for k in shares.keys() | prior_shares.keys())/2 if shares and prior_shares else None,
                change_evidence, period_reason or "当期或上期没有可归类的风险正文词数"),
        "F06": (-math.log(total_words/prior_words) if total_words and prior_words else None,
                {"total_words":total_words, "previous_total_words":prior_words}, period_reason or "当期或上期风险正文词数为零"),
        "F07": (ratio(strict,p), {"strict_ai":strict,"products":p}, "当期披露产品数为零"),
        "F08": (main_share-prior_main if main_share is not None and prior_main is not None else None,
                {"main_ai":a,"products":p,"previous_main_ai":ai[prev][0] if adjacent_period else None,"previous_products":old_p}, period_reason or "当期或上期披露产品数为零"),
        "F09": (f9, all_scores, exposure_reason(all_scores)),
        "F10": (f10, {"substantial":s,"previous_products":old_p,**core_scores},
                comparison_reason or ("上期披露产品为零" if not old_p else exposure_reason(core_scores))),
    }


def use_vintages(index_path, current_rows):
    """Use the archived values, never assign an early date to a later rebuilt value."""
    index = unique(read_csv(index_path), "period_end")
    periods = {r["period_end"] for r in current_rows}
    check(set(index) <= periods, "Archive index refers to an unknown period")
    archives = {}
    for d, item in index.items():
        snapshot = index_path.parent / item["snapshot_path"]
        checksum = file_hash(snapshot)
        check(checksum == item["sha256"], f"Archived signal file checksum {d}")
        published = iso(item["available_date"])
        all_rows = read_csv(snapshot)
        check(all_rows and all(iso(r["filing_date"]) <= published and iso(r["available_date"]) <= published
                               and r["period_end"] <= d and r["source_version"] == VERSION for r in all_rows),
              f"Archive contains later periods, uses later data, or method version differs: {d}")
        block = unique([r for r in all_rows if r["period_end"] == d], "factor_id")
        check(set(block) == set(NAMES), f"Archived signal vector missing factors {d}")
        archives[d] = (block, published, checksum)
    for current in current_rows:
        d = current["period_end"]
        if d not in archives:
            continue
        block, available, checksum = archives[d]
        archived = block[current["factor_id"]]
        check(available >= current["available_date"], f"Archive timestamp precedes a required SEC filing {d}")
        for field in ("cik", "period_end", "filing_date", "accession", "source_url", "factor_name"):
            check(archived[field] == current[field], f"Archived identity differs for {d}: {field}")
        check(isinstance(json.loads(archived["inputs_json"]), dict) and
              re.fullmatch(r"[0-9a-f]{64}", archived["source_bundle_sha256"]), f"Invalid archive provenance {d}")
        raw = archived["value"]
        check((not raw and archived["missing_reason"]) or (raw and math.isfinite(float(raw)) and not archived["missing_reason"]),
              f"Invalid archived value or missingness {d}")
        for field in ("value", "inputs_json", "missing_reason", "source_bundle_sha256"):
            current[field] = archived[field]
        current.update(available_date=available, vintage_status="archived_as_supplied", vintage_sha256=checksum)


def build(args):
    files = {
        "manifest":args.manifest, "growth":args.growth/"年度业务增长.csv", "catalog":args.growth/"产品逐年清单.csv",
        "risks":args.risk/"risk_items.csv", "taxonomy":args.risk/"risk_taxonomy.csv",
        "exposure":args.exposure/"新品与风险关联.xlsx", "exposure_audit":args.exposure/"分析底稿.json",
        "ai":args.ai/"年度AI采用占比.csv", "ai_audit":args.ai/"AI判读底稿.json",
    }
    if args.trends:
        trends = args.trends
        if trends.is_dir():
            machine = trends/"annual_category.csv"
            trends = machine if machine.is_file() else trends/"年度风险披露占比.xlsx"
        files["trends"] = trends
    filings, cik = load_manifest(files["manifest"])
    growth, catalog = load_growth(files, filings)
    topics, words = load_risks(files, filings)
    if args.trends:
        check_trends(files["trends"], filings, topics, words)
    ai = load_ai(files, filings, cik, growth)
    exposures = load_exposures(files, cik, catalog, topics, filings)
    hashes = {k: file_hash(p) for k,p in sorted(files.items())}
    bundle = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    rows, previous = [], None
    for d in sorted(filings):
        filing = filings[d]
        for indicator, (value, evidence, missing) in calculate(d, previous, growth, words, ai, exposures).items():
            available = filing["filing_date"]
            if previous and indicator not in {"F04","F07"}:
                available = max(available, filings[previous]["filing_date"])
            rows.append(dict(cik=cik, period_end=d, filing_date=filing["filing_date"], available_date=available,
                             accession=filing["accession"], source_url=filing["url"], factor_id=indicator,
                             factor_name=NAMES[indicator], value=value, missing_reason=missing if value is None else "",
                             vintage_status="retrospective_reconstruction", source_version=VERSION,
                             inputs_json=json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",",":")),
                             source_bundle_sha256=bundle, vintage_sha256=""))
        previous = d
    if args.vintages:
        use_vintages(args.vintages, rows)
        hashes["vintage_index"] = file_hash(args.vintages)
    return rows, hashes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("manifest","growth","risk","exposure","ai","out"):
        parser.add_argument("--" + field, required=True, type=Path)
    parser.add_argument("--trends", type=Path, help="Optional risk-trend table or its output directory")
    parser.add_argument("--vintages", type=Path, help="Optional dated archive index (see references/factors.md)")
    args = parser.parse_args()
    if args.out.exists():
        parser.exit(1, f"Choose a new result directory: {args.out}\n")
    try:
        rows, hashes = build(args)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=args.out.parent) as temp:
            stage = Path(temp)/"signals"
            stage.mkdir()
            with (stage/"signals.csv").open("w", encoding="utf-8-sig", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
            provenance = {"version":VERSION, "exposure_coverage_threshold":MIN_COVERAGE,"source_sha256":hashes,
                          "vintage_status_counts":dict(Counter(r["vintage_status"] for r in rows))}
            (stage/"signal_sources.json").write_text(json.dumps(provenance, ensure_ascii=False, indent=2), encoding="utf-8")
            stage.rename(args.out)
        print(f"{len(rows)} factor-period rows. {args.out}")
    except (KeyError, ValueError, OSError, StopIteration) as exc:
        parser.exit(1, f"Cannot build signals: {exc}\n")


if __name__ == "__main__":
    main()
