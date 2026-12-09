# Filing Atlas · 十年年报研究 Agent

在自己的终端输入模型 API Key 和一家公司，Filing Atlas 会从 SEC EDGAR 下载最近十个财年的原始 10-K，逐年分析风险、产品及 AI 采用，再把这些数据转成可解释的信号并回测。适用于提交 Form 10-K 的发行人。

## 给 Agent 的提示词

把下面整段复制给能联网、运行终端命令并读写本地文件的 Agent。换公司时只需改第一行，填公司名、股票代码或 SEC CIK 均可。模板使用 DeepSeek 和主因子 F01，模型调用按使用者自己的 API 账户计费。

```text
研究对象：特斯拉（TSLA）

请在我的电脑上运行 Filing Atlas，研究上述公司最近十个财年的 10-K。
请负责从安装、监控到交付最终报告。仓库地址如下。
https://github.com/fuzhekai37-lgtm/filing-atlas

1. 工作区已有仓库时，先检查版本和已有研究，保留本地修改。首次使用时克隆仓库。
   按 README 创建 Python 虚拟环境并安装依赖，记录本次使用的 Git 提交号。

2. 用虚拟环境中的 Python 启动 run.py --provider deepseek --factor F01。
   打开我能亲自输入的交互式终端，让我在隐藏输入框填写自己的 DeepSeek API Key。
   公司提示出现时使用第一行的研究对象。首次配置 SEC 时，让我填写自己的机构和联系邮箱。
   密钥只在终端输入，避免出现在聊天、脚本、命令行参数或日志中。

3. 保持原终端和研究会话开启。记录终端输出的研究目录，持续检查其中的 session.json。
   running 或 retry_wait 时等候程序，按阶段简报。needs_agent 时读取 stage 和 error，
   自行排查，修复并验证后从第二个终端执行同一虚拟环境的 python run.py --resume "原研究目录"。
   此命令唤醒持有密钥的原会话。继续监控，直到状态为 complete 并取得报告。
   只在需要本人处理账户、权限、研究对象或实质判断时询问我。技术问题无需我回复“继续”。

4. 可复现的程序缺陷可以在本地做最小修复，验证后续跑，并记录修改的文件。
   保留原文校验、产品定义、因子公式和回测口径。研究判断有争议时，保留在人工裁决表。

5. 七步完成后确认进程成功退出，打开最终 HTML 报告，核对报告中的公司和研究区间。
   给我报告路径、年报覆盖范围、逐年新名称与实质新品数量、AI 采用占比、
   F01 回测摘要和待人工裁决数。如遇阻，列出具体步骤、错误和已经保存的成果。
```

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
2. 输入研究对象的公司名称、股票代码或 SEC CIK，例如 `MSFT`。
3. 首次下载时，填写**你所属机构**的英文名或缩写，以及 SEC 可以联系到你的邮箱。Agent 自动将两项用一个空格连接为请求头，例如 `Example University contact@example.org`，用于查询公司代码、读取申报历史和下载年报正文。终端会显示下载进度与产出路径。

机构和邮箱保存在当前电脑用户的 `~/.filing-atlas/sec-contact.json`。以后研究其他公司或续跑时会复用这份配置。需要更新时，用同一个 Python 运行 `python run.py --configure-sec`；这条命令可以单独运行，无需模型密钥。研究输出保存在项目的 `runs/`。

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

### 一次输入密钥与断点续跑

同一次运行中，有效的 API Key 只需输入一次。原终端中的 Python 进程在内存里持有密钥。程序在 `runs/<本次目录>/session.json` 记录阶段、尝试次数及暂停原因，外层 Agent 可从另一个终端跟进。

| 会话状态 | Agent 的操作 |
| --- | --- |
| `running` / `retry_wait` | 等待。同一阶段的暂时性连接错误最多自动续跑两次，SEC 限流遵守提示的冷却时间。 |
| `needs_agent` | 根据阶段和错误检查代码、数据或服务，验证修复后执行终端打印的 `--resume` 命令。 |
| `needs_user` | 处理需要本人的事项，如选择证券类别或补充账户额度。若提示密钥已失效，在原终端的隐藏输入框更换密钥。 |
| `complete` | 打开原研究目录中的最终报告。第 5 步的待裁决项保存在人工裁决表里，可在报告生成后复核。 |

原会话收到续跑请求后会重新载入研究引擎和技能脚本，从原目录校验并复用已有成果。对于多类别股票，可以在续跑命令中加 `--ticker` 指定回测代码。Agent 可自行处理技术故障；单独运行 Python 时，提示中的命令也可手动执行。

若主动按 Ctrl+C、关闭终端或重启电脑，持有密钥的进程会结束。下次执行同一个 `--resume` 命令时需要重新输入密钥，原目录中已保存的研究成果仍然可用。

程序会尝试自动取得日行情。若数据源缺少该证券的复权历史，可用 `--market-csv 路径` 提供 UTF-8 文件，列名为 `date,stock_return,market_return,rf_return`，收益率用小数表示，个股收益应包含拆股和分红影响。

已有环境变量 `SEC_USER_AGENT` 或 `EDGAR_IDENTITY` 时，程序优先使用其中声明的机构和联系邮箱，适用于无人值守运行。SEC 对自动请求实施公平访问限制，遇到限流时，程序会停止请求并显示等待时间。按提示冷却后可使用 `--resume` 续跑。运行 `python run.py --help` 查看完整参数。[SEC 自动下载说明](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data)

## 许可证

项目代码采用 [MIT License](LICENSE)。运行时从 SEC、行情源和模型服务商获取的数据适用各自来源的使用条件。
