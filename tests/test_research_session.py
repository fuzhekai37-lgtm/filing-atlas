from contextlib import redirect_stdout
import io
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

import research_session
import run


class ResearchSessionTests(unittest.TestCase):
    def test_agent_can_repair_and_resume_the_original_process_without_a_key(self):
        # A separate process uses the public CLI. Only the model and research work are doubles.
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            for file in ("run.py", "research_session.py", "model_provider.py"):
                shutil.copy2(Path(run.__file__).with_name(file), project / file)
            (project / "sec_identity.py").write_text("", encoding="utf-8")
            fake_engine = project / "engine.py"
            fake_engine.write_text(textwrap.dedent("""\
                import sec_identity
                class Workflow:
                    def __init__(self, company, directory, credentials, event, cancelled, options):
                        self.root, self.key, self.event = directory, credentials["api_key"], event
                    def run(self):
                        self.event(4, "start", "test")
                        marker = self.root / "first-pass"
                        if not marker.exists():
                            marker.write_text("checkpoint")
                        raise ValueError("Fixture error " + self.key)
                """), encoding="utf-8")
            # Discovery stays offline even when the supervisor reloads provider code.
            with (project / "model_provider.py").open("a", encoding="utf-8") as provider:
                provider.write('\nModelClient.choose_model = lambda self, requested: "test-model"\n')
            launcher = textwrap.dedent("""\
                import run
                def prompt(provider):
                    print("KEY_PROMPT", flush=True)
                    return input()
                run.input_key = prompt
                raise SystemExit(run.main(["--provider","deepseek"]))
                """)
            env = {**os.environ, "PYTHONUTF8":"1", "PYTHONDONTWRITEBYTECODE":"1"}
            key = "private-fixture-value"
            proc = subprocess.Popen([sys.executable, "-u", "-c", launcher], cwd=project,
                                    env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, encoding="utf-8")
            try:
                proc.stdin.write(key + "\nTSLA\n")
                proc.stdin.flush()
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    paths = list(project.glob("runs/*/session.json"))
                    if paths and research_session.read_json(paths[0])["state"] == "needs_agent":
                        break
                    if proc.poll() is not None:
                        self.fail(proc.stdout.read())
                    time.sleep(0.05)
                else:
                    self.fail("Owner did not publish a repair request.")
                directory = paths[0].parent
                paused = research_session.read_json(paths[0])
                self.assertEqual(paused["stage"], 4)
                self.assertNotIn(key, paused["error"])
                cli = [sys.executable, "run.py", "--resume", str(directory)]
                wrong = subprocess.run([*cli, "--factor", "F02"], cwd=project, env=env,
                                       capture_output=True, text=True, encoding="utf-8", timeout=10)
                self.assertNotEqual(wrong.returncode, 0)
                self.assertEqual(research_session.read_json(paths[0])["state"], "needs_agent")
                fixed = fake_engine.read_text(encoding="utf-8").split('        raise ValueError')[0]
                fake_engine.write_text(fixed + '        assert self.key and marker.read_text() == "checkpoint"\n',
                                       encoding="utf-8")
                wake_env = {**env, "PYTHONIOENCODING":"cp1252"} if os.name == "nt" else env
                wake = subprocess.run([*cli, "--ticker", "TSLA"], cwd=project, env=wake_env, stdin=subprocess.DEVNULL,
                                      capture_output=True, text=True, encoding="utf-8", timeout=10)
                self.assertEqual(wake.returncode, 0, wake.stderr)
                self.assertNotIn("API Key", wake.stdout + wake.stderr)
                log, _ = proc.communicate(timeout=15)
                self.assertEqual(proc.returncode, 0, log)
                self.assertEqual(log.count("KEY_PROMPT"), 1)
                self.assertNotIn(key, log)
                final = research_session.read_json(paths[0])
                self.assertEqual((final["state"], final["attempt"]), ("complete", 2))
                self.assertEqual(research_session.read_json(directory / "research.json")["ticker"], "TSLA")
                self.assertEqual(len(list((project / "runs").iterdir())), 1)
                for file in directory.rglob("*"):
                    if file.is_file():
                        self.assertNotIn(key.encode(), file.read_bytes())
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=10)
                proc.stdin.close()
                proc.stdout.close()

    def test_cooldown_and_duplicate_requests_do_not_start_extra_attempts(self):
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(io.StringIO()):
            directory = Path(temp)
            session = research_session.ResearchSession(directory)
            message = "SEC limited requests. Stop requests for at least 901 seconds."
            for n in range(2):
                with patch("time.time", return_value=10):
                    self.assertEqual(session.recover(message), {})
                self.assertEqual(research_session.read_json(session.path)["retry_at"], 911)
                research_session.request_resume(directory, {})
                self.assertFalse(list(directory.glob(".continue-*")))
                with patch("time.time", return_value=11), patch("time.sleep") as sleep:
                    research_session.ResearchSession(directory).wait_cooldown()
                    sleep.assert_called_once_with(900)
            def wake(_):
                self.assertEqual(research_session.read_json(session.path)["state"], "needs_agent")
                research_session.request_resume(directory, {"ticker":"GOOG"})
                research_session.request_resume(directory, {"ticker":"GOOGL"})
            with patch("time.sleep", side_effect=wake):
                self.assertEqual(session.recover(message), {"ticker":"GOOG"})
            self.assertEqual(research_session.read_json(session.path)["state"], "resuming")
            self.assertFalse(list(directory.glob(".continue-*")))

    def test_account_block_waits_for_resolution_without_automatic_calls(self):
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(io.StringIO()):
            directory = Path(temp)
            session = research_session.ResearchSession(directory)
            def account_ready(_):
                self.assertEqual(research_session.read_json(session.path)["state"], "needs_user")
                research_session.request_resume(directory, {})
            with patch("time.sleep", side_effect=account_ready):
                self.assertEqual(session.recover("DeepSeek 账户额度不足。（HTTP 402）"), {})
            self.assertFalse(session.retries)

    def test_only_a_rejected_credential_requires_a_replacement(self):
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(io.StringIO()):
            directory = Path(temp)
            research_session.write_json(directory / "research.json", {"provider":"deepseek"})
            refused = RuntimeError("DeepSeek 未通过密钥验证。（HTTP 401）")
            with patch.object(run, "run_attempt", side_effect=[refused, None]) as attempts, \
                    patch.object(run, "input_key", return_value="replacement-fixture") as prompt:
                self.assertEqual(run.supervise(directory, "expired-fixture", {}), 0)
                prompt.assert_called_once_with("deepseek")
                self.assertEqual([c.args[1] for c in attempts.call_args_list],
                                 ["expired-fixture", "replacement-fixture"])
