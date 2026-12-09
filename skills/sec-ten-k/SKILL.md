---
name: sec-ten-k
description: 根据公司名称、股票代码或 CIK，通过 SEC EDGAR 的 Python 下载脚本获取最近十个财年的原始 Form 10-K 年报正文及逐份清单。用于抓取或更新一家公司的美国年报数据。
---

# SEC 十年 10-K

收到公司名或股票代码后，直接执行本技能目录下的 `scripts/fetch_10k.py`。运行需要 Python 3.10+ 和网络，使用标准库。对中文公司名或品牌，可用明确对应的 SEC 注册名称或代码；存在多个合理发行人时，先列出候选供用户选择。

```text
python "<skill directory>/scripts/fetch_10k.py" MSFT --out "<output directory>"
```

用当前环境的 Python，将两个路径替换成实际路径。优先使用用户指定的输出目录；否则在当前任务的交付目录内建立 `sec-10k`。脚本声明工具身份；用户已配置的 `SEC_USER_AGENT` 或 `EDGAR_IDENTITY` 优先用于请求。不需要 SEC API 密钥。

脚本从 SEC 公司目录解析 CIK，合并所需的近期与历史 submissions 数据，再从 EDGAR Archives 下载每份申报的主文档。十年窗口以该公司最新一份原始 10-K 的报告期末为基准。输入 CIK 时可直接查 submissions。保留 SEC 的报告期末、正式提交日、accession number 和原始文件名。交付内容为主文档，包含该文档内的文本与表格。

运行后，向用户返回 `CIK…/manifest.csv` 和 `filings/` 的位置、实际份数和报告期范围。历史不足、缺年、只提交其他年报表格或访问失败时，按实际结果说明。更新同一公司时复用原目录，脚本会核对已有正文的 SHA-256；下载失败不会发布新清单。
