"""Resolve an issuer and select original SEC Form 10-K filings by report end date."""

from datetime import date
import re
import unicodedata
from urllib.parse import quote


TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS = "https://data.sec.gov/submissions/"
ARCHIVES = "https://www.sec.gov/Archives/edgar/data/"
ALIASES = {
    "英伟达": "NVDA", "英偉達": "NVDA", "輝達": "NVDA",
    "苹果": "AAPL", "苹果公司": "AAPL", "蘋果": "AAPL", "蘋果公司": "AAPL",
    "微软": "MSFT", "微軟": "MSFT", "亚马逊": "AMZN", "亞馬遜": "AMZN",
    "特斯拉": "TSLA", "谷歌": "GOOGL", "google": "GOOGL",
    "脸书": "META", "臉書": "META", "facebook": "META",
    "台积电": "TSM", "台積電": "TSM", "tsmc": "TSM",
}


def _name_words(value):
    value = unicodedata.normalize("NFKD", value).casefold().replace("&", " and ")
    value = "".join(c for c in value if not unicodedata.combining(c))
    return " ".join(re.findall(r"[^\W_]+", value))


def _short_name(value):
    # SEC titles sometimes include a state of incorporation, e.g. "CORP /DE/".
    value = re.sub(r"\s*/[A-Za-z]{2}/\s*$", "", value)
    words = _name_words(value).split()
    if words and words[0] == "the":
        words.pop(0)
    endings = {"inc", "incorporated", "corp", "corporation", "ltd", "limited",
               "co", "company", "plc", "llc"}
    while words and words[-1] in endings:
        words.pop()
    return " ".join(words)


def _resolve_cik(company, get_json):
    query = str(company).strip()
    if not query:
        raise ValueError("请输入公司名称、股票代码或 SEC CIK。")
    number = re.fullmatch(r"(?:CIK[\s:#-]*)?(\d{1,10})", query, re.IGNORECASE)
    if number:
        if int(number[1]) == 0:
            raise ValueError("CIK 必须为正整数。")
        return number[1].zfill(10)

    query = ALIASES.get(query.casefold(), query)
    table = get_json(TICKERS_URL)
    rows = list(table.values())
    ticker = query.upper().replace(".", "-")
    tokens = _name_words(query)
    base = _short_name(query)
    matches = [r for r in rows if r["ticker"].upper().replace(".", "-") == ticker]
    if not matches:
        matches = [r for r in rows if _name_words(r["title"]) == tokens]
    if not matches and base:
        matches = [r for r in rows if _short_name(r["title"]) == base]
    if not matches and base:
        phrase = " " + base + " "
        matches = [r for r in rows if phrase in " " + _short_name(r["title"]) + " "]
    issuers = {str(r["cik_str"]).zfill(10) for r in matches}
    if len(issuers) == 1:
        return issuers.pop()
    if issuers:
        # Multiple tickers can belong to a single company. Show one row per CIK.
        names = {str(r["cik_str"]).zfill(10): r["title"] for r in matches}
        choices = [f"{names[cik]} (CIK {cik})" for cik in sorted(names)[:12]]
        raise ValueError(f"公司名称匹配到 {len(names)} 家申报主体，请指定代码或 CIK："
                         + "；".join(choices))
    raise ValueError(f"SEC 股票代码名录中未找到 {company!r}。请提供准确的代码、英文名或 CIK。")


def _date(value):
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def _annual_slot(newest, ending):
    # A 52/53-week calendar can end on either side of January 1 in adjacent FYs.
    # Nearest anniversary gives those periods distinct slots and leaves gaps empty.
    return int((newest - ending).days / 365.2425 + 0.5)


def _primary_url(cik, accession, document):
    if not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession):
        raise ValueError("无效的 SEC accession")
    if not document or any(c in document for c in '\\:?#%<>|"*') or any(
            ord(c) < 32 or ord(c) == 127 for c in document):
        raise ValueError("无效的主文档路径")
    parts = document.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("无效的主文档路径")
    encoded = "/".join(quote(part, safe="-._~") for part in parts)
    return f"{ARCHIVES}{int(cik)}/{accession.replace('-', '')}/{encoded}"


def find_filings(company, get_json, years=10):
    """Return (identity, ascending filing rows, warnings). get_json accepts a full URL.

    CIK is a zero-padded string. Dates are ISO dates from the submissions record.
    Coverage is anchored at the newest original 10-K report date, so a gap never
    makes the selection reach into earlier fiscal cycles to fill a row count.
    """
    if isinstance(years, bool) or not isinstance(years, int) or years < 1:
        raise ValueError("years 必须为正整数。")
    cik = _resolve_cik(company, get_json)
    info = get_json(f"{SUBMISSIONS}CIK{cik}.json")
    if "cik" in info and str(info["cik"]).zfill(10) != cik:
        raise ValueError("SEC 主体资料返回的 CIK 与查询不一致。")
    identity = {"cik": cik, "name": info["name"]}
    filings = info["filings"]
    periods = {}
    warnings = []
    other_annual = set()

    def add_records(data):
        if "filings" in data:
            data = data["filings"]["recent"]
        forms = data["form"]
        if not forms:
            return
        columns = ("reportDate", "filingDate", "accessionNumber", "primaryDocument")
        if any(len(data.get(key, [])) != len(forms) for key in columns):
            raise ValueError("SEC 申报数据的字段行数不一致。")
        for index, form in enumerate(forms):
            if form in {"20-F", "40-F", "10-KT"}:
                other_annual.add(form)
            if form != "10-K":
                continue
            ending = _date(data["reportDate"][index])
            accession = data["accessionNumber"][index] or ""
            if not ending:
                warnings.append(f"10-K {accession} 缺少有效的报告期末日，无法确定其财年位置。")
                continue
            row = (data["filingDate"][index] or "", accession, data["primaryDocument"][index] or "")
            periods.setdefault(ending, set()).add(row)

    add_records(filings["recent"])
    archives = sorted(filings.get("files", []), key=lambda f: f.get("filingTo") or "",
                      reverse=True)
    for archive in archives:
        if periods:
            newest = max(periods)
            slots = {_annual_slot(newest, d) for d in periods}
            if all(i in slots for i in range(years)):
                break
            last_filing = _date(archive.get("filingTo"))
            if last_filing and last_filing < newest and _annual_slot(newest, last_filing) >= years:
                # Later-listed archives may omit the date. Skip just this segment.
                continue
        filename = archive["name"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+\.json", filename):
            raise ValueError(f"SEC 历史分段路径无效：{filename!r}")
        add_records(get_json(SUBMISSIONS + filename))

    if not periods:
        details = "，另有 " + "、".join(sorted(other_annual)) if other_annual else ""
        warnings.append("未找到具有可用报告期末日的原始 Form 10-K" + details + "。")
        return identity, [], list(dict.fromkeys(warnings))

    newest = max(periods)
    slots = {}
    for ending in sorted(periods, reverse=True):
        slot = _annual_slot(newest, ending)
        if slot >= years:
            continue
        if slot in slots:
            warnings.append(f"接近同一年度位置的两个报告期末 {ending}、{slots[slot]}；"
                            f"保留较新的 {slots[slot]}，需核查是否更改了财年。")
        else:
            slots[slot] = ending
    if len(slots) < years:
        warnings.append(f"截至 {newest} 的最近 {years} 个年度位置中仅找到 {len(slots)} 个"
                        "原始 10-K 报告期；未用更早的申报补足。")
    selected = []
    for ending in sorted(slots.values()):
        candidates = sorted(periods[ending])
        for filed, accession, document in candidates:
            if not _date(filed) or _date(filed) < ending:
                warnings.append(f"{ending} 的 10-K {accession} 缺少有效的提交日期。")
                continue
            try:
                url = _primary_url(cik, accession, document)
            except ValueError as error:
                warnings.append(f"{ending} 的 10-K {accession}：{error}。")
                continue
            if not document.lower().endswith((".htm", ".html")):
                warnings.append(f"{ending} 的原始主文档 {document} 文件名未标示为 HTML。")
            selected.append({"report_date": ending.isoformat(), "filing_date": filed,
                             "accession": accession, "primary_document": document, "url": url})
            if len(candidates) > 1:
                warnings.append(f"{ending} 有多条原始 10-K 记录，采用最早可用的 {accession}。")
            break
    return identity, selected, list(dict.fromkeys(warnings))
