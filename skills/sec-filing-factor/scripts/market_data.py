"""Align daily stock total returns with the US Fama-French market and risk-free returns."""
import argparse
import csv
from datetime import date, datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib import error, parse, request
from zipfile import ZipFile, is_zipfile


ALPHA_DOC = "https://www.alphavantage.co/documentation/#dailyadj"
FRENCH_DOC = "https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/Data_Library/f-f_factors.html"
FRENCH_URL = "https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/F-F_Research_Data_Factors_daily_CSV.zip"


def iso_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError(f"Expected ISO date YYYY-MM-DD, found {value!r}")
    return date.fromisoformat(value).isoformat()


def finite(value, context):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{context}: expected numeric value, found {value!r}") from None
    if not math.isfinite(number):
        raise ValueError(f"{context}: missing or non-finite value")
    return number


def file_info(path, source):
    return {"file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "source": source}


def read_stock(path, mode, symbol):
    if mode == "alpha":
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        actual = payload.get("Meta Data", {}).get("2. Symbol")
        if actual != symbol:
            raise ValueError(f"Expected Alpha Vantage daily adjusted series for {symbol}, found {actual!r}")
        series = payload.get("Time Series (Daily)")
        if not isinstance(series, dict) or not series:
            raise ValueError("Missing Alpha Vantage daily records. Check API access or the stored response.")
        pairs = [(day, record["5. adjusted close"]) for day, record in series.items()]
    else:
        field = "adjusted_close" if mode == "prices" else "stock_return"
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            fields = reader.fieldnames or []
            if len(set(fields)) != len(fields) or not {"date", field}.issubset(fields):
                raise ValueError(f"Stock CSV requires unique columns including date and {field}")
            pairs = [(row["date"], row[field]) for row in reader]
    stock = {}
    for day, value in pairs:
        day = iso_date(day)
        if day in stock:
            raise ValueError(f"Duplicate stock date: {day}")
        value = finite(value, day)
        if (mode == "returns" and value < -1) or (mode != "returns" and value <= 0):
            raise ValueError(f"{day}: invalid stock return or adjusted close")
        stock[day] = value
    if not stock:
        raise ValueError("The stock series is empty")
    return stock


def read_french(path):
    if is_zipfile(path):
        with ZipFile(path) as archive:
            members = [n for n in archive.namelist() if n.lower().endswith(".csv")]
            if len(members) != 1:
                raise ValueError("The French ZIP must contain exactly one CSV")
            raw = archive.read(members[0])
    else:
        raw = path.read_bytes()
    text = raw.decode("utf-8-sig", errors="replace")
    rows = csv.reader(io.StringIO(text))
    header = next(([field.strip() for field in row] for row in rows if "Mkt-RF" in [s.strip() for s in row]), None)
    if not header or "RF" not in header:
        raise ValueError("Expected the French daily CSV header containing Mkt-RF and RF")
    market_col, rf_col = header.index("Mkt-RF"), header.index("RF")
    values = {}
    for row in rows:
        if not row or not row[0].strip():
            continue
        key = row[0].strip()
        if not re.fullmatch(r"\d{8}", key):
            if key[:1].isdigit():
                raise ValueError(f"Expected daily YYYYMMDD dates in French data, found {key!r}")
            continue
        day = iso_date(f"{key[:4]}-{key[4:6]}-{key[6:]}")
        if day in values or len(row) != len(header):
            raise ValueError(f"Duplicate or malformed French record: {day}")
        mktrf = finite(row[market_col], day)
        rf = finite(row[rf_col], day)
        if mktrf in (-99.99, -999) or rf in (-99.99, -999):
            raise ValueError(f"French daily data contain a missing-value code at {day}")
        # Percent columns must be added in identical units before converting to decimals.
        market = (mktrf + rf) / 100
        if market < -1 or rf <= -100:
            raise ValueError(f"Impossible market or cash return at {day}")
        values[day] = (market, rf / 100)
    if not values:
        raise ValueError("The French series contains no daily records")
    return values, text.splitlines()[0] if text and "CRSP" in text.splitlines()[0] else ""


def aligned(stock, mode, french, start, end):
    stock_days = sorted(stock)
    market_days = sorted(french)
    # When deriving a return, its prior close must be the preceding market session.
    # Validate the prior trading date as well as the interior of the selected range.
    first = max(stock_days[0], market_days[0], start or stock_days[0])
    last = min(stock_days[-1], market_days[-1], end or market_days[-1])
    selected = [d for d in market_days if first <= d <= last]
    if not selected:
        raise ValueError("No common daily date range")
    expected = set(selected)
    missing = expected.difference(stock)
    extra = {d for d in stock if selected[0] <= d <= selected[-1]} - expected
    if missing or extra:
        raise ValueError(f"Trading calendars disagree. Missing stock dates {sorted(missing)[:6]}, extra {sorted(extra)[:6]}")
    prev_stock = dict(zip(stock_days[1:], stock_days))
    prev_market = dict(zip(market_days[1:], market_days))
    rows = []
    for day in selected:
        if mode == "returns":
            stock_return = stock[day]
        else:
            stock_previous = prev_stock.get(day)
            market_previous = prev_market.get(day)
            if not stock_previous or not market_previous:
                continue
            if stock_previous != market_previous:
                raise ValueError(f"{day}: previous stock and market closes differ ({stock_previous}, {market_previous})")
            stock_return = stock[day] / stock[stock_previous] - 1
        market, rf = french[day]
        rows.append((day, stock_return, market, rf))
    if not rows:
        raise ValueError("Insufficient observations for a close-to-close return")
    return rows


def fetch_sources(arguments):
    parser = argparse.ArgumentParser(description="Fetch daily adjusted stock prices and the official US Fama-French daily vintage.")
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--out", required=True, type=Path, help="New directory for the two unmodified source files")
    parser.add_argument("--direct", action="store_true", help="Connect directly when the system proxy is unavailable")
    parser.add_argument("--french", type=Path, help="Reuse a previously downloaded official French daily ZIP")
    args = parser.parse_args(arguments)
    symbol = args.symbol.upper().strip()
    if not symbol:
        parser.error("A ticker is required")
    key = os.getenv("ALPHAVANTAGE_API_KEY") or "demo"
    query = parse.urlencode({"function": "TIME_SERIES_DAILY_ADJUSTED", "symbol": symbol, "outputsize": "full", "apikey": key})
    endpoints = (("stock.json", "https://www.alphavantage.co/query?" + query), ("french.zip", FRENCH_URL))
    opener = request.build_opener(request.ProxyHandler({})) if args.direct else request.build_opener()
    out = args.out.resolve()
    if out.exists():
        parser.error(f"Choose a new output directory: {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        stage = Path(tmp) / "sources"
        stage.mkdir()
        for name, url in endpoints:
            if name == "french.zip" and args.french:
                if not is_zipfile(args.french):
                    parser.exit(1, "--french must be a downloaded French daily ZIP.\n")
                (stage / name).write_bytes(args.french.read_bytes())
                continue
            req = request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; sec-filing-factor/1.0)"})
            for attempt in range(2):
                try:
                    with opener.open(req, timeout=30) as response:
                        payload = response.read(32 * 1024 * 1024 + 1)
                    break
                except error.HTTPError as exc:
                    if attempt == 0 and exc.code in {408, 500, 502, 503, 504}:
                        continue
                    parser.exit(1, f"{name}: HTTP {exc.code}. Check provider availability and requested data access.\n")
                except (error.URLError, OSError) as exc:
                    if attempt == 0:
                        continue
                    parser.exit(1, f"{name}: connection failure ({type(exc).__name__}). Check connectivity or provide local data.\n")
            if len(payload) > 32 * 1024 * 1024:
                parser.exit(1, f"{name}: daily data response exceeds 32 MiB.\n")
            (stage / name).write_bytes(payload)
        try:
            read_stock(stage / "stock.json", "alpha", symbol)
            read_french(stage / "french.zip")
        except (ValueError, KeyError, IndexError, OSError):
            parser.exit(1, "One source did not provide its expected daily series. Check Alpha Vantage adjusted-price access "
                        "(ALPHAVANTAGE_API_KEY), or prepare a dividend/split-adjusted local series.\n")
        if out.exists():
            parser.error(f"Choose a new output directory: {out}")
        stage.rename(out)
    print(f"Saved and validated original downloads: {out / 'stock.json'}, {out / 'french.zip'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", required=True, help="Issuer ticker, e.g. MSFT")
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--prices", type=Path, help="CSV with date,adjusted_close (cash dividends and splits adjusted)")
    inputs.add_argument("--returns", type=Path, help="CSV with date,stock_return (close-to-close total returns, decimal)")
    inputs.add_argument("--alpha-json", type=Path, help="Original Alpha Vantage TIME_SERIES_DAILY_ADJUSTED JSON")
    parser.add_argument("--french", required=True, type=Path, help="US F-F Research Data Factors daily ZIP or uncompressed CSV")
    parser.add_argument("--stock-source", help="Vendor URL or source citation for the supplied stock data")
    parser.add_argument("--french-source", default=FRENCH_URL, help="Citation for the supplied French vintage")
    parser.add_argument("--start", type=iso_date, help="First desired return date, inclusive")
    parser.add_argument("--end", type=iso_date, help="Last desired return date, inclusive")
    parser.add_argument("--out", required=True, type=Path, help="New output directory")
    args = parser.parse_args()
    if args.start and args.end and args.end < args.start:
        parser.error("--end precedes --start")
    try:
        stockfile = args.alpha_json or args.prices or args.returns
        mode = "alpha" if args.alpha_json else ("prices" if args.prices else "returns")
        symbol = args.symbol.strip().upper()
        if not symbol:
            raise ValueError("An issuer ticker is required")
        stock = read_stock(stockfile, mode, symbol)
        french, vintage = read_french(args.french)
        rows = aligned(stock, mode, french, args.start, args.end)
        source = args.stock_source or (ALPHA_DOC if args.alpha_json else "user-provided local data")
        stock_info = file_info(stockfile, source)
        stock_info.update(mode=mode, start=min(stock), end=max(stock), supplied_dates=len(stock))
        french_info = file_info(args.french, args.french_source)
        french_info.update(definitions=FRENCH_DOC, vintage=vintage, start=min(french), end=max(french))
        report = {
            "symbol": symbol, "created_utc": datetime.now(timezone.utc).isoformat(),
            "stock": stock_info, "french": french_info, "requested_start": args.start, "requested_end": args.end,
            "start": rows[0][0], "end": rows[-1][0], "observations": len(rows),
            "units": "Decimal simple close-to-close returns; cash dividends and stock splits reflected in the equity input.",
            "stock_method": "Supplied daily total returns" if mode == "returns" else "Adjusted_close[t] / Adjusted_close[t-1] - 1",
            "benchmark": "US Fama-French value-weighted market. market_return = (Mkt-RF + RF) / 100, rf_return = RF / 100.",
            "calendar": "Common US trading dates. Internal gaps fail validation; data beyond either source's coverage are excluded.",
            "vintage_note": "Historical adjusted levels and research factors can be restated by the vendors. Source hashes identify this vintage.",
        }
        target = args.out.resolve()
        if target.exists():
            raise FileExistsError(f"Choose a new output directory: {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            stage = Path(tmp) / "result"
            stage.mkdir()
            csvpath = stage / "market.csv"
            with csvpath.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(("date","stock_return","market_return","rf_return"))
                writer.writerows(rows)
            report["market_csv_sha256"] = hashlib.sha256(csvpath.read_bytes()).hexdigest()
            (stage / "provenance.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            if target.exists():
                raise FileExistsError(target)
            stage.rename(target)
        print(f"{symbol}: {len(rows)} common sessions {rows[0][0]} to {rows[-1][0]}. {target}")
    except (ValueError, IndexError, KeyError, OSError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    if sys.argv[1:2] == ["fetch"]:
        fetch_sources(sys.argv[2:])
    else:
        main()
