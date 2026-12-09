"""Backtest one annual filing signal against daily total returns and a cash return."""
import argparse
import bisect
import csv
import hashlib
import json
import math
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from statistics import median
import tempfile

import numpy as np


@dataclass(frozen=True)
class Signal:
    period: date
    filed: date
    available: date
    accession: str
    value: float | None
    vintage: str


@dataclass(frozen=True)
class Day:
    date: date
    stock: float
    market: float
    cash: float


def csv_rows(path, required):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not required.issubset(reader.fieldnames or []):
            raise ValueError(f"{path}: missing columns {sorted(required.difference(reader.fieldnames or []))}")
        if len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError(f"{path}: duplicate columns")
        return list(reader)


def number(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"Expected a finite decimal, received {value!r}")
    return result


def read_signals(path, factor):
    rows = csv_rows(path, {"period_end", "filing_date", "accession", "factor_id", "value"})
    ciks = {row["cik"] for row in rows if row["factor_id"]==factor and row.get("cik")}
    if len(ciks)>1:
        raise ValueError("A single-company backtest cannot combine multiple CIKs")
    result = []
    for row in rows:
        if row["factor_id"] != factor:
            continue
        period = date.fromisoformat(row["period_end"])
        filed = date.fromisoformat(row["filing_date"])
        available = date.fromisoformat(row.get("available_date") or row["filing_date"])
        if not period <= filed <= available or not row["accession"].strip():
            raise ValueError(f"Invalid filing identity or release chronology: {row['accession']}")
        value = number(row["value"]) if row["value"].strip() else None
        vintage = row.get("vintage_status") or row.get("vintage") or "unverified_reconstruction"
        result.append(Signal(period, filed, available, row["accession"], value, vintage))
    if not result:
        raise ValueError(f"No signal rows found for {factor}")
    if len({s.period for s in result}) != len(result) or len({s.accession for s in result}) != len(result):
        raise ValueError("One single-issuer filing and one selected-factor observation per fiscal period are required")
    return sorted(result, key=lambda s: s.period)


def read_market(path, calendar, as_of):
    rows = csv_rows(path, {"date", "stock_return", "market_return", "rf_return"})
    days = []
    for row in rows:
        day = date.fromisoformat(row["date"])
        if as_of and day > as_of:
            continue
        try:
            stock, market, cash = (number(row[key]) for key in ("stock_return", "market_return", "rf_return"))
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{day}: incomplete daily stock/market/cash decimal returns") from exc
        if day.weekday() >= 5 or stock < -1 or market < -1 or cash <= -1:
            raise ValueError(f"{day}: invalid US trading date or simple return")
        days.append(Day(day, stock, market, cash))
    dates = [day.date for day in days]
    if len(days) < 2 or dates != sorted(set(dates)):
        raise ValueError("Daily market data must have at least two unique chronological sessions")
    if calendar:
        sessions = [date.fromisoformat(r["date"]) for r in csv_rows(calendar, {"date"})]
        if sessions != sorted(set(sessions)) or [d for d in sessions if dates[0] <= d <= dates[-1]] != dates:
            raise ValueError("Market dates differ from the supplied reference session calendar")
    elif any((b-a).days > 7 for a, b in zip(dates, dates[1:])):
        raise ValueError("Daily market data has a gap longer than one week. Check the independent session calendar")
    return days


def decisions(signals, dates, min_history):
    result = []
    for signal in signals:
        # Same-day releases have no intra-day order in a date-only source.
        history = [s.value for s in signals if s.period < signal.period and s.available < signal.available
                   and s.value is not None]
        threshold = median(history) if len(history) >= min_history else None
        next_index = bisect.bisect_right(dates, signal.available)
        execution = dates[next_index] if dates[0] <= signal.available and next_index < len(dates) else None
        if signal.available < dates[0]:
            status = "pre_market_window"
        elif execution is None:
            status = "no_following_session"
        elif any(s.period > signal.period and s.available <= signal.available for s in signals):
            status = "superseded"
        elif signal.value is None:
            status = "missing_signal_cash"
        elif threshold is None:
            status = "warmup_cash"
        else:
            status = "eligible"
        result.append(dict(period_end=signal.period, filing_date=signal.filed, available_date=signal.available,
                           accession=signal.accession, vintage_status=signal.vintage, value=signal.value,
                           prior_valid=len(history), historical_median=threshold, execution_date=execution,
                           status=status, target_weight=int(status=="eligible" and signal.value>threshold)))
    # Weekend/holiday releases may map to the same closing auction. Only the newest fiscal report can trade.
    scheduled = {}
    for row in result:
        execution = row["execution_date"]
        if execution and row["status"] not in {"superseded", "pre_market_window", "no_following_session"}:
            if execution in scheduled:
                scheduled[execution].update(status="superseded", target_weight=0)
            scheduled[execution] = row
    return result, scheduled


def compounded(days, name):
    return math.prod(1.0+getattr(d, name) for d in days)-1.0


def annual_observations(signals, events, days, test_start):
    dates = [d.date for d in days]
    records = []
    for i, (s, event) in enumerate(zip(signals, events)):
        next_event = events[i+1] if i+1<len(events) else None
        start = event["execution_date"]
        end = next_event["execution_date"] if next_event else None
        row = dict(period_end=s.period, accession=s.accession, available_date=s.available, vintage_status=s.vintage,
                   value=s.value, entry_close=start, exit_close=end, sessions=None, days=None,
                   stock_return=None, market_return=None, rf_return=None, stock_excess=None, market_excess=None)
        if s.value is None:
            status = "missing_factor"
        elif start is None:
            status = event["status"]
        elif test_start and start < test_start:
            status = "before_test_start"
        elif not next_event or not end:
            status = "incomplete_exit"
        elif "superseded" in {event["status"], next_event["status"]} or start >= end:
            status = "superseded_or_overlapping"
        elif not (300 <= (signals[i+1].period-s.period).days <= 430 and 300 <= (end-start).days <= 430):
            status = "irregular_or_missing_annual_period"
        else:
            segment = days[bisect.bisect_right(dates, start):bisect.bisect_right(dates, end)]
            stock, market, cash = (compounded(segment, key) for key in ("stock", "market", "cash"))
            row.update(sessions=len(segment), days=(end-start).days, stock_return=stock, market_return=market,
                       rf_return=cash, stock_excess=stock-cash, market_excess=market-cash)
            status = "included"
        row["status"] = status
        records.append(row)
    return records


# Two-sided Student t tail = integral of sin(u)^(df-1), from 0 to atan2(sqrt(df), |t|),
# divided by its integral from 0 to pi/2. Gaussian quadrature avoids a SciPy dependency.
_NODES, _WEIGHTS = np.polynomial.legendre.leggauss(64)


def t_probability(t_stat, df):
    if t_stat == 0:
        return 1.0
    theta = math.atan2(math.sqrt(df), abs(t_stat))
    angle = 0.5 * theta * (_NODES+1)
    scale = 0.5*math.log(math.pi)-math.log(2)+math.lgamma(df/2)-math.lgamma((df+1)/2)
    result = 0.5*theta*float(_WEIGHTS @ np.exp((df-1)*np.log(np.sin(angle))-scale))
    return min(1.0, max(0.0, result))


def t_critical(df):
    lo, hi = 0.0, 16.0  # 95% two-sided t critical value is at most 12.707 (df=1).
    for _ in range(54):
        middle = (lo+hi)/2
        if t_probability(middle, df) > 0.05:
            lo = middle
        else:
            hi = middle
    return (lo+hi)/2


def fit(y, x, names):
    n, k = len(y), len(names)
    result = dict(n=n, residual_df=n-k, coefficients={}, r_squared=None, adjusted_r_squared=None)
    if n<=k:
        return {**result, "status":"insufficient_residual_df"}
    beta, _, rank, singular_values = np.linalg.lstsq(x, y, rcond=None)
    if rank < k:
        return {**result, "status":"rank_deficient"}
    residuals = y-x@beta
    sse = float(residuals@residuals)
    sst = float((y-y.mean())@(y-y.mean()))
    if sst > 0:
        result["r_squared"] = 1.0-sse/sst
        result["adjusted_r_squared"] = 1.0-(sse/(n-k))/(sst/(n-1))
    crit = t_critical(n-k)
    # The pseudoinverse avoids squaring the design matrix condition number.
    inv_x = np.linalg.pinv(x)
    se = np.sqrt(np.sum(inv_x**2, axis=1)*sse/(n-k))
    exact_fit = np.linalg.norm(residuals) <= np.finfo(float).eps*max(n,k)*max(np.linalg.norm(y), 1e-100)
    for i, name in enumerate(names):
        point = float(beta[i])
        if exact_fit or not se[i]:
            result["coefficients"][name] = dict(estimate=point, std_error=None, t=None, p_two_sided=None, ci95=None)
        else:
            error = float(se[i])
            t_stat = point/error
            result["coefficients"][name] = dict(estimate=point, std_error=error, t=t_stat,
                                               p_two_sided=t_probability(t_stat, n-k),
                                               ci95=[point-crit*error, point+crit*error])
    return {**result, "status":"perfect_fit_no_inference" if exact_fit else "ok",
            "design_condition_number":float(singular_values[0]/singular_values[-1])}


def regressions(annual):
    rows = [a for a in annual if a["status"]=="included"]
    y = np.array([a["stock_excess"] for a in rows])
    market = np.array([a["market_excess"] for a in rows])
    factor = np.array([a["value"] for a in rows])
    x = np.column_stack((np.ones(len(y)), market))
    capm = fit(y, x, ["alpha", "beta_market"])
    augmented = fit(y, np.column_stack((x,factor)), ["alpha", "beta_market", "beta_signal"])
    increase = None
    if augmented["r_squared"] is not None and capm["r_squared"] is not None:
        increase = augmented["r_squared"]-capm["r_squared"]
    return dict(n=len(rows), small_sample=len(rows)<20, capm=capm, capm_plus_signal=augmented,
                delta_r_squared=increase, inference="Classical OLS, two-sided Student t and 95% CI, conditional on independent homoskedastic annual errors. "
                "Both regressions use identical complete observations. Interpret beta_signal per one raw signal unit. "
                "Alpha is a regression intercept, not strategy performance.")


def trade(days, schedule, test_start, fee):
    eligible = [d for d,e in schedule.items() if e["status"]=="eligible" and (not test_start or d>=test_start)]
    if not eligible or min(eligible)>=days[-1].date:
        return []
    start = min(eligible)
    evaluation = [d for d in days if d.date>=start]
    position, benchmark_position = 0, 0
    nav = dict(net=1.0, gross=1.0, buyhold=1.0, buyhold_net=1.0, market=1.0, cash=1.0)
    active = None
    rows=[]
    for i, day in enumerate(evaluation):
        previous = position
        old_active = active
        do_liquidate = i==len(evaluation)-1
        event = schedule.get(day.date)
        if event:
            active = event
            position = event["target_weight"]
        if do_liquidate:
            position = 0
        stock, market, cash = (day.stock,day.market,day.cash) if i else (0.0,0.0,0.0)
        turnover = abs(position-previous)
        gross = previous*stock+(1-previous)*cash
        net = (1+gross)*(1-fee*turnover)-1
        bench_target = int(not do_liquidate)
        bench_turn = abs(bench_target-benchmark_position)
        bench_net = (1+stock)*(1-fee*bench_turn)-1
        benchmark_position = bench_target
        old_nav = nav["net"]
        returns = dict(net=net,gross=gross,buyhold=stock,buyhold_net=bench_net,market=market,cash=cash)
        for key, value in returns.items():
            nav[key] *= 1+value
        rows.append(dict(date=day.date, weight_start=previous, weight_end=position, turnover=turnover,
                         holding_accession=old_active["accession"] if old_active else None,
                         closing_signal_accession=active["accession"] if active else None,
                         event=event["status"] if event else "", terminal_liquidation=do_liquidate,
                         cost_rate=fee*turnover, cost_nav=old_nav*(1+gross)*fee*turnover,
                         **{k+"_return":v for k,v in returns.items()}, **{k+"_nav":v for k,v in nav.items()}))
    return rows


def summarize(rows, fee, min_history):
    meta=dict(cost_bps_one_way=fee*10000, required_history=min_history,
              start_close=None, end_close=None, return_sessions=0, portfolio={}, turnover=None)
    if not rows:
        return {**meta, "status":"no_evaluable_strategy_window"}
    n=len(rows)-1
    span=(rows[-1]["date"]-rows[0]["date"]).days/365.2425
    for key in ("net", "gross", "buyhold", "buyhold_net", "market", "cash"):
        values = np.array([row[key+"_return"] for row in rows])
        nav = np.array([1.0]+[row[key+"_nav"] for row in rows])
        # The first row represents only the opening auction. Carry its entry cost into the first holding return.
        daily = values[1:].copy()
        daily[0] = (1+values[0])*(1+daily[0])-1
        cash=np.array([r["cash_return"] for r in rows[1:]])
        vol=float(np.std(daily, ddof=1)) if n>=2 else None
        excess = daily-cash
        excess_vol=float(np.std(excess,ddof=1)) if n>=2 else None
        peaks = np.maximum.accumulate(nav)
        meta["portfolio"][key]=dict(total_return=float(nav[-1])-1, cagr=float(nav[-1])**(1/span)-1,
                                   annual_vol=vol*math.sqrt(252) if vol is not None else None,
                                   sharpe=float(excess.mean())*math.sqrt(252)/excess_vol if excess_vol and excess_vol>1e-14 else None,
                                   max_drawdown=float(np.min(nav/peaks-1)))
    return {**meta, "status":"ok","start_close":rows[0]["date"],"end_close":rows[-1]["date"],
            "return_sessions":n,"turnover":sum(r["turnover"] for r in rows),
            "cost_nav_sum":sum(r["cost_nav"] for r in rows),"stock_exposure_share":sum(r["weight_start"] for r in rows[1:])/n}


def write_rows(path, rows, names):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer=csv.DictWriter(stream,fieldnames=names)
        writer.writeheader()
        writer.writerows(rows)


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str, allow_nan=False)+"\n", encoding="utf-8")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--signals", type=Path, required=True)
    p.add_argument("--market", type=Path, required=True)
    p.add_argument("--factor", default="F01")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--calendar", type=Path, help="Independent complete list of US trading sessions in CSV column date")
    p.add_argument("--test-start", type=date.fromisoformat, help="Only initiate testing on or after this date")
    p.add_argument("--as-of", type=date.fromisoformat, help="Last market date to use (inclusive)")
    p.add_argument("--min-history", type=int, default=3)
    p.add_argument("--cost-bps", type=number, default=10.0, help="One-way costs in basis points")
    args=p.parse_args()
    if args.min_history<1 or not 0<=args.cost_bps<10000:
        p.error("min-history must be positive and cost-bps in [0, 10000)")
    if args.test_start and args.as_of and args.test_start>args.as_of:
        p.error("test-start must be no later than as-of")
    if args.out.exists():
        p.error("output directory already exists")
    try:
        signals=read_signals(args.signals,args.factor)
        days=read_market(args.market,args.calendar,args.as_of)
        if args.as_of:
            signals=[s for s in signals if s.available<=args.as_of]
            if not signals:
                raise ValueError("No filing signal had become available by the requested as-of date")
        events,schedule=decisions(signals,[d.date for d in days],args.min_history)
        annual=annual_observations(signals,events,days,args.test_start)
        daily=trade(days,schedule,args.test_start,args.cost_bps/10000)
        metrics=summarize(daily,args.cost_bps/10000,args.min_history)
        regression=regressions(annual)
        input_files={"signals":args.signals,"market":args.market}
        if args.calendar:
            input_files["session_calendar"]=args.calendar
        shared=dict(factor=args.factor, vintage_status=sorted({s.vintage for s in signals}),
                    market_first=days[0].date, market_last=days[-1].date, test_start=args.test_start,
                    conventions={"signal_direction":"higher_is_favorable",
                        "entry":"First eligible market close strictly after available_date. Returns accrue from following session.",
                        "position":"Long stock when signal exceeds median of earlier available lower-fiscal-period signals; otherwise earn daily risk-free return.",
                        "dates":"Warmup excluded. All portfolios start at the first eligible closing auction and end at the same final close.",
                        "costs":"Fees on one-way notional turnover at each close, including initial purchase and terminal liquidation.",
                        "benchmarks":"buyhold is the issuer gross total return; buyhold_net pays the same one-way fees. market and cash are gross benchmarks.",
                        "annual":"Geometrically compound each leg over (entry_close, exit_close], then subtract compounded cash return. Consecutive period ends and entry closes must be 300-430 days apart."},
                    calendar_check="independent_exact" if args.calendar else "market_file_declares_complete_sessions",
                    input_sha256={k:hashlib.sha256(v.read_bytes()).hexdigest() for k,v in input_files.items()})
        args.out.parent.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=args.out.parent) as temp:
            stage=Path(temp)/"result"
            stage.mkdir()
            write_rows(stage/"decisions.csv",events,list(events[0]))
            write_rows(stage/"annual.csv",annual,list(annual[0]))
            fields = list(daily[0]) if daily else ["date","weight_start","weight_end","turnover","holding_accession",
                "closing_signal_accession","event","terminal_liquidation","cost_rate","cost_nav",
                *[k+s for s in ("_return","_nav") for k in ("net","gross","buyhold","buyhold_net","market","cash")]]
            write_rows(stage/"daily.csv",daily,fields)
            write_json(stage/"metrics.json",{**shared,**metrics})
            write_json(stage/"regression.json",{**shared,**regression})
            stage.rename(args.out)
        print(f"{args.factor}: {metrics['status']}, {metrics['return_sessions']} daily returns, {regression['n']} complete annual observations.")
    except (OSError,ValueError,TypeError,OverflowError) as exc:
        p.exit(1,str(exc)+"\n")


if __name__=="__main__":
    main()
