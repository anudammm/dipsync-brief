import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import main


class BriefTests(unittest.TestCase):
    def setUp(self):
        # Подменённые API не должны печатать подтверждение реальной отправки.
        logs = patch("sys.stderr", new_callable=StringIO)
        logs.start()
        self.addCleanup(logs.stop)
        self.days, self.day = main.load(main.ROOT / "sales.csv")

    def test_example(self):
        text = main.report(self.days, self.day, None)
        for expected in ["214", "176 070 ₽", "13 430 ₽", "45 880 ₽", "6 из 12",
                         "менее суток", "-60%", "25.6%", "-370 ₽", "620 ₽ без выручки"]:
            self.assertIn(expected, text)
        self.assertNotIn("BOX-06", text)

    def test_store_changes(self):
        text = main.report(self.days, self.day, None)
        for expected in ["-22 480 ₽", "LAMP-01 -24 000 ₽", "+1 520 ₽", "-7 560 ₽",
                         "10.0% до 4.0%", "108 шт.", "1 110 ₽", "600 ₽ до 1 100 ₽"]:
            self.assertIn(expected, text)
        self.assertNotIn("RUG-05", text)

    def test_delivery(self):
        sale = main.Sale(10, 1000, 0, 500, 20, 2, 50)
        def alerts(**updates):
            return main.analyze([{"A": sale}, {"A": sale._replace(**updates)}])
        self.assertFalse(alerts())
        self.assertIn("не хватить около 10 шт.", alerts(eta=3)[0].facts)
        self.assertIn("с поставкой", alerts(incoming=10)[0].facts)

    def test_funnel(self):
        old = main.Sale(10, 1000, 0, 500, 200, impressions=1000, visits=100)
        for impressions, visits, orders, expected in [
            (0, 0, 0, "до нуля"), (500, 50, 5, "показы -50%"),
            (1000, 50, 5, "CTR"), (1000, 100, 5, "конверсия в заказ")
        ]:
            new = old._replace(impressions=impressions, visits=visits, orders=orders)
            self.assertIn(expected, main.funnel(new, [old])[0])

    def test_price_and_ad_changes(self):
        old = main.Sale(10, 1000, 50, 500, 200)
        for change, expected in [({"revenue": 800}, "средний чек"), ({"ads": 75}, "+50%")]:
            alert = main.analyze([{"A": old}, {"A": old._replace(**change)}])
            self.assertIn(expected, alert[0].facts)
        self.assertFalse(main.analyze([{"A": old}, {"A": old._replace(ads=75, revenue=1200)}]))

    def test_optional_columns(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "in.csv"
            for bad in ["2,,100,10", ",,5,10", ",,100,1", ",,10,"]:
                path.write_text("date,sku,orders,revenue,ad_cost,costs,stock,eta_days,incoming,impressions,visits\n"
                                "2026-10-01,A,2,100,2,70,30,,,,\n"
                                f"2026-10-02,A,2,100,2,70,30,{bad}\n")
                with self.assertRaisesRegex(ValueError, "3"):
                    main.load(path)

    @patch.dict(os.environ, TELEGRAM_BOT_TOKEN="fake", TELEGRAM_CHAT_ID="123")
    @patch("sys.argv", ["main.py", "--offline", "--telegram"])
    @patch("main.post", return_value={"ok": True})
    def test_long_telegram(self, post):
        message = "\n".join(["Товар " + str(i) for i in range(900)])
        with patch("main.report", return_value=message), redirect_stdout(StringIO()):
            main.main()
        parts = [call.args[1]["text"] for call in post.call_args_list]
        self.assertEqual("\n".join(parts), message)
        self.assertTrue(all(len(part) <= 4000 for part in parts))

    @patch("main.post", return_value={"ok": True})
    def test_no_split_inside_product(self, post):
        block = "Лампа <A&B> · проблема\n→ Проверьте цену."
        main.send_telegram("\n\n".join([block] * 120), "test", "123")
        self.assertGreater(post.call_count, 1)
        for call in post.call_args_list:
            text = call.args[1]["text"]
            self.assertIn("&lt;A&amp;B&gt;", text)
            self.assertEqual(text.count("Лампа"), text.count("→"))

    def test_priority(self):
        text = main.report(self.days, self.day, None)
        red, yellow, blue = text.index("🔴"), text.index("🟡"), text.index("🔵")
        self.assertTrue(red < text.index("TOWEL-03") < yellow)
        self.assertTrue(red < text.index("MUG-12") < yellow)
        self.assertTrue(yellow < text.index("VASE-09") < blue)
        self.assertTrue(blue < text.index("PAN-08"))

    @patch("main.post")
    def test_every_item_gets_advice(self, post):
        days, day = main.load(main.ROOT / "examples/example_3.csv")
        answers = {str(i): "Проверьте карточку товара" for i in range(1, 11)}
        post.return_value = {"choices": [{"message": {"content": json.dumps(answers)}}]}
        text = main.report(days, day, "test")
        self.assertEqual(text.count("Проверьте карточку"), 10)
        signals = json.loads(post.call_args.args[1]["messages"][1]["content"])
        self.assertEqual(len(signals), 10)

    def test_thresholds(self):
        days = [{"A": main.Sale(10, 100, 15, 50, 70)}, {"A": main.Sale(10, 100, 15, 50, 70)}]
        self.assertFalse(main.analyze(days))
        days[1]["A"] = main.Sale(7, 100, 16, 50, 59)
        facts = main.analyze(days)[0].facts
        for expected in ["-30%", "16.0%", "осталось"]:
            self.assertIn(expected, facts)

    @patch("main.post")
    def test_no_sales_no_call(self, post):
        days = [{"A": main.Sale(0, 0, 0, 0, 50)}] * 2
        self.assertIn("отклонений нет", main.report(days, self.day, "test"))
        post.assert_not_called()

    def test_minimal_csv(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sales.csv"
            path.write_text("date;sku;orders;revenue;ad_cost;stock\n"
                            "2026-10-02;A;0;0;100;0\n"
                            "2026-10-01;A;10;1000;10;10\n")
            text = main.report(*main.load(path), None)
            self.assertIn("Маржа неизвестна", text)
            self.assertIn("нет в наличии", text)
            self.assertIn("100 ₽ без выручки", text)
            self.assertIn("-100%", text)

    def test_advertising_vs_margin(self):
        base = main.Sale(10, 1000, 100, 800, 200)
        for costs, priority in [(700, 2), (800, 1), (850, 1)]:
            alert, = main.analyze([{"A": base}, {"A": base._replace(ads=200, costs=costs)}])
            self.assertEqual(alert.priority, priority)
            self.assertEqual("до рекламы" in alert.facts, costs >= 800)

    def test_independent_examples(self):
        for file, expected in [
            ("example_2.csv", {"ZERO-BOTH", "LOSS", "STOCK-UNDER", "STOPPED",
                               "AD-16", "DECLINE-30", "DECLINE-40"}),
            ("example_3.csv", {"MUG01", "LAMP02", "TRAY03", "CUSH04", "VASE05",
                               "SHELF06", "HOOK07", "BLANK08", "CLOCK09", "BASK10"}),
        ]:
            days, _ = main.load(main.ROOT / "examples" / file)
            self.assertEqual({a.sku for a in main.analyze(days)}, expected)

    @patch("main.post", side_effect=TimeoutError)
    def test_model_timeout(self, post):
        self.assertEqual(main.report(self.days, self.day, "test"), main.report(self.days, self.day, None))
        post.assert_called_once()

    def test_invalid_export(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "in.csv"
            for day, sku in [(1, "A"), (3, "A"), (2, "B")]:
                path.write_text("date,sku,orders,revenue,ad_cost,costs,stock\n"
                                "2026-10-01,A,1,100,2,70,30\n"
                                f"2026-10-0{day},{sku},1,100,2,70,30\n")
                with self.assertRaises(ValueError):
                    main.load(path)

    @patch("main.post")
    def test_ai_validation(self, post):
        answers = {str(i): "Проверьте карточку товара" for i in range(6, 0, -1)}
        answers["1"] = "Закупите 999 штук"
        post.return_value = {"choices": [{"message": {"content": json.dumps(answers)}}]}
        text = main.report(self.days, self.day, "test")
        self.assertNotIn("999", text)
        self.assertEqual(text.count("Проверьте карточку"), 5)
        self.assertNotIn("MUG-12", str(post.call_args))
        self.assertNotIn("Полотенце", post.call_args.args[1]["messages"][1]["content"])
        del answers["6"]
        post.return_value = {"choices": [{"message": {"content": json.dumps(answers)}}]}
        self.assertEqual(main.report(self.days, self.day, "test").count("Проверьте карточку"), 4)
        answers["1"] = "Сравните кампании и отключите убыточные"
        post.return_value = {"choices": [{"message": {"content": json.dumps(answers)}}]}
        self.assertNotIn("отключите", main.report(self.days, self.day, "test"))
        post.return_value = {"choices": []}
        self.assertEqual(main.report(self.days, self.day, "test"), main.report(self.days, self.day, None))

    @patch.dict(os.environ, TELEGRAM_BOT_TOKEN="fake", TELEGRAM_CHAT_ID="123")
    @patch("sys.argv", ["main.py", "--offline", "--telegram"])
    @patch("main.post", return_value={"ok": True})
    def test_telegram(self, post):
        with redirect_stdout(StringIO()) as output:
            main.main()
        post.assert_called_once()
        payload = post.call_args.args[1]
        self.assertEqual(payload["chat_id"], "123")
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertIn("<b>Лампа (LAMP-01)</b>", payload["text"])
        self.assertEqual(payload["text"].replace("<b>", "").replace("</b>", ""), output.getvalue().strip())


if __name__ == "__main__":
    unittest.main()
