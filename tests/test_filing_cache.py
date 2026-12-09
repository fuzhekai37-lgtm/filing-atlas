from importlib import import_module
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from skill_runner import cached_document


class FilingCacheTests(unittest.TestCase):
    def test_resume_checks_contents_and_redownloads_damaged_entry(self):
        scripts = Path(__file__).resolve().parents[1] / "skills/sec-ten-k/scripts"
        with patch.object(sys, "path", [str(scripts), *sys.path]):
            fetch = import_module("fetch_10k")
        client = Mock()
        body = b"<html><body>Form 10-K</body></html>"
        client.get_bytes.return_value = body
        url = "https://www.sec.gov/Archives/edgar/data/1318605/filing.htm"
        with tempfile.TemporaryDirectory() as tmp, patch("skill_runner.progress"):
            root = Path(tmp)
            cache = root / "cache"
            out = root / "filing.htm"
            args = (fetch, fetch.store_document, client, url, out, cache)
            original = cached_document(*args)
            out.unlink()
            self.assertEqual(cached_document(*args), original)
            self.assertEqual(out.read_bytes(), body)
            client.get_bytes.assert_called_once_with(url)
            next(cache.rglob("filing.htm")).write_bytes(b"x" * len(body))
            self.assertEqual(cached_document(*args), original)
            self.assertEqual(out.read_bytes(), body)
            self.assertEqual(client.get_bytes.call_count, 2)
