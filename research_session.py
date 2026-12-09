"""Coordinate one in-memory research session and credential-free requests to resume it."""
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import re
import tempfile
import time
from uuid import uuid4


class RunBusy(Exception):
    pass


@contextmanager
def own_run(directory):
    """The OS releases this single-writer lock even if the owner exits unexpectedly."""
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
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            raise RunBusy() from None
        yield


def write_json(path, value, *, exclusive=False):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as f:
            tmp = Path(f.name)
            json.dump(value, f, ensure_ascii=False, indent=2)
        if exclusive:
            os.link(tmp, path)
        else:
            # A status reader on Windows may hold the target open for a few milliseconds.
            for attempt in range(6):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:
                    if os.name != "nt" or attempt == 5:
                        raise
                    time.sleep(0.04)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def request_resume(directory, options):
    """Wake only the specific pause observed by this caller. Two requests cannot replace each other."""
    path = directory / "session.json"
    state = read_json(path) if path.is_file() else {}
    if state.get("action") == "replace_key":
        print("请在原终端的隐藏输入框更换已被服务商拒绝的密钥。")
        return
    if state.get("state") not in ("needs_agent", "needs_user"):
        print("原会话正在运行或等待自动重试。请查看 session.json 跟进进度。")
        return
    pause = state["pause_id"]
    if not re.fullmatch("[0-9a-f]{32}", pause):
        raise ValueError("会话状态中的暂停编号无效。")
    try:
        write_json(directory / f".continue-{pause}.json", options, exclusive=True)
    except FileExistsError:
        print("本次暂停已有续跑请求。")
        return
    print("已向原会话提交续跑请求。请查看原终端或 session.json 确认结果。")


def retry_delay(message, attempt):
    if re.search(r"SEC (?:limited requests|reports a rate limit)", message, re.I):
        wait = re.search(r"at least (\d+) (seconds?|minutes?)", message, re.I)
        if not wait:
            return 600
        unit = 60 if wait[2].lower().startswith("minute") else 1
        return max(600, int(wait[1]) * unit)
    if re.search(r"timed?\s*out|WinError 10060|连接.{0,25}(?:中断或超时|超时)|HTTP (?:408|429|500|502|503|504)\b", message, re.I):
        return 5 * (2 ** min(attempt, 1))
    return None


class ResearchSession:
    def __init__(self, directory):
        self.directory = directory
        self.path = directory / "session.json"
        previous = read_json(self.path) if self.path.exists() else {}
        self.retry_at = previous.get("retry_at", 0)
        self.attempt = 0
        self.stage = 0
        self.retries = {}

    def status(self, state, **details):
        write_json(self.path, dict(state=state, attempt=self.attempt, stage=self.stage, **details))

    def stage_started(self, stage):
        self.stage = stage
        self.status("running")

    def wait_cooldown(self):
        remaining = self.retry_at - time.time()
        if remaining > 0:
            previous = read_json(self.path) if self.path.is_file() else {}
            if previous.get("state") != "retry_wait":
                self.status("retry_wait", retry_at=self.retry_at, error=previous.get("error", ""))
            time.sleep(remaining)
        self.retry_at = 0

    def recover(self, message):
        print(f"研究暂停  {message}", flush=True)
        used = self.retries.get(self.stage, 0)
        delay = retry_delay(message, used)
        if delay is not None:
            self.retry_at = time.time() + delay
            if used < 2:
                self.retries[self.stage] = used + 1
                self.status("retry_wait", error=message, retry_at=self.retry_at)
                print(f"暂时性错误，{delay} 秒后从原目录自动重试（{used + 1}/2）。", flush=True)
                return {}

        needs_user = re.search(r"HTTP (?:401|402)\b|未通过密钥验证|账户额度不足|拒绝访问此模型|"
                               r"多个交易类别|请指定代码或 CIK|没有原始 Form 10-K", message)
        state = "needs_user" if needs_user else "needs_agent"
        pause = uuid4().hex
        signal = self.directory / f".continue-{pause}.json"
        self.status(state, error=message, pause_id=pause, retry_at=self.retry_at)
        action = "等待账户或研究对象确认" if needs_user else "等待 Agent 排查并续跑"
        print(f'{action}。请保持本窗口开启。\n续跑命令  python run.py --resume "{self.directory}"', flush=True)
        try:
            while not signal.is_file():
                time.sleep(0.3)
            changes = read_json(signal)
            self.status("resuming", retry_at=self.retry_at)
            return changes
        finally:
            signal.unlink(missing_ok=True)
