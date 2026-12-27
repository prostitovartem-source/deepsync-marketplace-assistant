import csv
from dataclasses import replace
from xml.etree import ElementTree
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import analytics
import integrations
import report


ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "data" / "demo.csv"
KEY_ENV = {"AITUNNEL_API_KEY": "test-key-not-a-secret"}
TELEGRAM_ENV = {
    "TELEGRAM_BOT_TOKEN": "123456:test-token-not-a-secret",
    "TELEGRAM_CHAT_ID": "-100123",
}


def demo_records():
    with DEMO.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        return reader.fieldnames, list(reader)


def write_csv(path, fieldnames, records):
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(records)


def run_report(*args):
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        status = report.main(list(args))
    return status, stdout.getvalue(), stderr.getvalue()


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.config = analytics.load_config(ROOT / "config.toml")

    def test_demo_matches_independent_calculations(self):
        fields, records = demo_records()
        self.assertIn("orders", fields)
        self.assertIn("units_sold", fields)
        self.assertEqual(len(records), 36)
        self.assertEqual(len({row["sku"] for row in records}), 12)
        data = analytics.analyze(analytics.load_csv(DEMO), self.config)
        cards = {card.sku: card for card in data.cards}

        lamp = cards["LAMP-01"]
        self.assertEqual((lamp.prior_units, lamp.units_sold), (20, 12))
        self.assertEqual(lamp.drop_pct, Decimal("-40"))
        self.assertEqual(lamp.ad_ratio_pct, Decimal("10"))
        self.assertEqual(lamp.coverage_days.quantize(Decimal("0.01")), Decimal("5.77"))
        self.assertEqual(set(lamp.signals), {"sales_drop", "low_stock"})

        mug = next(row for row in records if row["sku"] == "MUG-02" and row["date"] == str(data.date))
        self.assertEqual((mug["orders"], mug["units_sold"]), ("8", "10"))
        self.assertNotIn("MUG-02", cards)  # 750/5000 = 15%, 70/10 = 7 days.

        towel = cards["TOWEL-03"]
        self.assertEqual(towel.drop_pct, Decimal("-100"))
        self.assertEqual(towel.ad_spend, Decimal("400"))
        self.assertEqual(towel.coverage_days, Decimal("5"))
        self.assertIsNone(towel.ad_ratio_pct)
        self.assertEqual(set(towel.signals), {"sales_drop", "low_stock", "ad_without_revenue"})

        self.assertNotIn("BOX-04", cards)
        self.assertNotIn("HANGER-12", cards)
        self.assertIn("sales_drop", cards["PILLOW-11"].signals)  # 10 → 8.
        self.assertEqual(data.cards[0].sku, "VASE-10")
        self.assertTrue(data.cards[0].urgent)
        latest = [row for row in records if row["date"] == str(data.date)]
        self.assertEqual(data.revenue, sum(Decimal(row["revenue_rub"]) for row in latest))
        self.assertEqual(data.ad_spend, sum(Decimal(row["ad_spend_rub"]) for row in latest))
        self.assertEqual(data.units_sold, sum(int(row["units_sold"]) for row in latest))

    def test_thresholds_use_values_before_display_rounding(self):
        fields, records = demo_records()
        latest = max(row["date"] for row in records)
        mug = next(row for row in records if row["date"] == latest and row["sku"] == "MUG-02")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "threshold.csv"
            for ad_spend, remaining, expected in (
                ("749.99", "71", set()),
                ("750.00", "70", set()),
                ("750.01", "69", {"low_stock", "high_ad_ratio"}),
            ):
                with self.subTest(ad_spend=ad_spend, remaining=remaining):
                    mug.update(ad_spend_rub=ad_spend, stock_units_eod=remaining)
                    write_csv(path, fields, records)
                    data = analytics.analyze(analytics.load_csv(path), self.config)
                    mug_card = next((card for card in data.cards if card.sku == "MUG-02"), None)
                    self.assertEqual(set(mug_card.signals) if mug_card else set(), expected)

    def test_invalid_csv_rows_fail_validation(self):
        fields, records = demo_records()
        invalid_files = {
            "duplicate key": records + [records[0]],
            "missing SKU per date": records[1:],
            "negative stock": [dict(records[0], stock_units_eod="-1")] + records[1:],
            "NaN revenue": [dict(records[0], revenue_rub="NaN")] + records[1:],
            "infinite spend": [dict(records[0], ad_spend_rub="Infinity")] + records[1:],
            "empty field": [dict(records[0], units_sold="")] + records[1:],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.csv"
            for case, invalid in invalid_files.items():
                with self.subTest(case=case):
                    write_csv(path, fields, invalid)
                    with self.assertRaises(analytics.InputError):
                        analytics.load_csv(path)

    def test_accepts_two_days_but_rejects_nonconsecutive_days(self):
        fields, records = demo_records()
        first, middle, _ = sorted({row["date"] for row in records})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "days.csv"
            write_csv(path, fields, [row for row in records if row["date"] != first])
            self.assertEqual(len(analytics.load_csv(path)), 24)
            write_csv(path, fields, [row for row in records if row["date"] != middle])
            with self.assertRaises(analytics.InputError):
                analytics.load_csv(path)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.cards = [
            {
                "signal_id": "s1",
                "signals": ["low_stock"],
                "metrics": {"coverage_days": "5.77"},
                "allowed_actions": {"check_inbound": "Сверить поставку", "check_stock": "Проверить остаток"},
            },
            {
                "signal_id": "s2",
                "signals": ["high_ad_ratio"],
                "metrics": {"ad_ratio_pct": "16"},
                "allowed_actions": {"check_campaign": "Проверить кампанию"},
            },
        ]
        self.defaults = {"s1": "check_inbound", "s2": "check_campaign"}
        self.valid = {
            "choices": [
                {"signal_id": "s1", "action_id": "check_stock"},
                {"signal_id": "s2", "action_id": "check_campaign"},
            ]
        }

    @staticmethod
    def model_response(content, finish_reason="stop"):
        return {"choices": [{"finish_reason": finish_reason, "message": {"content": content}}]}

    def test_aitunnel_honors_allowlist_with_one_request(self):
        response = self.model_response(json.dumps(self.valid))
        with patch.dict(os.environ, KEY_ENV, clear=True), patch.object(
            integrations, "_post_json", return_value=response
        ) as transport:
            selected, used_model = integrations.choose_actions(self.cards, self.defaults, "Выбери действие")

        self.assertEqual(selected, {"s1": "check_stock", "s2": "check_campaign"})
        self.assertTrue(used_model)
        transport.assert_called_once()
        url, payload, _ = transport.call_args.args
        self.assertEqual(url, "https://api.aitunnel.ru/v1/chat/completions")
        self.assertEqual(payload["model"], "gpt-4.1-mini")
        self.assertEqual(payload["response_format"]["type"], "json_schema")

    def test_invalid_model_choices_fall_back_without_retry(self):
        first, second = self.valid["choices"]
        cases = {
            "unknown signal": self.model_response(json.dumps({"choices": [first, dict(second, signal_id="s9")]})),
            "repeated signal": self.model_response(json.dumps({"choices": [first, first]})),
            "missing signal": self.model_response(json.dumps({"choices": [first]})),
            "unsupported pair": self.model_response(
                json.dumps({"choices": [first, dict(second, action_id="check_inbound")]})
            ),
            "extra field": self.model_response(json.dumps(dict(self.valid, summary="Придуманное число"))),
            "duplicate JSON key": self.model_response('{"choices":[],"choices":' + json.dumps([first, second]) + "}"),
            "not JSON": self.model_response("Обычный текст"),
            "truncated": self.model_response(json.dumps(self.valid), finish_reason="length"),
        }
        for name, response in cases.items():
            with self.subTest(name=name), patch.dict(os.environ, KEY_ENV, clear=True), patch.object(
                integrations, "_post_json", return_value=response
            ) as transport:
                self.assertEqual(
                    integrations.choose_actions(self.cards, self.defaults, "Промпт"), (self.defaults, False)
                )
                transport.assert_called_once()

    def test_llm_timeout_and_missing_key_use_defaults(self):
        with patch.dict(os.environ, KEY_ENV, clear=True), patch.object(
            integrations, "_post_json", side_effect=TimeoutError
        ) as transport:
            self.assertEqual(integrations.choose_actions(self.cards, self.defaults, "Промпт"), (self.defaults, False))
            transport.assert_called_once()
        with patch.dict(os.environ, {}, clear=True), patch.object(integrations, "_post_json") as transport:
            self.assertEqual(integrations.choose_actions(self.cards, self.defaults, "Промпт"), (self.defaults, False))
            transport.assert_not_called()

    def test_telegram_refusal_and_timeout_redact_secrets_and_prevent_retry(self):
        token = TELEGRAM_ENV["TELEGRAM_BOT_TOKEN"]
        errors = [
            {"ok": False, "description": f"provider echoed {token}"},
            TimeoutError(f"https://api.telegram.org/bot{token}/sendMessage"),
        ]
        for error in errors:
            with self.subTest(error_type=type(error).__name__), patch.dict(
                os.environ, TELEGRAM_ENV, clear=True
            ), patch.object(integrations, "_post_json") as transport:
                if isinstance(error, Exception):
                    transport.side_effect = error
                else:
                    transport.return_value = error
                with self.assertRaises(integrations.DeliveryError) as caught:
                    integrations.send_telegram("Сводка")
                self.assertNotIn(token, str(caught.exception))
                self.assertNotIn(TELEGRAM_ENV["TELEGRAM_CHAT_ID"], str(caught.exception))
                transport.assert_called_once()


class WorkflowTests(unittest.TestCase):
    def test_store_ratio_includes_spend_without_sales(self):
        data = analytics.analyze(analytics.load_csv(DEMO), analytics.load_config(ROOT / "config.toml"))
        self.assertEqual(data.ad_ratio_pct, Decimal(8050) * 100 / 71500)
        self.assertIn("Доля рекламы в выручке — 11,26%", run_report()[1])
        empty = replace(data, revenue=Decimal(0), cards=())
        self.assertIsNone(empty.ad_ratio_pct)
        self.assertIn("нет выручки", report.render_report(empty, {}, telegram=True))

    def test_html_escapes_dynamic_fields(self):
        data = analytics.analyze(analytics.load_csv(DEMO), analytics.load_config(ROOT / "config.toml"))
        card = replace(data.cards[0], sku='A & <b>"x"</b>')
        data = replace(data, cards=(card,))
        with patch.object(report, "action_options", return_value={"check": "Цена < 5 & > 1"}):
            html = report.render_report(data, {card.id: "check"}, telegram=True)
            plain = report.render_report(data, {card.id: "check"})
        tree = ElementTree.fromstring(f"<root>{html}</root>")
        self.assertEqual("".join(tree.itertext()), plain)
        self.assertIsNone(tree.find(".//b/b"))
        self.assertIn("&lt;b&gt;", html)

    def test_offline_demo_is_stable_and_never_uses_network(self):
        fields, records = demo_records()
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {**KEY_ENV, **TELEGRAM_ENV}, clear=True
        ), patch.object(integrations, "_post_json") as transport:
            shuffled = Path(directory) / "reversed.csv"
            saved = Path(directory) / "report.txt"
            write_csv(shuffled, fields, reversed(records))
            original = run_report()
            status, reordered, errors = run_report("--csv", str(shuffled), "--output", str(saved))
            self.assertEqual(status, 0)
            self.assertEqual(errors, "")
            self.assertEqual(original, (0, reordered, ""))
            self.assertEqual(saved.read_text(encoding="utf-8").rstrip("\n"), reordered.rstrip("\n"))
            self.assertLessEqual(len(reordered.encode("utf-16-le")) // 2, 4096)
            self.assertLess(reordered.index("VASE-10"), reordered.index("LAMP-01"))
            self.assertNotIn("MUG-02", reordered)
            transport.assert_not_called()

    def test_mocked_llm_changes_only_allowed_action_or_uses_offline_report(self):
        offline_status, offline_report, _ = run_report()
        self.assertEqual(offline_status, 0)
        expected = "Сверить поставку и расходы кампании за день без выручки."

        def select_actions(url, payload, headers):
            cards = json.loads(payload["messages"][1]["content"])["cards"]
            return IntegrationTests.model_response(json.dumps({
                "choices": [
                    {
                        "signal_id": card["signal_id"],
                        "action_id": (
                            "check_inbound_and_spend"
                            if "check_inbound_and_spend" in card["allowed_actions"]
                            else next(iter(card["allowed_actions"]))
                        ),
                    }
                    for card in cards
                ]
            }))

        with patch.dict(os.environ, KEY_ENV, clear=True), patch.object(
            integrations, "_post_json", side_effect=select_actions
        ) as transport:
            status, llm_report, errors = run_report("--llm")
            self.assertEqual((status, errors), (0, ""))
            self.assertNotIn(expected, offline_report)
            self.assertIn(expected, llm_report)
            self.assertEqual(
                llm_report.replace(expected, "Сверить расходы кампании и учёт выручки за день."),
                offline_report,
            )
            transport.assert_called_once()

        with patch.dict(os.environ, KEY_ENV, clear=True), patch.object(
            integrations, "_post_json", side_effect=ValueError("test-key-not-a-secret")
        ) as transport:
            status, fallback_report, errors = run_report("--llm")
            self.assertEqual((status, fallback_report), (0, offline_report))
            self.assertNotIn(KEY_ENV["AITUNNEL_API_KEY"], errors)
            transport.assert_called_once()

    def test_invalid_input_stops_before_optional_integrations(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(integrations, "_post_json") as transport:
            broken = Path(directory) / "broken.csv"
            broken.write_text("invalid_header\n", encoding="utf-8")
            status, stdout, stderr = run_report("--csv", str(broken), "--llm", "--send")
            self.assertNotEqual(status, 0)
            self.assertEqual(stdout, "")
            self.assertTrue(stderr)
            transport.assert_not_called()

    def test_mocked_telegram_receives_same_report_as_local_workflow(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, TELEGRAM_ENV, clear=True
        ), patch.object(integrations, "_post_json", return_value={"ok": True, "result": {"message_id": 7}}) as transport:
            saved = Path(directory) / "report.txt"
            status, stdout, _ = run_report("--output", str(saved), "--send")
            self.assertEqual(status, 0)
            transport.assert_called_once()
            _, payload, _ = transport.call_args.args
            self.assertEqual(payload["parse_mode"], "HTML")
            tree = ElementTree.fromstring("<root>" + payload["text"] + "</root>")
            self.assertIn("💰 Выручка за день — 71 500 ₽", tree.findall("b")[1].text)
            self.assertEqual("".join(tree.itertext()), saved.read_text(encoding="utf-8").rstrip("\n"))
            self.assertEqual("".join(tree.itertext()), stdout.rstrip("\n"))

    def test_mocked_model_choice_reaches_telegram_and_invalid_choice_falls_back(self):
        baseline = run_report()[1]
        environment = {**KEY_ENV, **TELEGRAM_ENV}
        alternative = "Сверить поставку и расходы кампании за день без выручки."

        for action_id, expected_model_action in (
            ("check_inbound_and_spend", True),
            ("invented_action", False),
        ):
            def transport(url, payload, headers):
                if url == integrations.AITUNNEL_URL:
                    cards = json.loads(payload["messages"][1]["content"])["cards"]
                    choices = [
                        {
                            "signal_id": card["signal_id"],
                            "action_id": action_id if "ad_without_revenue" in card["signals"]
                            else next(iter(card["allowed_actions"])),
                        }
                        for card in cards
                    ]
                    return IntegrationTests.model_response(json.dumps({"choices": choices}))
                self.assertTrue(url.endswith("/sendMessage"))
                return {"ok": True, "result": {"message_id": 7}}

            with self.subTest(action_id=action_id), patch.dict(
                os.environ, environment, clear=True
            ), patch.object(integrations, "_post_json", side_effect=transport) as http:
                status, stdout, stderr = run_report("--llm", "--send")
            self.assertEqual(status, 0)
            self.assertEqual(http.call_count, 2)
            tree = ElementTree.fromstring("<root>" + http.call_args.args[1]["text"] + "</root>")
            self.assertEqual("".join(tree.itertext()), stdout.rstrip("\n"))
            self.assertEqual(alternative in stdout, expected_model_action)
            if not expected_model_action:
                self.assertEqual(stdout, baseline)
                self.assertIn("действия по умолчанию", stderr)


if __name__ == "__main__":
    unittest.main()
