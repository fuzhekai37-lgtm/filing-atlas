"""Deterministic calibration sampling and explicitly attributed human review."""

import csv
from hashlib import sha256
import json
from pathlib import Path
import re


REVIEW_FIELDS = ("pid", "topic_id", "review_snapshot", "decision", "human_score",
                 "human_reason", "human_reviewer")
HUMAN_EVIDENCE_FIELDS = ("human_product_quote", "human_risk_id", "human_risk_quote")
MODEL_FIELDS = ("pid", "topic", "score", "reason", "product_quote", "risk_id", "risk_quote", "mixed")


def _digest(value):
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return sha256(data.encode("utf-8")).hexdigest()


def _traits(p):
    identity = " ".join(p.get(k, "") for k in ("产品或服务名称", "产品家族", "用途说明")).casefold()
    reasoning = p.get("判断理由", "").casefold()
    difference = p.get("差异等级", "")
    def matches(pattern):
        return bool(re.search(pattern, identity))
    return {
        "delivery": difference == "实质差异" and bool(re.search("交付方式|作为云服务交付|as a service|cloud desktop|managed capacity", identity + " " + reasoning)),
        "acquired": bool(re.search("第三方或收购标的|拟收购", p.get("上年同名出现的性质", "") + reasoning)),
        "security": matches(r"threat protection|endpoint|cybersecurity|防护|安全工具|security"),
        "regulated": difference == "无差异" and matches(r"医疗|health|银行|banking|药物|pharma|保险|insurance"),
        "automated": matches(r"developer ai|coding assistant|code generation|编写代码|自动驾驶|自动诊断|autonomous |自动决策") and difference == "实质差异",
        "hardware": difference == "待复核" and matches(r"device|hardware|硬件|设备型号|processor|芯片|车辆型号|vehicle"),
        "returning": str(p.get("历史曾出现", "")) in {"1", "True", "true", "是"},
        "minor": difference == "轻微差异",
    }


def select_pilot(products, limit=8, sample_keys=None):
    """Optional sample_keys are exact pid, unique case-insensitive name, or 'period|name'."""
    if type(limit) is not int or limit < 0:
        raise ValueError("limit must be a nonnegative integer")
    products = list(products)
    if len({p["pid"] for p in products}) != len(products):
        raise ValueError("Duplicate pilot product ID")
    limit = min(limit, len(products))
    pool = {p["pid"]: p for p in products}
    traits = {pid: _traits(p) for pid, p in pool.items()}
    selected = []

    def take(p):
        selected.append(p)
        del pool[p["pid"]]

    if isinstance(sample_keys, str):
        sample_keys = [sample_keys]
    for key in sample_keys or ():
        key = key.strip().casefold()
        options = [p for p in products if key in {p["pid"].casefold(), p["产品或服务名称"].casefold(),
                   (p["报告期末"] + "|" + p["产品或服务名称"]).casefold()}]
        if len(options) != 1 or options[0]["pid"] not in pool or len(selected) >= limit:
            raise ValueError(f"Unknown, ambiguous, duplicate, or too many pilot keys: {key}")
        take(options[0])

    for role in ("delivery", "acquired", "security", "regulated", "automated", "hardware", "returning", "minor", None):
        while len(selected) < limit:
            options = [p for p in pool.values() if role is None or traits[p["pid"]][role]]
            if not options:
                break
            def rank(p):
                specific = {
                    "acquired": "收购标的" in p.get("上年同名出现的性质", ""),
                    "regulated": bool(re.search("更名|改名|formerly", p.get("判断理由", ""), re.I)),
                    "security": p.get("差异等级") == "无差异",
                }.get(role, False)
                return (-int(specific), sum(q["报告期末"] == p["报告期末"] for q in selected),
                        sum(q.get("产品家族") == p.get("产品家族") for q in selected),
                        sum(q.get("差异等级") == p.get("差异等级") for q in selected), _digest(p["pid"]))
            take(min(options, key=rank))
            if role is not None:
                break
    return selected


def _rename_or_return(p):
    return (p.get("差异等级") == "无差异" or _traits(p)["returning"] or
            bool(re.search(r"^(?:纯)?(?:更名|改名|重命名)|仅(?:作了|作|是)?(?:品牌|名称)?(?:更名|改名|调整名称)",
                           p.get("判断理由", ""))))


def _zero_sample(rows, by_pid):
    # Cover every available year and every available topic at least once. Prefer one row
    # covering two uncovered strata; spread ties over products, then break by stable hash.
    options = [(r["pid"], r["topic"]) for r in rows if r.get("initial_score", r["score"]) == 0
               and not (r["mixed"] or r.get("initial_mixed"))]
    years = {by_pid[p]["报告期末"] for p, t in options}
    topics = {t for p, t in options}
    options.sort(key=_digest)
    chosen, used = set(), set()
    while years or topics:
        def rank(pair):
            p, t = pair
            return (int(by_pid[p]["报告期末"] in years) + int(t in topics), p not in used)
        p, t = max(options, key=rank)
        chosen.add((p, t))
        used.add(p)
        years.discard(by_pid[p]["报告期末"])
        topics.discard(t)
    return chosen


def _read_decisions(path, snapshots):
    entered, seen = {}, set()
    with Path(path).open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        headers = reader.fieldnames or []
        if len(headers) != len(set(headers)) or not set(REVIEW_FIELDS) <= set(headers):
            raise ValueError(f"Review CSV requires unique headers including {', '.join(REVIEW_FIELDS)}")
        for line, row in enumerate(reader, 2):
            if None in row or None in row.values():
                raise ValueError(f"Review CSV line {line}: malformed column count")
            pid, topic, snapshot, decision, score, reason, reviewer = (row[k].strip() for k in REVIEW_FIELDS)
            key = (pid, topic)
            if key not in snapshots or key in seen:
                raise ValueError(f"Review CSV line {line}: duplicate or unknown pair {key}")
            if snapshot != snapshots[key]:
                raise ValueError(f"Review CSV line {line}: stale or mismatched review snapshot {key}")
            seen.add(key)
            evidence = tuple(row.get(k, "").strip() for k in HUMAN_EVIDENCE_FIELDS)
            if not any((decision, score, reason, reviewer, *evidence)):
                continue
            if decision not in {"confirm", "override", "defer"} or not reason or not reviewer:
                raise ValueError(f"Review CSV line {line}: decision, reason and reviewer are required {key}")
            if (decision == "defer" and score) or (decision != "defer" and score not in {"-1", "0", "1", "+1"}):
                raise ValueError(f"Review CSV line {line}: invalid score for {decision} {key}")
            if any(evidence) and (not all(evidence) or score not in {"1", "+1", "-1"}):
                raise ValueError(f"Review CSV line {line}: supply all three evidence fields for a signed decision {key}")
            entered[key] = decision, (int(score) if score else None), reason, reviewer, evidence
    return entered


def apply_review(products, topics, details, review_file=None, evidence_version=None):
    """Apply a version-bound CSV of named human decisions to the complete product/topic grid."""
    by_pid = {p["pid"]: p for p in products}
    by_topic = {t["类别编号"]: t for t in topics}
    details = list(details)
    by_pair = {(r["pid"], r["topic"]): r for r in details}
    if (len(by_pid) != len(products) or len(by_topic) != len(topics) or len(by_pair) != len(details)
            or set(by_pair) != {(p, t) for p in by_pid for t in by_topic}):
        raise ValueError("Review inputs must contain unique keys and one result for each product/topic pair")
    snapshots = {}
    for (p, t), r in by_pair.items():
        for k in ("score", "initial_score", "full_pass_score", "calibration_score"):
            if k in r and r[k] is not None and (type(r[k]) is not int or r[k] not in {-1, 0, 1}):
                raise ValueError(f"Invalid {k} for {(p, t)}")
        if any(type(r[k]) is not bool for k in ("mixed", "initial_mixed", "full_pass_mixed", "calibration_mixed") if k in r):
            raise ValueError(f"Invalid mixed flag for {(p, t)}")
        # A change to a cited passage, an alternative model judgment, or the project
        # owner's hold must invalidate a response that was signed against earlier material.
        material = {k: v for k, v in r.items() if k in MODEL_FIELDS or k.startswith(
            ("initial_", "audit_", "explicit_hold", "full_pass_", "calibration_"))}
        snapshots[p, t] = _digest(["review-v1", evidence_version, by_pid[p], by_topic[t], material])
    decisions = _read_decisions(review_file, snapshots) if review_file else {}
    zeros = _zero_sample(details, by_pid)
    output = []
    for (p, t), r in by_pair.items():
        model = r.get("initial_score", r["score"])
        model_reason = r.get("initial_reason", r["reason"])
        checked = r["score"]
        checked_reason = r.get("audit_reason") or r["reason"]
        triggers = []
        if model is None:
            triggers.append("模型缺少定向依据")
        if model == -1:
            triggers.append("缓解发行人风险的判断")
        if r.get("audit_status") == "disputed" or checked != model:
            triggers.append("证据复查对初判存疑")
        if r.get("explicit_hold"):
            hold = r["explicit_hold"]
            triggers.append("项目负责人指定人工裁决" + ("：" + hold if isinstance(hold, str) else ""))
        if any(k in r and r[k] != model for k in ("full_pass_score", "calibration_score")):
            triggers.append("校准与全量评分的方向不一致")
        if any(r.get(k) for k in ("initial_mixed", "mixed", "full_pass_mixed", "calibration_mixed")):
            triggers.append("正反机制并存")
        if model in {-1, 1} and _rename_or_return(by_pid[p]):
            triggers.append("更名、相同能力或历史回归项目出现非零分")
        if (p, t) in zeros:
            triggers.append("零分分层抽查（覆盖财年和类别）")
        decision, human, reason, reviewer, evidence = decisions.get((p, t), ("", None, "", "", ("", "", "")))
        if decision == "confirm" and human != model or decision == "override" and human == model:
            raise ValueError(f"Human {decision} contradicts supplied model and human scores: {(p, t)}")
        pending = bool(triggers) and not decision or decision == "defer"
        status = {"confirm": "人工确认", "override": "人工改判", "defer": "人工暂缓"}.get(
            decision, "待人工复核" if pending else "模型暂定")
        effective = None if pending else (human if decision else checked)
        working_evidence = evidence if all(evidence) else (r["product_quote"], r["risk_id"], r["risk_quote"])
        if effective in {-1, 1} and not all(working_evidence):
            raise ValueError(f"Signed working score requires a product quote, risk ID and risk quote: {(p, t)}")
        output.append({**r, "model_score": model, "model_reason": model_reason,
                       "evidence_checked_score": checked, "evidence_checked_reason": checked_reason, "review_status": status,
                       "review_reason": "；".join(triggers), "human_score": human, "human_reason": reason,
                       "human_reviewer": reviewer, "decision": decision, "needs_review": pending,
                       "review_selected": bool(triggers), "review_snapshot": snapshots[p, t], "score": effective,
                       **dict(zip(HUMAN_EVIDENCE_FIELDS, evidence)),
                       **dict(zip(("working_product_quote", "working_risk_id", "working_risk_quote"), working_evidence))})
    return output


def select_examples(pilot_products, topics, input_details):
    """Present distinct real decisions; never assign directions or imitate a reviewer."""
    names = {t["类别编号"]: t["风险类别"] for t in topics}
    lookup = {p["pid"]: p for p in pilot_products}
    details = [r for r in input_details if r["pid"] in lookup and r["topic"] in names]
    used, used_topics, used_scores = set(), set(), set()
    output = []

    def raw_score(r):
        return r.get("model_score", r.get("initial_score", r["score"]))

    def affinity(p, topic):
        tags = _traits(p)
        rules = {"security": "网络|安全|隐私|cyber|secur", "regulated": "隐私|合规|监管|privacy|regulat",
                 "delivery": "中断|连续|运营|服务交付|基础设施|operat|availability",
                 "acquired": "收购|整合|投资|acquisition|investment",
                 "hardware": "供应|生产|制造|库存|supply|manufactur",
                 "automated": "知识产权|技术滥用|责任|知识财产|intellectual|misuse"}
        return any(tags[k] and re.search(pattern, topic, re.I) for k, pattern in rules.items())

    def pick(r):
        p = lookup[r["pid"]]
        s = raw_score(r)
        nearby = affinity(p, names[r["topic"]])
        if r["mixed"]:
            focus, question = "方向相反的机制", "两条机制是否都影响发行人？原文足以确定净方向吗？"
        elif s == -1:
            focus, question = "发行人与客户的受益边界", "哪项新增功能实际降低了发行人自身的成本、损失或发生概率？"
        elif s is None:
            focus, question = "材料不足", "缺少的是当期分类正文、产品证据，还是可判断方向的因果环节？"
        elif _rename_or_return(p):
            focus, question = "更名或历史回归", "比起上期已经提供的能力，本期改变了哪项义务或经营暴露？"
        elif _traits(p)["acquired"]:
            focus, question = "收购后的发行人责任", "将业务纳入发行人组合后，本年度具体承担了哪项额外风险？"
        elif _traits(p)["security"] and nearby:
            focus, question = "安全产品与自身风险", "保护客户的能力会怎样影响发行人对本类风险的暴露？"
        elif p.get("差异等级") == "待复核":
            focus, question = "产品差异仍待判", "当前引文揭示了新增能力，还是只列出新名称或型号？"
        elif s == 0:
            focus, question = "零分的证据边界", "本年业务及风险原文中是否有被遗漏的具体增量机制？"
        else:
            focus, question = "具体增量机制", "与上期业务相比，当前引文与风险引文能否共同支持这一方向？"
        output.append({**r, "name": p["产品或服务名称"], "date": p["报告期末"], "topic_name": names[r["topic"]],
                       "calibration_focus": focus, "calibration_question": question})
        used.add(r["pid"])
        used_topics.add(r["topic"])
        used_scores.add(s)

    def priority(r):
        s = raw_score(r)
        p = lookup[r["pid"]]
        return (-int(affinity(p, names[r["topic"]])), -int(s not in used_scores),
                -int(r["topic"] not in used_topics), -int(s in {-1, 1}), _digest([r["pid"], r["topic"]]))

    limit = min(8, len(lookup))
    for criterion in (lambda r: raw_score(r) == -1, lambda r: r["mixed"],
                      lambda r: _rename_or_return(lookup[r["pid"]]) and raw_score(r) in {-1, 1}):
        choices = [r for r in details if r["pid"] not in used and criterion(r)]
        if choices and len(output) < limit:
            pick(min(choices, key=priority))
    for pid in lookup:
        choices = [r for r in details if r["pid"] == pid and pid not in used]
        if choices and len(output) < limit:
            pick(min(choices, key=priority))
    return output
