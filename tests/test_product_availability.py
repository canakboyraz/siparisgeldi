import unittest
from unittest.mock import patch

from app import create_app
from extensions import db
from models import Integration, MenuCategory, MenuItem, ProductAlias, User


class TestConfig:
    TESTING = True
    SECRET_KEY = "test-only"
    ENCRYPTION_KEY = "M0dkZ3VvQ1ZqZ0x2b3pXVmJ6a1FwR3hJb1N5c3h6Zkk="   # yalnız test
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    RUN_SCHEDULER = False


TGO_MENU = [
    {"id": 11, "name": "Sahlep", "status": "ACTIVE", "price": 210},
    {"id": 12, "name": "Latte", "status": "PASSIVE", "price": 180},
]


class ProductAvailabilityTest(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig, start_scheduler=False)
        self.context = self.app.app_context()
        self.context.push()
        user = User(email="av@example.invalid", name="Test", password_hash="unused")
        db.session.add(user)
        db.session.flush()
        self.uid = user.id
        intg = Integration(user_id=user.id, platform="trendyolgo", is_active=True,
                           tgo_supplier_id="1", tgo_store_id="2")
        intg.tgo_api_key, intg.tgo_api_secret = "k", "s"
        db.session.add(intg)
        cat = MenuCategory(user_id=user.id, name="Sıcak")
        db.session.add(cat)
        db.session.flush()
        db.session.add(MenuItem(user_id=user.id, category_id=cat.id, name="Salep", price=200, is_available=True))
        db.session.add(ProductAlias(user_id=user.id, alias_key="salep", alias_name="Salep", canonical_name="Sahlep"))
        db.session.commit()
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["_user_id"] = str(user.id)
            session["_fresh"] = True
            session["_csrf_token"] = "test"

    def _new_aliases(self):
        """Kurulumdaki 'Salep → Sahlep' eşleştirmesi dışındaki kayıtlar."""
        return ProductAlias.query.filter(ProductAlias.user_id == self.uid, ProductAlias.alias_key != "salep").all()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.context.pop()

    @patch("integrations.trendyolgo.get_meal_products", return_value=TGO_MENU)
    def test_page_groups_aliases(self, _menu):
        html = self.client.get("/panel/urun-durumu").get_data(as_text=True)
        self.assertIn("Sahlep", html)
        self.assertIn('class="av-b av-qr on" title="QR menü · Salep · Açık"', html)
        self.assertIn('class="av-b av-tgo off" title="Trendyol Go · Latte · Kapalı"', html)   # Latte

    @patch("integrations.trendyolgo.set_meal_product_status")
    @patch("integrations.trendyolgo.get_meal_products", return_value=TGO_MENU)
    def test_close_everywhere(self, _menu, set_status):
        resp = self.client.post("/panel/urun-durumu", data={"_csrf_token": "test", "key": "sahlep", "action": "close"})
        self.assertEqual(resp.status_code, 302)
        set_status.assert_called_once_with("1", "2", "k", "s", 11, False)
        self.assertFalse(MenuItem.query.filter_by(name="Salep").first().is_available)

    @patch("integrations.trendyolgo.set_meal_product_status")
    @patch("integrations.trendyolgo.get_meal_products", return_value=TGO_MENU)
    def test_open_skips_already_open(self, _menu, set_status):
        self.client.post("/panel/urun-durumu", data={"_csrf_token": "test", "key": "latte", "action": "open"})
        set_status.assert_called_once_with("1", "2", "k", "s", 12, True)

    @patch("integrations.trendyolgo.get_meal_products", return_value=TGO_MENU)
    def test_merge_from_page(self, _menu):
        self.client.post("/panel/urun-durumu", data={"_csrf_token": "test", "action": "merge",
                                                     "names": ["Latte", "Sahlep"], "canonical": "Sahlep"})
        self.assertEqual(ProductAlias.query.filter_by(user_id=self.uid, alias_key="latte").first().canonical_name, "Sahlep")
        self.client.post("/panel/urun-durumu", data={"_csrf_token": "test", "action": "split", "key": "sahlep"})
        self.assertEqual(ProductAlias.query.filter_by(user_id=self.uid).count(), 0)

    @patch("integrations.trendyolgo.get_meal_products", return_value=TGO_MENU)
    def test_platform_matching_links_under_typed_name(self, _menu):
        html = self.client.get("/panel/platform-eslestirme").get_data(as_text=True)
        self.assertIn("Platform eşleştirme", html)
        self.client.post("/panel/platform-eslestirme", data={"_csrf_token": "test", "names": ["Latte", "Sahlep"],
                                                             "canonical": "Kış İçeceği"})
        rows = ProductAlias.query.filter_by(user_id=self.uid, canonical_name="Kış İçeceği").all()
        self.assertEqual({r.alias_key for r in rows} >= {"latte", "sahlep"}, True)

    def test_platform_matching_detach_same_named_member(self):
        for key, name in (("cappuccino büyük", "Cappuccino Büyük"), ("capp b", "Capp B")):
            db.session.add(ProductAlias(user_id=self.uid, alias_key=key, alias_name=name, canonical_name="Cappuccino (Büyük)"))
        db.session.commit()
        self.client.post("/panel/platform-eslestirme", data={"_csrf_token": "test", "action": "detach",
                                                             "group": "Cappuccino (Büyük)"})
        rows = self._new_aliases()
        self.assertEqual([(r.alias_name, r.canonical_name) for r in rows], [("Cappuccino Büyük", "Capp B")])

    def test_platform_matching_bulk_links_picked_suggestions(self):
        self.client.post("/panel/platform-eslestirme", data={
            "_csrf_token": "test", "action": "bulk", "pick": ["0"],
            "names_0": ["Vanilya Latte", "Vanilya Latte (360 Ml)"], "canonical_0": "Vanilya Latte",
            "names_1": ["Cool Lime", "Cool Lime (420 Ml)"], "canonical_1": "Cool Lime"})
        rows = self._new_aliases()
        self.assertEqual([(r.alias_name, r.canonical_name) for r in rows], [("Vanilya Latte (360 Ml)", "Vanilya Latte")])

    def test_platform_matching_same_name_everywhere_is_already_linked(self):
        resp = self.client.post("/panel/platform-eslestirme", data={"_csrf_token": "test",
                                "names": ["Berry Hibiscus", "Berry Hibiscus"], "canonical": "Berry Hibiscus"},
                                follow_redirects=True)
        self.assertIn("zaten bağlı", resp.get_data(as_text=True))
        self.assertEqual(self._new_aliases(), [])

    @patch("integrations.trendyolgo.set_meal_product_status")
    @patch("integrations.trendyolgo.get_meal_products", return_value=TGO_MENU)
    def test_close_only_one_platform_keeps_others(self, _menu, set_status):
        self.client.post("/panel/urun-durumu", data={"_csrf_token": "test", "key": "sahlep", "action": "close", "only": "migros"})
        set_status.assert_not_called()
        self.assertTrue(MenuItem.query.filter_by(name="Salep").one().is_available)

    def test_group_rename_keeps_items_with_old_name(self):
        db.session.add(ProductAlias(user_id=self.uid, alias_key="latte büyük", alias_name="Latte Büyük", canonical_name="Latte (Büyük)"))
        db.session.commit()
        self.client.post("/panel/platform-eslestirme", data={"_csrf_token": "test", "action": "rename",
                                                             "old": "Latte (Büyük)", "new": "Latte"})
        got = {a.alias_key: a.canonical_name for a in ProductAlias.query.filter_by(user_id=self.uid)}
        self.assertEqual(got["latte büyük"], "Latte")
        self.assertEqual(got["latte (büyük)"], "Latte")


if __name__ == "__main__":
    unittest.main()


class QrSyncTest(ProductAvailabilityTest):
    CLOSED_MENU = [{"id": 11, "name": "Sahlep", "status": "PASSIVE", "price": 150.0}]

    @patch("integrations.trendyolgo.get_meal_products", return_value=CLOSED_MENU)
    def test_banner_and_qr_sync_closes_items_closed_on_platforms(self, _menu):
        html = self.client.get("/panel/urun-durumu").get_data(as_text=True)
        self.assertIn("kapalı ama QR menünüzde hâlâ açık", html)
        self.client.post("/panel/urun-durumu", data={"_csrf_token": "test", "action": "qr-sync"})
        self.assertFalse(MenuItem.query.filter_by(name="Salep").first().is_available)
        html = self.client.get("/panel/urun-durumu").get_data(as_text=True)
        self.assertNotIn("kapalı ama QR menünüzde hâlâ açık", html)


class ActiveTableOrdersTest(ProductAvailabilityTest):
    def test_table_order_note_on_active_screen(self):
        from models import TableOrder, TableOrderLine
        o = TableOrder(user_id=self.uid, table_name="Masa 4", status="preparing", note="Şekersiz olsun", total=200)
        o.lines.append(TableOrderLine(name="Latte · Yulaf sütü", price=200, quantity=1))
        db.session.add(o)
        db.session.add(TableOrder(user_id=self.uid, table_name="Masa 9", status="served", note="eski", total=10))
        db.session.commit()
        html = self.client.get("/panel/aktif-siparisler").get_data(as_text=True)
        self.assertIn("Masa 4", html)
        self.assertIn("📝 Şekersiz olsun", html)
        self.assertNotIn("Masa 9", html)
        resp = self.client.post(f"/panel/menu/siparis/{o.id}/served",
                                data={"_csrf_token": "test", "next": "/panel/aktif-siparisler?"})
        self.assertEqual(resp.headers["Location"].split("?")[0].rstrip("/").endswith("/panel/aktif-siparisler"), True)
