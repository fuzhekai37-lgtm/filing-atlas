---
name: sec-risk-trends
description: 根据 sec-risk-classify 的年报风险分类明细，以 Python 衡量各财年 10-K Item 1A 披露份额、十年趋势与相邻财年转折，并用大语言模型逐份对照年报正文，解释篇幅、分母和分类边界对结果的影响。
---

# SEC 风险披露变化

输入同一公司、同一版分类的 `risk_items.csv` 和 `risk_taxonomy.json`。如果用户只给了公司名，在任务文件中寻找对应的已分类结果；缺少时先运行 `sec-risk-classify`。确认实际覆盖的报告期，样本不完整时按可用年份标明缺口。

## 计算

从本技能目录执行：

```text
python scripts/measure.py "<risk_items.csv>" "<risk_taxonomy.json>" --out "<metrics directory>" --heatmap "<company heatmap.png>" --title "<公司名与样本期间>风险披露占比"
```

Python 3.10+ 可计算数值。生成热力图使用 matplotlib 和 NumPy。脚本会自动寻找中文字体，也可用 `--font` 指定字体文件。机器缺少中文字体时，热力图使用英文图注和类别编号，`category_summary.csv` 保留编号对应的完整中文名称。

- `annual_category.csv` 列出每个报告期、每个类别的正文词数、条目数、分母、占比和年度变动。`periods.csv` 汇总每年覆盖与复核情况。已观测年份的缺席类别计 0，缺失年份保留为空档。
- `category_summary.csv` 以各财年等权计算平均占比和首尾差；`adjacent_changes.csv` 将相邻年度变动按绝对百分点排序。占比列单位是百分数，变化列单位是百分点。
- 年度分母纳入 `REVIEW`。主口径将已归类但带复核标志的行留在原类别，敏感性口径将它们全部移至 `REVIEW`，保持年度分母不变。此情景用于量化现有标记的影响。重大变化涉及其他类别的边界条目时，核对该段并计算具体替代归类的影响。

## 核对转折

调用已安装的 `sec-risk-classify` 的模型接口，用变动前后两个财年的全部已提取小节检查文本的增加、缩写和跨类别迁移：

```text
python scripts/explain.py --items "<risk_items.csv>" --metrics-dir "<metrics directory>" --out "<evidence.json>" --top 4
```

有 `OPENAI_API_KEY` 时默认使用 Responses API，否则使用已登录的 Codex CLI。可传 `--backend responses|codex`、`--model`、`--workers` 或用 `--model-helper` 指定上游技能的 `scripts/risk_model.py`。已验证的响应会缓存在 `--work-dir`，默认位于证据文件旁边的隐藏目录。也可在当前对话中由模型按同样方法阅读前后正文，并逐条核实原文、年度和主类别。

报告给出平均占比最高的类别、主要长期变化、最大的相邻年度升降，并说明绝对词数、条目数和分母的变化。保留前后财年的原文、条目 ID 和 SEC 链接，可直接回查原始年报。若较早一年没有该类独立条目，查找当年其他类别中涉及同一主题的段落；引用时写明当时归属。交付年度占比表、全类别趋势热力图和有原文支持的转折说明。解读仅限文本支持的披露变化。
