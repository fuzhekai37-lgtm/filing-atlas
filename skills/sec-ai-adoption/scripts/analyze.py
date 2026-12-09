"""Analyze AI adoption in a single issuer's annual catalog of products and services."""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

from keywords import load_dictionary, score
from model_io import atomic_json, make_call
from session_io import SessionPending, make_session_call


RUBRIC = "sec-ai-adoption-v1"
METHOD = ("分母为每份 10-K Item 1 产品清单中的全部具名产品和服务。AI_Label 表示该年证据支持该产品直接使用 AI、"
          "支持 AI 开发或运行，或明确向客户提供 AI 服务。严格口径只计有具体功能或开发、运行用途证据的产品。"
          "0 表示当前披露未证实。关键词法在相同的当年英文描述中使用固定的 20 组词形，AI_Count 为非重叠出现次数，"
          "大于 0 即命中。语义模型阅读产品与原文，独立判读时看不到词典分数。")
CSV_COLUMNS = ("财年","全部披露产品服务数","AI产品数_语义","AI占比_语义","词典命中产品数","词典命中占比",
               "两法均命中","仅语义","仅词典","语义边界标记数","严格口径AI产品数","严格口径AI占比")
POSITIVE_KINDS = {"直接使用AI", "支持AI开发或运行", "明确提供AI服务"}


def digest(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def binding(products, meta, dictionary):
    # Paths and machine-specific metadata are intentionally outside the fingerprint.
    filings = [{k:p[k] for k in ("year","report_date","accession","source_url")} for p in meta["periods"]]
    input_fields = ("id","year","name","family","description","source_url","main_paragraph",
                    "original_quote","description_en","paragraphs")
    evidence = [{key:p[key] for key in input_fields} for p in products]
    return {"format":1,"rubric":RUBRIC,"cik":meta["cik"],"periods":filings,
            "evidence_sha256":digest(evidence),"dictionary_sha256":digest(dictionary)}


def validate_labels(products, labels):
    if not isinstance(labels,list) or len(labels)!=len(products):
        raise ValueError("AI decisions do not cover the complete product catalog.")
    for p,l in zip(products,labels):
        if not isinstance(l,dict) or p["id"] != l.get("id"):
            raise ValueError("AI decisions and product IDs or order do not agree.")
        label, strict, kind = l.get("label"), l.get("strict_label"), l.get("kind")
        if (type(label) is not int or label not in (0,1) or type(strict) is not int or
                strict not in (0,1) or strict>label or type(l.get("uncertain")) is not bool or
                not isinstance(kind,str) or kind not in POSITIVE_KINDS | {"未证实"} or bool(label)!=(kind in POSITIVE_KINDS) or
                (strict and kind=="明确提供AI服务")):
            raise ValueError("Invalid main/strict AI classification: "+p["id"])
        n,q = l.get("paragraph"),l.get("quote")
        if (type(n) is not int or not isinstance(q,str) or not q.strip() or not isinstance(l.get("reason"),str)
                or not l["reason"].strip() or not any(e["n"]==n and q in e["text"] for e in p["paragraphs"])):
            raise ValueError("Decision lacks a reason or valid current-year product citation: "+p["id"])


def aggregate(products, labels, keyword_rows, periods):
    validate_labels(products,labels)
    if [k["id"] for k in keyword_rows] != [p["id"] for p in products]:
        raise ValueError("Keyword scores do not match the complete ordered catalog.")
    rows = []
    for p,l,k in zip(products,labels,keyword_rows):
        if k["count"] != len(k["matches"]) or k["hit"] != int(bool(k["count"])):
            raise ValueError("Invalid keyword result: "+p["id"])
        row = {key:value for key,value in p.items() if key!="paragraphs"}
        # Supply only classification fields to the report. A saved label cannot replace source identity.
        row.update({key:l[key] for key in ("label","strict_label","kind","paragraph","quote","reason","uncertain")})
        row.update({key:k[key] for key in ("hit","count","terms","matched_text")})
        rows.append(row)
    annual=[]
    for period in periods:
        group = [r for r in rows if r["year"]==period["year"]]
        annual.append({**period, "total":len(group),"ai":sum(r["label"] for r in group),
            "dict_ai":sum(r["hit"] for r in group),"strict_ai":sum(r["strict_label"] for r in group),
            "overlap":sum(r["label"]==r["hit"]==1 for r in group),
            "model_only":sum(r["label"]==1 and r["hit"]==0 for r in group),
            "dict_only":sum(r["hit"]==1 and r["label"]==0 for r in group),
            "uncertain":sum(r["uncertain"] for r in group)})
    if sum(a["total"] for a in annual)!=len(rows):
        raise ValueError("Annual denominators do not reconcile.")
    return rows,annual


def write_annual(path,annual):
    with path.open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.writer(f)
        writer.writerow(CSV_COLUMNS)
        for a in annual:
            def fraction(key):
                return format(a[key]/a["total"],".8f") if a["total"] else ""
            writer.writerow([a["year"],a["total"],a["ai"],fraction("ai"),a["dict_ai"],fraction("dict_ai"),
                             a["overlap"],a["model_only"],a["dict_only"],a["uncertain"],a["strict_ai"],fraction("strict_ai")])


def run(args):
    from source_data import load_inputs
    from report import write_workbook
    out=args.out.resolve()
    if out.exists():
        raise FileExistsError(f"Choose a new result directory: {out}")
    products,meta=load_inputs(args.catalog,args.manifest)
    for previous, following in meta["period_gaps"]:
        print(f"报告期末 {previous} 至 {following} 间隔超过 400 天，解读趋势时请核对年报覆盖期。", file=sys.stderr)
    dictionary=load_dictionary()
    keyword_rows=score(products,dictionary)
    context=binding(products,meta,dictionary)
    if args.reuse_decisions:
        snapshot=json.loads(args.reuse_decisions.read_text(encoding="utf-8-sig"))
        if snapshot.get("binding")!=context:
            raise ValueError("The saved decisions do not match this issuer, evidence, period sequence, dictionary or rubric.")
        labels=snapshot.get("labels")
        if snapshot.get("labels_sha256")!=digest(labels):
            raise ValueError("Saved decision checksum mismatch.")
        provenance=snapshot["provenance"]
    else:
        from semantic import classify
        cache=(args.work_dir or out.parent/".sec-ai-adoption-cache").resolve()
        if cache==out or out in cache.parents:
            raise ValueError("Use a work directory outside the new result directory.")
        backend=args.backend or ("responses" if os.getenv("OPENAI_API_KEY") else "codex")
        model=args.model or os.getenv("OPENAI_MODEL")
        if backend == "session":
            call = make_session_call(cache)
            model_name = "current Codex session"
        else:
            call = make_call(cache/"calls",backend,model)
            model_name = model or ("gpt-4.1" if backend=="responses" else "Codex CLI default")
        labels=classify(products,keyword_rows,call,workers=args.workers)
        provenance={"backend":backend,"model":model_name}
    rows,annual=aggregate(products,labels,keyword_rows,meta["periods"])
    out.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        stage=Path(tmp)/"result"
        stage.mkdir()
        write_annual(stage/"年度AI采用占比.csv",annual)
        write_workbook(stage/"年报AI产品占比.xlsx",rows,annual,dictionary,METHOD)
        atomic_json(stage/"AI判读底稿.json",{"binding":context,"company":meta["company"],"provenance":provenance,
                                          "labels_sha256":digest(labels),"labels":labels})
        if out.exists():
            raise FileExistsError(out)
        stage.rename(out)
    print(f"{meta['company']}: {len(annual)} periods, {len(rows)} product-year rows. {out}")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--catalog",required=True,type=Path,help="sec-product-growth output folder or complete annual catalog CSV")
    p.add_argument("--manifest",required=True,type=Path,help="sec-ten-k manifest.csv for the catalog's issuer and periods")
    p.add_argument("--out",required=True,type=Path,help="New result directory")
    p.add_argument("--reuse-decisions",type=Path,help="Revalidate a saved decision snapshot and rebuild the report offline")
    p.add_argument("--work-dir",type=Path,help="Resumable model-response cache directory")
    p.add_argument("--backend",choices=("codex","responses","session"))
    p.add_argument("--model")
    p.add_argument("--workers",type=int,default=4)
    args=p.parse_args()
    if args.workers<1:
        p.error("--workers must be positive")
    if args.reuse_decisions and (args.backend or args.model):
        p.error("--reuse-decisions uses no model; omit --backend and --model")
    if args.backend == "session" and (args.model or not args.work_dir):
        p.error("--backend session requires --work-dir and uses the model in the current Codex conversation")
    try:
        run(args)
    except SessionPending as exc:
        folder = exc.request_path.parent
        missing = sum(not (exc.answer_path.parent / (request.stem + ".json")).exists() for request in folder.glob("*.txt"))
        p.exit(3, f"{missing} session request(s) awaiting model judgments in {folder}.\n{exc}\n")
    except (ValueError, OSError, RuntimeError, KeyError, ImportError) as exc:
        p.exit(1, f"{exc}\n")


if __name__=="__main__":
    main()
