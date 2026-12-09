# Filing Atlas · 十年年报研究 Agent

在自己的终端输入模型 API Key 和一家公司，Filing Atlas 会从 SEC EDGAR 下载最近十个财年的原始 10-K，逐年分析风险、产品及 AI 采用，再把这些数据转成可解释的信号并回测。适用于提交 Form 10-K 的发行人。

## 快速开始

在终端克隆仓库，或从 GitHub 的 **Code → Download ZIP** 下载并解压后进入含有 `run.py` 的目录。

```sh
git clone https://github.com/fuzhekai37-lgtm/filing-atlas.git
cd filing-atlas
```

推荐使用 Python 3.11 或更高版本。按操作系统选择下面的安装命令，首次运行时执行一次即可。

**Windows PowerShell**

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

**macOS / Linux**

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

**启动研究**

```powershell
# Windows
.\.venv\Scripts\python.exe run.py
```

```sh
# macOS / Linux
.venv/bin/python run.py
```

1. 粘贴自己的模型 API Key，按回车。终端会隐藏输入。
2. 输入公司名称、股票代码或 SEC CIK，例如 `MSFT`。终端随即显示当前阶段、进度和产出路径。

普通 `sk-` 密钥默认按 DeepSeek 处理。使用 OpenAI 或 Anthropic 时，可以在启动命令末尾添加 `--provider openai` 或 `--provider anthropic`，明确指定密钥的接收方。年报摘录会发送到所选服务商，模型调用按该账号的实际用量计费。完整分析会处理多份长年报，耗时与公司披露量、网络和模型限流有关。

## 七个阶段与产出

| 阶段 | 做什么 | 主要产出 |
| --- | --- | --- |
| 1. 年报清单 | 按公司和财年匹配 10-K，核对申报编号、备案日期与文件哈希 | 原文、清单、SEC 来源链接 |
| 2. 风险分类 | 从 Item 1A 建立跨年类别，再逐条核对正文 | 风险类别、逐条证据 |
| 3. 风险变化 | 计算各类披露词数占比，追溯相邻财年的转折 | 年度份额、热力图、变化引文 |
| 4. 业务增长 | 从 Item 1 建立产品清单，与上一年比较名称、功能和用途 | 年度新名称与实质新品数量及判断依据 |
| 5. 新品与风险 | 判断新增产品对发行人风险敞口的影响 | 评分矩阵、校准样例、人工裁决表 |
| 6. AI 采用 | 以同年完整产品清单为分母，分别使用语义、严格功能与词典口径 | 年度采用比例和逐项引文 |
| 7. 因子与回测 | 计算十个候选信号，按披露日对齐收益，检验预选主因子 | 年度因子、CAPM 回归、交易结果、HTML 报告 |

## 阅读结果与调整设置

结果按运行分开保存在 `runs/`。终端列出各阶段文件及最终 HTML 报告的路径。第 5 步保留模型初判和人工待审项，例如缺少直接依据的风险缓释判断可以留待裁决。第 6 步中的 AI 占比基于年报披露的产品与服务数量。

默认主因子是 `F01` 实质创新强度，即当年具有实质差异的新增产品数除以上一财年披露的产品总数。首个财年用作产品比较基期。使用 `--factor F07` 可以改用严格口径的 AI 产品渗透率。十个因子的公式、经济含义和可用时点见[因子定义](skills/sec-filing-factor/references/factors.md)。

如因网络、限额或行情缺失而中断，复制终端给出的 `--resume` 命令，再次输入同一服务商的密钥。程序会复用已经完成的步骤。对于同一发行人的多个股票类别，可用 `--ticker` 指定回测使用的代码。

程序会尝试自动取得日行情。若数据源缺少该证券的复权历史，可用 `--market-csv 路径` 提供 UTF-8 文件，列名为 `date,stock_return,market_return,rf_return`，收益率用小数表示，个股收益应包含拆股和分红影响。

SEC 联系标识可通过 `SEC_USER_AGENT` 环境变量设置为你的工具名称和真实联系邮箱。遇到 SEC 限流时，程序会停止请求并显示等待时间，待冷却后使用 `--resume` 续跑。运行 `python run.py --help` 查看完整参数。

## 许可证

项目代码采用 [MIT License](LICENSE)。运行时从 SEC、行情源和模型服务商获取的数据适用各自来源的使用条件。
