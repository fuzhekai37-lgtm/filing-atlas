from importlib import import_module
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


class RiskIntroductionTests(unittest.TestCase):
    def test_selected_passage_preserves_source_and_rejects_invalid_reference(self):
        scripts = Path(__file__).resolve().parents[1] / "skills/sec-risk-classify/scripts"
        with patch.object(sys, "path", [str(scripts), *sys.path]):
            pipeline = import_module("pipeline")
            source = {"id": "2016:001", "body": "First disclosure.\nA supplier’s delay may affect us."}
            taxonomy = {"categories": [{"id":"C01"}]}
            label = {"id":source["id"], "category_id":"C01", "reason_zh":"供应中断",
                     "review_reason_zh":"", "evidence_sentence":2}
            pipeline.check_labels({"items":[label]}, [source], taxonomy)
            self.assertEqual(label["evidence"], "A supplier’s delay may affect us.")
            label["evidence_sentence"] = 3
            with self.assertRaisesRegex(ValueError, "evidence_sentence"):
                pipeline.check_labels({"items":[label]}, [source], taxonomy)

    def test_emphasized_introduction_and_missing_risk_body(self):
        html = """<html><body><h2>Item 1A. Risk Factors</h2>
        <p><i>You should carefully consider the risks described below together
        with the other information set forth in this report.</i></p>
        <p><b>Risks Related to Our Business</b></p>
        <p><i>We may lose a key supplier.</i></p>{body}
        <p><i>Higher interest rates may increase borrowing costs.</i></p>
        <p>Our credit line bears a floating interest rate.</p>
        <h2>Item 1B. Unresolved Staff Comments</h2></body></html>"""
        with tempfile.TemporaryDirectory() as d:
            filing = Path(d) / "report.htm"
            for skill in ("sec-risk-classify", "sec-product-risk"):
                extract = import_module(f"skills.{skill}.scripts.extract_risks")
                with self.subTest(skill=skill):
                    filing.write_text(html.format(body="<p>Suppliers have limited capacity.</p>"), encoding="utf-8")
                    risks = extract.risks_from(filing)
                    self.assertEqual(len(risks), 2)
                    self.assertEqual(risks[0], ("We may lose a key supplier.", "Suppliers have limited capacity."))
                    filing.write_text(html.format(body=""), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "Missing source body"):
                        extract.risks_from(filing)
