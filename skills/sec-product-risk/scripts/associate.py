"""Calibrate, score, and review new-product exposure to an issuer's Form 10-K risks."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

from judge import judge_products
from model_io import atomic_json, make_call
from source_data import load


DEFAULT_RULES = """按发行人、相邻财年和实际提供的最接近产品比较。拆清客户的收益和发行人承担的责任。
0表示已有充分的产品说明、未识别与该主题有关的增量机制；披露缺口及有具体关联而方向不足时用null。
更名、新列示、收购及重新出现本身不能证明敞口变化；收购纳入运营责任时与上年发行人实际组合比较。
若已有类似服务，说明新产品改变了哪个具体环节、对象、交付责任或依赖。不得仅凭每个新品都要竞争或都可能出故障而逐一赋分。
合理经济推断须结合两侧证据，注明推断，避免断言实际损失、概率或影响幅度。+1与-1衡量方向；产品有效防护客户并不自动降低发行人风险。
上年功能难辨的硬件型号及待复核产品仍逐类阅读；不能在两年原文没有区别时臆造功能。"""


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_csv(path, rows, columns):
    with Path(path).open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=columns,extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def score_batches(products, topics, risks, rules, call, workers, size, stage):
    by_year=defaultdict(list)
    for p in products:
        by_year[p["报告期末"]].append(p)
    batches=[(day,items[i:i+size]) for day,items in by_year.items() for i in range(0,len(items),size)]
    def process(day, batch):
        same_year=[r for r in risks if r["report_date"]==day]
        return judge_products(batch,topics,same_year,rules,call)
    judgments={}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures={pool.submit(process,day,batch):(day,batch) for day,batch in batches}
        for idx,fut in enumerate(as_completed(futures),1):
            day,batch=futures[fut]
            for r in fut.result():
                judgments[r["pid"],r["topic"]]=r
            print(f"{stage}: {idx}/{len(batches)} batches ({day}, {len(batch)} products)",flush=True)
    return [judgments[p["pid"],t["类别编号"]] for p in products for t in topics]


def pilot(products, topics, risks, options, rules, call):
    from review import select_pilot,select_examples
    sample=select_pilot(products)
    draft=score_batches(sample,topics,risks,rules,call,options.workers,options.batch_size,"pilot")
    atomic_json(options.work_dir/"pilot-details.json",draft)
    examples=select_examples(sample,topics,draft)
    if not examples:
        return [],rules
    cases=[{k:r[k] for k in ("name","date","topic_name","score","reason","product_quote","risk_quote","mixed") if k in r} for r in examples]
    prompt=("已明确的项目准则：\n"+rules+"\n以下是校准样例的模型初判。根据这些边界情形，写3–6条适用于任意公司/财年的操作细则。"
            "只提炼可复用的证据标准，不使用公司、产品、具体年份、分数配额或历史个案结论。不要改变给定准则或主张样例已由人批准。"
            "涵盖相关性、增量、归属及相反作用，避免泛化推论。返回 JSON 对象，guidelines 字段为中文字符串列表。\n"
            +json.dumps(cases,ensure_ascii=False,separators=(",",":")))
    guidelines=call(prompt).get("guidelines")
    if not isinstance(guidelines,list) or not 1<=len(guidelines)<=12 or not all(isinstance(s,str) and s.strip() for s in guidelines):
        raise ValueError("Invalid pilot guidelines")
    return examples,rules+"\n校准样例提炼的操作细则（模型建议）：\n"+"\n".join(guidelines)


def preserve_pilot(data,pilot_rows,hold_file):
    if not hold_file:
        return
    from source_data import read_rows
    marked=read_rows(hold_file,("pid","topic_id","review_note"))
    samples={(r["pid"],r["topic"]):r for r in pilot_rows}
    full={(r["pid"],r["topic"]):r for r in data["model_details"]}
    seen=set()
    for item in marked:
        key=(item["pid"],item["topic_id"])
        if key in seen or key not in samples or key not in full or not item["review_note"].strip():
            raise ValueError(f"Invalid or duplicate held pilot pair: {key}")
        seen.add(key)
        baseline=samples[key]
        expected=item.get("expected_initial_score","").strip()
        if expected and expected not in ({str(baseline["score"]),f"{baseline['score']:+d}"} if baseline["score"] is not None else {"null"}):
            raise ValueError(f"Pilot score changed; inspect the new case before reusing its hold: {key}")
        current=full[key]
        for k in ("score","reason","product_quote","risk_id","risk_quote","mixed"):
            current["full_pass_"+k]=current[k]
            current[k]=baseline[k]
        current["explicit_hold"]=item["review_note"]
        current["initial_stage"]="项目负责人指定保留校准轮初判"
    data["provenance"]["pilot_holds"]=marked


def calibrate_or_run(args):
    products,topics,risks,provenance=load(args.growth,args.risk,args.manifest)
    rules=DEFAULT_RULES
    if args.rules:
        rules+="\n项目负责人补充口径优先：\n"+args.rules.read_text(encoding="utf-8-sig")
    backend=args.backend or ("responses" if os.getenv("OPENAI_API_KEY") else "codex")
    model=args.model or os.getenv("OPENAI_MODEL")
    call=make_call(args.work_dir/"calls",backend,model)
    examples,rubric=pilot(products,topics,risks,args,rules,call)
    atomic_json(args.work_dir/"pilot.json",{"examples":examples,"rubric":rubric})
    if args.mode=="pilot":
        print(json.dumps(examples,ensure_ascii=False),flush=True)
        return
    raw=score_batches(products,topics,risks,rubric,call,args.workers,args.batch_size,"score")
    data={"schema":1,"products":products,"topics":topics,"risks":risks,"model_details":raw,"calibration":examples,
          "rubric":rubric,"provenance":{**provenance,"backend":backend,"model":model or "backend default"}}
    atomic_json(args.work_dir/"scored.json",data)
    preserve_pilot(data,read_json(args.work_dir/"pilot-details.json"),args.pilot_holds)
    audit_run(data,call,args.workers)
    atomic_json(args.work_dir/"audited.json",data)
    publish(data,args.out,args.decisions)


def audit_run(data,call,workers):
    from audit import audit_signed
    products,risks=data["products"],data["risks"]
    raw=data["model_details"]
    annual=defaultdict(list)
    for p in products:
        annual[p["报告期末"]].append(p)
    sets=[(day,group[i:i+3]) for day,group in annual.items() for i in range(0,len(group),3)]
    def examine(day,items):
        keys={p["pid"] for p in items}
        return audit_signed(items,data["topics"],[r for r in risks if r["report_date"]==day],
                            [r for r in raw if r["pid"] in keys],data["rubric"],call)
    checked={}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures=[pool.submit(examine,day,items) for day,items in sets]
        for i,fut in enumerate(as_completed(futures),1):
            for r in fut.result():
                checked[r["pid"],r["topic"]]=r
            print(f"evidence audit: {i}/{len(sets)} batches",flush=True)
    data["model_details"]=[checked[r["pid"],r["topic"]] for r in raw]
    data["provenance"]["signed_decisions_checked"]=sum(r["score"] in (-1,1) for r in raw)


def published_counts(rows, field):
    counts=Counter(r[field] for r in rows)
    return {"increase":counts[1],"reduce":counts[-1],"zero":counts[0],"blank":counts[None]}


def reviewed(data, decisions):
    from review import apply_review, REVIEW_FIELDS, HUMAN_EVIDENCE_FIELDS
    fields=list(REVIEW_FIELDS)+list(HUMAN_EVIDENCE_FIELDS)
    version=hashlib.sha256(json.dumps([data["rubric"],data["provenance"]["source_files"]],
                                        sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    def evaluate(path):
        return apply_review(data["products"],data["topics"],data["model_details"],path,evidence_version=version)
    previous=data.get("human_decisions",[])
    if not previous:
        return evaluate(decisions)
    with tempfile.TemporaryDirectory() as tmp:
        base=Path(tmp)/"prior.csv"
        old=[{**r,"topic_id":r["topic"]} for r in previous]
        write_csv(base,old,fields)
        carried=evaluate(base)
        if not decisions:
            return carried
        incoming=evaluate(decisions)
        merged={(r["pid"],r["topic"]):r for r in carried if r.get("human_reviewer")}
        for r in incoming:
            if r.get("human_reviewer"):
                merged[r["pid"],r["topic"]]=r
        keep=[{**r,"topic_id":r["topic"]} for r in merged.values()]
        write_csv(base,keep,fields)
        return evaluate(base)


def publish(data,out,decisions=None):
    from report import write_workbook
    if data.get("schema")!=1:
        raise ValueError("Unknown scored-analysis version.")
    products,topics,risks=data["products"],data["topics"],data["risks"]
    pmap={p["pid"]:p for p in products}
    tmap={t["类别编号"]:t for t in topics}
    rmap={r["id"]:r for r in risks}
    details=reviewed(data,decisions)
    expected=[(p["pid"],t["类别编号"]) for p in products for t in topics]
    if len(set(expected))!=len(expected) or expected!=[(r["pid"],r["topic"]) for r in details]:
        raise ValueError("Incomplete, reordered or duplicated product/topic pairs.")
    for d in details:
        product=pmap[d["pid"]]
        d.update(name=product["产品或服务名称"],date=product["报告期末"],topic_name=tmap[d["topic"]]["风险类别"],
                 source_url=product["本年SEC年报"], prior_url=product.get("上年SEC年报",""),
                 difference=product["差异等级"])
        for human in (False,True):
            prefix="human_" if human else ""
            product_quote=d.get(prefix+"product_quote") or (d.get("product_quote","") if human else "")
            risk_id=d.get(prefix+"risk_id") or (d.get("risk_id","") if human else "")
            risk_quote=d.get(prefix+"risk_quote") or (d.get("risk_quote","") if human else "")
            score=d.get("human_score" if human else "model_score")
            if human and not any(d.get("human_"+k) for k in ("product_quote","risk_id","risk_quote")) and score not in (-1,1):
                continue
            if score in (-1,1) and not (product_quote and risk_id and risk_quote):
                raise ValueError(f"Signed decision is missing evidence for {d['pid']}/{d['topic']}.")
            if product_quote and not any(product_quote in product.get(k,"") for k in ("本年清单证据","本年对比证据","本年补充证据")):
                raise ValueError("Product quote does not match this filing: "+d["pid"])
            if risk_quote or risk_id:
                src=rmap.get(risk_id)
                if (not src or src["report_date"]!=d["date"] or src["category_id"]!=d["topic"]
                        or not risk_quote or risk_quote not in src["body"]):
                    raise ValueError(f"Risk citation does not match for {d['pid']}/{d['topic']}.")
        risk=rmap.get(d.get("risk_id",""),{})
        d["risk_heading"]=risk.get("heading","")
    focus=[r for r in details if r["difference"]=="实质差异"]
    summary={**data["provenance"],"new_names":len(products),"substantial_products":sum(p["差异等级"]=="实质差异" for p in products),
             "topics":len(topics),"pairs":len(details),"model":data["provenance"]["model"],
             "model_counts":published_counts(details,"model_score"),"working_counts":published_counts(details,"score"),
             "substantial_model_counts":published_counts(focus,"model_score"),"substantial_working_counts":published_counts(focus,"score"),
             "review_status_counts":dict(Counter(r["review_status"] for r in details)),
             "needs_review":sum(bool(r["needs_review"]) for r in details),
             "human_decisions":sum(bool(r.get("human_reviewer")) for r in details)}
    summary["evidence_checked_counts"]=published_counts(details,"evidence_checked_score")
    summary["disputed_directions"]=sum(r.get("audit_status")=="disputed" for r in details)
    summary["substantial_evidence_checked_counts"]=published_counts(focus,"evidence_checked_score")
    out=Path(out)
    if out.exists():
        raise FileExistsError(out)
    out.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        stage=Path(tmp)/"results"
        stage.mkdir()
        write_workbook(stage/"新品与风险关联.xlsx",products,topics,details,data["calibration"],summary)
        cols=["pid","topic_id","review_snapshot","decision","human_score","human_reason","human_reviewer",
              "human_product_quote","human_risk_id","human_risk_quote","报告期末","产品名称","风险类别","模型初判","入队原因"]
        form=[{"pid":r["pid"],"topic_id":r["topic"],"review_snapshot":r["review_snapshot"],
               "报告期末":r["date"],"产品名称":r["name"],"风险类别":r["topic_name"],"模型初判":r["model_score"],
               "入队原因":r["review_reason"]} for r in details if r["needs_review"]]
        write_csv(stage/"人工裁决表.csv",form,cols)
        if summary.get("pilot_holds"):
            write_csv(stage/"校准阶段指定复核.csv",summary["pilot_holds"],list(summary["pilot_holds"][0]))
        # The source snapshot provides a no-model re-entry point for actual human decisions.
        ledger=dict(data)
        ledger["human_decisions"]=[{k:r.get(k) for k in ("pid","topic","review_snapshot","decision","human_score","human_reason",
                   "human_reviewer","human_product_quote","human_risk_id","human_risk_quote")} for r in details if r.get("human_reviewer")]
        ledger["human_history"]=list(data.get("human_history",[]))
        previous={(r["pid"],r["topic"]):r for r in data.get("human_decisions",[])}
        ledger["human_history"].extend(r for r in ledger["human_decisions"] if r!=previous.get((r["pid"],r["topic"])))
        atomic_json(stage/"分析底稿.json",ledger)
        atomic_json(stage/"运行摘要.json",summary)
        if out.exists():
            raise FileExistsError(out)
        stage.rename(out)
    print(json.dumps(summary,ensure_ascii=False),flush=True)


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    cmd=ap.add_subparsers(dest="mode",required=True)
    for mode in ("pilot","run"):
        p=cmd.add_parser(mode)
        for k in ("growth","risk","work-dir"):
            p.add_argument("--"+k,type=Path,required=True)
        p.add_argument("--manifest",type=Path)
        p.add_argument("--rules",type=Path)
        p.add_argument("--backend",choices=("codex","responses"))
        p.add_argument("--model")
        p.add_argument("--workers",type=int,default=4)
        p.add_argument("--batch-size",type=int,choices=(1,2,3),default=3)
        if mode=="run":
            p.add_argument("--out",type=Path,required=True)
            p.add_argument("--decisions",type=Path)
            p.add_argument("--pilot-holds",type=Path,help="CSV of pilot pair IDs to retain for human adjudication")
    p=cmd.add_parser("review")
    p.add_argument("--analysis",type=Path,required=True)
    p.add_argument("--decisions",type=Path)
    p.add_argument("--out",type=Path,required=True)
    args=ap.parse_args()
    if hasattr(args,"out") and args.out.exists():
        ap.error("Choose a new --out directory.")
    if getattr(args,"workers",1)<1:
        ap.error("--workers must be positive.")
    if args.mode=="review":
        publish(read_json(args.analysis),args.out,args.decisions)
    else:
        calibrate_or_run(args)


if __name__=="__main__":
    if os.name == "nt":
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    try:
        main()
    except (ValueError, KeyError, OSError, RuntimeError) as exc:
        sys.exit(str(exc))
