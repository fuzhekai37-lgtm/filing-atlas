"""Run all seven Filing Atlas research skills from a terminal."""
import argparse
from contextlib import contextmanager
from datetime import datetime
import getpass
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import warnings

from engine import EngineError, Workflow, file_hash, sec_identity
from model_provider import ModelClient, ModelError, NAMES, select_provider


def arguments(argv=None):
    parser = argparse.ArgumentParser(description="Filing Atlas · SEC 十年年报研究")
    parser.add_argument("--provider", choices=list(NAMES), help="API 服务商，默认 DeepSeek，识别 sk-proj-、sk-ant- 前缀")
    parser.add_argument("--model", help="指定已授权的文本模型，省略时按服务商模型列表自动选择")
    parser.add_argument("--factor", choices=[f"F{i:02d}" for i in range(1, 11)], help="主因子，默认 F01")
    parser.add_argument("--ticker", help="多类别股票的交易代码，如 GOOG")
    parser.add_argument("--market-csv", type=Path, help="导入四列日收益数据，默认自动获取")
    parser.add_argument("--resume", type=Path, metavar="RUN_DIR", help="恢复之前中断的运行")
    parser.add_argument("--configure-sec", action="store_true", help="设置或更新本机 SEC 请求使用的机构和联系邮箱，然后退出")
    return parser.parse_args(argv)


@contextmanager
def own_run(directory):
    """Keep one writer per run. The OS releases the lock if a process exits."""
    with (directory / ".run.lock").open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise EngineError("该研究正在另一个终端运行。") from None
        yield


def emit(stage, kind, message, **details):
    labels = {"start": "开始", "progress": "进度", "artifact": "文件", "done": "完成"}
    suffix = "  " + details["path"] if details.get("path") else ""
    print(f"[{stage}/7 {labels.get(kind, kind)}] {message}{suffix}", flush=True)


def save_record(directory, record):
    temporary = directory / "research.json.tmp"
    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(directory / "research.json")


def main(argv=None):
    args = arguments(argv)
    directory = None
    try:
        if args.configure_sec:
            sec_identity.configure_contact()
            print("已保存 SEC 联系信息。")
            return 0
        record = {}
        if args.resume:
            directory = args.resume.resolve()
            manifest = directory / "research.json"
            if not manifest.is_file():
                raise EngineError("--resume 请指向包含 research.json 的运行目录。")
            record = json.loads(manifest.read_text(encoding="utf-8"))
        intended_provider = args.provider or record.get("provider")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            hint = NAMES.get(intended_provider, "默认 DeepSeek")
            key = getpass.getpass(f"API Key（{hint}，输入隐藏）: ").strip()
        provider = select_provider(key, intended_provider)
        if args.resume:
            company = record["company"]
            if provider != record["provider"] or (args.model and args.model != record["model"]) or (
                    args.factor and args.factor != record["factor"]):
                raise EngineError("续跑须使用原服务商、模型与因子。")
        else:
            company = input("公司名称、股票代码或 CIK: ").strip()
        if not company or len(company) > 160 or any(ord(c) < 32 for c in company):
            raise EngineError("请输入有效的公司名称、股票代码或 CIK。")
        factor = args.factor or record.get("factor", "F01")
        market = args.market_csv.resolve(strict=True) if args.market_csv else None
        if market and (not market.is_file() or market.suffix.lower() != ".csv"):
            raise EngineError("--market-csv 请指定一个收益 CSV 文件。")
        model = ModelClient(provider, key).choose_model(args.model or record.get("model"))
        if directory is None:
            root = Path("runs").resolve()
            root.mkdir(exist_ok=True)
            prefix = datetime.now().strftime("%Y%m%d-%H%M%S-")
            directory = Path(tempfile.mkdtemp(prefix=prefix, dir=root))
        print(f"研究目录  {directory}\n研究配置  {company} · {NAMES[provider]} / {model} · {factor}", flush=True)
        with own_run(directory):
            if args.resume and json.loads(manifest.read_text(encoding="utf-8")) != record:
                raise EngineError("另一个终端已更新运行配置，请重新续跑。")
            options = {"factor": factor, "ticker": args.ticker or record.get("ticker")}
            plan_file = directory / "steps/07/plan/plan.json"
            if plan_file.exists():
                plan = json.loads(plan_file.read_text(encoding="utf-8"))
                frozen_ticker = plan["symbol"].upper().replace(".", "-")
                if options["ticker"] and options["ticker"].upper().replace(".", "-") != frozen_ticker:
                    raise EngineError("研究方案已冻结交易代码，请新建运行以更换代码。")
                options["ticker"] = plan["symbol"]
            local_csv = directory / "inputs/market.csv"
            if market:
                identical = local_csv.exists() and file_hash(local_csv) == file_hash(market)
                if not identical and (directory / "steps/07/backtest/.checkpoint.json").is_file():
                    raise EngineError("回测结果已生成，请新建研究以更换行情来源。")
                local_csv.parent.mkdir(exist_ok=True)
                if not identical:
                    temporary = local_csv.with_suffix(".tmp")
                    shutil.copyfile(market, temporary)
                    temporary.replace(local_csv)
            if local_csv.is_file():
                options["market_csv"] = "inputs/market.csv"
            record = {"company": company, "provider": provider, "model": model, **options}
            save_record(directory, record)
            credentials = {"provider": provider, "model": model, "api_key": key}
            workflow = Workflow(company, directory, credentials, emit, lambda: False, options)
            try:
                workflow.run()
            finally:
                if plan_file.is_file():
                    symbol = json.loads(plan_file.read_text(encoding="utf-8"))["symbol"]
                    if record["ticker"] != symbol:
                        record["ticker"] = symbol
                        save_record(directory, record)
        print(f"完整研究报告  {directory / 'steps/07/report/研究报告.html'}")
        return 0
    except getpass.GetPassWarning:
        print("请在支持隐藏输入的交互式终端中运行 python run.py。", file=sys.stderr)
    except KeyboardInterrupt:
        print("\n运行已停止。", file=sys.stderr)
    except EOFError:
        print("输入已结束。", file=sys.stderr)
    except (ModelError, EngineError, OSError, ValueError, KeyError) as error:
        detail = str(error)
        if 'key' in locals() and key:
            detail = detail.replace(key, "[已隐藏]")
        print(f"研究未完成  {detail}", file=sys.stderr)
    if directory and (directory / "research.json").is_file():
        print(f'续跑命令  python run.py --resume "{directory}"', file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
