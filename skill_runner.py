"""Network and issuer adapters for the public-data parts of the seven skills."""
import argparse
import csv
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import sys
from urllib import error, request
from urllib.parse import quote, urlencode


def progress(message):
    print("AGENT_DATA_EVENT " + json.dumps({"message": message}, ensure_ascii=False), flush=True)


class Transport:
    """Read public data over TLS; a configured proxy is a fallback on connection failure."""
    def __init__(self, normal, direct):
        self.normal, self.direct = normal, direct
        self.using_proxy = False

    def open(self, req, timeout=40):
        if self.using_proxy:
            return self.normal.open(req, timeout=timeout)
        try:
            return self.direct.open(req, timeout=timeout)
        except error.HTTPError:
            raise
        except (error.URLError, OSError) as exc:
            cause = getattr(exc, "reason", exc)
            if isinstance(cause, ssl.SSLCertVerificationError) or not request.getproxies():
                raise
            self.using_proxy = True
            return self.normal.open(req, timeout=timeout)


def cached_document(fetch_10k, download, client, url, path, cache):
    folder = cache / hashlib.sha256(url.encode("utf-8")).hexdigest()
    folder.mkdir(parents=True, exist_ok=True)
    saved = folder / path.name
    receipt = folder / "receipt.json"
    try:
        record = json.loads(receipt.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        record = None
    if isinstance(record, dict) and fetch_10k.verified_local(saved, record, url):
        size, digest = saved.stat().st_size, record["sha256"]
        progress(f"已复用并校验年报主文档 {path.name}。")
    else:
        size, digest = download(client, url, saved)
        pending = receipt.with_suffix(".tmp")
        pending.write_text(json.dumps({"url":url, "bytes":str(size), "sha256":digest}), encoding="utf-8")
        pending.replace(receipt)
        progress(f"已获取年报主文档 {path.name}，完成字节数与 SHA-256 核对。")
    shutil.copyfile(saved, path)
    return size, digest


def filings(skill, query, destination, cache=None):
    sys.path.insert(0, str(skill/"scripts"))
    import fetch_10k
    from filings import ALIASES
    from sec_http import SecClient, _SecRedirects
    metadata = {}

    class ObservedClient(SecClient):
        def __init__(self, identity):
            super().__init__(identity)
            self._opener = Transport(self._opener, request.build_opener(request.ProxyHandler({}), _SecRedirects()))

        def get_json(self, url):
            result = super().get_json(url)
            if url.startswith("https://data.sec.gov/submissions/CIK") and url.endswith(".json") and "cik" in result:
                metadata.update(name=result["name"], cik=str(result["cik"]).zfill(10), tickers=result.get("tickers", []))
                progress(f"已核对 SEC 登记主体 {result['name']}，CIK {metadata['cik']}。")
            return result

    fetch_10k.SecClient = ObservedClient
    download = fetch_10k.store_document

    def tracked(client, url, path):
        if cache is not None:
            return cached_document(fetch_10k, download, client, url, path, cache)
        result = download(client, url, path)
        progress(f"已获取年报主文档 {path.name}，完成字节数与 SHA-256 核对。")
        return result

    fetch_10k.store_document = tracked
    manifest, rows, notices = fetch_10k.fetch_ten_k(query, destination)
    if not rows:
        raise ValueError("该主体在此期间没有原始 Form 10-K。可核对它是否改用 20-F 或 40-F 申报。")
    metadata.update(manifest=str(manifest.relative_to(destination.resolve())), count=len(rows), warnings=notices,
                    query_symbol=ALIASES.get(query.casefold(), query).upper(), first=rows[0]["report_date"],
                    last=rows[-1]["report_date"], cik=rows[0]["cik"], name=rows[0]["company"])
    (destination/"issuer.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    for message in notices:
        progress(message)


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def get_public(url, service, size=36*1024*1024):
    transport = Transport(request.build_opener(NoRedirect()), request.build_opener(request.ProxyHandler({}), NoRedirect()))
    try:
        with transport.open(request.Request(url, headers={"User-Agent":"Filing Research Agent/1.0"}), timeout=25) as response:
            data = response.read(size+1)
    except error.HTTPError as exc:
        raise ValueError(f"{service} 返回 HTTP {exc.code}") from None
    except (error.URLError, OSError, socket.timeout):
        raise ValueError(f"无法连接 {service}") from None
    if len(data)>size:
        raise ValueError(f"{service} 文件超过读取上限。")
    return data


def yahoo_prices(symbol, since, until):
    def unix(day):
        return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp())
    query=urlencode({"period1":unix(since),"period2":unix(until)+86400,
                     "interval":"1d","events":"div,splits","includeAdjustedClose":"true"})
    issues=[]
    for host in ("query1.finance.yahoo.com","query2.finance.yahoo.com"):
        try:
            url=f"https://{host}/v8/finance/chart/{quote(symbol,safe='.-')}?{query}"
            obj=json.loads(get_public(url,"Yahoo Finance"))["chart"]
            if obj.get("error") or not isinstance(obj.get("result"),list) or len(obj["result"])!=1:
                raise ValueError("数据源未提供该交易代码")
            row=obj["result"][0]
            meta=row["meta"]
            if (str(meta.get("symbol","")).upper()!=symbol or meta.get("dataGranularity")!="1d"
                    or meta.get("currency")!="USD"):
                raise ValueError("交易代码、报价货币或日频标志与研究标的不符")
            prices=row["indicators"]["adjclose"][0]["adjclose"]
            dates=row["timestamp"]
            if len(dates)!=len(prices) or len(prices)<2 or any(p is None for p in prices):
                raise ValueError("日复权价格缺少记录")
            if meta.get("exchangeTimezoneName") not in ("America/New_York","US/Eastern"):
                raise ValueError("无法核对美国股票交易日历")
            # US regular-session daily bar timestamps fall on the same UTC and exchange dates.
            pairs=[(datetime.fromtimestamp(t,timezone.utc).date().isoformat(),p) for t,p in zip(dates,prices)]
            return pairs,f"https://{host}/v8/finance/chart/{quote(symbol,safe='.-')} · USD daily adjclose"
        except (ValueError,KeyError,TypeError,IndexError,OverflowError) as exc:
            issues.append(str(exc))
    raise ValueError(issues[-1])


def market(skill, ticker, start, destination):
    sys.path.insert(0, str(skill/"scripts"))
    import market_data
    from tempfile import TemporaryDirectory
    symbol=ticker.upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9.\-]{0,15}", symbol):
        raise ValueError("交易代码不符合美股标的格式。")
    with TemporaryDirectory(dir=destination.parent) as temp:
        raw=Path(temp)
        issues=[]
        args=None
        key=os.environ.get("ALPHAVANTAGE_API_KEY")
        # The data vendors individually control which tickers their public demo supports.
        sources=("alpha","eod","yahoo") if key or symbol=="MSFT" else ("eod","yahoo","alpha")
        for provider in sources:
            try:
                if provider=="alpha":
                    url="https://www.alphavantage.co/query?"+urlencode({"function":"TIME_SERIES_DAILY_ADJUSTED","symbol":symbol,
                                                                        "outputsize":"full","apikey":key or "demo"})
                    stock=raw/"stock.json"
                    stock.write_bytes(get_public(url, "Alpha Vantage"))
                    market_data.read_stock(stock,"alpha",symbol)
                    args=["--alpha-json",str(stock)]
                else:
                    since=(date.fromisoformat(start)-timedelta(days=15)).isoformat()
                    if provider=="eod":
                        url=f"https://eodhd.com/api/eod/{quote(symbol, safe='.-')}.US?"+urlencode({
                            "from":since,"to":date.today().isoformat(),"api_token":"demo","fmt":"json"})
                        payload=json.loads(get_public(url,"EODHD"))
                        if not isinstance(payload,list) or len(payload)<2:
                            raise ValueError("EODHD 未提供此标的的日复权行情")
                        pairs=[(r["date"],r["adjusted_close"]) for r in payload]
                        citation=f"https://eodhd.com/api/eod/{symbol}.US · adjusted_close"
                    else:
                        pairs,citation=yahoo_prices(symbol.replace(".","-"),since,date.today().isoformat())
                    stock=raw/"daily-adjusted.csv"
                    with stock.open("w", newline="", encoding="utf-8") as f:
                        writer=csv.writer(f)
                        writer.writerow(["date","adjusted_close"])
                        writer.writerows(pairs)
                    market_data.read_stock(stock,"prices",symbol)
                    args=["--prices",str(stock),"--stock-source",citation]
                name={"alpha":"Alpha Vantage","yahoo":"Yahoo Finance","eod":"EODHD"}[provider]
                progress(f"已获取 {symbol} 的含分红、拆股调整日行情（{name}）。")
                break
            except (ValueError, KeyError, TypeError, IndexError) as exc:
                issues.append(f"{provider}：{str(exc)[:100]}")
        if args is None:
            raise ValueError("此证券的复权行情暂不可得。可配置 ALPHAVANTAGE_API_KEY，或在续跑命令中加入 --market-csv market.csv 提供日收益。"+" / ".join(issues))
        french=raw/"french.zip"
        try:
            french.write_bytes(get_public(market_data.FRENCH_URL,"Kenneth French Data Library"))
            market_data.read_french(french)
        except (ValueError,KeyError,OSError) as exc:
            raise ValueError(f"市场基准和无风险数据不可用，可在续跑命令中加入 --market-csv market.csv。{exc}") from None
        sys.argv=["market_data.py","--symbol",symbol,*args,"--french",str(french),"--start",start,"--out",str(destination)]
        market_data.main()


def main():
    p=argparse.ArgumentParser()
    sub=p.add_subparsers(dest="command",required=True)
    f=sub.add_parser("filings")
    f.add_argument("skill",type=Path); f.add_argument("company"); f.add_argument("out",type=Path)
    f.add_argument("--cache",type=Path)
    m=sub.add_parser("market")
    m.add_argument("skill",type=Path); m.add_argument("ticker"); m.add_argument("start"); m.add_argument("out",type=Path)
    args=p.parse_args()
    try:
        if args.command=="filings":
            filings(args.skill,args.company,args.out,args.cache)
        else:
            market(args.skill,args.ticker,args.start,args.out)
    except (ValueError,OSError,RuntimeError) as exc:
        p.exit(1,str(exc)+"\n")


if __name__=="__main__":
    main()
