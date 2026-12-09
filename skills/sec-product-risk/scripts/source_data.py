"""Read compatible product and risk exports, preserving the original product columns."""
import csv
from datetime import date
import hashlib
from pathlib import Path
import re


def read_rows(path, required):
    with Path(path).open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames or []
        if len(set(fields)) != len(fields) or not set(required).issubset(fields):
            raise ValueError(f"{path}: invalid or missing columns {set(required)-set(fields)}")
        rows = list(reader)
    if not rows or any(None in row or None in row.values() for row in rows):
        raise ValueError(f"{path}: empty or malformed source")
    return rows


def load(growth, risk, manifest=None):
    growth, risk = Path(growth), Path(risk)
    product_file = growth/"产品逐年清单.csv" if growth.is_dir() else growth
    files = [product_file, risk/"risk_taxonomy.csv", risk/"risk_items.csv"]
    catalog = read_rows(files[0], ("报告期末","产品或服务名称","产品家族","用途说明","新名称","差异等级",
                                   "本年原文段号","本年清单证据","本年SEC年报","本年备案编号"))
    topics = read_rows(files[1], ("类别编号","风险类别","定义","纳入条件","排除条件"))
    risks = read_rows(files[2], ("id","report_date","heading","category_id","evidence","body","source_url","accession"))
    topic_ids = {t["类别编号"] for t in topics}
    if len(topic_ids) != len(topics) or "" in topic_ids or "REVIEW" in topic_ids:
        raise ValueError("Risk taxonomy needs unique category IDs. REVIEW is a holding category.")
    dates = {}
    issuers = set()
    ids = set()
    for r in risks:
        d = r["report_date"]
        date.fromisoformat(d)
        match = re.fullmatch(r"https://(?:www\.)?sec\.gov/Archives/edgar/data/(\d+)/(\d+)/[^?#]+", r["source_url"])
        if not match or match[2] != r["accession"].replace("-",""):
            raise ValueError(f"Invalid SEC source for {r['id']}")
        issuers.add(int(match[1]))
        claim = (r["accession"],r["source_url"])
        if dates.setdefault(d, claim) != claim or r["id"] in ids:
            raise ValueError(f"Conflicting risk filing or ID for {d}")
        ids.add(r["id"])
        if r["category_id"] not in topic_ids | {"REVIEW"} or not r["body"].strip():
            raise ValueError("Missing or unrecognized risk evidence: "+r["id"])
    if len(issuers) != 1:
        raise ValueError("Use one SEC issuer per analysis.")
    products, keys = [], set()
    for item in catalog:
        day, name = item["报告期末"],item["产品或服务名称"]
        if dates.get(day) != (item["本年备案编号"], item["本年SEC年报"]):
            raise ValueError(f"Product and risk filing do not agree: {day}, {name}")
        if (day,name) in keys or not name.strip() or item["新名称"] not in {"","0","1"}:
            raise ValueError(f"Duplicate, incomplete or invalid product: {day}, {name}")
        keys.add((day,name))
        if item["新名称"] == "1":
            if not item["本年清单证据"].strip():
                raise ValueError("Missing Item 1 evidence: "+name)
            pid = day+"-"+hashlib.sha256((item["本年备案编号"]+"|"+name).encode()).hexdigest()[:12]
            products.append({**item, "pid":pid})
    if len({p["pid"] for p in products}) != len(products):
        raise ValueError("Product key collision")
    if manifest:
        verify_originals(manifest, products, risks)
        files.append(Path(manifest))
    provenance = {"cik":str(issuers.pop()).zfill(10),"report_dates":sorted(dates),
                  "product_columns":list(catalog[0]), "source_files":{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
                  "original_html_verified":bool(manifest), "risk_items":len(risks),
                  "unassigned_risk_items":sum(r["category_id"]=="REVIEW" for r in risks),
                  "catalog_rows":len(catalog), "product_periods":{d:sum(p["报告期末"]==d for p in products) for d in sorted(dates)}}
    return products, topics, risks, provenance


def verify_originals(manifest, products, risks):
    from business import load_filings
    from extract_risks import extract_manifest
    docs = {f["report_date"]:f for f in load_filings(manifest)}
    original = {r["id"]:r for r in extract_manifest(manifest)}
    if set(original) != {r["id"] for r in risks}:
        raise ValueError("Risk export and original HTML have different coverage")
    for r in risks:
        if any(original[r["id"]][k] != r[k] for k in ("source_url","report_date","accession","heading","body")):
            raise ValueError("Risk evidence differs from the original filing: "+r["id"])
    for p in products:
        cur=docs[p["报告期末"]]
        if (cur["accession"],cur["source_url"])!=(p["本年备案编号"],p["本年SEC年报"]):
            raise ValueError("Item 1 filing identity mismatch")
        prev=next((f for f in docs.values() if f["source_url"]==p.get("上年SEC年报")),None)
        for quote_key, num_key, doc in (("本年清单证据","本年原文段号",cur),("本年对比证据","本年对比证据段号",cur),
                ("本年补充证据","本年补充段号",cur),("上年原文证据","上年证据段号",prev),
                ("上年相近能力证据","上年相近能力段号",prev)):
            q=p.get(quote_key,"")
            if not q: continue
            n=int(p[num_key])
            if not doc or n<1 or n>len(doc["paragraphs"]) or q not in doc["paragraphs"][n-1]:
                raise ValueError(f"Original citation mismatch: {p['pid']}, {quote_key}")
