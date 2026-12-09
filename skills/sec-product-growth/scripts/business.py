"""Load the visible Item 1 Business text from a verified sec-ten-k manifest."""
import csv
from dataclasses import dataclass
from datetime import date
import hashlib
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

from lxml import etree, html


BLOCK_TAGS = set("article section div p h1 h2 h3 h4 h5 h6 li tr td th dd dt blockquote pre caption".split())
HIDDEN_TAGS = {"head", "style", "script", "noscript", "template", "ix:hidden", "ix:header"}
PUNCT = r"[\s.:,\-–—]*"
START = re.compile(r"(?:part\s+i[.\s–—-]+)?item\s*1"+PUNCT+r"(?:description of (?:the )?)?business[.\s]*$", re.I)
END = re.compile(r"(?:part\s+i[.\s–—-]+)?item\s*(?:1\s*a"+PUNCT+r"risk factors|1\s*b"+PUNCT+r"unresolved staff comments|"
                 r"1\s*c"+PUNCT+r"cybersecurity|2"+PUNCT+r"(?:description of (?:the )?)?properties)[.\s]*$", re.I)
NUMBER = re.compile(r"(?:part\s+i[.\s–—-]+)?item\s*(?:1\s*[abc]?|2)"+PUNCT+r"$", re.I)
HEADER = re.compile(r"(?:part\s+[ivx]+|item\s*1(?:\s*[abc])?\.?|table of contents|index)[.\s]*$",re.I)
PAGE = re.compile(r"(?:(?:page\s+)?\d{1,3}(?:\s+of\s+\d+)?|[-–—]\s*\d+\s*[-–—])$",re.I)
BULLET = re.compile(r"[•●▪·\uf0b7]+$")
HIDE_RULE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse))\s*(?:!important)?\s*(?:;|$)",re.I)


@dataclass
class Block:
    text: str
    link: bool
    table: bool


def _blocks(root):
    hidden_selectors = set()
    for sheet in root.xpath("//style"):
        for selectors, rules in re.findall(r"([^{}]+)\{([^{}]*)\}",sheet.text or ""):
            if HIDE_RULE.search(rules):
                hidden_selectors.update(s.strip() for s in selectors.split(","))
    blocks, pending = [], []

    def flush(in_table):
        text = " ".join("".join(s for s,_ in pending).replace("\u00ad","").split())
        if text:
            blocks.append(Block(text, all(link for s,link in pending if s.strip()), in_table))
        pending.clear()

    def walk(node, linked=False, table=False, pre=False):
        if not isinstance(node.tag,str):
            return
        tag = node.tag.lower().rsplit("}",1)[-1]
        if tag in HIDDEN_TAGS or "hidden" in node.attrib or HIDE_RULE.search(node.get("style","")):
            return
        classes = node.get("class","").split()
        if (tag in hidden_selectors or any("."+c in hidden_selectors or tag+"."+c in hidden_selectors for c in classes)
                or (node.get("id") and "#"+node.get("id") in hidden_selectors)):
            return
        linked = linked or (tag=="a" and bool(node.get("href","").strip()))
        if tag in BLOCK_TAGS or tag=="br":
            flush(table)
        table = table or tag=="table"
        pre = pre or tag=="pre"

        def collect(text):
            if not text:
                return
            if pre:
                for n,line in enumerate(text.splitlines(keepends=True)):
                    pending.append((line,linked))
                    if line.endswith(("\n","\r")):
                        flush(table)
            else:
                pending.append((text,linked))

        collect(node.text)
        for child in node:
            walk(child,linked,table,pre)
            collect(child.tail)
        if tag in BLOCK_TAGS:
            flush(table)

    walk(root)
    flush(False)
    return blocks


def _section(blocks):
    starts,ends=[],[]
    for i,b in enumerate(blocks):
        if b.link:
            continue
        j=i
        label=b.text
        if NUMBER.fullmatch(label) and i+1<len(blocks) and not blocks[i+1].link:
            j=i+1
            label+=" "+blocks[j].text
        if START.fullmatch(label):
            starts.append(j)
        elif END.fullmatch(label):
            ends.append(i)
    candidates=[]
    for start in starts:
        stop=next((end for end in ends if end>start),None)
        if stop is None:
            continue
        paragraphs=[]
        for i in range(start+1,stop):
            b=blocks[i]
            s=b.text
            unexpected = re.match(r"^(?:part\s+i[.\s–—-]+)?item\s*(?:1\s*[abc]|2)\b",s,re.I)
            if unexpected and not b.link and i < stop-2:
                raise ValueError(f"Unresolved intervening Item heading or reference {s[:120]!r}; "
                                 "verify the end of Item 1.")
            if HEADER.fullmatch(s) or BULLET.fullmatch(s):
                continue
            # Plain numeric table cells are substantive. Remove page numbers only
            # when their own label or adjacent page header identifies their role.
            if PAGE.fullmatch(s) and ("page" in s.lower() or (not s.isdigit() and not b.table)
                    or HEADER.fullmatch(blocks[i-1].text) or HEADER.fullmatch(blocks[i+1].text)):
                continue
            paragraphs.append(s)
        if any(re.search(r"\w[^\W\d_]*\s+[^\W\d_]",p) and not END.fullmatch(p) for p in paragraphs):
            candidates.append(paragraphs)
    if len(candidates)!=1:
        raise ValueError(f"Found {len(candidates)} plausible Item 1 Business sections; "
                         "verify the body heading and its next Item against the original filing.")
    return candidates[0]


def _verified_source(row, folder):
    if row["form"].strip()!="10-K":
        raise ValueError("Expected an original Form 10-K.")
    cik=row["cik"].strip()
    accession=row["accession"].strip()
    if not re.fullmatch(r"[0-9]{1,10}",cik) or not int(cik) or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}",accession):
        raise ValueError("Invalid issuer CIK or filing accession.")
    u=urlsplit(row["url"])
    prefix=f"/Archives/edgar/data/{int(cik)}/{accession.replace('-','')}/"
    if (u.scheme!="https" or u.hostname not in {"www.sec.gov","sec.gov"} or u.username is not None
            or u.port not in {None,443} or u.fragment or u.query or not u.path.startswith(prefix)):
        raise ValueError("Original SEC URL does not match the issuer and accession.")
    document=unquote(u.path[len(prefix):])
    if (not document or any(part in {".","..",""} for part in document.split("/")) or "\\" in document
            or (row.get("primary_document") and document!=row["primary_document"])):
        raise ValueError("Invalid primary document in original SEC URL.")
    source=(folder/row["local_path"]).resolve()
    if (not source.is_relative_to(folder) or source.suffix.lower() not in {".htm",".html",".xhtml"}
            or not source.is_file()):
        raise ValueError("Expected a local primary HTML file inside the manifest folder.")
    raw=source.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=row["sha256"].lower().strip():
        raise ValueError("Source HTML failed manifest SHA-256 verification.")
    if row.get("bytes") and str(len(raw))!=row["bytes"]:
        raise ValueError("Source size differs from the download manifest.")
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        parser=html.HTMLParser(no_network=True)
    else:
        parser=html.HTMLParser(encoding="utf-8",no_network=True)
    root=html.fromstring(raw,parser=parser)
    return cik.zfill(10), _section(_blocks(root))


def load_filings(manifest_path):
    """Return chronological dicts with company, cik, report_date, accession, source_url, paragraphs."""
    file=Path(manifest_path).resolve()
    fields={"company","cik","form","report_date","accession","url","local_path","sha256"}
    with file.open(encoding="utf-8-sig",newline="") as stream:
        reader=csv.DictReader(stream)
        missing=fields.difference(reader.fieldnames or [])
        if missing:
            raise ValueError(f"Download manifest is missing {', '.join(sorted(missing))}.")
        records=list(reader)
    if not records:
        raise ValueError("Download manifest contains no filings.")
    years,accessions,issuers=set(),set(),set()
    filings=[]
    for r in sorted(records,key=lambda row: row["report_date"] or ""):
        when=r["report_date"]
        accession=r["accession"]
        try:
            if None in r or None in r.values() or not r["company"].strip():
                raise ValueError("Incomplete manifest row.")
            if date.fromisoformat(when).isoformat()!=when or when in years or accession in accessions:
                raise ValueError("Duplicate or invalid report date or accession.")
            cik,paragraphs=_verified_source(r,file.parent)
        except (ValueError,OSError,etree.ParserError) as exc:
            raise ValueError(f"{when}, {accession}: {exc}") from exc
        years.add(when)
        accessions.add(accession)
        issuers.add(cik)
        if len(issuers)>1:
            raise ValueError("Use a single-issuer download manifest.")
        filings.append(dict(company=r["company"],cik=cik,report_date=when,accession=accession,
                            source_url=r["url"],paragraphs=paragraphs))
    return filings
