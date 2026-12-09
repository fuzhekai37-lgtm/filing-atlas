"""Portable AI adoption report, requiring openpyxl >= 3.1.  No network access."""
from collections import Counter
from datetime import date
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.chart import LineChart, Reference, Series
from openpyxl.chart.data_source import AxDataSource, NumData, NumVal, StrData, StrRef, StrVal
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


FIRST = 8
TAB = ("年度占比", "产品判定", "词典与口径")
PRODUCT = ["财年", "产品或服务", "AI_Label", "AI_Count", "词典命中", "两种方法对照", "边界案例",
           "判定类型", "模型判断理由", "模型判断的英文原文", "判断证据段号", "SEC 年报", "命中词组",
           "匹配的原文", "词典所读英文描述", "产品用途说明", "清单原始引文", "产品家族", "产品记录编号",
           "清单原始段号", "strict_label"]
ANNUAL = ["财年", "披露产品数", "模型 AI 产品数", "模型占比", "词典命中产品数", "词典占比",
          "两者均判有关", "仅模型判有关", "仅词典命中", "边界案例数", "占比差（百分点）",
          "严格口径产品数", "严格口径占比"]
COUNT_KEYS = ("total", "ai", "dict_ai", "overlap", "model_only", "dict_only", "uncertain", "strict_ai")
NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
ET.register_namespace("", NS)
ET.register_namespace("r", NS_REL)
TEXT = Font(name="Helvetica Neue", size=10, color="233B50")
BOLD = Font(name="Helvetica Neue", size=10, color="233B50", bold=True)
LINK = Font(name="Helvetica Neue", size=10, color="286482", underline="single")
WARNING = PatternFill("solid", fgColor="FFF0D9")


def period(value):
    if type(value) is int and 1 <= value <= 9999:
        return value
    if isinstance(value, str) and len(value) == 10 and date.fromisoformat(value).isoformat() == value:
        return value
    raise ValueError(f"Expected a numeric fiscal year or an ISO reporting date, got {value!r}.")


def bit(value, field):
    if type(value) in (bool, int) and value in (0, 1):
        return int(value)
    raise ValueError(f"{field} must be 0 or 1, got {value!r}.")


def literal(cell, value):
    if isinstance(value, (list, tuple)):
        value = "、".join(map(str, value))
    if isinstance(value, str) and len(value) > 32767:
        raise ValueError(f"{cell.parent.title}!{cell.coordinate} exceeds Excel's cell text limit.")
    cell.value = value
    if isinstance(value, str):
        cell.data_type = "s"  # Preserve original text even when it begins with '='.
    cell.font = TEXT
    cell.alignment = Alignment(vertical="center", wrap_text=True)


def year_format(cell):
    cell.number_format = '"FY"0' if type(cell.value) is int else "@"


def setup(sheet, title, note, headers, widths, header=7):
    sheet.sheet_view.showGridLines = False
    sheet.column_dimensions["A"].width = 3
    literal(sheet["B2"], title)
    sheet["B2"].font = Font(name="Helvetica Neue", size=14, bold=True, color="233B50")
    sheet.row_dimensions[2].height = 24
    literal(sheet["B3"], note)
    sheet.merge_cells(start_row=3, start_column=2, end_row=3, end_column=len(headers)+1)
    sheet.row_dimensions[3].height = 29
    for j, (name, width) in enumerate(zip(headers, widths), 2):
        sheet.column_dimensions[get_column_letter(j)].width = width
        sheet.cell(2,j).border = Border(bottom=Side(style="thin", color="AFBFC7"))
        cell = sheet.cell(header,j)
        literal(cell,name)
        cell.font = BOLD
        cell.fill = PatternFill("solid", fgColor="E9EFF1")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    sheet.row_dimensions[header].height = 29
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0


def width(text):
    return sum(2 if ord(c)>255 else 1 for c in str(text or ""))


def validate(rows, annual, dictionary):
    periods = [period(r["year"]) for r in annual]
    if len(set(periods)) != len(periods) or len(set(map(type,periods))) > 1:
        raise ValueError("Duplicate or mixed reporting periods.")
    if len(rows) > 1048577-FIRST or len(annual)>1048574-FIRST or len(dictionary)>1048576-9:
        raise ValueError("Excel worksheet row limit exceeded.")
    if len({r["term"] for r in dictionary}) != len(dictionary):
        raise ValueError("Duplicate keyword groups.")
    groups = {y:Counter() for y in periods}
    seen = set()
    for row in rows:
        y = period(row["year"])
        if y not in groups or row["id"] in seen or not row["id"]:
            raise ValueError(f"Missing period or invalid product ID: {row['id']!r}.")
        seen.add(row["id"])
        url = urlsplit(row["source_url"])
        if url.scheme != "https" or url.hostname not in {"sec.gov","www.sec.gov"} or not url.path.startswith("/Archives/edgar/data/"):
            raise ValueError(f"Expected an SEC filing URL for {row['id']}.")
        label, hit, uncertain, strict = [bit(row[k],k) for k in ("label","hit","uncertain","strict_label")]
        n = row["count"]
        if type(n) is not int or n < 0 or hit != int(n > 0):
            raise ValueError(f"Inconsistent AI_Count and keyword flag for {row['id']}.")
        groups[y].update(total=1, ai=label, dict_ai=hit, overlap=label*hit,
                         model_only=label*(1-hit), dict_only=(1-label)*hit, uncertain=uncertain, strict_ai=strict)
    for row in annual:
        for k in COUNT_KEYS:
            if type(row[k]) is not int or row[k] != groups[row["year"]][k]:
                raise ValueError(f"Annual {k} does not match product detail for {row['year']}.")


def product_sheet(sheet, rows, iso, cache):
    headers = [("报告期末" if iso else "财年"), *PRODUCT[1:]]
    setup(sheet, "逐年产品的 AI 判定及年报证据",
          "筛选“两种方法对照”查找分歧，筛选“边界案例”为 1 查看需要核对的判断。可在 SEC 年报中搜索英文引文。",
          headers, [16,34,12,12,12,19,13,23,55,82,17,19,34,40,100,49,70,28,32,17,15])
    for i, r in enumerate(rows,FIRST):
        y, a, h = r["year"],int(r["label"]),int(r["hit"])
        group = ("均判有关" if a else "均判无关") if a==h else ("仅模型判有关" if a else "仅词典命中")
        values = [y,r["name"],a,r["count"],h,group,int(r["uncertain"]),r.get("kind"),r.get("reason"),r.get("quote"),
                  r.get("paragraph"),"打开年报",r.get("terms"),r.get("matched_text"),r.get("description_en"),
                  r.get("description"),r.get("original_quote"),r.get("family"),r["id"],r.get("main_paragraph"),int(r["strict_label"])]
        for j,value in enumerate(values,2):
            literal(sheet.cell(i,j), value)
        year_format(sheet[f"B{i}"])
        sheet[f"M{i}"].hyperlink = r["source_url"]
        sheet[f"M{i}"].font = LINK
        sheet[f"F{i}"] = f"=IF(E{i}>0,1,0)"
        sheet[f"G{i}"] = f'=IF(D{i}=F{i},IF(D{i}=1,"均判有关","均判无关"),IF(D{i}=1,"仅模型判有关","仅词典命中"))'
        cache[f"F{i}"] = h
        cache[f"G{i}"] = group
        lines = max(2, math.ceil(width(r.get("quote"))/78), math.ceil(width(r.get("reason"))/49),
                    math.ceil(width(r.get("description_en"))/92))
        sheet.row_dimensions[i].height = min(405,14*lines)
    last = FIRST-1+len(rows)
    sheet.freeze_panes = "D8"
    sheet.auto_filter.ref = f"B7:V{last}"
    sheet.print_title_rows = "7:7"
    sheet.print_title_cols = "B:C"
    if rows:
        sheet.conditional_formatting.add(f"H8:H{last}",CellIsRule(operator="equal",formula=["1"],fill=WARNING))
        for value in ("仅模型判有关","仅词典命中"):
            sheet.conditional_formatting.add(f"G8:G{last}",CellIsRule(operator="equal",formula=[f'"{value}"'],fill=WARNING))


def make_chart(sheet, annual):
    if not annual:
        literal(sheet["B9"],"无报告期记录。")
        return
    last = FIRST-1+len(annual)
    chart = LineChart()
    chart.title = "两种方法识别的 AI 产品占比"
    chart.y_axis.numFmt = "0%"
    chart.y_axis.scaling.min = 0
    chart.y_axis.title = "占当期全部披露产品的比例"
    chart.display_blanks = "gap"
    chart.legend.position = "t"
    chart.width,chart.height = 24,10
    for name,col,key,color,symbol in (("模型占比",5,"ai","233B50","circle"),("词典占比",7,"dict_ai","377F7C","diamond")):
        series = Series(Reference(sheet,min_col=col,min_row=FIRST,max_row=last),title=name)
        labels = [StrVal(idx=i,v=str(a["year"])) for i,a in enumerate(annual)]
        series.cat = AxDataSource(strRef=StrRef(f=f"'年度占比'!$B${FIRST}:$B${last}",strCache=StrData(ptCount=len(labels),pt=labels)))
        values = [NumVal(idx=i,v=a[key]/a["total"]) for i,a in enumerate(annual) if a["total"]]
        series.val.numRef.numCache = NumData(formatCode="0.0%",ptCount=len(annual),pt=values)
        series.graphicalProperties.line.solidFill = color
        series.graphicalProperties.line.width = 26000
        series.marker.symbol,series.marker.size = symbol,4
        series.marker.graphicalProperties.solidFill = color
        series.marker.graphicalProperties.line.solidFill = color
        chart.series.append(series)
    sheet.add_chart(chart,f"B{last+3}")


def annual_sheet(sheet, rows, annual, iso, cache):
    setup(sheet, "年报中的 AI 产品占比",
          "当期全部披露产品为分母。占比差为模型占比减去词典占比。某期没有产品时保留零项计数，占比留空。",
          [("报告期末" if iso else "财年"),*ANNUAL[1:]], [16,17,18,15,21,15,18,18,17,16,19,18,17])
    # Even a zero-row catalog has a legal bounded reference to its first blank data cell.
    end = max(FIRST,FIRST-1+len(rows))
    rng = lambda c:f"'产品判定'!${c}${FIRST}:${c}${end}"
    for i,a in enumerate(annual,FIRST):
        literal(sheet[f"B{i}"], a["year"])
        year_format(sheet[f"B{i}"])
        # An ISO key is text. A trailing wildcard prevents Excel from treating it as a date serial.
        key = f'$B{i}&"*"' if iso else f"$B{i}"
        denom = a["total"]
        formulas = [f"COUNTIF({rng('B')},{key})",f"SUMIFS({rng('D')},{rng('B')},{key})",
                    f'IF(C{i}=0,"",D{i}/C{i})',f"SUMIFS({rng('F')},{rng('B')},{key})",
                    f'IF(C{i}=0,"",F{i}/C{i})',f"COUNTIFS({rng('B')},{key},{rng('D')},1,{rng('F')},1)",
                    f"D{i}-H{i}",f"F{i}-H{i}",f"SUMIFS({rng('H')},{rng('B')},{key})",
                    f'IF(C{i}=0,"",(E{i}-G{i})*100)',f"SUMIFS({rng('V')},{rng('B')},{key})",
                    f'IF(C{i}=0,"",M{i}/C{i})']
        count=a["ai"]; hits=a["dict_ai"]
        values=[denom,count,count/denom if denom else None,hits,hits/denom if denom else None,
                a["overlap"],a["model_only"],a["dict_only"],a["uncertain"],100*(count-hits)/denom if denom else None,
                a["strict_ai"],a["strict_ai"]/denom if denom else None]
        for j,(formula,value) in enumerate(zip(formulas,values),3):
            cell=sheet.cell(i,j,"="+formula)
            cell.font=TEXT
            if j in (5,7,14):cell.number_format="0.0%"
            if j==12:cell.number_format="+0.0;-0.0;0.0"
            if i%2:cell.fill=PatternFill("solid",fgColor="F2F6F7")
            cache[cell.coordinate]=value
    sheet.freeze_panes="C8"
    make_chart(sheet,annual)


def dictionary_sheet(sheet,dictionary,method):
    setup(sheet,"AI 词典及判定口径","同一词组在各期使用相同的匹配形式。",
          ["词组","识别的英文形式","词义与适用范围"],[34,84,78],header=9)
    literal(sheet["B5"],"本次判定口径")
    sheet["B5"].font=BOLD
    sheet.merge_cells("C5:D5")
    literal(sheet["C5"],method)
    sheet.row_dimensions[5].height=min(405,max(2,math.ceil(width(method)/146))*15)
    for i,d in enumerate(dictionary,10):
        for j,k in enumerate(("term","variants","notes"),2):
            literal(sheet.cell(i,j),d.get(k))
        sheet.row_dimensions[i].height=max(28,min(405,15*max(math.ceil(width(sheet.cell(i,j).value)/w) for j,w in [(2,30),(3,76),(4,72)])))
    sheet.freeze_panes="C10"
    sheet.auto_filter.ref=f"B9:D{9+len(dictionary)}"


def with_caches(raw,final,caches):
    """Populate OOXML formula results without replacing Excel formulas or hyperlink relationships."""
    tag=lambda local:f"{{{NS}}}{local}"
    with ZipFile(raw) as source,ZipFile(final,"w",ZIP_DEFLATED) as dest:
        for entry in source.infolist():
            data=source.read(entry.filename)
            expected=caches.get(entry.filename)
            if expected:
                root=ET.fromstring(data)
                found=set()
                for cell in root.iter(tag("c")):
                    addr=cell.get("r")
                    if addr not in expected:continue
                    if cell.find(tag("f")) is None:raise ValueError(f"Missing formula at {entry.filename} {addr}.")
                    value=expected[addr]
                    cell.set("t","str" if value is None or isinstance(value,str) else "n")
                    element=cell.find(tag("v"))
                    if element is None:element=ET.SubElement(cell,tag("v"))
                    element.text=None if value is None else str(value)
                    found.add(addr)
                if found!=expected.keys():raise ValueError("Export lost formula cells.")
                data=ET.tostring(root,encoding="utf-8",xml_declaration=True)
            dest.writestr(entry,data)


def write_workbook(path,rows,annual,dictionary,method):
    """Return the atomically written Path. Accept numeric FYs or one consistent ISO-date key per period."""
    rows,annual,dictionary=list(rows),list(annual),list(dictionary)
    validate(rows,annual,dictionary)
    annual.sort(key=lambda a:a["year"])
    iso=bool(annual and isinstance(annual[0]["year"],str))
    workbook=Workbook()
    summary=workbook.active
    summary.title=TAB[0]
    details=workbook.create_sheet(TAB[1])
    terms=workbook.create_sheet(TAB[2])
    caches={f"xl/worksheets/sheet{i}.xml":{} for i in (1,2)}
    product_sheet(details,rows,iso,caches["xl/worksheets/sheet2.xml"])
    annual_sheet(summary,rows,annual,iso,caches["xl/worksheets/sheet1.xml"])
    dictionary_sheet(terms,dictionary,method)
    workbook.calculation.calcMode="auto"
    workbook.calculation.fullCalcOnLoad=True
    target=Path(path)
    target.parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as stage:
        raw,final=Path(stage)/"raw.xlsx",Path(stage)/"verified.xlsx"
        workbook.save(raw)
        with_caches(raw,final,caches)
        check=load_workbook(final,data_only=True)
        try:
            if check.sheetnames!=list(TAB) or len(check.worksheets[0]._charts)!=int(bool(annual)):
                raise ValueError("Workbook structure or chart count failed validation.")
            for i,sheet in enumerate(check.worksheets[:2],1):
                for at,expected in caches[f"xl/worksheets/sheet{i}.xml"].items():
                    if sheet[at].value!=expected:raise ValueError(f"Formula cache mismatch at {sheet.title}!{at}.")
            for i,row in enumerate(rows,FIRST):
                cell=check.worksheets[1][f"M{i}"]
                if cell.hyperlink is None or cell.hyperlink.target!=row["source_url"]:
                    raise ValueError(f"Missing original filing for {row['id']}.")
        finally:
            check.close()
        os.replace(final,target)
    return target
