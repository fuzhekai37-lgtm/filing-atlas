"""Two-pass analysis of products disclosed in a single issuer's annual Form 10-Ks."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import date
import os
from pathlib import Path
import sys
import tempfile

from model_io import atomic_json, make_call


LEVELS = ("实质差异", "轻微差异", "无差异", "待复核")


def neighboring(first, second):
    d1, d2 = date.fromisoformat(first), date.fromisoformat(second)
    try:
        anniversary = d1.replace(year=d1.year + 1)
    except ValueError:
        anniversary = d1.replace(year=d1.year + 1, day=28)
    return abs((anniversary - d2).days) <= 7


def write_csv(path, fields, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def evidence_ok(filing, para, quote):
    if not isinstance(para, int) or isinstance(para, bool) or not 1 <= para <= len(filing["paragraphs"]):
        return False
    return isinstance(quote, str) and bool(quote.strip()) and quote in filing["paragraphs"][para-1]


def publish(out, filings, catalogs, comparisons, backend, model):
    from compare import norm
    annual, products, changes = [], [], []
    for i, doc in enumerate(filings):
        day = doc["report_date"]
        previous = filings[i-1] if i else None
        paired = previous is not None and neighboring(previous["report_date"], day)
        catalog = catalogs[day]
        cmp = comparisons.get(day, [])
        labels = {norm(r["name"]):r for r in cmp}
        keys = [norm(item["name"]) for item in catalog]
        if len(set(keys)) != len(keys) or (paired and (len(labels) != len(cmp) or set(keys) != set(labels))):
            raise ValueError("Duplicate or mismatched catalog/comparison rows for " + day)
        buckets = Counter()
        for item in catalog:
            if not evidence_ok(doc, item["paragraph"], item["quote"]):
                raise ValueError(f"{day} {item['name']}: invalid source paragraph or quote")
            if item.get("support_quote") and not evidence_ok(doc, item.get("support_paragraph"), item["support_quote"]):
                raise ValueError(f"{day} {item['name']}: additional source evidence is invalid")
            label = labels.get(norm(item["name"]), {}) if paired else {}
            new = label.get("new_name")
            level = label.get("difference", "")
            if paired and (new not in (0, 1) or (new == 1 and level not in LEVELS) or (new == 0 and level)):
                raise ValueError(f"{day} {item['name']}: inconsistent new-name / difference flags")
            if label.get("prior_quote") and not evidence_ok(previous, label.get("prior_paragraph"), label["prior_quote"]):
                raise ValueError(f"{day} {item['name']}: prior evidence not in previous filing")
            if label.get("prior_mention_quote") and not evidence_ok(previous, label.get("prior_mention_paragraph"), label["prior_mention_quote"]):
                raise ValueError(f"{day} {item['name']}: invalid earlier name citation")
            if label.get("prior_overlap_quote") and not evidence_ok(previous, label.get("prior_overlap_paragraph"), label["prior_overlap_quote"]):
                raise ValueError(f"{day} {item['name']}: invalid earlier capability citation")
            if label.get("current_quote") and not evidence_ok(doc, label.get("current_paragraph"), label["current_quote"]):
                raise ValueError(f"{day} {item['name']}: comparison evidence not in current filing")
            if label.get("upgrade_zh") and not evidence_ok(doc,label.get("upgrade_paragraph"),label.get("upgrade_quote")):
                raise ValueError(f"{day} {item['name']}: upgrade lacks a current-year citation")
            if new == 1:
                buckets[level] += 1
                buckets["new"] += 1
                if label.get("reappeared"):
                    buckets["returned"] += 1
            if label.get("upgrade_zh"):
                buckets["upgrade"] += 1
            row = {
                "报告期末": day, "产品或服务名称": item["name"], "产品家族": item["family"],
                "用途说明": item["description_zh"], "新名称": new, "差异等级": level,
                "历史曾出现": int(bool(label.get("reappeared"))) if new == 1 else "",
                "判断理由": label.get("reason_zh",""), "本年原文段号":item["paragraph"],
                "本年清单证据": item["quote"], "本年对比证据段号":label.get("current_paragraph") or "",
                "本年对比证据": label.get("current_quote",""),
                "上年最接近产品":label.get("prior_name",""), "上年证据段号":label.get("prior_paragraph") or "",
                "上年原文证据":label.get("prior_quote",""), "同名产品重大升级说明": label.get("upgrade_zh",""),
                "升级证据段号":label.get("upgrade_paragraph") or "", "升级证据":label.get("upgrade_quote",""),
                "本年SEC年报":doc["source_url"],"上年SEC年报":previous["source_url"] if paired else "",
                "本年备案编号":doc["accession"], "同年有据别名":" | ".join(item.get("aliases", [])),
                "上年同名核查说明":label.get("prior_name_check_zh", ""),
                "上年同名证据段号":label.get("prior_mention_paragraph") or "",
                "上年同名原文证据":label.get("prior_mention_quote", ""),
                "本年补充段号":item.get("support_paragraph") or "", "本年补充证据":item.get("support_quote", ""),
                "上年比较依据类型":label.get("prior_basis",""), "上年同名出现的性质":label.get("prior_mention_role",""),
                "上年相近能力核查说明":label.get("prior_overlap_check_zh",""),
                "上年相近能力段号":label.get("prior_overlap_paragraph") or "", "上年相近能力证据":label.get("prior_overlap_quote",""),
                "模型校验说明":label.get("validation_note_zh",""),
            }
            products.append(row)
            if new == 1 or label.get("upgrade_zh"):
                changes.append(row)
        def count(key):
            return buckets[key] if paired else None
        annual.append({"报告期末":day,"披露产品数":len(catalog),"新名称数":count("new"),
                       "实质差异新增":count("实质差异"),"轻微差异":count("轻微差异"),
                       "无差异":count("无差异"),"待复核":count("待复核"),
                       "新名称中历史曾出现":count("returned"),"同名重大升级":count("upgrade"),
                       "比较基期":previous["report_date"] if paired else "",
                       "说明":"" if paired else ("样本首年" if previous is None else "缺少相邻财年"),
                       "SEC年报":doc["source_url"]})
    if not products:
        raise ValueError("No product rows found in any year; check Item 1 before delivering an empty result.")
    out = Path(out)
    if out.exists():
        raise FileExistsError(f"Use a new output directory: {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        stage = Path(tmp) / "deliver"
        stage.mkdir()
        write_csv(stage/"年度业务增长.csv", list(annual[0]), annual)
        write_csv(stage/"产品逐年清单.csv", list(products[0]), products)
        write_csv(stage/"新品与升级明细.csv", list(products[0]), changes)
        atomic_json(stage/"运行记录.json", {
            "issuer":filings[0]["company"],"cik":filings[0]["cik"],"backend":backend,"model":model or "backend default",
            "scope":"Item 1 Business; named external offerings with a disclosed identifiable use",
            "periods":[{"report_date":r["report_date"],"accession":r["accession"],"url":r["source_url"],
                        "paragraphs":len(r["paragraphs"])} for r in filings],
            "annual":annual,"product_year_rows":len(products),
            "new_name_definition":"Name absent from the prior annual catalog after typographic normalization and unambiguous source-supported short-name or acronym matching. Rebrands remain new names.",
            "substantial_definition":"Newly named offering with a disclosed core capability, customer use, or delivery method not covered by the prior year's portfolio.",
            "reappearance":"Previously disclosed in the available sample before the immediately preceding year.",
            "uncertainty":"Unknown differences are kept separate. Prior absence from disclosure does not establish launch date.",
        })
        stage.rename(out)
    return annual


def run(manifest, out, work, backend, model, workers):
    from business import load_filings
    from catalog import extract_catalog, audit_coverage, verify_catalog, reconcile_catalogs
    filings = load_filings(manifest)
    work = Path(work)
    call = make_call(work/"calls", backend, model)
    dates = [r["report_date"] for r in filings]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        raw = dict(zip(dates, pool.map(lambda f: extract_catalog(f, call),filings)))
        union = [row for day in dates for row in raw[day]]
        audited = dict(zip(dates, pool.map(
            lambda f: audit_coverage(f, raw[f["report_date"]], union, call), filings)))
        verified = dict(zip(dates, pool.map(
            lambda f: verify_catalog(f, audited[f["report_date"]], union, call), filings)))
    catalogs = reconcile_catalogs(filings, audited, verified, call, workers)
    atomic_json(work/"catalogs.json",catalogs)
    return run_comparisons(filings,catalogs,out,work,backend,model,workers)


def run_comparisons(filings, catalogs, out, work, backend, model, workers):
    from compare import compare_year, catalog_history_names
    work = Path(work)
    call = make_call(work/"calls", backend, model)
    pairs, seen = [], set()
    for i in range(1, len(filings)):
        prev,curr = filings[i-1],filings[i]
        if neighboring(prev["report_date"],curr["report_date"]):
            pairs.append((prev,curr,set(seen)))
        seen.update(catalog_history_names(catalogs[prev["report_date"]], prev))
    def compare_pair(pair):
        prev,curr,history = pair
        labels = compare_year(prev,curr,catalogs[prev["report_date"]],catalogs[curr["report_date"]],history,call)
        atomic_json(work/"comparisons"/(curr["report_date"]+".json"),labels)
        print(f"Completed comparison to {curr['report_date']}",flush=True)
        return curr["report_date"],labels
    with ThreadPoolExecutor(max_workers=workers) as pool:
        comparisons = dict(pool.map(compare_pair, pairs))
    return publish(out, filings, catalogs, comparisons, backend, model)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("manifest", type=Path, help="One issuer's sec-ten-k manifest.csv")
    p.add_argument("--out",type=Path,required=True,help="New results folder")
    p.add_argument("--work-dir",type=Path,help="Cache for resuming model calls")
    p.add_argument("--backend",choices=("responses","codex"))
    p.add_argument("--model")
    p.add_argument("--workers",type=int,default=3)
    args=p.parse_args()
    if args.out.exists() or args.workers<1:
        p.error("Choose a new --out directory and --workers >= 1.")
    backend=args.backend or ("responses" if os.getenv("OPENAI_API_KEY") else "codex")
    totals=run(args.manifest,args.out,args.work_dir or args.out.parent/".product-growth-cache",
               backend,args.model or os.getenv("OPENAI_MODEL"),args.workers)
    print(f"{len(totals)} reporting periods. {args.out.resolve()}")


if __name__=="__main__":
    try:
        main()
    except (ValueError, OSError, RuntimeError) as exc:
        sys.exit(str(exc))
