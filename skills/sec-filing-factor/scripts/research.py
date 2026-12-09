"""Freeze one annual filing hypothesis, then run its single-stock backtest and cost sensitivity."""
import argparse
import csv
from datetime import date, datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


SKILL = Path(__file__).resolve().parent.parent
FACTORS = [f"F{n:02d}" for n in range(1, 11)]
METHOD_FILES = ("scripts/signals.py", "scripts/backtest.py", "references/factors.md")


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_csv(path):
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def iso_date(value):
    return date.fromisoformat(value).isoformat()


def plan(args):
    manifest = sorted(read_csv(args.manifest), key=lambda r: r["report_date"])
    if not manifest or len({r["cik"].zfill(10) for r in manifest}) != 1:
        raise ValueError("Research plan needs the original 10-K filings for a single issuer.")
    periods = {}
    for row in manifest:
        end, filed, accession = iso_date(row["report_date"]), iso_date(row["filing_date"]), row["accession"]
        if row["form"] != "10-K" or filed < end or end in periods or not accession:
            raise ValueError(f"Invalid or duplicate 10-K: {end}")
        periods[end] = {"filing_date": filed, "accession": accession}
    if len({r["accession"] for r in periods.values()}) != len(periods):
        raise ValueError("Duplicate filing accession.")
    if not math.isfinite(args.cost_bps) or not 0 <= args.cost_bps < 10000 or args.min_history < 1:
        raise ValueError("Use a nonnegative one-way cost below 10000 bps and a positive history length.")
    dates = sorted(p["filing_date"] for p in periods.values() if not args.as_of or p["filing_date"]<=args.as_of)
    if not dates:
        raise ValueError("No filing was public on the requested as-of date.")
    cutoff = args.test_start or dates[len(dates)*2//3]
    if args.as_of and args.as_of < cutoff:
        raise ValueError("--as-of precedes the specified holdout.")
    data = {
        "format": 1, "created_utc": datetime.now(timezone.utc).isoformat(), "company": manifest[-1]["company"],
        "cik": manifest[0]["cik"].zfill(10), "symbol": args.symbol, "primary_factor": args.factor,
        "hypothesis": args.hypothesis or "较高的方向调整后因子值，预期对应较高的下一持有期个股超额收益。",
        "periods": periods, "manifest_sha256": sha(args.manifest),
        "method_sha256": {r: sha(SKILL/r) for r in METHOD_FILES},
        "history_rule": "prior disclosed values only; strictly above expanding median holds stock, otherwise cash",
        "min_history": args.min_history, "primary_one_way_cost_bps": args.cost_bps,
        "sensitivity_cost_bps": sorted({0.0, args.cost_bps, 30.0}), "test_start": cutoff,
        "test_start_basis": "user-specified calendar date" if args.test_start else "filing date at the two-thirds chronological split",
        "as_of": args.as_of, "decision_time": "first trading close strictly after public availability",
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")
    print(f"{args.symbol} {args.factor}: {len(periods)} filings, holdout from {cutoff}. {args.out}")


def verify_inputs(data, signals):
    if data.get("format") != 1 or data["primary_factor"] not in FACTORS:
        raise ValueError("Unrecognized research plan.")
    for name in METHOD_FILES:
        if sha(SKILL/name) != data["method_sha256"].get(name):
            raise ValueError(f"The method has changed since the plan was frozen: {name}")
    rows = [r for r in read_csv(signals) if r["factor_id"] == data["primary_factor"]]
    actual = {r["period_end"]: {"filing_date": r["filing_date"], "accession": r["accession"]} for r in rows}
    if (len(actual) != len(rows) or actual != data["periods"] or
            any(r["cik"].zfill(10) != data["cik"] for r in rows)):
        raise ValueError("Selected signal rows do not match the plan's issuer and dated filings.")
    return sorted({r["vintage_status"] for r in rows})


def run(args):
    data = json.loads(args.plan.read_text(encoding="utf-8-sig"))
    vintages = verify_inputs(data, args.signals)
    if args.out.exists():
        raise FileExistsError(f"Choose a new result directory: {args.out}")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.out.parent) as tmp:
        stage = Path(tmp)/"results"
        stage.mkdir()
        shutil.copyfile(args.plan, stage/"plan.json")
        main_cost = data["primary_one_way_cost_bps"]
        scenarios = [("primary", main_cost, None), ("holdout", main_cost, data["test_start"])]
        scenarios.extend((f"cost_{cost:g}bps", cost, data["test_start"])
                         for cost in data["sensitivity_cost_bps"] if cost != main_cost)
        for label, cost, cutoff in scenarios:
            cmd = [sys.executable, str(SKILL/"scripts/backtest.py"), "--signals", str(args.signals),
                   "--market", str(args.market), "--factor", data["primary_factor"], "--cost-bps", str(cost),
                   "--min-history", str(data["min_history"]), "--out", str(stage/label)]
            if cutoff:
                cmd += ["--test-start", cutoff]
            if data.get("as_of"):
                cmd += ["--as-of", data["as_of"]]
            if args.calendar:
                cmd += ["--calendar", str(args.calendar)]
            subprocess.run(cmd, check=True)
        if args.market_meta:
            market_meta = json.loads(args.market_meta.read_text(encoding="utf-8-sig"))
            identity = market_meta.get("symbol") or market_meta.get("ticker")
            if identity and str(identity).upper() != data["symbol"].upper():
                raise ValueError("Market metadata identifies a different stock than the research plan.")
            for key in ("market_csv_sha256", "market_sha256"):
                if market_meta.get(key) and market_meta[key].lower() != sha(args.market):
                    raise ValueError("Market metadata and return-file hash disagree.")
            shutil.copyfile(args.market_meta, stage/"market_source.json")
        save_json(stage/"inputs.json", {
            "plan_sha256": sha(args.plan), "signals_sha256": sha(args.signals), "market_sha256": sha(args.market),
            "market_metadata_sha256": sha(args.market_meta) if args.market_meta else None,
            "calendar_sha256": sha(args.calendar) if args.calendar else None, "vintage_status": vintages,
        })
        stage.rename(args.out)
    print(f"{data['symbol']} {data['primary_factor']}: completed {args.out}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="task", required=True)
    p = sub.add_parser("plan", help="Commit the primary factor, trading rule, costs and holdout before viewing returns.")
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--symbol", required=True, help="Traded stock symbol for this issuer and share class")
    p.add_argument("--factor", choices=FACTORS, default="F01")
    p.add_argument("--hypothesis", help="Optional researcher's economic hypothesis")
    p.add_argument("--test-start", type=iso_date)
    p.add_argument("--as-of", type=iso_date)
    p.add_argument("--cost-bps", type=float, default=10)
    p.add_argument("--min-history", type=int, default=3)
    p.add_argument("--out", type=Path, required=True, help="New plan.json")
    r = sub.add_parser("run", help="Apply an existing plan without selecting signals from the realized returns.")
    r.add_argument("--plan", type=Path, required=True)
    r.add_argument("--signals", type=Path, required=True)
    r.add_argument("--market", type=Path, required=True)
    r.add_argument("--market-meta", type=Path)
    r.add_argument("--calendar", type=Path)
    r.add_argument("--out", type=Path, required=True, help="New output directory")
    args = parser.parse_args()
    try:
        (plan if args.task == "plan" else run)(args)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
