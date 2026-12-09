"""Render shareable single-stock research results with an offline wealth chart."""
import argparse
import base64
import csv
from datetime import date
from html import escape
import io
import json
from pathlib import Path
from tempfile import NamedTemporaryFile


def read_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def number(value, digits=3):
    return "—" if value is None or value == "" else f"{float(value):.{digits}f}"


def pct(value):
    return "—" if value is None or value == "" else f"{float(value):.1%}"


def table(headers, rows):
    def cell(s, tag):
        return f"<{tag}>{escape(str(s))}</{tag}>"
    head = "".join(cell(h, "th") for h in headers)
    body = "".join("<tr>"+"".join(cell(v, "td") for v in row)+"</tr>" for row in rows)
    return f"<div class='scroll'><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"


def wealth_figure(rows, holdout):
    if not rows:
        return ""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import MaxNLocator
    dates = [date.fromisoformat(r["date"]) for r in rows]
    fig, ax = plt.subplots(figsize=(9.6, 3.2), dpi=125, layout="constrained")
    for col, name, color in (("net_nav","Signal after costs","#006d77"),("buyhold_net_nav","Stock buy-and-hold after costs","#9c5424"),
                             ("market_nav","Broad US market","#61738b"),("cash_nav","Cash (RF)","#999999")):
        ax.plot(dates, [float(r[col]) for r in rows], label=name, color=color, linewidth=1.7)
    cutoff = date.fromisoformat(holdout)
    if dates[0]<cutoff<dates[-1]:
        ax.axvline(cutoff, color="#555", linestyle=":", linewidth=1, label="Calendar holdout begins")
    ax.set_ylabel("Wealth per $1 of initial capital")
    ax.yaxis.set_major_locator(MaxNLocator(nbins=5))
    ax.grid(axis="y", alpha=.22)
    ax.spines[["top", "right"]].set_visible(False)
    ax.legend(loc="best", fontsize=8, frameon=False)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight")
    plt.close(fig)
    payload = base64.b64encode(buf.getvalue()).decode("ascii")
    return f'<img src="data:image/png;base64,{payload}" alt="从同一交易日起，策略扣费净值、买持净值、市场和现金的走势">'


def factor_menu(names):
    formulas = (
        "实质新增数 ÷ 上年披露产品数", "（本年产品数 − 上年产品数）÷ 上年产品数",
        "实质新增数 ÷ 本年新名称数", "1 − 各风险类别披露份额的平方和",
        "−½ × 各类风险披露份额同比变动的绝对值之和", "−ln（本年风险正文词数 ÷ 上年词数）",
        "有明确 AI 功能的产品数 ÷ 当年产品数", "语义主口径 AI 产品占比较上年的变化",
        "（获确认的缓释对数 − 增险对数）÷ 有效新品风险配对数",
        "F01 ×（1 − 实质新品有效风险配对中的增险比例）",
    )
    ref = Path(__file__).resolve().parent.parent/"references/factors.md"
    records=[]
    for line in ref.read_text(encoding="utf-8").splitlines():
        if line.startswith("| F"):
            fid, _, mechanism, _ = line.strip("| ").split(" | ")
            records.append((fid, names[fid], formulas[int(fid[1:])-1], mechanism))
    return table(["代号","备选因子","计算口径","待检验的经济机制"],records)


def evidence_text(factor, item):
    if factor=="F01":
        return f"实质新增 {item.get('substantial')} 项，上年产品 {item.get('previous_products')} 项"
    if factor=="F02":
        return f"本年产品 {item.get('products')} 项，上年 {item.get('previous_products')} 项"
    if factor=="F03":
        return f"实质新增 {item.get('substantial')} 项，新名称 {item.get('new_names')} 项"
    if factor in ("F04","F05"):
        def counts(field):
            return "、".join(f"{k} {v}" for k,v in (item.get(field) or {}).items() if k!="REVIEW")
        text="当期各类别正文词数为 " + counts("category_word_counts")
        if factor=="F05":
            text+="；上期对应词数为 " + counts("previous_category_word_counts")
        return text
    if factor=="F06":
        return f"风险正文 {item.get('total_words')} 词，上期 {item.get('previous_total_words')} 词"
    if factor=="F07":
        return f"严格口径 AI 产品 {item.get('strict_ai')} 项，披露产品 {item.get('products')} 项"
    if factor=="F08":
        return (f"本年 AI 产品 {item.get('main_ai')}/{item.get('products')} 项，上年 "
                f"{item.get('previous_main_ai')}/{item.get('previous_products')} 项")
    pairs=f"有效工作分 {item.get('known')}/{item.get('possible')} 对，增险 {item.get('increase')} 对，缓释 {item.get('decrease')} 对"
    if factor=="F10":
        return f"实质新品 {item.get('substantial')} 项，上年产品 {item.get('previous_products')} 项；实质组{pairs}"
    return pairs


def render(results, signals_path):
    plan = read_json(results/"plan.json")
    provenance = read_json(results/"inputs.json")
    primary, hold = [read_json(results/folder/"metrics.json") for folder in ("primary","holdout")]
    reg = read_json(results/"primary/regression.json")
    hold_reg = read_json(results/"holdout/regression.json")
    annual = read_rows(results/"primary/annual.csv")
    decisions = read_rows(results/"primary/decisions.csv")
    all_signals = read_rows(signals_path)
    names = {r["factor_id"]: r["factor_name"] for r in all_signals}
    if plan.get("as_of"):
        all_signals=[r for r in all_signals if r["available_date"]<=plan["as_of"]]
    decision_map={r["accession"]:r for r in decisions}
    selected = [r for r in all_signals if r["factor_id"]==plan["primary_factor"] and r["accession"] in decision_map]
    if not selected:
        raise ValueError("Missing primary signal in supplied table.")
    from hashlib import sha256
    if sha256(signals_path.read_bytes()).hexdigest()!=provenance["signals_sha256"]:
        raise ValueError("This signal file does not match the backtest.")
    title = f'{plan["symbol"]} 年报因子与回测'
    factor_name = selected[0]["factor_name"]
    measure = []
    for window, result in (("可交易全期",primary),("时间留出期",hold)):
        for key, label in (("net","策略，扣费"),("gross","策略，毛收益"),("buyhold_net","个股买入持有，扣费"),("market","宽基市场"),("cash","现金")):
            stats = result.get("portfolio",{}).get(key,{})
            measure.append((window,label,result.get("start_close") or "—",result.get("end_close") or "—",pct(stats.get("total_return")),
                            pct(stats.get("cagr")),pct(stats.get("annual_vol")),pct(stats.get("max_drawdown")),number(stats.get("sharpe"),2)))
    model_rows=[]
    for window, result in (("全期年度观测",reg),("时间留出期",hold_reg)):
        for model, display in (("capm","CAPM"),("capm_plus_signal","CAPM + 年报因子")):
            fit = result[model]
            for param, label in (("alpha","截距 α"),("beta_market","市场 β"),("beta_signal","因子 β")):
                if model=="capm" and param=="beta_signal":
                    continue
                coef = fit["coefficients"].get(param,{})
                ci = coef.get("ci95")
                model_rows.append((window,display,result["n"],label,number(coef.get("estimate")),number(coef.get("p_two_sided")),
                                  "—" if ci is None else f"{ci[0]:.3f} 至 {ci[1]:.3f}",number(fit["r_squared"])))
    status_text={"eligible":"可形成仓位","missing_signal_cash":"信号缺失","warmup_cash":"历史不足","no_following_session":"尚无成交日",
                 "pre_market_window":"行情前","superseded":"已有更新备案"}
    events=[]
    for row in selected:
        e=decision_map[row["accession"]]
        events.append((row["period_end"],row["filing_date"],row["available_date"],number(row["value"],4),number(e["historical_median"],4),
                       e["execution_date"] or "—",status_text.get(e["status"],e["status"]),
                       ("股票" if e["target_weight"]=="1" else "现金") if e["status"] in ("eligible","missing_signal_cash","warmup_cash") else "—"))
    sensitivity=[]
    for cost in plan["sensitivity_cost_bps"]:
        folder = "holdout" if cost==plan["primary_one_way_cost_bps"] else f"cost_{cost:g}bps"
        result=read_json(results/folder/"metrics.json")
        row=result.get("portfolio",{}).get("net",{})
        sensitivity.append((f"{cost:g} bps",pct(row.get("total_return")),pct(row.get("cagr")),pct(row.get("max_drawdown"))))
    bet = reg["capm_plus_signal"]["coefficients"].get("beta_signal",{})
    pvalue = bet.get("p_two_sided")
    if pvalue is None:
        interpretation = "完整观测的数量或设计矩阵不足以支持此系数的常规显著性检验。"
    else:
        conclusion = "达到预设的双侧 5% 显著性水平" if pvalue<.05 else "未达到双侧 5% 显著性水平"
        interpretation = (f"在同等市场超额收益下，因子提高 0.01 单位，对应随后年度个股超额收益估计改变 "
                          f"{bet['estimate']:+.2f} 个百分点（p = {pvalue:.3f}），{conclusion}。")
    values = {(r["period_end"],r["factor_id"]):r["value"] for r in all_signals}
    ids=sorted(names)
    sig_panel=table(["报告期末",*ids], [[end, *[number(values.get((end,f)),4) for f in ids]]
                                     for end in sorted({r["period_end"] for r in all_signals})])
    strategy_comment=""
    if primary.get("portfolio") and hold.get("portfolio"):
        differences = [m["portfolio"]["net"]["total_return"] - m["portfolio"]["buyhold_net"]["total_return"]
                       for m in (primary,hold)]
        strategy_comment=(f"<p>策略相对同成本买入持有的累计收益差，全期为 {differences[0]*100:+.2f} 个百分点，"
                          f"留出期为 {differences[1]*100:+.2f} 个百分点。留出期最大回撤分别为 "
                          f"{pct(hold['portfolio']['net']['max_drawdown'])}（策略）和 {pct(hold['portfolio']['buyhold_net']['max_drawdown'])}（买持）。</p>")
    alpha = reg["capm_plus_signal"]["coefficients"].get("alpha",{})
    alpha_comment = "" if alpha.get("estimate") is None else (
        f"增强回归的截距估计为每个年度区间 {pct(alpha['estimate'])}（p = {number(alpha.get('p_two_sided'))}）。")
    example=""
    previous_weight=None
    for s in selected:
        e=decision_map[s["accession"]]
        if e["status"]=="eligible":
            w=e["target_weight"]
            if w!=previous_weight:
                evidence=escape(evidence_text(plan["primary_factor"],json.loads(s["inputs_json"])))
                action="持股" if w=="1" else "持现金"
                example=(f"<p>例如，{s['period_end']} 年报于 {s['filing_date']} 公开。{evidence}。"
                         f"信号值为 {number(s['value'],4)}，此前可得信号的中位数为 {number(e['historical_median'],4)}，"
                         f"据此在 {e['execution_date']} 收盘选择{action}。</p>")
            previous_weight=w
    reconstructed = any("reconstruction" in v for v in provenance["vintage_status"])
    vintage_note=("本次信号使用事后整理的历史披露。部分上游分类和产品核查使用了跨年材料；历史信号在当时能否原样产生仍待逐期档案验证。"
                  if reconstructed else "本次使用带有可用日期的归档输入。日期声明与历史生产过程的真实性需要独立证据。")
    lines = [
        f"<h1>{escape(title)}</h1><p>{escape(plan['company'])} · {escape(plan['primary_factor'])} {escape(factor_name)} · 行情截至 {primary['market_last']}</p>",
        "<h2>研究假设与时点</h2>", f"<p>{escape(plan['hypothesis'])} {escape(vintage_note)}</p>",
        f"<p>披露可用后的下一交易日收盘成交。因子严格高于此前已知值的中位数时持股，否则持现金。"
        f"至少需要 {plan['min_history']} 个历史值。单边成本 {plan['primary_one_way_cost_bps']:g} 个基点，含期末平仓。"
        f"预设时间留出起点为 {plan['test_start']}；各窗口从其首个合格调仓日开始比较。</p>",
        "<h2>交易结果</h2>",wealth_figure(read_rows(results/"primary/daily.csv"),plan["test_start"]),
        strategy_comment,table(["期间","组合","开始","结束","累计收益","年化收益","年化波动","最大回撤","夏普"],measure),
        f"<p>可交易全期股票敞口日数占比 {pct(primary.get('stock_exposure_share'))}，累计单边换手 {number(primary.get('turnover'),1)} 倍。"
        f"留出期对应为 {pct(hold.get('stock_exposure_share'))} 和 {number(hold.get('turnover'),1)} 倍。</p>",
        "<h2>年度 CAPM 与增量解释力</h2>",
        f"<p>个股超额收益 = α + 市场 β × 市场超额收益 + 因子 β × 期初信号 + 误差。"
        f"两个模型使用相同年度。{escape(interpretation)} 增量 R² 为 {number(reg['delta_r_squared'])}。"
        f"{alpha_comment} 策略收益见上表的扣费组合。置信区间使用经典 OLS 的独立同方差年度误差假设。</p>",
        table(["窗口","模型","年度数","系数","估计","双侧 p","95% 区间","R²"],model_rows),
        f"<p>年报共有 {len(annual)} 期，完整且有信号的年度收益有 {reg['n']} 期。"
        f"留出期完整年度数为 {hold_reg['n']}。空白估计表示样本或有效自由度不足等原因，具体状态见 regression.json。</p>",
        "<h2>信号如何变成持仓</h2>",example,table(["财年期末","SEC 备案日","信息可用日","信号","历史中位数","调仓收盘","状态","目标仓位"],events),
        "<h2>交易成本敏感性</h2>",table(["留出期单边成本","累计净收益","年化净收益","最大回撤"],sensitivity),
        "<h2>十个备选信号的经济含义</h2>",factor_menu(names),
        "<p>F09 和 F10 仅在相关组别的有效风险配对覆盖率达到 50% 时计分。未经人工裁决的 −1 保留为待定。实质新品数为零且有有效比较基期时，F10 取零。</p>",
        "<h2>十个候选因子的年度值</h2>",sig_panel,
        "<p>数值为方向调整后的原始因子单位。带横线的格子表示缺少可计算的分母、比较基期或足够的证据覆盖；逐项原因见 signals.csv。</p>",
    ]
    if (results/"market_source.json").is_file():
        lines.extend(["<h2>数据来源</h2>","<p>年报来源、备案编号和分子分母在 signals.csv。日收益下载来源、口径和覆盖日期见同批回测明细中的 market_source.json。</p>"])
    style = "body{max-width:1100px;margin:3rem auto;padding:0 1.4rem;font:16px/1.65 system-ui,sans-serif;color:#18323c}h1{font-size:2.2rem}h2{margin-top:2.3rem;border-bottom:1px solid #ccd8dc}table{border-collapse:collapse;width:100%;font-size:.9rem;font-variant-numeric:tabular-nums}td,th{border-bottom:1px solid #d9e2e5;padding:.35rem .5rem;text-align:right}th{color:#085962;background:#eff6f5}.scroll{overflow-x:auto}img{max-width:100%;height:auto}p{max-width:90ch}@media print{body{margin:0}.scroll{overflow:visible}table{font-size:.72rem}}"
    return f"<!doctype html><html lang='zh-CN'><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>{escape(title)}</title><style>{style}</style><main>{''.join(lines)}</main></html>"


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--results",type=Path,required=True)
    p.add_argument("--signals",type=Path,required=True)
    p.add_argument("--out",type=Path,required=True)
    args=p.parse_args()
    try:
        if args.out.exists():
            raise FileExistsError(f"Choose a new report path: {args.out}")
        html=render(args.results,args.signals)
        args.out.parent.mkdir(parents=True,exist_ok=True)
        with NamedTemporaryFile("w",encoding="utf-8",dir=args.out.parent,delete=False) as file:
            path=Path(file.name)
            file.write(html)
        try:
            path.rename(args.out)
        finally:
            path.unlink(missing_ok=True)
    except (ImportError, KeyError, OSError, ValueError) as exc:
        p.exit(1, f"{exc}\n")


if __name__=="__main__":
    main()
