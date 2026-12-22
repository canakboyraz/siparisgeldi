import json
import unittest
from datetime import datetime, timedelta
from unittest import mock

import price_check
from app import create_app
from extensions import db
from models import AppState, Integration, Order, User


class TestConfig:
    TESTING = True
    SECRET_KEY = "test-only"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    RUN_SCHEDULER = False


def ys_payload(*items):
    return {"products": [{"name": n, "pricing": {"unit_price": p, "quantity": q, "total_price": p * q}}
                         for n, p, q in items]}


class BuildRowsTest(unittest.TestCase):
    def test_flags_differences_and_strikethrough(self):
        tgo = [{"name": "Latte", "price": 200, "status": "ACTIVE"},
               {"name": "Cookie Pie", "price": 250, "status": "ACTIVE", "list_price": 280},
               {"name": "Salep", "price": 150, "status": "PASSIVE"}]
        mig = [{"name": "Latte", "price": 150, "status": "ACTIVE"},
               {"name": "Cookie Pie", "price": 250, "status": "ACTIVE"},
               {"name": "Salep", "price": 210, "status": "ACTIVE"}]
        ys = {"latte": {"name": "Latte", "price": 170, "last_at": None}}
        rows = {r["name"]: r for r in price_check.build_rows(tgo, mig, ys)}
        self.assertEqual(rows["Latte"]["status"], "farkli")
        self.assertEqual(rows["Latte"]["diff"], 50)
        self.assertEqual(rows["Cookie Pie"]["status"], "ayni")
        self.assertEqual(rows["Cookie Pie"]["strike"], ["trendyolgo"])
        # Kapalı Trendyol ürünü farkı etkilemez
        self.assertEqual(rows["Salep"]["status"], "tek")
        s = price_check.summary(list(rows.values()))
        self.assertEqual((s["farkli"], s["strike"]), (1, 1))

    def test_aliases_merge_names(self):
        rows = price_check.build_rows([{"name": "Ice Latte", "price": 200, "status": "ACTIVE"}],
                                      [{"name": "Buzlu Latte (420 Ml)", "price": 200, "status": "ACTIVE"}],
                                      {}, aliases={"buzlu latte (420 ml)": "Ice Latte"})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "ayni")

    def test_signature_changes_only_with_diffs(self):
        a = price_check.build_rows([{"name": "Latte", "price": 200, "status": "ACTIVE"}],
                                   [{"name": "Latte", "price": 150, "status": "ACTIVE"}])
        b = price_check.build_rows([{"name": "Latte", "price": 200, "status": "ACTIVE"}],
                                   [{"name": "Latte", "price": 200, "status": "ACTIVE"}])
        self.assertTrue(price_check.diff_signature(a))
        self.assertEqual(price_check.diff_signature(b), "")
        self.assertIn("Latte: Tr 200 · Mi 150 (fark 50 TL)", price_check.telegram_text(a, "https://x/p"))


class PageTest(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig, start_scheduler=False)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.user = User(email="pc@example.invalid", name="Pc", password_hash="x")
        db.session.add(self.user)
        db.session.flush()
        now = datetime.utcnow()
        for i, (items, age) in enumerate([((("Latte", 170, 1), ("Browni", 330, 1)), 1),
                                          ((("Latte", 200, 1),), 2)]):
            db.session.add(Order(user_id=self.user.id, platform="yemeksepeti", external_id=f"y{i}",
                                 status="Delivered", total_price=1, created_at=now - timedelta(days=age),
                                 raw_json=json.dumps(ys_payload(*items))))
        db.session.commit()
        self.client = self.app.test_client()
        with self.client.session_transaction() as s:
            s["_user_id"] = str(self.user.id)
            s["_fresh"] = True

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def test_ys_price_is_min_of_recent_sales(self):
        prices = price_check.ys_recent_prices(price_check.ys_orders_since(self.user.id))
        self.assertEqual(prices["latte"]["price"], 170)
        self.assertEqual(prices["browni"]["price"], 330)

    def test_page_renders_with_tgo_menu(self):
        from routes import dashboard
        fake = mock.Mock(tgo_supplier_id="1", tgo_store_id="2", tgo_api_key="k", tgo_api_secret="s")
        with mock.patch.object(dashboard, "_tgo_menu_integration", return_value=fake), \
             mock.patch.object(dashboard.tgo, "get_meal_products",
                               return_value=[{"id": 1, "name": "Latte", "price": 200.0, "status": "ACTIVE"}]):
            html = self.client.get("/panel/fiyat-karsilastirma").get_data(as_text=True)
            all_html = self.client.get("/panel/fiyat-karsilastirma?goster=tumu").get_data(as_text=True)
        self.assertIn("Fiyat karşılaştırma", html)
        self.assertIn("Latte", html)
        self.assertIn("30 TL", html)
        self.assertNotIn("Browni", html)
        self.assertIn("Browni", all_html)

    def test_daily_alert_sends_once_per_change(self):
        import worker
        db.session.add(Integration(user_id=self.user.id, platform="yemeksepeti", is_active=True))
        db.session.commit()
        rows = price_check.build_rows([{"name": "Latte", "price": 200, "status": "ACTIVE"}], None,
                                      {"latte": {"name": "Latte", "price": 170, "last_at": None}})
        sources = {"trendyolgo": True, "migros": False, "yemeksepeti": True}
        with mock.patch("routes.dashboard._price_compare_rows", return_value=(rows, sources, [])), \
             mock.patch.object(worker, "send_to_user") as send:
            worker.send_price_diff_alerts(self.app)
            worker.send_price_diff_alerts(self.app)
        self.assertEqual(send.call_count, 1)
        self.assertTrue(AppState.get(f"price_diff:{self.user.id}"))


class FreshnessAndMigrosParseTest(unittest.TestCase):
    def test_stale_ys_price_not_counted(self):
        now = datetime(2026, 12, 18, 12, 0)
        ys = {"browni": {"name": "Browni", "price": 250, "last_at": datetime(2026, 12, 9)},
              "latte": {"name": "Latte", "price": 170, "last_at": datetime(2026, 12, 17)}}
        rows = {r["name"]: r for r in price_check.build_rows(
            [{"name": "Browni", "price": 300, "status": "ACTIVE"}, {"name": "Latte", "price": 200, "status": "ACTIVE"}],
            None, ys, now=now)}
        self.assertEqual(rows["Browni"]["status"], "tek")
        self.assertTrue(rows["Browni"]["yemeksepeti"]["stale"])
        self.assertEqual(rows["Latte"]["status"], "farkli")

    def test_migros_menu_price_shapes(self):
        from integrations.migros import _menu_price
        self.assertEqual(_menu_price({"price": {"amountAsPenny": 22000}}, ("price",)), 220.0)
        self.assertEqual(_menu_price({"salePrice": "180,5"}, ("price", "salePrice")), 180.5)
        self.assertEqual(_menu_price({"unitPrice": 150}, ("price", "unitPrice")), 150.0)
        self.assertIsNone(_menu_price({"price": None}, ("price",)))


class MigrosPennyTest(unittest.TestCase):
    def test_pennies_normalized(self):
        from integrations.migros import _normalize_pennies
        rows = [{"price": 15000.0, "list_price": 17000.0}, {"price": 22000.0, "list_price": 22000.0}]
        _normalize_pennies(rows)
        self.assertEqual((rows[0]["price"], rows[0]["list_price"]), (150.0, 170.0))
        tl = [{"price": 150.0, "list_price": 170.0}, {"price": 220.0, "list_price": None}]
        _normalize_pennies(tl)
        self.assertEqual(tl[0]["price"], 150.0)


class MatchKeyTest(unittest.TestCase):
    def test_volume_and_iced_variants_match(self):
        k = price_check.match_key
        self.assertEqual(k("Buzlu Karamel Latte (420 Ml)"), k("Ice Karamel Latte"))
        self.assertEqual(k("Iced Mocha"), k("Ice Mocha"))
        self.assertEqual(k("Vanilya Latte (360 Ml)"), k("Vanilya Latte"))
        self.assertNotEqual(k("Latte"), k("Ice Latte"))
