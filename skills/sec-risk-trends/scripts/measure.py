"""Measure the share of each period's risk-disclosure body dedicated to each category."""
import argparse
from collections import defaultdict
import csv
from dataclasses import dataclass
from datetime import date
import json
import math
import os
from pathlib import Path
import re
import tempfile
import unicodedata


REVIEW = "REVIEW"
WORD = re.compile(r"[\w]+(?:[’'-][\w]+)*")
ADJACENT_FIELDS = (
    "rank", "previous_report_date", "report_date", "category_id", "category_name_zh",
    "previous_words", "words", "previous_total_words", "total_words", "previous_share_pct",
    "share_pct", "yoy_change_pp", "abs_change_pp", "sensitivity_previous_share_pct",
    "sensitivity_share_pct", "sensitivity_yoy_change_pp",
)


@dataclass
class Counts:
    items: int = 0
    words: int = 0
    flagged_items: int = 0
    flagged_words: int = 0


def load_inputs(items_path, taxonomy_path):
    taxonomy = json.loads(Path(taxonomy_path).read_text(encoding="utf-8-sig"))
    if not isinstance(taxonomy, dict) or not isinstance(taxonomy.get("categories"), list):
        raise ValueError("Taxonomy must contain a list named categories.")
    categories = {}
    names = set()
    for c in taxonomy["categories"]:
        if not isinstance(c, dict) or not all(isinstance(c.get(k), str) for k in ("id", "name_zh")):
            raise ValueError("Each taxonomy category must have a text ID and Chinese name.")
        key, name = c["id"].strip(), c["name_zh"].strip()
        if not key or not name or key == REVIEW or name == "待复核" or key in categories or name in names:
            raise ValueError(f"Duplicate, reserved or blank taxonomy ID/name: {key!r}, {name!r}")
        categories[key] = name
        names.add(name)
    if not categories:
        raise ValueError("The taxonomy has no categories.")
    categories[REVIEW] = "待复核"
    counts = defaultdict(lambda: defaultdict(Counts))
    seen, issuers, period_acc, acc_period = set(), set(), {}, {}
    sequences = defaultdict(set)
    required = {"id", "report_date", "category_id", "body_word_count", "review_reason_zh"}
    with Path(items_path).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        missing = required.difference(reader.fieldnames or ())
        if missing or len(reader.fieldnames) != len(set(reader.fieldnames)):
            raise ValueError(f"Missing or duplicate columns in item CSV. Missing: {sorted(missing)}")
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"Incomplete or malformed item record ending at CSV line {reader.line_num}.")
            ident, period, key = row["id"].strip(), row["report_date"].strip(), row["category_id"].strip()
            if ident in seen or not re.fullmatch(re.escape(period) + r":[0-9]{3,}", ident):
                raise ValueError(f"Duplicate or inconsistent upstream item ID: {ident!r}")
            seen.add(ident)
            sequence = int(ident.split(":")[-1])
            if sequence < 1 or ident != f"{period}:{sequence:03d}":
                raise ValueError(f"Noncanonical upstream item ID: {ident!r}")
            sequences[period].add(sequence)
            if date.fromisoformat(period).isoformat() != period:
                raise ValueError(f"Non-ISO report date on {ident}.")
            if key not in categories:
                raise ValueError(f"Unknown category {key!r} on {ident}.")
            if row.get("category_name_zh") and key != REVIEW and row["category_name_zh"] != categories[key]:
                raise ValueError(f"Category name and taxonomy disagree for {ident}.")
            raw = row["body_word_count"].strip()
            if not re.fullmatch(r"[0-9]+", raw):
                raise ValueError(f"Expected a nonnegative integer body_word_count on {ident}.")
            words = int(raw)
            if "body" in row and len(WORD.findall(row["body"])) != words:
                raise ValueError(f"body_word_count differs from upstream word-count rules on {ident}.")
            accession = row.get("accession")
            if accession:
                if period_acc.setdefault(period, accession) != accession or acc_period.setdefault(accession, period) != period:
                    raise ValueError(f"Inconsistent period and SEC accession on {ident}.")
            sec = re.search(r"/Archives/edgar/data/(\d+)/", row.get("source_url") or "", re.I)
            if sec:
                issuers.add(int(sec[1]))
            count = counts[period][key]
            count.items += 1
            count.words += words
            if key != REVIEW and row["review_reason_zh"].strip():
                count.flagged_items += 1
                count.flagged_words += words
    if len(issuers) > 1 or not seen:
        raise ValueError("Input must contain at least one risk item and refer to one issuer.")
    for period, numbers in sequences.items():
        if numbers != set(range(1, len(numbers)+1)):
            raise ValueError(f"Incomplete item ID sequence in {period}; use the full upstream result.")
    return categories, counts


def annual_interval(before, after):
    """One calendar anniversary, allowing seven days for 52/53-week fiscal calendars."""
    try:
        anniversary = before.replace(year=before.year + 1)
    except ValueError:
        anniversary = before.replace(year=before.year + 1, day=28)
    return abs((after - anniversary).days) <= 7


def calculate(categories, counts):
    dates = sorted(counts)
    annual, periods, adjacent, previous = [], [], [], {}
    by_cat = defaultdict(list)
    for i, label in enumerate(dates):
        rows = counts[label]
        total = sum(x.words for x in rows.values())
        if total == 0:
            raise ValueError(f"Total body words are zero for {label}; shares are undefined.")
        total_items = sum(x.items for x in rows.values())
        flagged_w = sum(x.flagged_words for x in rows.values())
        flagged_i = sum(x.flagged_items for x in rows.values())
        unresolved = rows.get(REVIEW, Counts())
        prev = dates[i - 1] if i else ""
        when = date.fromisoformat(label)
        prior = date.fromisoformat(prev) if prev else None
        consecutive = annual_interval(prior, when) if prior else None
        periods.append(dict(
            report_date=label, previous_report_date=prev, gap_days=(when-prior).days if prior else None,
            is_annual_interval=consecutive, total_words=total, total_items=total_items,
            review_items=unresolved.items, review_words=unresolved.words, review_share_pct=100*unresolved.words/total,
            assigned_flagged_items=flagged_i, assigned_flagged_words=flagged_w, assigned_flagged_share_pct=100*flagged_w/total,
            sensitivity_review_items=unresolved.items+flagged_i, sensitivity_review_words=unresolved.words+flagged_w,
            sensitivity_review_share_pct=100*(unresolved.words+flagged_w)/total,
        ))
        for key, name in categories.items():
            c = rows.get(key, Counts())
            w = c.words - c.flagged_words + (flagged_w if key == REVIEW else 0)
            n = c.items - c.flagged_items + (flagged_i if key == REVIEW else 0)
            pct, alt = 100*c.words/total, 100*w/total
            old = previous.get(key)
            diff = pct - old["share_pct"] if consecutive else None
            alt_diff = alt - old["sensitivity_share_pct"] if consecutive else None
            row = dict(report_date=label, previous_report_date=prev, is_annual_interval=consecutive,
                       category_id=key, category_name_zh=name, items=c.items, words=c.words,
                       assigned_flagged_items=c.flagged_items, assigned_flagged_words=c.flagged_words,
                       total_words=total, share_pct=pct, yoy_change_pp=diff, sensitivity_items=n,
                       sensitivity_words=w, sensitivity_share_pct=alt, sensitivity_yoy_change_pp=alt_diff)
            annual.append(row)
            by_cat[key].append(row)
            if consecutive:
                adjacent.append(dict(previous_report_date=prev, report_date=label, category_id=key,
                                     category_name_zh=name, previous_words=old["words"], words=c.words,
                                     previous_total_words=old["total_words"], total_words=total,
                                     previous_share_pct=old["share_pct"], share_pct=pct,
                                     yoy_change_pp=diff, abs_change_pp=abs(diff),
                                     sensitivity_previous_share_pct=old["sensitivity_share_pct"],
                                     sensitivity_share_pct=alt, sensitivity_yoy_change_pp=alt_diff))
            previous[key] = row
        if sum(annual[-j-1]["sensitivity_words"] for j in range(len(categories))) != total:
            raise ArithmeticError(f"Review stress scenario changed the denominator in {label}.")
    summary = []
    for key, series in by_cat.items():
        a,b = series[0],series[-1]
        row = dict(category_id=key, category_name_zh=categories[key], start_report_date=dates[0],
                   end_report_date=dates[-1], observed_periods=len(dates), total_words=sum(x["words"] for x in series),
                   total_items=sum(x["items"] for x in series),
                   assigned_flagged_items=sum(x["assigned_flagged_items"] for x in series),
                   assigned_flagged_words=sum(x["assigned_flagged_words"] for x in series))
        for prefix in ("", "sensitivity_"):
            value = prefix+"share_pct"
            row.update({prefix+"start_share_pct":a[value], prefix+"end_share_pct":b[value],
                        prefix+"change_pp":b[value]-a[value], prefix+"mean_share_pct":sum(x[value] for x in series)/len(dates)})
        summary.append(row)
    adjacent.sort(key=lambda a: (-a["abs_change_pp"], a["report_date"], a["category_id"]))
    for rank, jump in enumerate(adjacent, 1):
        jump["rank"] = rank
    return {"annual_category": annual, "periods": periods, "category_summary": summary, "adjacent_changes": adjacent}


def write_csv(path, rows, fields):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        w = csv.DictWriter(stream, fieldnames=fields)
        w.writeheader()
        for row in rows:
            w.writerow({k: format(v, ".10f").rstrip("0").rstrip(".") if isinstance(v, float) else v
                        for k,v in row.items()})


def cjk_font(explicit):
    from matplotlib import font_manager
    from matplotlib.ft2font import FT2Font
    from matplotlib.font_manager import FontProperties
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise ValueError(f"Font file not found: {path}")
        candidates = [str(path)]
    else:
        candidates = []
        for family in ("Microsoft YaHei", "Noto Sans CJK SC", "Noto Sans SC", "PingFang SC",
                       "Source Han Sans SC", "WenQuanYi Micro Hei", "SimHei"):
            try:
                candidates.append(font_manager.findfont(FontProperties(family=family), fallback_to_default=False))
            except ValueError:
                continue
    for filename in candidates:
        if all(FT2Font(filename).get_char_index(ord(char)) for char in "年度风险披露"):
            return FontProperties(fname=filename)
    if explicit:
        raise ValueError(f"The selected font cannot render the Chinese chart labels: {explicit}")
    return None


def display_width(text):
    return sum(2 if unicodedata.east_asian_width(c) in {"W","F"} else 1 for c in text)


def wrap_label(text, max_width=48):
    lines, part, width = [], "", 0
    for c in text:
        chars = display_width(c)
        if width+chars>max_width and part:
            lines.append(part)
            part, width = "", 0
        part += c
        width += chars
    lines.append(part)
    return "\n".join(lines)


def heatmap(tables, output, title="年度风险披露占比", font_path=None):
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib import pyplot as plt
    from matplotlib.colors import LinearSegmentedColormap, Normalize
    import numpy as np
    font = cjk_font(font_path)
    dates = [r["report_date"] for r in tables["periods"]]
    summary = sorted(tables["category_summary"], key=lambda r:(r["category_id"]==REVIEW,-r["mean_share_pct"],r["category_id"]))
    cat = [r["category_id"] for r in summary]
    if font:
        labels = [wrap_label(r["category_name_zh"] if r["category_id"]!=REVIEW else "待复核（REVIEW）") for r in summary]
        legend_title = "披露占比（%）"
        footer = "每格为该类风险正文词数占本期已提取风险正文总词数的百分比，含待复核条目。数据来自 Form 10-K Item 1A。"
    else:
        # Matplotlib includes a Latin font. The accompanying CSV maps IDs to full Chinese names.
        labels = cat
        if not title.isascii():
            title = "Annual risk disclosure by category"
        legend_title = "Share (%)"
        footer = "Share of Item 1A risk text by word count, including review items. See category_summary.csv for category names."
    source = {(r["category_id"],r["report_date"]): r["share_pct"] for r in tables["annual_category"]}
    values = np.array([[source[key,d] for d in dates] for key in cat])
    ceiling = min(100,max(5,math.ceil(np.max(values)/5)*5))
    palette = LinearSegmentedColormap.from_list("disclosure",["#f2f7f6","#cce6df","#94cbbc","#55a99c","#287e7f","#14555f"])
    norm = Normalize(0,ceiling)
    n,m = values.shape
    margin = 0.48
    west = max(2.5,0.077*max(display_width(x) for lab in labels for x in lab.splitlines())+0.35)
    gridw = max(5.9,0.89*m)
    rowh = 0.40+0.17*(max(len(l.splitlines()) for l in labels)-1)
    gridh = n*rowh
    lower, upper = 1.20, 1.52
    width,height = margin+west+gridw+margin, lower+gridh+upper
    fig = plt.figure(figsize=(width,height),facecolor="white")
    try:
        ax = fig.add_axes([(margin+west)/width,lower/height,gridw/width,gridh/height])
        ax.imshow(values,cmap=palette,norm=norm,aspect="auto",interpolation="nearest")
        common=dict(fontproperties=font, color="#183943")
        fig.text(margin/width,1-0.28/height,title,va="top",fontsize=24,**common)
        years=[d[:4] for d in dates]
        year_labels=years if len(set(years))==len(years) else [d[:4]+"\n"+d[5:] for d in dates]
        if font:
            period_unit="列标为报告期末年份" if year_labels==years else "列标为报告期末日期"
            subtitle=period_unit+"  ·  类别按各期平均占比排列"
        else:
            period_unit="Fiscal year end" if year_labels==years else "Period end date"
            subtitle=period_unit+"  |  Categories ordered by average share"
        fig.text(margin/width,1-0.87/height,subtitle,
                 va="center",fontsize=10.5,fontproperties=font,color="#506574")
        ax.set_xticks(range(m),year_labels,fontproperties=font,fontsize=10,color="#25474a")
        ax.xaxis.tick_top()
        ax.set_yticks(range(n),labels,fontproperties=font,fontsize=10.7,color="#183943")
        ax.tick_params(axis="both",length=0,pad=8)
        for spine in ax.spines.values():
            spine.set_visible(False)
        for i,row in enumerate(values):
            for j,val in enumerate(row):
                rgb=palette(norm(val))[:3]
                lum=sum(w*(c/12.92 if c<=0.04045 else ((c+0.055)/1.055)**2.4)
                        for w,c in zip((0.2126,0.7152,0.0722),rgb))
                ax.text(j,i,f"{val:.1f}",ha="center",va="center",fontsize=10.3,
                        color="#ffffff" if lum<0.20 else "#112e37",fontproperties=font)
        ax.set_xticks(np.arange(-0.5,m,1),minor=True)
        ax.set_yticks(np.arange(-0.5,n,1),minor=True)
        ax.grid(which="minor",color="white",linewidth=1.5)
        ax.tick_params(which="minor",bottom=False,left=False)
        ax.axhline(n-1.5,color="white",linewidth=3.5)
        legendw=min(2.7,gridw/2)
        x0=margin+west
        fig.text(x0/width,0.72/height,legend_title,va="center",fontsize=9.8,**common)
        cax=fig.add_axes([(x0+1.16)/width,0.66/height,legendw/width,0.12/height])
        cb=fig.colorbar(ax.images[0],cax=cax,orientation="horizontal",ticks=np.linspace(0,ceiling,6))
        cb.outline.set_visible(False)
        cb.ax.tick_params(labelsize=8,length=0,pad=3,colors="#506574")
        fig.text(margin/width,0.18/height,footer,
                 va="bottom",fontsize=9,fontproperties=font,color="#506574")
        output=Path(output)
        output.parent.mkdir(parents=True,exist_ok=True)
        with tempfile.NamedTemporaryFile(suffix=".png",dir=output.parent,delete=False) as tmp:
            name=tmp.name
        try:
            fig.savefig(name,dpi=210,facecolor="white",metadata={"Title":title})
            os.replace(name,output)
        finally:
            Path(name).unlink(missing_ok=True)
    finally:
        plt.close(fig)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("items",type=Path,help="risk_items.csv from sec-risk-classify")
    parser.add_argument("taxonomy",type=Path,help="risk_taxonomy.json from the same run")
    parser.add_argument("--out",type=Path,required=True,help="Output directory for four machine-readable CSVs")
    parser.add_argument("--heatmap",type=Path,help="Optional path for the annotated PNG")
    parser.add_argument("--title",default="年度风险披露占比",help="Heatmap title")
    parser.add_argument("--font",help="Chinese font file; automatically detected if omitted")
    args=parser.parse_args()
    try:
        tables=calculate(*load_inputs(args.items,args.taxonomy))
        args.out.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=args.out) as stage:
            for key,rows in tables.items():
                fields=ADJACENT_FIELDS if key=="adjacent_changes" else rows[0].keys()
                write_csv(Path(stage)/(key+".csv"),rows,fields)
            if args.heatmap:
                heatmap(tables,args.heatmap,args.title,args.font)
            for csv_file in Path(stage).glob("*.csv"):
                os.replace(csv_file,args.out/csv_file.name)
    except (OSError,ValueError,KeyError,TypeError) as error:
        parser.exit(1,f"Measurement failed: {error}\n")
    print(f"{len(tables['periods'])} periods, {len(tables['category_summary'])} categories including REVIEW; {args.out}")


if __name__ == "__main__":
    main()
