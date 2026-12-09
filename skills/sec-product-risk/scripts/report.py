"""Create and verify the product-risk workbook using openpyxl."""
from collections import Counter
from datetime import date
import math
import os
from pathlib import Path
import re
import tempfile
import unicodedata
from zipfile import ZIP_DEFLATED, ZipFile

from lxml import etree


SCORE_FMT = "+0;-0;0"
INPUT_FIELDS = ["pid","topic_id","review_snapshot","decision","human_score","human_reason","human_reviewer",
                "human_product_quote","human_risk_id","human_risk_quote"]
SCORE_NAMES = {1:"加剧",-1:"缓解",0:"未见增量",None:"待定"}
MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE = "http://schemas.openxmlformats.org/package/2006/relationships"


def _score(value):
    if value is None or value == "":
        return None
    if type(value) is int and value in (-1,0,1):
        return value
    if isinstance(value,str) and value in {"-1","0","1","+1"}:
        return int(value)
    raise ValueError(f"Invalid incremental exposure score: {value!r}")


def _column(n):
    name = ""
    while n:
        n, r = divmod(n-1,26)
        name = chr(65+r) + name
    return name


def _typed(key, value):
    if value is None or value == "":
        return None
    if key in {"报告期末","比较基期"}:
        return (date.fromisoformat(value)-date(1899,12,30)).days
    if (key in {"新名称","历史曾出现","本年原文段号","本年对比证据段号","上年证据段号","升级证据段号"}
            or key.endswith("段号")) and re.fullmatch(r"\d+",str(value)):
        return int(value)
    return value


def _width(text):
    return sum(2 if unicodedata.east_asian_width(c) in {"W","F"} else 1 for c in str(text or ""))


def _sheet(name,title,note,headers,rows,widths,*,frozen=2,raw=False,scores=(),dates=(),links=None,edit=()):
    if len(headers)!=len(widths) or any(len(row)!=len(headers) for row in rows):
        raise ValueError(f"Invalid row width on {name}.")
    heights=[]
    for row in rows:
        lines=max((math.ceil(_width(v)/max(4,w*0.86)) for v,w in zip(row,widths)), default=1)
        heights.append(min(405, 15*max(1,lines)))
    return dict(name=name,title=title,note=note,headers=headers,rows=rows,widths=widths,heights=heights,
                frozen=frozen,raw=raw,scores=list(scores),dates=list(dates),links=links or [],edit=list(edit))


def _address(i,j,raw=False):
    return _column(j+(1 if raw else 2))+str(i+(2 if raw else 8))


def _link(links,i,j,url,raw=False):
    if url:
        links.append([_address(i,j,raw),url])


def _build(products,topics,details,calibration,summary):
    """Assemble the workbook specification used for export and verification."""
    if not topics:
        raise ValueError("A workbook needs at least one risk category.")
    ps={r["pid"]:r for r in products}
    ts={r["类别编号"]:r for r in topics}
    grid={(r["pid"],r["topic"]):r for r in details}
    expected={(p,t) for p in ps for t in ts}
    if (len(ps)!=len(products) or len(ts)!=len(topics) or len(grid)!=len(details) or set(grid)!=expected):
        raise ValueError("Duplicate or missing product, risk topic, or product–risk pair.")
    orig=list(summary.get("product_columns") or ([k for k in products[0] if k!="pid"] if products else ()))
    if not orig or len(set(orig))!=len(orig) or "pid" in orig:
        raise ValueError("An empty sample requires the upstream product_columns in the summary.")
    if any([k for k in p if k!="pid"]!=orig for p in products):
        raise ValueError("Original product columns are inconsistent across rows.")
    def working(r): return _score(r.get("score"))
    def model(r): return _score(r.get("model_score",r.get("initial_score",r.get("score"))))
    def checked(r):
        return _score(r.get("evidence_checked_score",None if r.get("audit_status")=="disputed" else model(r)))
    def original_reason(r): return r.get("model_reason") or r.get("initial_reason") or r.get("reason") or ""
    def audit_label(r):
        v=r.get("audit_status","")
        return {"supported":"证据支持","disputed":"证据有争议","not_applicable":"不适用"}.get(v,v)
    def needs(r): return bool(r.get("needs_review",r.get("review_status") in {"待人工复核","人工暂缓"}))
    def signed(r): return r.get("review_status") in {"人工确认","人工改判"}
    def source_for_risk(r,p):
        original,working_id=r.get("risk_id"),r.get("working_risk_id")
        for rid in (original,working_id,r.get("human_risk_id")):
            if rid and rid.partition(":")[0]!=p["报告期末"]:
                raise ValueError(f"Risk item {rid} does not belong to {p['报告期末']}.")
        if working_id and working_id!=original:
            return p["本年SEC年报"]
        if original:
            return r.get("risk_source_url") or p["本年SEC年报"]
        return ""
    for r in details:
        m,w,h=model(r),working(r),_score(r.get("human_score"))
        if needs(r) and w is not None:
            raise ValueError(f"Unresolved human review has a working score on {r['pid']} / {r['topic']}.")
        if signed(r) and (h is None or h!=w or not r.get("human_reviewer") or not r.get("human_reason")):
            raise ValueError("An adjudicated row requires the reviewer, reasoning, and matching human score.")
        if not signed(r) and h is not None:
            raise ValueError("Human score present without a human decision.")
        source_for_risk(r,ps[r["pid"]])

    sheets=[]
    totals=[]; links=[]
    for label,pids in [("全部新名称",list(ps)),("仅实质差异",[p for p in ps if ps[p].get("差异等级")=="实质差异"])]:
        entire=[grid[p,t] for p in pids for t in ts]
        m,w=Counter(model(r) for r in entire),Counter(working(r) for r in entire)
        totals.append([label,len(pids),"合计","全部产品与风险的组合",*[m[i] for i in (1,-1,0,None)],
                       *[w[i] for i in (1,-1,0,None)],sum(needs(r) for r in entire),sum(signed(r) for r in entire)])
        for key,t in ts.items():
            g=[grid[p,key] for p in pids]
            m=Counter(model(r) for r in g); w=Counter(working(r) for r in g)
            row=[label,len(pids),key,t["风险类别"],*[m[i] for i in (1,-1,0,None)],*[w[i] for i in (1,-1,0,None)],
                 sum(needs(r) for r in g),sum(signed(r) for r in g)]
            totals.append(row)
    sheets.append(_sheet("风险汇总","新名称产品的风险暴露判断",
        "每项产品在每类风险下计一次。模型初判和当前工作分分别统计。未完成的人工复核保留空分。",
        ["统计范围","产品数","风险编号","风险类别","模型加剧","模型缓解","模型未见增量","模型待定",
         "工作分加剧","工作分缓解","工作分未见增量","工作分待定","待人工复核","已人工裁定"],totals,
        [18,10,12,31,12,12,18,12,15,15,20,15,16,16],frozen=4))
    arranged=sorted(products,key=lambda p: p["差异等级"]!="实质差异")
    compact=[]
    for p in arranged:
        pairs=[grid[p["pid"],k] for k in ts]
        compact.append([_typed("报告期末",p["报告期末"]),p["产品或服务名称"],p["差异等级"],
                        *[working(r) for r in pairs],sum(needs(r) for r in pairs),
                        sum(model(r)==1 for r in pairs),sum(model(r)==-1 for r in pairs),p["pid"]])
    sheets.append(_sheet("产品速览","各产品的风险暴露方向",
        "+1 加剧，−1 缓解，0 为披露中未见具体增量，空白为待定。实质差异产品排在前面，风险编号见“风险汇总”。",
        ["报告期末","产品或服务名称","差异等级",*ts,"待人工复核数","模型加剧数","模型缓解数","产品编号"],compact,
        [16,35,16]+[8]*len(ts)+[18,16,16,40],frozen=3,scores=range(3,3+len(ts)),dates=[0]))
    wide=[];links=[]; widths=[]
    for k in orig:
        if "SEC" in k: widths.append(46)
        elif "证据" in k or "说明" in k or "理由" in k: widths.append(54 if not k.endswith("段号") else 16)
        elif k in {"产品或服务名称","产品家族","上年最接近产品","本年备案编号"}: widths.append(30)
        else: widths.append(max(16,_width(k)+4))
    for n,p in enumerate(products):
        for j,k in enumerate(orig):
            if "SEC" in k: _link(links,n,j,p[k],True)
        wide.append([_typed(k,p[k]) for k in orig]+[working(grid[p["pid"],t]) for t in ts])
    risk_headers=[t+" "+ts[t]["风险类别"] for t in ts]
    sheets.append(_sheet("原表与评分","","",orig+risk_headers,wide,widths+[max(21,_width(k)+2) for k in risk_headers],
                         raw=True,scores=range(len(orig),len(orig)+len(ts)),dates=[n for n,k in enumerate(orig) if k in {"报告期末","比较基期"}],links=links))

    dhead=["报告期末","产品或服务名称","差异等级","风险编号","风险类别","模型初判","证据复查分","当前工作分","人工终分","复核状态",
           "模型初判理由","独立证据复查","独立复查理由","指定保留意见","双向机制","产品判断引文","风险条目编号","风险小标题","当年风险正文引文",
           "人工理由","复核人","送审原因","产品清单英文证据","产品证据段号","产品年报","风险年报","产品编号",
           "人工产品引文","人工风险条目编号","人工风险引文","工作分产品引文","工作分风险条目编号","工作分风险引文",
           "初判来源","全样本再评分","全样本再评理由"]
    dw=[16,35,16,12,30,13,15,15,13,18,60,22,60,55,12,60,24,45,65,50,20,55,62,16,18,18,40,60,24,65,60,24,65,32,17,62]
    def evidence_sheet(name,title,note,records):
        rr=[];links=[]
        for i,r in enumerate(records):
            p,t=ps[r["pid"]],ts[r["topic"]]
            url=source_for_risk(r,p)
            rr.append([_typed("报告期末",p["报告期末"]),p["产品或服务名称"],p["差异等级"],r["topic"],t["风险类别"],
                       model(r),checked(r),working(r),_score(r.get("human_score")),r.get("review_status"),
                       original_reason(r),audit_label(r),r.get("audit_reason"),r.get("explicit_hold"),"是" if r.get("mixed") else "否",
                       r.get("product_quote"),r.get("risk_id"),r.get("risk_heading"),r.get("risk_quote"),
                       r.get("human_reason"),r.get("human_reviewer"),r.get("review_reason"),
                       p.get("本年清单证据"),_typed("本年原文段号",p.get("本年原文段号")),
                       "Item 1 年报","Item 1A 年报" if url else None,p["pid"],r.get("human_product_quote"),r.get("human_risk_id"),
                       r.get("human_risk_quote"),r.get("working_product_quote"),r.get("working_risk_id"),r.get("working_risk_quote"),
                       r.get("initial_stage"),_score(r.get("full_pass_score")),r.get("full_pass_reason")])
            _link(links,i,24,p.get("本年SEC年报"));_link(links,i,25,url)
        return _sheet(name,title,note,dhead,rr,dw,frozen=2,scores=[5,6,7,8,34],dates=[0],links=links)
    sheets.append(evidence_sheet("逐项证据","产品与风险逐项判断",
        "模型初判、当前工作分和人工评分分别保留。正负方向按发行人承担的增量风险判定，可对读产品与风险两侧英文依据。",details))
    queue=[];links=[]
    for r in sorted(details,key=lambda r:not bool(r.get("explicit_hold"))):
        if not needs(r): continue
        p,t=ps[r["pid"]],ts[r["topic"]]
        url=source_for_risk(r,p)
        queue.append([_typed("报告期末",p["报告期末"]),p["产品或服务名称"],r["topic"],t["风险类别"],model(r),checked(r),
                      _score(r.get("human_score")),r.get("review_status"),r.get("explicit_hold"),r.get("review_reason"),
                      original_reason(r),audit_label(r),r.get("audit_reason"),r.get("product_quote") or p.get("本年清单证据"),
                      r.get("risk_id"),r.get("risk_quote"),"Item 1 年报","Item 1A 年报" if url else None,
                      p["差异等级"],r.get("human_reason"),r.get("human_reviewer"),
                      p["pid"],r["topic"],r.get("review_snapshot"),None,None,None,None,None,None,None])
        _link(links,len(queue)-1,16,p.get("本年SEC年报"));_link(links,len(queue)-1,17,url)
    sheets.append(_sheet("人工复核","待人工判断的产品与风险",
        "填写右侧浅黄色字段，把 pid 至 human_risk_quote 十列按原列名另存为 CSV 后重跑。decision 取 confirm、override 或 defer。",
        ["报告期末","产品或服务名称","风险编号","风险类别","模型初判","证据复查分","人工终分","当前状态","指定保留意见","送审原因",
         "模型初判理由","独立证据复查","独立复查理由","产品证据","风险条目编号","风险证据","产品年报","风险年报",
         "差异等级","已有人工说明","已有复核人"]+INPUT_FIELDS,queue,
        [16,35,12,30,14,16,14,20,55,50,60,22,60,65,24,65,18,18,16,48,20,40,15,72,19,18,52,22,60,24,65],
        frozen=2,scores=[4,5,6,25],dates=[0],links=links,edit=list(range(24,31))))
    samples=[]; links=[]
    sample_records=[("项目负责人指定复核",r) for r in details if r.get("explicit_hold")]+[("代表性校准样本",r) for r in calibration]
    for i,(kind,r) in enumerate(sample_records):
        p,t=ps[r["pid"]],ts[r["topic"]]
        url=source_for_risk(r,p)
        samples.append([kind,_typed("报告期末",p["报告期末"]),p["产品或服务名称"],p["差异等级"],r["topic"],t["风险类别"],
                        model(r),_score(r.get("human_score")),r.get("explicit_hold"),r.get("calibration_focus"),r.get("calibration_question"),original_reason(r),
                        r.get("product_quote"),r.get("risk_id"),r.get("risk_quote"),p.get("本年清单证据"),
                        "Item 1 年报","Item 1A 年报" if url else None,r["pid"],r.get("audit_reason")])
        _link(links,i,16,p["本年SEC年报"]);_link(links,i,17,url)
    sheets.append(_sheet("校准样本","统一口径前的模型判断样本",
        "这些初评用于讨论证据标准。正式逐项结果见“逐项证据”。",
        ["来源","报告期末","产品或服务名称","差异等级","风险编号","风险类别","模型初判","人工终分","指定保留意见","校准重点","供团队讨论的问题","模型初判理由",
         "产品判断引文","风险条目编号","风险判断引文","产品清单证据","产品年报","风险年报","产品编号","独立复查理由"],
        samples,[26,16,35,16,12,30,13,13,55,30,55,62,62,24,65,62,18,18,40,60],frozen=3,scores=[6,7],dates=[1],links=links))
    defs=[]; links=[]
    for i,(key,t) in enumerate(ts.items()):
        defs.append([key,t["风险类别"],t.get("定义"),t.get("纳入条件"),t.get("排除条件"),t.get("正文示例编号"),t.get("示例风险标题"),t.get("示例证据"),"打开年报" if t.get("SEC年报链接") else None])
        _link(links,i,8,t.get("SEC年报链接"))
    sheets.append(_sheet("分类口径","跨年风险分类口径","同一风险编号在所有报告期使用同一套定义。示例引文来自风险分类表所列年报。",
        ["风险编号","风险类别","定义","纳入条件","排除条件","示例风险编号","示例风险标题","示例英文证据","示例来源"],
        defs,[12,30,55,55,55,26,55,65,18],frozen=2,links=links))
    return sheets


def write_workbook(path, products, topics, details, calibration, summary):
    """Write a single verified XLSX, atomically replacing an earlier report."""
    out=Path(path).resolve()
    out.parent.mkdir(parents=True,exist_ok=True)
    sheets=_build(products,topics,details,calibration,summary)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        tmp=Path(tmp); raw=tmp/"raw.xlsx"; final=tmp/"checked.xlsx"
        _write_sheets(raw,sheets)
        _finish(raw,final,sheets)
        _verify(final,sheets)
        os.replace(final,out)
    return out


def _write_sheets(path,sheets):
    from openpyxl import Workbook
    from openpyxl.formatting.rule import CellIsRule
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    wb=Workbook()
    wb.remove(wb.active)
    normal=Font(name="Helvetica Neue",size=10,color="253E4C")
    heading=Font(name="Helvetica Neue",size=10,color="253E4C",bold=True)
    linkfont=Font(name="Helvetica Neue",size=10,color="185978",underline="single")
    fill=lambda color:PatternFill("solid",fgColor=color)
    for s in sheets:
        w=wb.create_sheet(s["name"]); w.sheet_view.showGridLines=False
        c,h=(1,1) if s["raw"] else (2,7)
        for j,width in enumerate(s["widths"],c):
            w.column_dimensions[_column(j)].width=width
        if not s["raw"]:
            w.column_dimensions["A"].width=2.83
            w["B2"]=s["title"]; w["B2"].font=Font(name="Helvetica Neue",size=14,bold=True,color="253E4C")
            w["B3"]=s["name"]; w["B5"]=s["note"]; w["B3"].font=normal; w["B5"].font=normal
            w.row_dimensions[2].height=24
            for j in range(c,c+len(s["headers"])):
                w.cell(2,j).border=Border(bottom=Side(style="thin",color="A8BCC8"))
        for j,txt in enumerate(s["headers"],c):
            k=w.cell(h,j,txt);k.font=heading;k.fill=fill("E9EFF1");k.alignment=Alignment(horizontal="center",vertical="center",wrap_text=True)
        w.row_dimensions[h].height=32
        for i,row in enumerate(s["rows"],h+1):
            for j,v in enumerate(row):
                k=w.cell(i,c+j,v)
                if isinstance(v,str):k.data_type="s"
                k.font=normal;k.alignment=Alignment(vertical="center",horizontal="center" if j in s["scores"] else None,wrap_text=True)
                if j in s["scores"]:k.number_format=SCORE_FMT
                if j in s["dates"]:k.number_format="yyyy-mm-dd"
                if j in s["edit"]:k.fill=fill("FFF3CE")
            w.row_dimensions[i].height=s["heights"][i-h-1]
        for ref,url in s["links"]:w[ref].font=linkfont
        if s["rows"]:
            for j in s["scores"]:
                letter=_column(c+j); area=f"{letter}{h+1}:{letter}{h+len(s['rows'])}"
                for k,color in [(1,"F2D7CA"),(-1,"D0E9E1")]:
                    w.conditional_formatting.add(area,CellIsRule(operator="equal",formula=[str(k)],fill=fill(color)))
    wb.save(path)


def _tag(x): return f"{{{MAIN}}}{x}"


def _insert(tree, element, successors):
    pos=next((n for n,e in enumerate(tree) if etree.QName(e).localname in successors),len(tree))
    tree.insert(pos,element)


def _finish(raw,final,sheets):
    with ZipFile(raw) as zin,ZipFile(final,"w",ZIP_DEFLATED) as zout:
        parts={}
        for index,s in enumerate(sheets,1):
            file=f"xl/worksheets/sheet{index}.xml"; relfile=f"xl/worksheets/_rels/sheet{index}.xml.rels"
            tree=etree.fromstring(zin.read(file))
            rels=etree.fromstring(zin.read(relfile)) if relfile in zin.namelist() else etree.Element(f"{{{PACKAGE}}}Relationships",nsmap={None:PACKAGE})
            c,h=(1,1) if s["raw"] else (2,7)
            n=len(s["rows"]); last=_column(c+len(s["headers"])-1)
            parent=tree.find(_tag("sheetViews")).find(_tag("sheetView"))
            pane=parent.find(_tag("pane"))
            if pane is None:
                pane=etree.Element(_tag("pane"));parent.insert(0,pane)
            fixed=c-1+s["frozen"];first=f"{_column(fixed+1)}{h+1}"
            pane.attrib.update({"xSplit":str(fixed),"ySplit":str(h),"topLeftCell":first,"activePane":"bottomRight","state":"frozen"})
            for old in parent.findall(_tag("selection")):parent.remove(old)
            etree.SubElement(parent,_tag("selection"),pane="bottomRight",activeCell=first,sqref=first)
            tail={"printOptions","pageMargins","pageSetup","headerFooter","rowBreaks","colBreaks","drawing","tableParts","extLst",
                  "ignoredErrors","smartTags","picture","oleObjects","controls","webPublishItems","legacyDrawing","legacyDrawingHF"}
            if s["links"]:
                links=etree.Element(_tag("hyperlinks"));ids={}
                for ref,url in s["links"]:
                    if url not in ids:
                        ids[url]="rIdSEC"+str(len(ids)+1)
                        etree.SubElement(rels,f"{{{PACKAGE}}}Relationship",Id=ids[url],Type=REL+"/hyperlink",Target=url,TargetMode="External")
                    etree.SubElement(links,_tag("hyperlink"),{"ref":ref,f"{{{REL}}}id":ids[url]})
                _insert(tree,links,tail)
                parts[relfile]=etree.tostring(rels,encoding="utf-8",xml_declaration=True)
            if s["name"]=="人工复核" and n:
                v=etree.Element(_tag("dataValidations"),count="2")
                j=s["headers"].index("decision");k=s["headers"].index("human_score")
                for pos,attrs,f1,f2 in [(j,dict(type="list"),'"confirm,override,defer"',None),
                                         (k,dict(type="whole",operator="between"),"-1","1")]:
                    col=_column(c+pos)
                    v1=etree.SubElement(v,_tag("dataValidation"),**attrs,allowBlank="1",showErrorMessage="1",sqref=f"{col}{h+1}:{col}{h+n}")
                    etree.SubElement(v1,_tag("formula1")).text=f1
                    if f2 is not None:etree.SubElement(v1,_tag("formula2")).text=f2
                _insert(tree,v,tail|{"hyperlinks"})
            filt=etree.Element(_tag("autoFilter"),ref=f"{_column(c)}{h}:{last}{h+n}")
            _insert(tree,filt,tail|{"hyperlinks","dataValidations","conditionalFormatting","mergeCells","phoneticPr","customSheetViews","dataConsolidate","sortState"})
            # Force literal storage for untrusted leading '=' source strings.
            for i,row in enumerate(s["rows"]):
                for j,value in enumerate(row):
                    if not isinstance(value,str) or not value.startswith("="):continue
                    cell=tree.find(".//"+_tag("c")+"[@r='"+_address(i,j,s["raw"])+"']")
                    if cell is None:raise ValueError("Missing literal source cell.")
                    for child in list(cell):cell.remove(child)
                    cell.set("t","inlineStr")
                    etree.SubElement(etree.SubElement(cell,_tag("is")),_tag("t")).text=value
            parts[file]=etree.tostring(tree,encoding="UTF-8",xml_declaration=True)
        for member in zin.infolist():zout.writestr(member,parts.pop(member.filename,zin.read(member.filename)))
        for name,content in parts.items():zout.writestr(name,content)


def _verify(path,sheets):
    """Reopen the saved package and compare every input, score, source URL, and row."""
    with ZipFile(path) as z:
        if z.testzip():raise ValueError("Invalid XLSX zip.")
        names=z.namelist()
        strings=[]
        if "xl/sharedStrings.xml" in names:
            strings=["".join(t.text or "" for t in si.iter(_tag("t"))) for si in etree.fromstring(z.read("xl/sharedStrings.xml"))]
        workbook=etree.fromstring(z.read("xl/workbook.xml"))
        if [x.get("name") for x in workbook.find(_tag("sheets"))]!=[s["name"] for s in sheets]:
            raise ValueError("The saved worksheets do not match the report.")
        for index,s in enumerate(sheets,1):
            part=f"xl/worksheets/sheet{index}.xml"; relpart=f"xl/worksheets/_rels/sheet{index}.xml.rels"
            tree=etree.fromstring(z.read(part));cells={}
            for cell in tree.iter(_tag("c")):
                typ=cell.get("t");v=cell.findtext(_tag("v"))
                if typ=="e" or cell.find(_tag("f")) is not None:
                    raise ValueError(f"Unexpected Excel formula or error on {s['name']} at {cell.get('r')}")
                if typ=="s":v=strings[int(v)]
                elif typ=="inlineStr":v="".join(t.text or "" for t in cell.iter(_tag("t")))
                elif typ not in {"str","b"} and v not in (None,""):v=float(v)
                cells[cell.get("r")]=v
            c,h=(1,1) if s["raw"] else (2,7)
            if [cells.get(_column(c+j)+str(h)) for j in range(len(s["headers"]))]!=s["headers"]:
                raise ValueError("Column labels were changed: "+s["name"])
            for i,row in enumerate(s["rows"]):
                for j,v in enumerate(row):
                    ref=_address(i,j,s["raw"]);have=cells.get(ref)
                    if have!=v and not (have in (None,"") and v in (None,"")):
                        raise ValueError(f"Cell differs after export: {s['name']}!{ref}.")
            refs={}
            if relpart in names:refs={e.get("Id"):e.get("Target") for e in etree.fromstring(z.read(relpart))}
            found={e.get("ref"):refs[e.get(f"{{{REL}}}id")] for e in tree.iter(_tag("hyperlink"))}
            if found!=dict(s["links"]):raise ValueError("Source hyperlink mismatch: "+s["name"])
            if tree.find(_tag("autoFilter")) is None or tree.find(".//"+_tag("pane")) is None:
                raise ValueError("Saved sheet is missing its filter or frozen header.")
