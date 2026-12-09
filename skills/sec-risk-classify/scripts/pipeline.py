"""Validate and deliver a two-pass, issuer-specific 10-K risk classification."""

import argparse
import csv
import hashlib
import json
import os
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from itertools import groupby
from pathlib import Path
import re
import sys
import tempfile


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def check_taxonomy(taxonomy, items):
    known = {row["id"] for row in items}
    seen = set()
    categories = taxonomy.get("categories") if isinstance(taxonomy, dict) else None
    if not isinstance(categories, list) or not categories:
        raise ValueError("A nonempty categories list is required.")
    for c in categories:
        for key in ("id", "name_zh", "definition_zh", "include_zh", "exclude_zh", "example_id"):
            if not isinstance(c.get(key), str) or not c[key].strip():
                raise ValueError(f"Missing taxonomy field {key}")
        if c["id"] == "REVIEW" or c["id"] in seen or c["example_id"] not in known:
            raise ValueError(f"Invalid or repeated category or unknown example: {c['id']}")
        seen.add(c["id"])
    if len({c["name_zh"] for c in categories}) != len(categories):
        raise ValueError("Category names must be unique.")


def check_labels(result, items, taxonomy):
    from risk_model import source_sentences
    by_id = {r["id"]: r for r in items}
    valid = {c["id"] for c in taxonomy["categories"]}
    labels = result.get("items") if isinstance(result, dict) else None
    if not isinstance(labels, list) or not all(isinstance(r, dict) for r in labels):
        raise ValueError("Expected a JSON object with an items list.")
    counts = Counter(r.get("id") for r in labels)
    if set(counts) != set(by_id) or any(v != 1 for v in counts.values()):
        raise ValueError(f"Missing, duplicate or extra IDs: {sorted(set(counts)^set(by_id), key=str)}, "
                         f"duplicates: {[k for k,v in counts.items() if v != 1]}")
    issues = []
    for row in labels:
        rid = row["id"]
        category = row.get("category_id")
        if category not in valid and category != "REVIEW":
            issues.append(f"{rid}: unknown category")
        if not isinstance(row.get("reason_zh"), str) or not row["reason_zh"].strip():
            issues.append(f"{rid}: missing reason")
        review = row.get("review_reason_zh")
        if not isinstance(review, str) or (category == "REVIEW" and not review.strip()):
            issues.append(f"{rid}: invalid review reason")
        body = by_id[rid]["body"]
        if "evidence_sentence" in row:
            number = row["evidence_sentence"]
            sentences = source_sentences(body)
            if type(number) is not int or not 1 <= number <= len(sentences):
                issues.append(f"{rid}: evidence_sentence must be an integer from 1 to {len(sentences)}")
                continue
            row["evidence"] = sentences[number - 1]
            del row["evidence_sentence"]
        quote = row.get("evidence")
        if isinstance(quote, str) and quote.strip() and quote not in body:
            # A model often flattens an original line break. Recover original characters only.
            words = quote.strip().split()
            matches = list(re.finditer(r"\s+".join(map(re.escape, words)), body))
            if len(matches) == 1:
                quote = row["evidence"] = matches[0].group()
        if not isinstance(quote, str) or not quote.strip() or quote not in body:
            issues.append(f"{rid}: evidence must be a verbatim, contiguous substring of its own English body")
    if issues:
        raise ValueError("; ".join(issues))


def split_year(items, char_limit):
    batch, size = [], 0
    for row in items:
        n = len(row["heading"]) + len(row["body"])
        if batch and size + n > char_limit:
            yield batch
            batch, size = [], 0
        batch.append(row)
        size += n
    if batch:
        yield batch


def checked_call(prompt, model, backend, validator, work):
    from risk_model import call_model
    # Include model, prompt version/content, exact filing inputs and taxonomy via prompt.
    key = hashlib.sha256(json.dumps([backend, model, prompt], ensure_ascii=False).encode()).hexdigest()
    cached = work / f"{key}.json"
    if cached.exists():
        result = read_json(cached)
        validator(result)
        return result
    request = prompt
    for attempt in range(2):
        try:
            result = call_model(request, model, backend)
            validator(result)
        except ValueError as exc:
            if attempt:
                raise
            request = prompt + "\nCorrect these validation issues in the complete response: " + str(exc)
            continue
        with tempfile.NamedTemporaryFile(dir=work, delete=False) as f:
            tmp = Path(f.name)
        try:
            write_json(tmp, result)
            os.replace(tmp, cached)
        finally:
            tmp.unlink(missing_ok=True)
        return result


def reconcile_recurring(items, taxonomy, labels, model, backend, work, workers):
    """Review conflicting labels on recurring headings in the body-coding round."""
    from risk_model import build_classify_prompt
    initial = {row["id"]: row for row in labels}
    headings = defaultdict(list)
    for item in items:
        key = " ".join(re.findall(r"\w+", item["heading"].casefold()))
        headings[key].append(item)
    conflicts = [group for group in headings.values()
                 if len({initial[x["id"]]["category_id"] for x in group}) > 1]
    resolved = dict(initial)
    reviewed_ids = []

    def review(group):
        # One decision for verbatim repeats. Keep occurrences separate in final results.
        by_body = defaultdict(list)
        for item in group:
            by_body[item["body"]].append(item)
        representatives = [copies[0] for copies in by_body.values()]
        prompt = build_classify_prompt(taxonomy, representatives) + (
            "\n\nThis is the cross-year consistency check within body coding. These are recurring "
            "headings whose provisional classifications disagree. Compare the underlying mechanisms "
            "in all supplied bodies under the SAME category boundaries. For unchanged mechanisms "
            "use the same category; if the primary risk changed, explain the textual difference. "
            "Use each category's inclusion and exclusion rules. Do not infer an unstated risk "
            "mechanism merely from the industry or from a possible downstream consequence. "
            "Keep explanations specific to each body. "
            "Do not assume any category fits. Use REVIEW if the primary category is undecidable."
        )
        result = checked_call(prompt, model, backend,
                              lambda v: check_labels(v, representatives, taxonomy), work)
        decisions = {r["id"]: r for r in result["items"]}
        return [{**decisions[copies[0]["id"]], "id": copy["id"]}
                for copies in by_body.values() for copy in copies]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for decisions in pool.map(review, conflicts):
            for row in decisions:
                resolved[row["id"]] = row
                reviewed_ids.append(row["id"])
    changes = [{"id": rid, "from": initial[rid]["category_id"], "to": resolved[rid]["category_id"]}
               for rid in reviewed_ids if initial[rid]["category_id"] != resolved[rid]["category_id"]]
    return [resolved[row["id"]] for row in items], {
        "recurring_heading_groups_reviewed": len(conflicts),
        "consistency_review_items": len(reviewed_ids), "consistency_label_changes": changes,
    }


def publish(out, items, taxonomy, labels, provenance):
    """Publish a complete, validated result in a new directory."""
    out = Path(out)
    if not items or len({r["id"] for r in items}) != len(items):
        raise ValueError("Empty corpus or duplicate source IDs.")
    check_taxonomy(taxonomy, items)
    check_labels({"items": labels}, items, taxonomy)
    if out.exists():
        raise FileExistsError(f"Choose a new output directory: {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    by_id = {r["id"]: r for r in labels}
    categories = {c["id"]: c["name_zh"] for c in taxonomy["categories"]}
    rows = []
    for item in items:
        label = by_id[item["id"]]
        rows.append({
            "id": item["id"], "report_date": item["report_date"], "heading": item["heading"],
            "category_id": label["category_id"],
            "category_name_zh": categories.get(label["category_id"], "待复核"),
            "reason_zh": label["reason_zh"], "evidence": label["evidence"],
            "review_reason_zh": label["review_reason_zh"],
            "body_word_count": len(re.findall(r"[\w]+(?:[’'-][\w]+)*", item["body"])),
            "accession": item["accession"], "source_url": item["source_url"], "body": item["body"],
        })
    summary = {**provenance, "total_items": len(rows), "category_count": len(categories),
               "by_report_date": dict(Counter(r["report_date"] for r in rows)),
               "by_category": dict(Counter(r["category_id"] for r in rows)),
               "review_ids": [r["id"] for r in rows if r["review_reason_zh"]],
               "evidence_verified": len(rows)}
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        stage = Path(tmp) / "result"
        stage.mkdir()
        write_json(stage / "risk_taxonomy.json", taxonomy)
        write_json(stage / "run_summary.json", summary)
        with (stage / "risk_taxonomy.csv").open("w", encoding="utf-8-sig", newline="") as f:
            fields = ["类别编号", "风险类别", "定义", "纳入条件", "排除条件", "条目数", "待复核数",
                      "正文示例编号", "示例风险标题", "示例证据", "SEC年报链接"]
            writer = csv.writer(f)
            writer.writerow(fields)
            for cat in taxonomy["categories"]:
                matches = [r for r in rows if r["category_id"] == cat["id"]]
                example = min(matches, key=lambda r: (bool(r["review_reason_zh"]),
                              r["id"] != cat["example_id"]), default={})
                writer.writerow([cat["id"], cat["name_zh"], cat["definition_zh"], cat["include_zh"],
                                 cat["exclude_zh"], len(matches), sum(bool(r["review_reason_zh"]) for r in matches),
                                 *(example.get(key, "") for key in ("id", "heading", "evidence", "source_url"))])
        with (stage / "risk_items.csv").open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        stage.rename(out)
    return summary


def main():
    from extract_risks import extract_manifest
    from risk_model import build_taxonomy_prompt, build_classify_prompt
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="sec-ten-k manifest.csv")
    parser.add_argument("--out", type=Path, required=True, help="New directory for results")
    parser.add_argument("--backend", choices=["responses", "codex"], default=None)
    parser.add_argument("--model", help="Model selected on the chosen backend")
    parser.add_argument("--taxonomy", type=Path, help="Reuse a first-pass taxonomy for this corpus")
    parser.add_argument("--work-dir", type=Path, help="Private validated model-response cache")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--batch-chars", type=int, default=110000, help="Split a long year between risk items")
    args = parser.parse_args()
    if args.out.exists():
        parser.error("Choose a new directory for --out.")
    if args.workers < 1 or args.batch_chars < 1:
        parser.error("--workers and --batch-chars must be positive.")
    backend = args.backend or ("responses" if os.getenv("OPENAI_API_KEY") else "codex")
    model = args.model or os.getenv("OPENAI_MODEL") or ("gpt-4.1" if backend == "responses" else "")
    work = args.work_dir or args.out.parent / ".sec-risk-work"
    work.mkdir(parents=True, exist_ok=True)
    items = extract_manifest(args.manifest)
    if not items:
        raise ValueError("No risk items to classify.")
    if args.taxonomy:
        taxonomy = read_json(args.taxonomy)
        check_taxonomy(taxonomy, items)
    else:
        headings = [{"id": r["id"], "heading": r["heading"]} for r in items]
        taxonomy = checked_call(build_taxonomy_prompt(headings), model, backend,
                                lambda t: check_taxonomy(t, items), work)
    batches = [batch for _, group in groupby(items, key=lambda r: r["report_date"])
               for batch in split_year(group, args.batch_chars)]

    def classify(batch):
        prompt = build_classify_prompt(taxonomy, batch)
        result = checked_call(prompt, model, backend, lambda r: check_labels(r, batch, taxonomy), work)
        return result["items"]

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        labels = [row for result in pool.map(classify, batches) for row in result]
    labels, consistency = reconcile_recurring(items, taxonomy, labels, model, backend, work, args.workers)
    summary = publish(args.out, items, taxonomy, labels, {
        "round_1": "supplied frozen taxonomy" if args.taxonomy else backend,
        "round_2": backend, "model": model or "Codex configured default",
        "second_round_batches": len(batches), **consistency,
    })
    print(f"{summary['total_items']} items; {summary['category_count']} categories; "
          f"{len(summary['review_ids'])} for review. {args.out.resolve()}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RuntimeError) as e:
        sys.exit(str(e))
