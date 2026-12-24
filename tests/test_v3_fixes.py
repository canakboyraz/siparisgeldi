"""Genel inceleme düzeltmeleri ve yeni ekranlar: tarih sınırları, iade düşümü, Telegram dayanıklılığı,
sayfalama, hedef kartı, sipariş arama ve Excel aktarımı."""
import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import requests

import menu
import worker
from app import create_app
from extensions import db
from integrations import migros, trendyolgo as tgo
from models import DailyAdvertisingExpense, Integration, Order, User
from notifications import telegram
from routes.dashboard import TURKEY_TZ, _build_report_summary, _daily_target, _same_day_last_month, _today_hero, _utc_day_bounds
from utils import money_text, parse_amount


class TestConfig:
    TESTING = True
    SECRET_KEY = "test-only"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    RUN_SCHEDULER = False
    ENCRYPTION_KEY = "M0dkZ3VvQ1ZqZ0x2b3pXVmJ6a1FwR3hJb1N5c3h6Zkk="


def reply(status, body=None):
    return SimpleNamespace(status_code=status, ok=status < 400, text=json.dumps(body or {}), json=lambda: body or {})


class ParseTest(unittest.TestCase):
    def test_turkish_amounts(self):
        for raw, want in (("28.000", 28000), ("1.250,50", 1250.5), ("1250.50", 1250.5), ("12,5", 12.5), ("5.000 TL", 5000)):
            self.assertEqual(parse_amount(raw), want, raw)
        for bad in ("nan", "inf", "-5", "", "abc"):
            with self.assertRaises(ValueError, msg=bad):
                parse_amount(bad)

    def test_menu_price(self):
        self.assertEqual(float(menu.money("1.250")), 1250)
        self.assertEqual(float(menu.money(85.5)), 85.5)
        for bad in ("NaN", "-10"):
            with self.assertRaises(ValueError):
                menu.money(bad)

    def test_money_text(self):
        self.assertEqual(money_text(177120), "177.120 TL")
        self.assertEqual(money_text(272.07), "272,07 TL")
        self.assertEqual(money_text(-5), "−5 TL")


class TelegramTest(unittest.TestCase):
    def test_broken_html_is_resent_as_plain_text(self):
        with mock.patch.object(telegram.requests, "post", side_effect=[reply(400), reply(200)]) as post:
            self.assertTrue(telegram.send_message("TOKEN", "1", "<b>Not:</b> seni <3 &amp; sevgiler"))
        second = post.call_args_list[1].kwargs["json"]
        self.assertNotIn("parse_mode", second)
        self.assertEqual(second["text"], "Not: seni <3 & sevgiler")

    def test_rate_limit_is_retried_but_timeout_is_not_duplicated(self):
        with mock.patch.object(telegram.time, "sleep"), \
                mock.patch.object(telegram.requests, "post", side_effect=[reply(429), reply(200)]):
            self.assertTrue(telegram.send_message("TOKEN", "1", "x"))
        with mock.patch.object(telegram.requests, "post", side_effect=requests.exceptions.ReadTimeout()) as post:
            self.assertFalse(telegram.send_message("TOKEN", "1", "x"))
        self.assertEqual(post.call_count, 1)

    def test_token_is_not_logged(self):
        err = requests.exceptions.ConnectionError("https://api.telegram.org/botGIZLI/sendMessage")
        with mock.patch.object(telegram.requests, "post", side_effect=err), mock.patch("builtins.print") as out:
            telegram.send_message("GIZLI", "1", "x")
        self.assertNotIn("GIZLI", str(out.call_args))

    def test_customer_text_is_escaped(self):
        text = tgo.format_new_order_message({"customerNote": "az <b> şeker", "lines": [{"name": "A&B <x>", "quantity": 1}]})
        self.assertIn("az &lt;b&gt; şeker", text)
        self.assertIn("A&amp;B &lt;x&gt;", text)
        text = migros.format_order_created({"id": 1, "customer": {"fullName": "Ali <3"}, "items": []})
        self.assertIn("Ali &lt;3", text)


class PagingTest(unittest.TestCase):
    def test_all_pages_are_read(self):
        pages = [[{"id": i} for i in range(50)], [{"id": i} for i in range(50, 70)]]

        def get(url, headers=None, params=None, timeout=None):
            page = dict(params)["page"]
            r = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"content": pages[page], "totalPages": 2})
            return r
        with mock.patch.object(tgo.requests, "get", side_effect=get):
            self.assertEqual(len(tgo.get_orders("1", "k", "s")), 70)


class PanelTest(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig, start_scheduler=False)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.user = User(email="v3@example.invalid", name="V3", password_hash="x", plan="pro")
        db.session.add(self.user)
        db.session.commit()
        self.client = self.app.test_client()
        with self.client.session_transaction() as s:
            s["_user_id"] = str(self.user.id)
            s["_fresh"] = True
            s["_csrf_token"] = "test"

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def order(self, number, total=100, status="Delivered", when=None, ext=None, platform="trendyolgo", **kw):
        o = Order(user_id=self.user.id, platform=platform, external_id=ext or f"o{number}", order_number=str(number),
                  status=status, total_price=total, created_at=when or datetime.utcnow(),
                  raw_json=json.dumps({"lines": [{"name": "Latte", "quantity": 1, "price": total}]}), **kw)
        db.session.add(o)
        db.session.commit()
        return o

    def test_single_or_odd_dates_do_not_crash(self):
        for url in ("/panel/maliyetler?start_date=2026-12-01", "/panel/maliyetler?end_date=2026-12-01",
                    "/panel/maliyetler?start_date=2026-12-05&end_date=2026-12-01",
                    "/panel/raporlar?period=custom&date_from=0001-01-01",
                    "/panel/istatistikler?period=custom&date_from=9999-12-31", "/panel/kar-karnesi?hafta=0001-01-01"):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_profit_day_uses_turkish_midnight(self):
        # 10 Aralık 00:30 (TR) = 9 Aralık 21:30 UTC
        self.order(1, 333, when=datetime(2026, 12, 9, 21, 30))
        self.assertIn("333 TL", self.client.get("/panel/maliyetler?start_date=2026-12-10&end_date=2026-12-10").text)
        self.assertNotIn("333 TL", self.client.get("/panel/maliyetler?start_date=2026-12-09&end_date=2026-12-09").text)

    def test_yesterday_counts_only_yesterdays_ads(self):
        today = datetime.now(TURKEY_TZ).date()
        for back, amount in ((0, 7001), (1, 7002), (2, 7003)):
            db.session.add(DailyAdvertisingExpense(user_id=self.user.id, day=today - timedelta(days=back), amount=amount))
        db.session.commit()
        page = self.client.get("/panel/maliyetler?days=1").text
        self.assertIn("7.002 TL", page)
        self.assertNotIn("7.001 TL", page)
        self.assertNotIn("7.003 TL", page)
        self.assertIn("7.001 TL", self.client.get("/panel/maliyetler?days=7").text)

    def test_refund_claim_reduces_revenue_once(self):
        rows = [self.order(5, 200), self.order(6, 100),
                self.order(5, 80, status="Refunded", ext="claim:9")]
        summary = _build_report_summary(rows)
        self.assertEqual((summary["valid_count"], summary["valid_total"]), (2, 220))
        self.assertEqual(summary["platforms"][0]["valid_total"], 220)
        import profit_report
        today = datetime.now(TURKEY_TZ).date()
        self.assertEqual(profit_report.compute(self.user.id, today, today)["revenue"], 220)

    def test_long_note_is_trimmed_to_column(self):
        self.assertEqual(len(self.order(7, customer_note="x" * 900).customer_note), 500)

    def test_one_bad_order_does_not_block_the_rest(self):
        intg = Integration(user_id=self.user.id, platform="trendyolgo", is_active=True)
        db.session.add(intg)
        db.session.commit()
        real = worker._upsert_tgo_order

        def upsert(i, u, data):
            if data["id"] == 1:
                raise RuntimeError("bozuk")
            return real(i, u, data)
        with mock.patch.object(worker, "_get_tgo_orders_for_service", return_value=[{"id": 1}, {"id": 2, "packageStatus": "Created", "orderNumber": "A2"}]), \
                mock.patch.object(worker, "_process_tgo_claims"), mock.patch.object(worker, "send_to_user"), \
                mock.patch.object(worker, "_upsert_tgo_order", side_effect=upsert):
            self.assertEqual(worker._process_tgo(intg), 1)
        self.assertEqual(Order.query.count(), 1)

    def test_scheduler_tolerates_late_jobs(self):
        self.assertGreaterEqual(worker.scheduler._job_defaults["misfire_grace_time"], 300)

    def test_hero_compares_with_same_weekday_and_hour(self):
        now = TURKEY_TZ.localize(datetime(2026, 12, 22, 15, 0))
        start, _ = _utc_day_bounds(now.date(), now.date())
        today = [self.order(1, 300, when=start + timedelta(hours=11))]
        self.order(2, 200, when=start - timedelta(days=7) + timedelta(hours=12))
        self.order(3, 999, when=start - timedelta(days=7) + timedelta(hours=20))   # bu saatten sonra
        with self.app.test_request_context(), mock.patch("routes.dashboard.current_user", self.user):
            hero = _today_hero(today, 1000, now)
        self.assertEqual((hero["total"], hero["last_now"], hero["last_total"]), (300, 200, 1199))
        self.assertEqual(round(hero["change"]), 50)
        self.assertEqual((hero["target_pct"], hero["target_left"]), (30, 700))
        self.assertEqual(hero["greeting"], "İyi günler")

    def test_hero_can_compare_with_same_date_last_month(self):
        now = TURKEY_TZ.localize(datetime(2026, 12, 24, 19, 0))
        start, _ = _utc_day_bounds(now.date(), now.date())
        month, _ = _utc_day_bounds(datetime(2026, 11, 24).date(), datetime(2026, 11, 24).date())
        today = [self.order(1, 300, when=start + timedelta(hours=11))]
        self.order(2, 400, when=month + timedelta(hours=12))
        self.order(3, 150, when=month + timedelta(hours=21))                     # bu saatten sonra
        self.order(4, 900, when=start - timedelta(days=7) + timedelta(hours=12))  # geçen hafta
        with self.app.test_request_context(), mock.patch("routes.dashboard.current_user", self.user):
            hero = _today_hero(today, None, now, compare="ay")
            week = _today_hero(today, None, now)
        self.assertEqual((hero["last_now"], hero["last_total"], hero["last_name"]), (400, 550, "24 Kasım Salı"))
        self.assertEqual((week["last_now"], week["last_name"], week["compare"]), (900, "geçen perşembe", "hafta"))
        for day, expected in (((2026, 3, 31), (2026, 2, 28)), ((2028, 3, 30), (2028, 2, 29)), ((2027, 1, 5), (2026, 12, 5))):
            self.assertEqual(_same_day_last_month(datetime(*day).date()), datetime(*expected).date())
        self.assertRegex(self.client.get("/panel/?kiyas=ay").text, r'aria-current="true">Geçen ay')
        self.assertRegex(self.client.get("/panel/?kiyas=x").text, r'aria-current="true">Geçen hafta')

    def test_hero_splits_change_by_platform(self):
        now = TURKEY_TZ.localize(datetime(2026, 12, 22, 23, 0))
        start, _ = _utc_day_bounds(now.date(), now.date())
        week = timedelta(days=7)
        today = [self.order(1, 5000, platform="adisyo", when=start + timedelta(hours=14)),
                 self.order(2, 900, platform="trendyolgo", when=start + timedelta(hours=14)),
                 self.order(3, 700, platform="trendyolgo", status="Cancelled", when=start + timedelta(hours=15))]
        self.order(4, 5200, platform="adisyo", when=start - week + timedelta(hours=14))
        self.order(5, 6000, platform="trendyolgo", when=start - week + timedelta(hours=14))
        self.order(6, 800, platform="trendyolgo", when=start - week + timedelta(hours=23, minutes=30))  # bu saatten sonra
        with self.app.test_request_context(), mock.patch("routes.dashboard.current_user", self.user):
            hero = _today_hero(today, None, now, ["trendyolgo", "migros"])
        rows = {r["platform"]: r for r in hero["split"]["rows"]}
        self.assertEqual((rows["adisyo"]["state"], rows["trendyolgo"]["state"], rows["migros"]["state"]), ("same", "down", "same"))
        self.assertEqual((rows["trendyolgo"]["total"], rows["trendyolgo"]["last"], round(rows["trendyolgo"]["change"])), (900, 6000, -85))
        self.assertEqual(hero["split"]["worst"]["platform"], "trendyolgo")
        self.assertEqual(sum(r["total"] for r in rows.values()), hero["total"])

    def test_daily_target_and_sound_are_saved(self):
        self.client.post("/panel/hedef", data={"_csrf_token": "test", "target": "9.000"})
        self.assertEqual(_daily_target(self.user.id), 9000)
        self.assertIn("Hedefe", self.client.get("/panel/").text)
        self.client.post("/panel/hedef", data={"_csrf_token": "test", "target": ""})
        self.assertTrue(self.client.post("/panel/ses", data={"on": "1"}, headers={"X-CSRF-Token": "test"}).json["on"])
        self.assertIsNone(_daily_target(self.user.id))

    def test_order_search_and_status(self):
        self.order("77123")
        self.order("88456", status="Cancelled", customer_note="kapıya bırak")
        page = self.client.get("/panel/siparisler?q=%2377123").text
        self.assertIn("#77123", page)
        self.assertNotIn("#88456", page)
        self.assertIn("#88456", self.client.get("/panel/siparisler?q=bırak").text)
        self.assertNotIn("#77123", self.client.get("/panel/siparisler?durum=iptal").text)
        self.assertIn("bulunamadı", self.client.get("/panel/siparisler?q=%25").text)

    def test_csv_export(self):
        self.order("9", 12.5, customer_note="=1+1")
        r = self.client.get("/panel/raporlar/indir.csv?period=daily")
        self.assertEqual(r.mimetype, "text/csv")
        self.assertIn("12,50", r.text)
        self.assertIn("'=1+1", r.text)
        self.assertIn("Latte x1", r.text)

    def test_cost_entry_with_suggestion_renders(self):
        from models import ProductCost
        db.session.add(ProductCost(user_id=self.user.id, platform="all", product_key="latte büyük",
                                   product_name="Latte Büyük", unit_cost=42.5))
        self.order("5")
        page = self.client.get("/panel/maliyet-girisi")
        self.assertEqual(page.status_code, 200)
        self.assertIn("42,50 TL", page.text)
        self.assertIn('value="Latte"', page.text)      # ad küçük harfe dönmüyor

    def test_ticket_lists_each_product(self):
        self.order("5", status="Created")
        page = self.client.get("/panel/aktif-siparisler").text
        self.assertIn('<ul class="ticket-lines">', page)
        self.assertIn("<b>1×</b>", page)


if __name__ == "__main__":
    unittest.main()
