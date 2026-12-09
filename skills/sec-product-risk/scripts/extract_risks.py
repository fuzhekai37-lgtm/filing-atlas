"""Extract traceable lowest-level risk disclosures from an SEC 10-K downloader manifest."""
import csv
from dataclasses import dataclass, field
from datetime import date
import hashlib
from pathlib import Path
import re

from lxml import etree, html


BLOCK = set("p div h1 h2 h3 h4 h5 h6 td th li tr blockquote article section".split())
HEAD = re.compile(r"h([1-6])$")
START = re.compile(r"item\s*1\s*a\s*[.:—–-]?\s*risk\s*factors[.\s]*$", re.I)
END = re.compile(
    r"item\s*(?:1\s*b\s*[.:—–-]?\s*unresolved\s+staff\s+comments|"
    r"1\s*c\s*[.:—–-]?\s*cybersecurity|2\s*[.:—–-]?\s*(?:description\s+of\s+)?properties)[.\s]*$",
    re.I)
PART = re.compile(r"item\s*(1\s*[abc]|2)[.:—–-]*$", re.I)
CHROME = re.compile(
    r"(?:[-–—]?\s*\d{1,4}\s*[-–—]?|part\s+[iv]+|item\s*1[abc]|table of contents|index|"
    r"page\s+\d+(?:\s+of\s+\d+)?|[•●▪·\uf0b7]+|item\s+1b,\s+(?:2,\s*3,\s*4|1c))$", re.I)
GROUP = re.compile(r"(?:(?:summary of )?(?:our )?risk factors(?: summary)?|general risk factors|"
                   r"risks (?:related|relating|associated|specific) (?:to|with) .+)$", re.I)
INTRO = re.compile(r"^(?:you|investors) should carefully consider the (?:following )?risks?"
                   r"(?: factors)?\b[^.]*\btogether with the other information\b", re.I)


def clean(text):
    return " ".join(text.replace("\u00ad", "").split())


@dataclass
class Block:
    tag: str
    listed: bool
    runs: list
    text: str
    linked: bool


def style_values(text):
    return {k.strip().lower(): v.strip().lower().split("!important")[0].strip()
            for k, sep, v in (entry.partition(":") for entry in text.split(";")) if sep}


def blocks_from(root):
    # A paragraph may be split over spans or share a block with its bold heading.
    # Walk each text node once, retaining emphasis, list membership and TOC links.
    rules = {}
    for sheet in root.xpath("//style"):
        for selectors, text in re.findall(r"([^{}]+)\{([^{}]*)\}", sheet.text or ""):
            for selector in selectors.split(","):
                if re.fullmatch(r"(?:[\w-]+)?\.[\w-]+", selector.strip()):
                    rules.setdefault(selector.strip(), {}).update(style_values(text))
    out = []
    pending = []

    def flush(tag, listed):
        if pending:
            title = clean("".join(s for s, *_ in pending))
            if title:
                out.append(Block(tag, listed, pending.copy(), title,
                                 all(link for s, _, _, link in pending if s.strip())))
            pending.clear()

    def walk(el, bold=False, italic=False, listed=False, linked=False, block=""):
        if not isinstance(el.tag, str):
            return
        tag = el.tag.lower()
        if tag in {"script", "style", "head", "ix:hidden", "ix:header", "noscript"}:
            return
        styles = {}
        for name in el.get("class", "").split():
            styles.update(rules.get("." + name, {}))
            styles.update(rules.get(tag + "." + name, {}))
        styles.update(style_values(el.get("style", "")))
        if styles.get("display") == "none" or styles.get("visibility") == "hidden" or "hidden" in el.attrib:
            return
        if "font" in styles:
            bold = bool(re.search(r"\b(?:bold(?:er)?|[6-9]00)\b", styles["font"]))
            italic = bool(re.search(r"\b(?:italic|oblique)\b", styles["font"]))
        weight = styles.get("font-weight", "")
        if weight:
            bold = weight in {"bold", "bolder"} or (weight.isdigit() and int(weight) >= 600)
        if "font-style" in styles:
            italic = styles["font-style"] in {"italic", "oblique"}
        bold = bold or tag in {"strong", "b"}
        italic = italic or tag in {"em", "i"}
        linked = linked or (tag == "a" and el.get("href", "").startswith("#"))
        parent_listed = listed
        listed = listed or tag == "li" or styles.get("display") == "list-item"
        if styles.get("display") == "flex" and clean(el.text_content())[:1] in "•●▪·\uf0b7":
            listed = True
        old_block = block
        if tag in BLOCK:
            flush(old_block, parent_listed)
            block = tag
        if tag == "br" and (bold or italic):
            pending.append((" ", bold, italic, linked))
        elif tag == "br":
            # Some EDGAR HTML uses BR in place of a paragraph break.
            flush(block, listed)
        if el.text:
            pending.append((el.text, bold, italic, linked))
        for child in el:
            walk(child, bold, italic, listed, linked, block)
            if child.tail:
                pending.append((child.tail, bold, italic, linked))
        if tag in BLOCK:
            flush(block, listed)

    walk(root)
    flush("", False)
    return out


def boundaries(blocks):
    starts, ends = [], []
    for n, block in enumerate(blocks):
        if block.linked:
            continue
        label = block.text
        j = n
        if PART.fullmatch(label) and n + 1 < len(blocks) and not blocks[n + 1].linked:
            j += 1
            label += " " + blocks[j].text
        if START.fullmatch(label):
            starts.append(j)
        elif END.fullmatch(label):
            ends.append(n)
    candidates = {}
    for start in starts:
        end = next((n for n in ends if n > start), None)
        if end is not None and end - start > 2:
            candidates.setdefault(end, []).append(start)
    if len(candidates) != 1:
        raise ValueError("Cannot uniquely locate Item 1A and its next Item heading in the filing body.")
    end, starts = next(iter(candidates.items()))
    if len(starts) > 1 and any(
            re.match(r"item\s*1\s*[.:—–-]?\s*business\b", b.text, re.I)
            for b in blocks[starts[0] + 1:starts[-1]]):
        raise ValueError("Multiple Item 1A starts span another Item; verify the source HTML.")
    return blocks[starts[0] + 1:end]


def classify_block(block):
    text = block.text
    if CHROME.fullmatch(text) or START.fullmatch(text):
        return "skip", "", ""
    match = HEAD.fullmatch(block.tag)
    if not match and (block.listed or re.match(r"^[•●▪·\uf0b7]\s*", text)):
        return "body", "", text
    first = next(r for r in block.runs if r[0].strip())
    if match:
        level, heading, rest = int(match[1]), text, ""
    elif first[1] or first[2]:
        emphasis = 2 if first[2] else 1
        cut = next((n for n, r in enumerate(block.runs) if r[0].strip() and not r[emphasis]),
                   len(block.runs))
        heading = clean("".join(r[0] for r in block.runs[:cut]))
        rest = clean("".join(r[0] for r in block.runs[cut:]))
        level = 9 if first[2] else 8
    else:
        level, heading, rest = None, text, ""
    group = GROUP.fullmatch(heading.rstrip(".:"))
    if (not rest and len(heading) < 170 and
            ((group and not re.search(r"\b(?:may|could|will|might|can|would)\b", heading, re.I))
             or (heading.isupper() and "RISK" in heading))):
        return "group", "", ""
    if level is None:
        return "body", "", text
    if not heading or len(heading.split()) > 100:
        raise ValueError("A putative heading is empty or spans over 100 words. Verify the hierarchy.")
    return level, heading, rest


@dataclass
class Risk:
    level: int
    title: str
    paragraphs: list = field(default_factory=list)
    children: bool = False


def risks_from(path, expected_sha256=None, expected_bytes=None):
    raw = path.read_bytes()
    if expected_bytes and str(len(raw)) != str(expected_bytes):
        raise ValueError("HTML length differs from the downloader manifest. Restore the original filing.")
    if expected_sha256 and hashlib.sha256(raw).hexdigest() != expected_sha256.strip().lower():
        raise ValueError("HTML SHA-256 differs from the downloader manifest. Restore the original filing.")
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        parser = html.HTMLParser()
    else:
        parser = html.HTMLParser(encoding="utf-8")
    doc = html.fromstring(raw, parser=parser)
    blocks = boundaries(blocks_from(doc))
    sections, stack = [], []
    for block in blocks:
        # A filing may emphasize the reader's introduction just like a risk heading.
        if not sections and INTRO.match(block.text):
            continue
        level, title, body = classify_block(block)
        if level == "group":
            stack.clear()
        elif level != "skip":
            if level != "body":
                while stack and stack[-1].level >= level:
                    stack.pop()
                if stack:
                    stack[-1].children = True
                section = Risk(level, title)
                sections.append(section)
                stack.append(section)
            if stack and body:
                stack[-1].paragraphs.append(body)
    leaves = []
    for i, section in enumerate(sections):
        # Some filings format a category caption exactly like its first risk.
        caption = (i + 1 < len(sections) and not section.paragraphs and
                   re.fullmatch(r"[\w ,&-]{1,80}\b(?:risks|risk factors)[:.]?", section.title, re.I) and
                   not re.search(r"\b(?:may|could|will|might|can|would)\b", section.title, re.I))
        if not section.children and not caption:
            leaves.append(section)
    if not leaves:
        raise ValueError("Item 1A has no identifiable leaf headings with associated body text; verify manually.")
    empty = [s.title for s in leaves if not s.paragraphs]
    if empty:
        raise ValueError("Missing source body for the following leaf heading(s): "
                         + " | ".join(empty) + ". Verify their boundaries in the original HTML before classifying.")
    return [(s.title, "\n".join(s.paragraphs)) for s in leaves]


def extract_manifest(manifest_path):
    """Return chronological {id, report_date, accession, source_url, heading, body} rows.

    IDs are stable for identical filing HTML and hierarchy. A structural ambiguity
    raises ValueError with the filing identifier rather than emitting partial data.
    """
    path = Path(manifest_path).resolve()
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        required = {"report_date", "accession", "url", "local_path"}
        if not required.issubset(reader.fieldnames or ()):
            raise ValueError("Manifest must include report_date, accession, url and local_path.")
        records = sorted(reader, key=lambda r: r["report_date"])
    if not records:
        raise ValueError("Manifest contains no filings.")
    rows = []
    seen = set()
    ciks = {r.get("cik") for r in records if r.get("cik")}
    if len(ciks) > 1:
        raise ValueError("The manifest contains filings from multiple companies.")
    for record in records:
        when = record["report_date"]
        if date.fromisoformat(when).isoformat() != when or when in seen:
            raise ValueError(f"Duplicate or non-ISO report date in manifest: {when!r}")
        seen.add(when)
        accession, url = record["accession"], record["url"]
        if not accession or not url or record.get("form", "10-K") != "10-K":
            raise ValueError(f"Missing 10-K provenance for {when}.")
        source = (path.parent / record["local_path"]).resolve()
        if not source.is_relative_to(path.parent):
            raise ValueError(f"{when}, accession {accession}: local_path resolves outside the manifest directory.")
        if source.suffix.lower() not in {".htm", ".html", ".xhtml"}:
            raise ValueError(f"{when}, accession {accession}: expected a local HTML primary document: {source}")
        if not source.is_file():
            raise ValueError(f"Missing local HTML for {when}: {source}")
        try:
            risks = risks_from(source, record.get("sha256"), record.get("bytes"))
        except (ValueError, etree.ParserError) as exc:
            raise ValueError(f"{when}, accession {accession}: {exc}") from exc
        for n, (title, body) in enumerate(risks, 1):
            rows.append({"id": f"{when}:{n:03d}", "report_date": when, "accession": accession,
                         "source_url": url, "heading": title, "body": body})
    return rows
