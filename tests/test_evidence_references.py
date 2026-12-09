from importlib import import_module
import unittest


class EvidenceReferenceTests(unittest.TestCase):
    def test_ai_label_and_quote_must_belong_to_current_product(self):
        semantic = import_module("skills.sec-ai-adoption.scripts.semantic")
        product = {"id":"a", "year":"2020-12-31", "name":"Example",
                   "paragraphs":[{"n":4,"text":"A vehicle. It uses computer vision."}]}
        row = {"id":"a", "label":1, "kind":semantic.DIRECT, "reason":"提供视觉识别",
               "source_packet":"S1", "evidence_sentence":2, "uncertain":False}

        def call(prompt):
            return {"rows":[row]}

        result = semantic._classify_batch([product], call, False, "")
        self.assertEqual(result[0]["quote"], "It uses computer vision.")
        self.assertEqual(result[0]["paragraph"], 4)
        row["source_packet"] = "S2"
        with self.assertRaisesRegex(ValueError, "allowed source packet"):
            semantic._classify_batch([product], call, False, "")
        row.update(source_packet="S1", kind=semantic.NO)
        with self.assertRaisesRegex(ValueError, "label and kind"):
            semantic._classify_batch([product], call, False, "")

    def test_trend_excerpts_preserve_source_year_and_word_limit(self):
        explain = import_module("skills.sec-risk-trends.scripts.explain")
        body = " ".join(f"word{i}" for i in range(45)) + ". Next sentence."
        excerpts = explain.excerpts(body)
        self.assertTrue(all(part in body and len(part.split()) <= 25 for part in excerpts))
        self.assertEqual(" ".join(excerpts), body)
        items = [dict(id=year, report_date=year, category_id="C01", source_url="url",
                      heading="heading", body=body) for year in ("2020", "2021")]
        event = {"previous_report_date":"2020", "report_date":"2021"}
        result = {"title_zh":"title", "explanation_zh":"analysis", "caveat_zh":"",
                  "before":{"id":"2020","excerpt_number":1}, "after":{"id":"2021","excerpt_number":2}}
        self.assertEqual(explain.check_result(result, event, items)["after"]["quote"], excerpts[1])
        result["after"]["id"] = "2020"
        with self.assertRaises(ValueError):
            explain.check_result(result, event, items)

    def test_signed_pair_checks_product_evidence_and_risk_topic(self):
        judge = import_module("skills.sec-product-risk.scripts.judge")
        product = {"pid":"p", judge.PRODUCT_QUOTES[0]:"A new delivery route."}
        risks = {"r":{"category_id":"C01", "body":"Operating risks. The route may close."}}
        values = ["p","C01",1,"交付风险增加",1,"r",2,False]
        row, issue = judge._read_pair(values, product, "C01", risks)
        self.assertIsNone(issue)
        self.assertEqual(row["product_quote"], product[judge.PRODUCT_QUOTES[0]])
        self.assertEqual(row["risk_quote"], "The route may close.")
        self.assertIsNotNone(judge._read_pair(values, product, "C02", risks)[1])
        values[4] = 2
        self.assertIsNotNone(judge._read_pair(values, product, "C01", risks)[1])
