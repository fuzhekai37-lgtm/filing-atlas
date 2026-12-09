---
name: sec-filing-factor
description: 将公司十年 SEC 10-K 的风险披露变化、产品增长、新品风险关联和 AI 采用结果转成十个有经济含义的备选信号，选择一个主因子，按披露日对齐单公司年度 CAPM 回归并回测股票与现金的择时策略。适用于年报研究、课程第 3 问、因子有效性和交易表现检验。
---

# 从年报到可检验的投资信号

用户给出公司名或代码时，确认对应的交易证券和 CIK，默认沿用前面分析的可用十年。使用 Python 核算信号、跑回归及回测。模型负责解释经济机制、阅读争议证据和撰写结论。支持 Python 3.10+；回测用 NumPy，核对上游 Excel 用 openpyxl，生成带图 HTML 用 Matplotlib。

## 选择主因子

向用户提供下列十个选项。阅读[候选因子手册](references/factors.md)中的公式、预期方向、可用性和可能推翻经济解释的情况。用户已有选择或经济假设时优先采用；未指定时用 F01 作主分析，并向用户说明。其余九个的年度数值一并输出。

| 产品组合 | 风险披露 | AI 与新品风险 |
| --- | --- | --- |
| F01 实质创新强度 | F04 风险披露分散度 | F07 严格 AI 产品渗透率 |
| F02 净产品广度增长 | F05 风险结构稳定度 | F08 AI 采用动量 |
| F03 新名称实质转化率 | F06 风险披露扩张反向信号 | F09 新品净风险缓释 |
| | | F10 风险调整后实质创新强度 |

先写一句可以被收益数据推翻的假设。区分对经营现金流的预期与对股票超额收益的预期；市场可能已提前定价。以下以当前技能目录为工作目录，替换尖括号内的实际路径，各次写入使用新的目标路径。

```text
python scripts/research.py plan --manifest "<10-K目录>/manifest.csv" --symbol "<交易代码>" --factor F01 --hypothesis "<经济机制与预期方向>" --out "<研究目录>/plan.json"
```

计划在读取收益前记录主因子、规则、样本划分、成本假设与方法文件哈希。可传 `--test-start YYYY-MM-DD` 和 `--as-of YYYY-MM-DD`。默认按备案日期排序，将约后 1/3 样本作时间留出。旧方案保留，以便解释后来为何改设定。若用户要求比较十项的业绩，命名为探索性检验，报告全部检验与多重比较处理，保留最初的主结果。

## 生成信号并准备行情

在同一家公司与相同报告期上衔接 `sec-ten-k`、`sec-risk-classify`、`sec-risk-trends`、`sec-product-growth`、`sec-product-risk` 和 `sec-ai-adoption`。缺少必要输入时先补对应上游。风险趋势表可作单独核对；没有该表时，程序可用原始分类明细的正文词数复算。人工作分缺失的新品风险配对保留待定，包括人工尚未裁决的 −1。

```text
python scripts/signals.py --manifest "<10-K目录>/manifest.csv" --growth "<业务增长目录>" --risk "<风险分类目录>" --trends "<风险变化目录>" --exposure "<新品风险关联目录>" --ai "<AI采用目录>" --out "<研究目录>/signals"
```

每条信号有原始数量、备案编号、信息可用日、方向调整后的数值和缺失原因。若只有事后整理的十年分类或产品表，标记为历史重建。若有当期真实存档，依手册提供 `--vintages` 指向的快照及日期；对真实可交易性的判断还要检查档案形成时间。

已有交易日总收益文件时直接使用 `date,stock_return,market_return,rf_return` 四列，均为收盘至收盘小数收益。核对股票代码、分红拆股、计价货币、交易日历和文件来源。需要抓取时可运行以下命令。行情源的可访问范围由其授权决定；有 Alpha Vantage 凭据时通过环境变量 `ALPHAVANTAGE_API_KEY` 传入。

```text
python scripts/market_data.py fetch --symbol "<交易代码>" --out "<研究目录>/raw"
python scripts/market_data.py --symbol "<交易代码>" --alpha-json "<研究目录>/raw/stock.json" --french "<研究目录>/raw/french.zip" --start "<起始日期>" --end "<结束日期>" --out "<研究目录>/market"
```

也可将 `--alpha-json` 换为 `--prices <date,adjusted_close的CSV>` 或 `--returns <date,stock_return的CSV>`，再用 `--stock-source` 记录数据出处。美国宽基市场收益由 Kenneth French 日频 `Mkt-RF + RF` 得到，现金按同表 RF 计息。仅使用行情来源共同覆盖的日期。

## 执行回测并解释

```text
python scripts/research.py run --plan "<研究目录>/plan.json" --signals "<研究目录>/signals/signals.csv" --market "<研究目录>/market/market.csv" --market-meta "<研究目录>/market/provenance.json" --out "<研究目录>/results"
python scripts/report.py --results "<研究目录>/results" --signals "<研究目录>/signals/signals.csv" --out "<研究目录>/研究报告.html"
```

- **交易**。在信息可用日之后的首个交易日收盘形成目标仓位，之后的收益归于新仓位。至少有三个此前已公开的有效值才开始评估。高于历史中位数持有股票，等于或低于则持有现金；新备案缺值时回到现金。默认单边成本 10 个基点，按实际换手扣除，期末平仓。可用独立的日历 CSV 经 `--calendar` 核对交易日。
- **业绩**。分别展示可交易全期 `primary`、按日期留出的 `holdout`，以及留出期单边 0 和 30 个基点的敏感性。与同起止日、同成本的个股买持，以及市场和现金比较。报告净累计及年化收益、波动、夏普、最大回撤、换手和持股日比例。若各窗口独立起算，注明各自的首个合格交易日。
- **课程年度回归**。将期初信号与随后一个完整披露区间的单股超额收益匹配。区间从本次可用后的成交收盘到下一份年报的成交收盘。日总收益各自复利到区间末，再减区间无风险总收益。相同有效年度先做 CAPM，再加入一个主因子。解释因子系数按实际单位的大小、方向、双侧 p 值、95% 区间、增量 R² 和截距 α。展示观测数及经典 OLS 的推断假设。样本小、剩余自由度不足、回归共线时按输出状态说明。
- **交付**。给出十个候选和主选理由、年度信号、逐次调仓、回归和策略对照、来源与可用日期。用至少一次真实调仓说明从年报计数到持仓的全过程。区分披露期末、SEC 公开日、判读结果可用日和成交日。最末年报可产生仓位，其未结束的年度区间留待后续回归。一个公司的结果适用于该公司的时间序列假设。
