"""Run the seven installed SEC skills and publish only verified, completed outputs."""
from collections import deque
from contextlib import contextmanager
import csv
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading


APP=Path(__file__).resolve().parent
SKILLS=("sec-ten-k","sec-risk-classify","sec-risk-trends","sec-product-growth",
        "sec-product-risk","sec-ai-adoption","sec-filing-factor")


class EngineError(RuntimeError):
    """Reportable skill or data-source failure."""


class RunCancelled(EngineError):
    """Work was stopped by the user."""


def read_json(path):
    return Path(path).read_text(encoding="utf-8-sig")


def load(path):
    return json.loads(read_json(path))


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def file_hash(path):
    digest=hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda:stream.read(1024*1024),b""):
            digest.update(block)
    return digest.hexdigest()


def stop_tree(process):
    if process.poll() is not None:
        return
    if os.name=="nt":
        subprocess.run(["taskkill","/PID",str(process.pid),"/T","/F"],stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW,check=False)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.poll() is None:
        process.kill()
    process.wait()


class Workflow:
    def __init__(self, company, run_dir, credentials, emit, cancelled, options):
        self.company=company.strip()
        if not self.company or len(self.company)>160 or any(ord(c)<32 for c in self.company):
            raise EngineError("请输入有效的公司名、股票代码或 CIK。")
        self.base=Path(run_dir).resolve()
        self.base.mkdir(parents=True, exist_ok=True)
        self.credentials=credentials
        self.options=options
        self.emit=emit
        self.cancelled=cancelled
        self.model=credentials["model"]
        self.provider=credentials["provider"]
        self.key=credentials.get("api_key") or credentials.get("key")
        self.factor=options.get("factor") or "F01"
        if self.factor not in {f"F{i:02d}" for i in range(1,11)}:
            raise EngineError("请选择 F01 至 F10 之间的主因子。")
        self.skills={name:(APP/"skills"/name).resolve() for name in SKILLS}
        for name,path in self.skills.items():
            if not (path/"SKILL.md").is_file():
                raise EngineError(f"缺少技能 {name}，请检查应用的 skills 目录。")
        self.stage=0
        self.cache=self.base/".cache"
        self.cache.mkdir(exist_ok=True)

    def check_cancel(self):
        if self.cancelled():
            raise RunCancelled("本次研究已停止。已发布的成果和模型缓存可用于续跑。")

    def env(self, *, model=False, sec=False, market=False):
        env=os.environ.copy()
        for name in ("FILING_ATLAS_API_KEY","FILING_ATLAS_PROVIDER","FILING_ATLAS_MODEL","ANTHROPIC_API_KEY","OPENAI_API_KEY","DEEPSEEK_API_KEY","DEEPSEEK_MODEL","OPENAI_MODEL","ALPHAVANTAGE_API_KEY",
                     "SEC_USER_AGENT","EDGAR_IDENTITY"):
            env.pop(name,None)
        env.update(PYTHONUTF8="1",PYTHONIOENCODING="utf-8",PYTHONUNBUFFERED="1",PYTHONDONTWRITEBYTECODE="1")
        if model:
            if not self.key:
                raise EngineError("请提供所选模型服务商的 API Key。")
            env.update(FILING_ATLAS_API_KEY=self.key,FILING_ATLAS_PROVIDER=self.provider,FILING_ATLAS_MODEL=self.model)
        if sec:
            identity=self.credentials.get("sec_contact") or os.getenv("SEC_USER_AGENT") or os.getenv("EDGAR_IDENTITY")
            if identity:
                if not isinstance(identity,str) or not identity.isascii() or any(ord(c)<32 or ord(c)==127 for c in identity):
                    raise EngineError("SEC 联系标识请使用单行英文字母或邮箱。")
                env["SEC_USER_AGENT"]=("Filing Research Agent "+identity if " " not in identity else identity)
        if market:
            alpha=self.credentials.get("alpha_key") or os.getenv("ALPHAVANTAGE_API_KEY")
            if alpha:
                env["ALPHAVANTAGE_API_KEY"]=alpha
        return env

    def clean(self, message):
        text=str(message)
        for value in (self.key,self.credentials.get("alpha_key"),os.getenv("ALPHAVANTAGE_API_KEY"),self.credentials.get("sec_contact")):
            if value:
                text=text.replace(value,"[已隐藏]")
        return text.replace(str(self.base),"本次研究目录").strip()[:520]

    def progress(self, message):
        self.emit(self.stage,"progress",self.clean(message))

    def subprocess(self, argv, *, model=False, sec=False, market=False):
        self.check_cancel()
        environment=self.env(model=model,sec=sec,market=market)
        cmd=[sys.executable,"-u", *([str(APP/"cli_runner.py"),"run"] if model else []), *map(str,argv)]
        if model:
            cmd.extend(["--backend","responses","--model",self.model])
        spawn_options={"creationflags":subprocess.CREATE_NO_WINDOW} if os.name=="nt" else {"start_new_session":True}
        proc=subprocess.Popen(cmd, env=environment, cwd=self.base, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,encoding="utf-8",
                              errors="replace",bufsize=1,**spawn_options)
        lines=queue.Queue()
        def collect(stream, kind):
            with stream:
                for line in stream:
                    lines.put((kind,line.strip()))
            lines.put((kind,None))
        for stream, kind in ((proc.stdout,"out"),(proc.stderr,"err")):
            threading.Thread(target=collect,args=(stream,kind),daemon=True).start()
        tails=deque(maxlen=5)
        streams=2
        try:
            while streams or proc.poll() is None:
                self.check_cancel()
                try:
                    kind,line=lines.get(timeout=.25)
                except queue.Empty:
                    continue
                if line is None:
                    streams-=1
                    continue
                if line.startswith(("AGENT_MODEL_EVENT ","AGENT_DATA_EVENT ")):
                    prefix,raw=line.split(" ",1)
                    try:
                        event=json.loads(raw)
                        if isinstance(event.get("message"),str):
                            self.progress(event["message"])
                    except (ValueError,AttributeError):
                        pass
                elif kind=="err" and line and not line.startswith(("Traceback","File ")):
                    tails.append(self.clean(line))
                elif match:=re.fullmatch(r"(pilot|score|evidence audit): (\d+)/(\d+) batches.*",line):
                    phase={"pilot":"校准","score":"产品评分","evidence audit":"证据复核"}[match[1]]
                    self.progress(f"{phase}完成 {match[2]} / {match[3]} 批。")
            if proc.returncode:
                detail=tails[-1] if tails else f"子任务退出码 {proc.returncode}"
                raise EngineError(detail)
        finally:
            stop_tree(proc)

    def part(self, code, title, build, signature=None):
        """Complete each command in a private directory, then atomically publish a hashed checkpoint."""
        self.check_cancel()
        parent=self.base/"steps"/f"{self.stage:02d}"
        parent.mkdir(parents=True,exist_ok=True)
        dest=parent/code
        binding={"company":self.company,"stage":self.stage,"part":code,"model":self.model if self.stage in (2,3,4,5,6) else "",
                 "provider":self.provider if self.stage in (2,3,4,5,6) else "", "parameters":signature}
        if dest.exists():
            record=load(dest/".checkpoint.json")
            if record["binding"]!=binding:
                raise EngineError("当前配置与这次已冻结的结果不同，请用新研究运行修改后的配置。")
            for name,checksum in record["files"].items():
                path=(dest/name).resolve()
                if not path.is_relative_to(dest) or not path.is_file() or file_hash(path)!=checksum:
                    raise EngineError(f"{title}的文件校验未通过，请新建研究重新执行。")
            self.progress(f"已恢复并核对{title}。")
            return dest
        self.progress(title)
        with tempfile.TemporaryDirectory(dir=parent,prefix=".work-") as tmp:
            here=Path(tmp)/"complete"
            here.mkdir()
            build(here)
            contents={p.relative_to(here).as_posix():file_hash(p) for p in sorted(here.rglob("*")) if p.is_file()}
            if not contents:
                raise EngineError(f"{title}未生成成果。")
            (here/".checkpoint.json").write_text(json.dumps({"binding":binding,"files":contents},ensure_ascii=False),encoding="utf-8")
            self.check_cancel()
            here.rename(dest)
        return dest

    @contextmanager
    def step(self, number, opening):
        self.stage=number
        self.check_cancel()
        self.emit(number,"start",opening)
        yield

    def done(self, message):
        self.emit(self.stage,"done",message)

    def artifact(self, path, label):
        path=path.resolve()
        if not path.is_relative_to(self.base) or not path.is_file() or path.name.startswith("."):
            raise EngineError(f"找不到可交付的{label}。")
        self.emit(self.stage,"artifact",label,path=path.relative_to(self.base).as_posix(),label=label)

    def script(self, number, filename):
        return self.skills[SKILLS[number-1]]/"scripts"/filename

    def run(self):
        with self.step(1,"解析 SEC 申报主体，检索原始 Form 10-K。"):
            root=self.part("filings","获取年报并核对备案编号与原文",
                lambda p:self.subprocess([APP/"skill_runner.py","filings",self.skills[SKILLS[0]],self.company,p],sec=True))
            issuer=load(root/"issuer.json")
            manifest=(root/issuer["manifest"]).resolve()
            if not manifest.is_relative_to(root):
                raise EngineError("年报清单路径无效。")
            self.artifact(manifest,"十年 10-K 清单")
            self.done(f"{issuer['name']} · {issuer['count']} 份原始年报，报告期 {issuer['first']} 至 {issuer['last']}。")

        with self.step(2,"读取 Item 1A 的标题和正文，建立跨财年的风险分类。"):
            root=self.part("risk","建立类别、复核逐项原文引句",lambda p:self.subprocess([
                self.script(2,"pipeline.py"),manifest,"--out",p/"data","--work-dir",self.cache/"risk","--workers","2"],model=True))
            risk=root/"data"
            summary=load(risk/"run_summary.json")
            self.artifact(risk/"risk_taxonomy.csv","风险分类及定义")
            self.artifact(risk/"risk_items.csv","风险逐项原文证据")
            self.done(f"{summary['category_count']} 个类别、{summary['total_items']} 条风险披露，{len(summary['review_ids'])} 条带复核标记。")

        with self.step(3,"计算风险披露份额，并对照原文解释变动。"):
            root=self.part("measure","计算类别词数、年度分母和相邻年度变动",lambda p:self.subprocess([
                self.script(3,"measure.py"),risk/"risk_items.csv",risk/"risk_taxonomy.json","--out",p/"data",
                "--heatmap",p/"披露热力图.png","--title",f"{issuer['name']} 风险披露占比"]))
            trends=root/"data"
            self.artifact(trends/"annual_category.csv","逐年风险披露份额")
            self.artifact(root/"披露热力图.png","风险披露热力图")
            changes=[r for r in read_csv(trends/"adjacent_changes.csv") if r["category_id"]!="REVIEW"]
            if changes:
                proof=self.part("evidence","核对变动最大的披露主题与前后财年引文",lambda p:self.subprocess([
                    self.script(3,"explain.py"),"--items",risk/"risk_items.csv","--metrics-dir",trends,
                    "--out",p/"evidence.json","--work-dir",self.cache/"trend","--workers","2"],model=True))
                self.artifact(proof/"evidence.json","转折年份与原文证据")
            self.done(f"测得 {len(changes)} 组可比年度变动；完成 {min(len(changes),4)} 个转折的原文核查。")

        with self.step(4,"从 Item 1 提取对外提供的产品，并和上一年度逐项比较。"):
            root=self.part("growth","读取完整业务章节，分辨新名称、更名与实质创新",lambda p:self.subprocess([
                self.script(4,"analyze.py"),manifest,"--out",p/"data","--work-dir",self.cache/"growth","--workers","2"],model=True))
            growth=root/"data"
            self.artifact(growth/"产品逐年清单.csv","逐年产品清单")
            self.artifact(growth/"新品与升级明细.csv","新品与升级明细")
            self.artifact(growth/"年度业务增长.csv","年度业务增长")
            total=load(growth/"运行记录.json")["product_year_rows"]
            annual=read_csv(growth/"年度业务增长.csv")
            names=sum(int(r["新名称数"] or 0) for r in annual)
            substantial=sum(int(r["实质差异新增"] or 0) for r in annual)
            self.done(f"共 {total} 条产品年度记录；可比年度出现 {names} 个新名称，其中 {substantial} 项有实质差异。")

        with self.step(5,"估计新品对发行人风险敞口的影响，保留待人工裁决项。"):
            model_args=["--growth",growth,"--risk",risk,"--manifest",manifest,"--work-dir",self.cache/"exposure","--workers","2"]
            def pilot(p):
                self.subprocess([self.script(5,"associate.py"),"pilot",*model_args],model=True)
                shutil.copy2(self.cache/"exposure/pilot.json",p/"pilot.json")
            pilot_root=self.part("pilot","执行校准样例并提取评分口径",pilot)
            self.artifact(pilot_root/"pilot.json","校准样例与模型建议")
            root=self.part("exposure","评估全部配对，独立复查有方向的评分",lambda p:self.subprocess([
                self.script(5,"associate.py"),"run",*model_args,"--out",p/"data"],model=True))
            exposure=root/"data"
            summary=load(exposure/"运行摘要.json")
            self.artifact(exposure/"新品与风险关联.xlsx","新品与风险关联矩阵")
            self.artifact(exposure/"人工裁决表.csv","待人工裁决清单")
            self.done(f"完成 {summary['pairs']} 个产品与风险类别配对；{summary['needs_review']} 项进入人工复核清单。")

        with self.step(6,"读取完整产品清单，核对 AI 功能、服务和词典命中。"):
            root=self.part("adoption","按语义、严格功能及固定词典三种口径计算",lambda p:self.subprocess([
                self.script(6,"analyze.py"),"--catalog",growth,"--manifest",manifest,"--out",p/"data",
                "--work-dir",self.cache/"ai","--workers","2"],model=True))
            ai=root/"data"
            self.artifact(ai/"年报AI产品占比.xlsx","AI 产品原文判读")
            self.artifact(ai/"年度AI采用占比.csv","三种口径的 AI 占比")
            counts=read_csv(ai/"年度AI采用占比.csv")
            self.done(f"{len(counts)} 期均已核算；末期主口径为 {counts[-1]['AI产品数_语义']}/{counts[-1]['全部披露产品服务数']} 项。")

        with self.step(7,"冻结主因子和交易规则，按披露可用日回测。"):
            symbol=self.select_symbol(issuer)
            plan_root=self.part("plan","在读取行情前冻结研究假设与时间留出",lambda p:self.subprocess([
                self.script(7,"research.py"),"plan","--manifest",manifest,"--symbol",symbol,"--factor",self.factor,
                "--out",p/"plan.json"]),[symbol,self.factor])
            plan=plan_root/"plan.json"
            self.artifact(plan,"因子与回测研究方案")
            root=self.part("signals","从已完成的六步研究构建十个候选因子",lambda p:self.subprocess([
                self.script(7,"signals.py"),"--manifest",manifest,"--growth",growth,"--risk",risk,"--trends",trends,
                "--exposure",exposure,"--ai",ai,"--out",p/"data"]))
            signals=root/"data/signals.csv"
            self.artifact(signals,"十个候选因子的年度信号")
            market,metadata=self.market_input(symbol,issuer["first"])
            root=self.part("backtest","依次计算净收益、买持基准、年度 CAPM 与交易成本敏感性",lambda p:self.subprocess([
                self.script(7,"research.py"),"run","--plan",plan,"--signals",signals,"--market",market,
                "--market-meta",metadata,"--out",p/"data"]),[self.factor,symbol,file_hash(market),file_hash(metadata),file_hash(signals),file_hash(plan)])
            results=root/"data"
            self.artifact(results/"primary/decisions.csv","各年调仓依据")
            self.artifact(results/"primary/annual.csv","完整年度收益区间")
            self.artifact(results/"primary/metrics.json","扣费策略与基准")
            self.artifact(results/"primary/regression.json","年度回归结果")
            report=self.part("report","生成带净值曲线和可追溯依据的研究报告",lambda p:self.subprocess([
                self.script(7,"report.py"),"--results",results,"--signals",signals,"--out",p/"研究报告.html"]),
                [file_hash(root/".checkpoint.json"),file_hash(signals)])
            self.artifact(report/"研究报告.html","完整因子研究报告")
            stat=load(results/"primary/regression.json")
            metrics=load(results/"primary/metrics.json")
            performance=metrics.get("portfolio",{})
            net=performance.get("net",{}).get("total_return")
            hold=performance.get("buyhold_net",{}).get("total_return")
            observation=(f"全期策略净收益 {net:+.2%}，同期买入持有 {hold:+.2%}。" if net is not None and hold is not None
                         else "本次样本没有可评估的交易窗口。")
            self.done(f"{symbol} · {self.factor}，年度回归有 {stat['n']} 个完整区间。{observation}")

    def select_symbol(self, issuer):
        tickers=[t for t in issuer["tickers"] if re.fullmatch(r"[A-Z0-9][A-Z0-9.\-]{0,15}",t)]
        target=(self.options.get("ticker") or issuer.get("query_symbol") or "").upper().replace(".","-")
        for symbol in tickers:
            if symbol.replace(".","-")==target:
                return symbol
        if not self.options.get("ticker") and len(tickers)==1:
            return tickers[0]
        if not tickers:
            raise EngineError("该 SEC 主体没有登记交易代码；前六步成果已生成，个股回测需要有可识别交易代码的证券。")
        raise EngineError("该主体有多个交易类别。请用 --ticker 指定一个交易代码后重试："+", ".join(tickers))

    def market_input(self, symbol, start):
        uploaded=self.options.get("market_csv")
        if not uploaded:
            root=self.part("market","对齐复权股票收益、美国市场和无风险日收益",lambda p:self.subprocess([
                APP/"skill_runner.py","market",self.skills[SKILLS[6]],symbol,start,p/"data"],market=True),symbol)
            return root/"data/market.csv",root/"data/provenance.json"
        supplied=(self.base/uploaded).resolve()
        inputs=(self.base/"inputs").resolve()
        if not supplied.is_relative_to(inputs) or not supplied.is_file() or supplied.suffix.lower()!=".csv":
            raise EngineError("请使用 --market-csv 传入本次研究的收益 CSV。")
        def import_csv(p):
            with supplied.open(encoding="utf-8-sig",newline="") as stream:
                reader=csv.DictReader(stream)
                if not {"date","stock_return","market_return","rf_return"}<=set(reader.fieldnames or []):
                    raise EngineError("行情表须含 date、stock_return、market_return 和 rf_return，收益用小数。")
                if "symbol" in reader.fieldnames and any(r["symbol"].upper()!=symbol for r in reader):
                    raise EngineError("收益文件中的交易代码与 SEC 登记证券不同。")
            shutil.copyfile(supplied,p/"market.csv")
            (p/"provenance.json").write_text(json.dumps({
                "symbol":symbol,"market_csv_sha256":file_hash(supplied),"source":"由本研究使用者提供的日总收益与市场基准",
                "units":"Decimal simple returns; the uploader supplies the stock, benchmark, cash and calendar."
            },ensure_ascii=False,indent=2),encoding="utf-8")
        # One import per uploaded version allows correcting invalid data before any backtest result is registered.
        checksum=file_hash(supplied)
        root=self.part("uploaded-"+checksum[:16],"校验并载入本次提供的总收益行情",import_csv,[symbol,checksum])
        return root/"market.csv",root/"provenance.json"


def execute(company, run_dir, credentials, emit, cancelled, options=None):
    workflow=Workflow(company,run_dir,credentials,emit,cancelled,options or {})
    try:
        return workflow.run()
    except (ValueError,OSError,KeyError,IndexError) as exc:
        raise EngineError(workflow.clean(exc)) from None
