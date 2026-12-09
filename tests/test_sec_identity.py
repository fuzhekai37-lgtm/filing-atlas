import io
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch

import run
from engine import Workflow, sec_identity


class SecIdentityTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        temp = stack.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(temp)
        self.config = self.root / "profile/sec-contact.json"
        stack.enter_context(patch.object(sec_identity, "contact_file", return_value=self.config))
        stack.enter_context(patch.dict(os.environ, {}, clear=False))
        for name in ("SEC_USER_AGENT", "EDGAR_IDENTITY"):
            os.environ.pop(name, None)
        stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(redirect_stderr(io.StringIO()))

    def workflow(self):
        return Workflow("MSFT", self.root / "run", {"provider": "deepseek", "model": "test",
                        "api_key": "test-key"}, lambda *a, **k: None, lambda: False, {})

    def test_first_download_builds_request_and_resume_reuses_identity(self):
        answers = ["", "Example University", "invalid", "contact+sec@example.org"]
        workflow = self.workflow()
        with patch.object(sys.stdin, "isatty", return_value=True), patch("builtins.input", side_effect=answers):
            child = workflow.env(sec=True)
        agent = "Example University contact+sec@example.org"
        self.assertEqual(child["SEC_USER_AGENT"], agent)
        self.assertNotIn("FILING_ATLAS_API_KEY", child)
        self.assertNotIn("SEC_USER_AGENT", workflow.env(model=True))
        with patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
            self.assertEqual(self.workflow().env(sec=True)["SEC_USER_AGENT"], agent)

        scripts = Path(run.__file__).parent / "skills/sec-ten-k/scripts"
        with patch.object(sys, "path", [str(scripts), *sys.path]):
            from sec_http import SecClient
        client = SecClient(child["SEC_USER_AGENT"])
        with patch.object(client._opener, "open") as opened:
            response = opened.return_value.__enter__.return_value
            response.status, response.headers = 200, {}
            response.read.return_value = b"{}"
            client.get_json("https://data.sec.gov/submissions/CIK0000789019.json")
            req = opened.call_args.args[0]
            self.assertEqual(req.get_header("User-agent"), agent)

    def test_update_without_model_key_and_environment_precedence(self):
        for org in ("Old Lab", "New Lab"):
            with patch("builtins.input", side_effect=[org, "ops@example.org"]):
                self.assertEqual(run.main(["--configure-sec"]), 0)
        self.assertEqual(sec_identity.resolve_user_agent(), "New Lab ops@example.org")
        os.environ["EDGAR_IDENTITY"] = "Team One a@example.org"
        os.environ["SEC_USER_AGENT"] = "Team Two b@example.org"
        self.assertEqual(sec_identity.resolve_user_agent(), os.environ["SEC_USER_AGENT"])
        self.assertEqual(sec_identity.resolve_user_agent("Team Three c@example.org"), "Team Three c@example.org")

    def test_invalid_or_missing_contact_fails_before_network_access(self):
        for unsafe in ("Org\r\nX-Header: value a@example.org", "Nobody", "a@example.org"):
            with self.subTest(unsafe=unsafe), self.assertRaises(ValueError):
                sec_identity.resolve_user_agent(unsafe)
        with self.assertRaisesRegex(ValueError, "configure-sec"):
            sec_identity.resolve_user_agent()
        self.assertFalse(self.config.exists())
