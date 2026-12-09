"""Run all seven Filing Atlas research skills from a terminal."""
import argparse
from datetime import datetime
import getpass
import importlib
import os
from pathlib import Path
import shutil
import sys
import tempfile
import warnings

import engine
import model_provider
from research_session import ResearchSession, RunBusy, own_run, read_json, request_resume, write_json


def arguments(argv=None):
    parser = argparse.ArgumentParser(description="Filing Atlas · SEC 十年年报研究")
    parser.add_argument("--provider", choices=list(model_provider.NAMES), help="API 服务商，默认 DeepSeek，识别 sk-proj-、sk-ant- 前缀")
    parser.add_argument("--model", help="指定已授权的文本模型，省略时按服务商模型列表自动选择")
    parser.add_argument("--factor", choices=[f"F{i:02d}" for i in range(1, 11)], help="主因子，默认 F01")
    parser.add_argument("--ticker", help="多类别股票的交易代码，如 GOOG")
    parser.add_argument("--market-csv", type=Path, help="导入四列日收益数据，默认自动获取")
    parser.add_argument("--resume", type=Path, metavar="RUN_DIR", help="唤醒原研究会话，或在原终端关闭后重新启动")
    parser.add_argument("--configure-sec", action="store_true", help="设置或更新本机 SEC 请求使用的机构和联系邮箱，然后退出")
    return parser.parse_args(argv)


def emit(stage, kind, message, **details):
    labels = {"start": "开始", "progress": "进度", "artifact": "文件", "done": "完成"}
    suffix = "  " + details["path"] if details.get("path") else ""
    print(f"[{stage}/7 {labels.get(kind, kind)}] {message}{suffix}", flush=True)


def input_key(provider):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        hint = model_provider.NAMES.get(provider, "默认 DeepSeek")
        return getpass.getpass(f"API Key（{hint}，输入隐藏）: ").strip()


def resume_options(args, record):
    for name in ("provider", "model", "factor"):
        value = getattr(args, name)
        if record and value and value != record.get(name):
            raise ValueError("续跑须使用原服务商、模型与因子。")
    options = {}
    if args.ticker:
        options["ticker"] = args.ticker
    if args.market_csv:
        path = args.market_csv.resolve(strict=True)
        if not path.is_file() or path.suffix.lower() != ".csv":
            raise ValueError("--market-csv 请指定一个收益 CSV 文件。")
        options["market_csv"] = str(path)
    return options


def run_attempt(directory, key, overrides, event):
    manifest = directory / "research.json"
    record = read_json(manifest)
    options = {"factor": record["factor"], "ticker": overrides.get("ticker") or record.get("ticker")}
    plan_file = directory / "steps/07/plan/plan.json"
    if plan_file.exists():
        symbol = read_json(plan_file)["symbol"]
        if options["ticker"] and options["ticker"].upper().replace(".", "-") != symbol.upper().replace(".", "-"):
            raise ValueError("研究方案已冻结交易代码，请新建运行以更换代码。")
        options["ticker"] = symbol
    local_csv = directory / "inputs/market.csv"
    if overrides.get("market_csv"):
        market = Path(overrides["market_csv"])
        if not market.is_file() or market.suffix.lower() != ".csv":
            raise ValueError("--market-csv 请指定一个收益 CSV 文件。")
        if not local_csv.exists() or engine.file_hash(local_csv) != engine.file_hash(market):
            if (directory / "steps/07/backtest/.checkpoint.json").is_file():
                raise ValueError("回测结果已生成，请新建研究以更换行情来源。")
            local_csv.parent.mkdir(exist_ok=True)
            temporary = local_csv.with_suffix(".tmp")
            shutil.copyfile(market, temporary)
            temporary.replace(local_csv)
    if local_csv.is_file():
        options["market_csv"] = "inputs/market.csv"
    provider = record["provider"]
    model = model_provider.ModelClient(provider, key).choose_model(record.get("model"))
    record.update(model=model, **options)
    write_json(manifest, record)
    print(f"研究配置  {record['company']} · {model_provider.NAMES[provider]} / {model} · {options['factor']}", flush=True)
    credentials = {"provider": provider, "model": model, "api_key": key}
    workflow = engine.Workflow(record["company"], directory, credentials, event, lambda: False, options)
    try:
        workflow.run()
    finally:
        if plan_file.is_file():
            symbol = read_json(plan_file)["symbol"]
            if record["ticker"] != symbol:
                record["ticker"] = symbol
                write_json(manifest, record)


def supervise(directory, key, options):
    session = ResearchSession(directory)

    def event(stage, kind, message, **details):
        if kind == "start":
            session.stage_started(stage)
        emit(stage, kind, message, **details)

    try:
        while True:
            session.wait_cooldown()
            session.attempt += 1
            session.stage_started(0)
            try:
                if session.attempt > 1:
                    # Skill scripts already use fresh subprocesses. Pick up local engine fixes too.
                    importlib.invalidate_caches()
                    importlib.reload(engine.sec_identity)
                    importlib.reload(engine)
                    importlib.reload(model_provider)
                run_attempt(directory, key, options, event)
            except (EOFError, getpass.GetPassWarning):
                raise
            except Exception as error:
                message = (str(error) or type(error).__name__).replace(key, "[已隐藏]")[:2000]
                if message in {f"{name} 未通过密钥验证。（HTTP 401）" for name in model_provider.NAMES.values()}:
                    session.status("needs_user", error=message, action="replace_key")
                    print("服务商拒绝了当前 API Key。请在本窗口输入有效的密钥。", flush=True)
                    provider = read_json(directory / "research.json")["provider"]
                    key = input_key(provider)
                    model_provider.select_provider(key, provider)
                    continue
                changes = session.recover(message)
                options.update(changes)
                continue
            session.status("complete")
            print(f"完整研究报告  {directory / 'steps/07/report/研究报告.html'}")
            return 0
    finally:
        if session.path.is_file() and read_json(session.path).get("state") != "complete":
            session.status("stopped", retry_at=session.retry_at)


def main(argv=None):
    args = arguments(argv)
    directory = None
    try:
        if args.configure_sec:
            engine.sec_identity.configure_contact()
            print("已保存 SEC 联系信息。")
            return 0
        if args.resume:
            directory = args.resume.resolve()
            manifest = directory / "research.json"
            if not manifest.is_file():
                raise ValueError("--resume 请指向包含 research.json 的运行目录。")
            try:
                with own_run(directory):
                    record = read_json(manifest)
                    options = resume_options(args, record)
                    session = ResearchSession(directory)
                    session.status("starting", retry_at=session.retry_at)
                    try:
                        key = input_key(record["provider"])
                        model_provider.select_provider(key, record["provider"])
                    except BaseException:
                        session.status("stopped", retry_at=session.retry_at)
                        raise
                    print(f"研究目录  {directory}", flush=True)
                    return supervise(directory, key, options)
            except RunBusy:
                options = resume_options(args, read_json(manifest))
                request_resume(directory, options)
                return 0

        options = resume_options(args, {})
        key = input_key(args.provider)
        provider = model_provider.select_provider(key, args.provider)
        company = input("公司名称、股票代码或 CIK: ").strip()
        if not company or len(company) > 160 or any(ord(c) < 32 for c in company):
            raise ValueError("请输入有效的公司名称、股票代码或 CIK。")
        root = Path("runs").resolve()
        root.mkdir(exist_ok=True)
        prefix = datetime.now().strftime("%Y%m%d-%H%M%S-")
        directory = Path(tempfile.mkdtemp(prefix=prefix, dir=root))
        with own_run(directory):
            write_json(directory / "research.json", {"company": company, "provider": provider,
                       "model": args.model, "factor": args.factor or "F01", "ticker": args.ticker})
            print(f"研究目录  {directory}", flush=True)
            return supervise(directory, key, options)
    except getpass.GetPassWarning:
        print("请在支持隐藏输入的交互式终端中运行 python run.py。", file=sys.stderr)
    except KeyboardInterrupt:
        print("\n运行已停止。", file=sys.stderr)
    except EOFError:
        print("输入已结束。", file=sys.stderr)
    except (model_provider.ModelError, OSError, ValueError, KeyError) as error:
        detail = str(error)
        if 'key' in locals() and key:
            detail = detail.replace(key, "[已隐藏]")
        print(f"研究未完成  {detail}", file=sys.stderr)
    if directory and (directory / "research.json").is_file():
        print(f'续跑命令  python run.py --resume "{directory}"', file=sys.stderr)
    return 1


if __name__ == "__main__":
    if os.name == "nt":
        for stream in (sys.stdout, sys.stderr):
            if not stream.isatty():
                stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
