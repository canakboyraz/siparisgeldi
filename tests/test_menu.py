import io
import json
import re
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock

from PIL import Image

from app import create_app
from extensions import db
import menu
from models import MenuCategory, MenuImage, MenuItem, MenuSetting, MenuTable, TableCall, TableOrder, User


class TestConfig:
    TESTING = True
    SECRET_KEY = "test-only"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    RUN_SCHEDULER = False
    TRIAL_DAYS = 0
    ENCRYPTION_KEY = "M0dkZ3VvQ1ZqZ0x2b3pXVmJ6a1FwR3hJb1N5c3h6Zkk="


class MenuTest(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig, start_scheduler=False)
        from flask import g
        self.app.before_request(lambda: g.pop("_login_user", None) and None)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.owner = self._user("pion@kafe.com", "Pion Coffee")
        self._user("baska@kafe.com", "Başka")
        self.staff = self.app.test_client()
        self._login(self.staff, "pion@kafe.com")
        self.guest = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def _user(self, email, name):
        u = User(name=name, email=email)
        u.set_password("sifre12345")
        db.session.add(u)
        db.session.commit()
        return u

    @staticmethod
    def _csrf(client, path):
        html = client.get(path).get_data(as_text=True)
        return re.search(r'(?:name="_csrf_token" value|data-csrf)="([^"]+)"', html).group(1)

    def _login(self, client, email):
        token = self._csrf(client, "/giris")
        client.post("/giris", data={"_csrf_token": token, "email": email, "password": "sifre12345"})

    def _post(self, path, data, page="/panel/menu/urunler", **kw):
        return self.staff.post(path, data=dict(data, _csrf_token=self._csrf(self.staff, page)), **kw)

    def _png(self, size=(1600, 1200)):
        buf = io.BytesIO()
        Image.new("RGB", size, (200, 120, 60)).save(buf, "PNG")
        buf.seek(0)
        return buf

    def _build_menu(self):
        self.assertEqual(self.staff.get("/panel/menu").status_code, 200)
        self._post("/panel/menu/kategori", {"name": "Sıcak kahveler"})
        cat = MenuCategory.query.one()
        r = self._post("/panel/menu/urun/yeni", {"name": "Latte", "price": "95", "category_id": str(cat.id),
                                                "description": "Çift shot", "is_active": "1", "is_available": "1",
                                                "photo": (self._png(), "latte.png")},
                       page=f"/panel/menu/urun/yeni?kategori={cat.id}", content_type="multipart/form-data")
        self.assertEqual(r.status_code, 302)
        self._post("/panel/menu/urun/yeni", {"name": "Cheesecake", "price": "120,50", "category_id": str(cat.id),
                                            "is_active": "1", "is_available": "1"}, page=f"/panel/menu/urun/yeni?kategori={cat.id}")
        self._post("/panel/menu/masalar", {"prefix": "Masa", "start": "1", "end": "4"}, page="/panel/menu/masalar")
        return cat

    def test_money_and_format(self):
        self.assertEqual(menu.money("85,5"), Decimal("85.50"))
        self.assertEqual(menu.tl(Decimal("85")), "85 TL")
        self.assertEqual(menu.tl(Decimal("85.5")), "85,50 TL")
        self.assertEqual(menu.tl(Decimal("1250")), "1.250 TL")
        with self.assertRaises(ValueError):
            menu.money("abc")

    def test_build_menu_tables_and_photo(self):
        self._build_menu()
        latte = MenuItem.query.filter_by(name="Latte").one()
        self.assertEqual(latte.price, Decimal("95.00"))
        img = db.session.get(MenuImage, latte.image_id)
        self.assertEqual(img.mime, "image/webp")
        self.assertEqual(Image.open(io.BytesIO(img.data)).size, (1000, 750))       # küçültüldü
        r = self.guest.get(f"/m/img/{latte.image_id}.webp")
        self.assertEqual((r.status_code, r.mimetype), (200, "image/webp"))
        self.assertIn("immutable", r.headers["Cache-Control"])
        self.assertEqual(MenuTable.query.count(), 4)
        self._post("/panel/menu/masalar", {"prefix": "Masa", "start": "3", "end": "5"}, page="/panel/menu/masalar")
        self.assertEqual(MenuTable.query.count(), 5)      # 3, 4 atlandı
        page = self.staff.get("/panel/menu/masalar").get_data(as_text=True)
        self.assertIn("Masa 5", page)
        printed = self.staff.get("/panel/menu/masalar/yazdir").get_data(as_text=True)
        self.assertIn("Okut, menüyü gör, sipariş ver", printed)
        self.assertEqual(printed.count('class="card"'), 5)
        items_page = self.staff.get("/panel/menu/urunler").get_data(as_text=True)
        self.assertIn("Cheesecake", items_page)
        self.assertIn("120,50", items_page)

    def test_customer_orders_from_table(self):
        self._build_menu()
        table = MenuTable.query.filter_by(name="Masa 3").one()
        latte = MenuItem.query.filter_by(name="Latte").one()
        cake = MenuItem.query.filter_by(name="Cheesecake").one()
        page = self.guest.get(f"/m/{table.code}")
        html = page.get_data(as_text=True)
        self.assertIn("Masa 3", html)
        self.assertIn("Latte", html)
        self.assertIn("Sipariş notu", html)
        self.assertIn("sg_menu_cihaz", page.headers.get("Set-Cookie", ""))
        token = self._csrf(self.guest, f"/m/{table.code}")
        send = lambda body: self.guest.post(f"/m/{table.code}/siparis", data=json.dumps(body),   # noqa: E731
                                            headers={"X-CSRF-Token": token, "Content-Type": "application/json"})
        # telefondan gelen fiyat yok sayılır, menü fiyatı kullanılır
        r = send({"items": [{"id": latte.id, "qty": 2, "price": 1}, {"id": cake.id, "qty": 1}],
                  "note": "Latte laktozsuz olsun", "name": "Ayşe"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        data = r.get_json()
        order = db.session.get(TableOrder, data["order"])
        self.assertEqual((order.table_name, order.total, order.note, order.status),
                         ("Masa 3", Decimal("310.50"), "Latte laktozsuz olsun", "new"))
        self.assertEqual([(l.name, l.quantity) for l in order.lines], [("Latte", 2), ("Cheesecake", 1)])
        status = self.guest.get(data["url"]).get_data(as_text=True)
        self.assertIn("Siparişin alındı", status)
        self.assertIn("Birazdan hazırlanmaya", status)
        self.assertIn("310,50 TL", status)
        # aynı telefondan hemen ikinci sipariş engellenir
        r = send({"items": [{"id": latte.id, "qty": 1}]})
        self.assertEqual(r.status_code, 400)
        self.assertIn("az önce", r.get_json()["message"])
        # panelde uyarı + liste
        alert = self.staff.get("/panel/menu/yeni.json").get_json()["items"]
        self.assertEqual((alert[0]["table"], alert[0]["note"]), ("Masa 3", "Latte laktozsuz olsun"))
        self.assertIn("qo-alert", self.staff.get("/panel/aktif-siparisler").get_data(as_text=True))
        listing = self.staff.get("/panel/menu").get_data(as_text=True)
        self.assertIn("Masa 3", listing)
        self.assertIn("Latte laktozsuz olsun", listing)
        # durum değişir, müşteri görür
        tok = self._csrf(self.staff, "/panel/menu")
        r = self.staff.post(f"/panel/menu/siparis/{order.id}/preparing",
                            headers={"X-CSRF-Token": tok, "X-Requested-With": "fetch"})
        self.assertEqual(r.get_json()["status"], "preparing")
        self.assertEqual(self.guest.get(data["url"] + "?json=1").get_json()["status"], "preparing")
        self.assertEqual(self.staff.get("/panel/menu/yeni.json").get_json()["items"], [])
        # başka işletme bu siparişe dokunamaz
        other = self.app.test_client()
        self._login(other, "baska@kafe.com")
        tok2 = self._csrf(other, "/panel/menu")
        self.assertEqual(other.post(f"/panel/menu/siparis/{order.id}/served",
                                    headers={"X-CSRF-Token": tok2, "X-Requested-With": "fetch"}).status_code, 404)

    def test_order_rules(self):
        self._build_menu()
        table = MenuTable.query.first()
        latte = MenuItem.query.filter_by(name="Latte").one()
        with self.assertRaises(menu.OrderError):
            menu.create_order(table, {"items": []}, "d1")
        latte.is_available = False
        db.session.commit()
        with self.assertRaisesRegex(menu.OrderError, "Latte şu an yok"):
            menu.create_order(table, {"items": [{"id": latte.id, "qty": 1}]}, "d1")
        latte.is_available = True
        db.session.commit()
        o = menu.create_order(table, {"items": [{"id": latte.id, "qty": 99}]}, "d1")
        self.assertEqual(o.lines[0].quantity, 20)                        # üst sınır
        x = self._user("x@x.com", "X")
        other_cat = MenuCategory(user_id=x.id, name="Diğer")
        db.session.add(other_cat)
        db.session.flush()
        other_item = MenuItem(user_id=x.id, category_id=other_cat.id, name="Başka", price=1)
        db.session.add(other_item)
        db.session.commit()
        with self.assertRaises(menu.OrderError):
            menu.create_order(table, {"items": [{"id": other_item.id, "qty": 1}]}, "d2")
        setting = MenuSetting.query.filter_by(user_id=self.owner.id).one()
        setting.ordering_open = False
        db.session.commit()
        with self.assertRaisesRegex(menu.OrderError, "sipariş alınmıyor"):
            menu.create_order(table, {"items": [{"id": latte.id, "qty": 1}]}, "d3")
        # görüntüleme bağlantısında sepet yok
        html = self.guest.get(f"/m/{setting.token}").get_data(as_text=True)
        self.assertIn("masandaki QR", html)
        self.assertNotIn('id="qm-send"', html)
        self.assertNotIn("Başka", html)
        self.assertEqual(self.guest.get("/m/yokboyle").status_code, 404)

    def test_call_waiter(self):
        self._build_menu()
        table = MenuTable.query.filter_by(name="Masa 3").one()
        html = self.guest.get(f"/m/{table.code}").get_data(as_text=True)
        self.assertIn("Garson çağır", html)
        setting = MenuSetting.query.filter_by(user_id=self.owner.id).one()
        self.assertNotIn('id="qm-call-btn"', self.guest.get(f"/m/{setting.token}").get_data(as_text=True))  # masasız bağlantıda yok
        token = self._csrf(self.guest, f"/m/{table.code}")
        call = lambda: self.guest.post(f"/m/{table.code}/garson", headers={"X-CSRF-Token": token})   # noqa: E731
        r = call()
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        status_url = r.get_json()["url"]
        self.assertEqual(self.guest.get(status_url).get_json()["status"], "open")
        self.assertEqual(call().get_json()["url"], status_url)          # açık çağrı varken ikincisi açılmaz
        self.assertEqual(TableCall.query.count(), 1)
        # panelde uyarı ve liste
        calls = self.staff.get("/panel/menu/yeni.json").get_json()["calls"]
        self.assertEqual((calls[0]["table"], calls[0]["text"]), ("Masa 3", "Masa 3 garson çağırıyor"))
        self.assertIn("Garson bekleyen masalar", self.staff.get("/panel/menu").get_data(as_text=True))
        # başka işletme kapatamaz
        other = self.app.test_client()
        self._login(other, "baska@kafe.com")
        tok2 = self._csrf(other, "/panel/menu")
        self.assertEqual(other.post(f"/panel/menu/cagri/{calls[0]['id']}/tamam",
                                    headers={"X-CSRF-Token": tok2, "X-Requested-With": "fetch"}).status_code, 404)
        tok = self._csrf(self.staff, "/panel/menu")
        r = self.staff.post(f"/panel/menu/cagri/{calls[0]['id']}/tamam", headers={"X-CSRF-Token": tok, "X-Requested-With": "fetch"})
        self.assertTrue(r.get_json()["ok"])
        self.assertEqual(self.guest.get(status_url).get_json()["status"], "done")
        self.assertEqual(self.staff.get("/panel/menu/yeni.json").get_json()["calls"], [])
        # aynı telefondan hemen yeniden çağrı: kısa bekleme
        r = call()
        self.assertEqual(r.status_code, 400)
        self.assertIn("Az önce", r.get_json()["message"])
        # vazgeç
        TableCall.query.update({"created_at": datetime.utcnow() - timedelta(minutes=1)})
        db.session.commit()
        url2 = call().get_json()["url"]
        self.assertTrue(self.guest.post(url2 + "/iptal", headers={"X-CSRF-Token": token}).get_json()["ok"])
        self.assertEqual(self.guest.get(url2).get_json()["status"], "cancelled")
        # kapatılınca düğme görünmez, çağrı reddedilir
        self._post("/panel/menu/ayarlar", {"action": "calls"}, page="/panel/menu")
        self.assertNotIn('id="qm-call-btn"', self.guest.get(f"/m/{table.code}").get_data(as_text=True))
        TableCall.query.update({"created_at": datetime.utcnow() - timedelta(minutes=1)})
        db.session.commit()
        self.assertEqual(call().status_code, 400)
        self.assertEqual(self.guest.post(f"/m/{setting.token}/garson", headers={"X-CSRF-Token": token}).status_code, 404)

    def test_adisyo_import(self):
        self.staff.get("/panel/menu")
        data = [{"categoryName": "Sıcak İçecekler", "categoryId": 11, "products": [
            {"productName": "Latte", "productId": 501, "productUnits": [
                {"unitName": "Tam", "productUnitId": 9001, "isDefault": True,
                 "prices": [{"price": 110, "orderType": 3, "isActive": True},
                            {"price": 95, "orderType": 1, "isActive": True}]}]},
            {"productName": "Eski ürün", "productId": 502, "productUnits": [
                {"unitName": "Tam", "productUnitId": 9002, "isDefault": True,
                 "prices": [{"price": 50, "orderType": 1, "isActive": False}]}]}]}]
        added, updated, skipped = menu.import_adisyo(self.owner, data)
        self.assertEqual((added, updated, skipped), (1, 0, 1))
        item = MenuItem.query.one()
        self.assertEqual((item.name, item.price, item.adisyo_unit_id), ("Latte", Decimal("95.00"), 9001))   # masa fiyatı
        item.description = "Benim açıklamam"
        db.session.commit()
        data[0]["products"][0]["productUnits"][0]["prices"][1]["price"] = 100
        self.assertEqual(menu.import_adisyo(self.owner, data), (0, 1, 1))
        db.session.expire_all()
        self.assertEqual((item.price, item.description), (Decimal("100.00"), "Benim açıklamam"))
        self.assertEqual(MenuCategory.query.count(), 1)
        # panel düğmesi: bağlantı yoksa uyarır
        r = self._post("/panel/menu/adisyo-aktar", {})
        self.assertEqual(r.status_code, 302)

    def _adisyo(self):
        from models import AdisyoConnection, Integration
        intg = Integration(user_id=self.owner.id, platform="adisyo", is_active=True)
        db.session.add(intg)
        conn = AdisyoConnection(integration=intg, restaurant_name="Pion", consumer="SG")
        conn.api_key, conn.api_secret = "k", "s"
        db.session.add(conn)
        db.session.commit()

    @staticmethod
    def _resp(payload):
        r = mock.Mock(status_code=200)
        r.json.return_value = payload
        return r

    def test_send_order_to_adisyo_table(self):
        self._build_menu()
        self._adisyo()
        latte = MenuItem.query.filter_by(name="Latte").one()
        cake = MenuItem.query.filter_by(name="Cheesecake").one()
        latte.adisyo_unit_id = 9001
        db.session.commit()
        tables = {"status": 100, "data": [{"id": 1, "name": "Salon", "tables": [
            {"id": 101, "name": "MASA 3"}, {"id": 102, "name": "Masa-1"}, {"id": 103, "name": "Bahçe 1"}]}]}
        with mock.patch("requests.request", return_value=self._resp(tables)):
            r = self._post("/panel/menu/adisyo-masalar", {}, page="/panel/menu/masalar")
        self.assertEqual(r.status_code, 302)
        t3 = MenuTable.query.filter_by(name="Masa 3").one()
        self.assertEqual((t3.adisyo_table_id, MenuTable.query.filter_by(name="Masa 1").one().adisyo_table_id), (101, 102))
        self.assertIsNone(MenuTable.query.filter_by(name="Masa 2").one().adisyo_table_id)
        page = self.staff.get("/panel/menu/masalar").get_data(as_text=True)
        self.assertIn("Adisyo: Salon · Bahçe 1", page)
        with mock.patch("requests.request", return_value=self._resp(tables)):
            self._post("/panel/menu/adisyo-masalar", {"action": "create"}, page="/panel/menu/masalar")
        self.assertEqual(MenuTable.query.filter_by(name="Bahçe 1").one().adisyo_table_id, 103)
        # elle eşleştirme: listede olmayan id kabul edilmez
        t2 = MenuTable.query.filter_by(name="Masa 2").one()
        self._post(f"/panel/menu/masa/{t2.id}/adisyo", {"adisyo_table_id": "999"}, page="/panel/menu/masalar")
        self.assertIsNone(db.session.get(MenuTable, t2.id).adisyo_table_id)

        # Adisyo karşılığı olmayan ürün varsa gönderilmez
        o = menu.create_order(t3, {"items": [{"id": latte.id, "qty": 2}, {"id": cake.id, "qty": 1}]}, "d1")
        with mock.patch("requests.request") as call:
            ok, msg = menu.send_to_adisyo(o)
        self.assertFalse(ok)
        self.assertIn("Cheesecake", msg)
        call.assert_not_called()
        self.assertEqual(o.adisyo_state, "error")

        # artık Hazırlanıyor'a basınca yazılmaz; masa hesabı "Ödeme alındı" ile kapanınca tek sipariş yazılır
        TableOrder.query.filter_by(id=o.id).update({"status": "cancelled"})
        db.session.commit()
        self._post("/panel/menu/ayarlar", {"action": "adisyo_send", "value": "accept"}, page="/panel/menu")
        o2 = menu.create_order(t3, {"items": [{"id": latte.id, "qty": 2}], "note": "az köpük"}, "d2")
        tok = self._csrf(self.staff, "/panel/menu")
        with mock.patch("requests.request") as call:
            self.staff.post(f"/panel/menu/siparis/{o2.id}/preparing",
                            headers={"X-CSRF-Token": tok, "X-Requested-With": "fetch"})
        call.assert_not_called()
        o3 = menu.create_order(t3, {"items": [{"id": latte.id, "qty": 1}]}, "d3")
        page = self.staff.get("/panel/menu").get_data(as_text=True)
        self.assertIn("Açık masa hesapları (1)", page)
        self.assertIn("2 sipariş", page)
        self.assertIn("<b>3×</b> Latte", page)
        # Adisyo hata: hesap açık kalır
        with mock.patch("requests.request", return_value=self._resp({"status": 715, "message": "Hatalı"})):
            self._post(f"/panel/menu/hesap/{t3.id}/kapat", {"adisyo": "1"}, page="/panel/menu")
        db.session.expire_all()
        self.assertIsNone(db.session.get(TableOrder, o2.id).paid_at)
        self.assertIn("Adisyo'suz kapat", self.staff.get("/panel/menu").get_data(as_text=True))
        # başarılı: tek SaveOrder, ürünler birleşik, masa sıfırlanır
        with mock.patch("requests.request", return_value=self._resp({"status": 100, "orderId": 55501})) as call:
            self._post(f"/panel/menu/hesap/{t3.id}/kapat", {"adisyo": "1"}, page="/panel/menu")
        self.assertEqual(call.call_count, 1)
        body = call.call_args.kwargs["json"]
        self.assertEqual((body["TableId"], body["OrderTotal"], body["WebOrderId"]), (101, 285.0, f"sg-qr-hesap-{o2.id}"))
        self.assertEqual(body["OrderDetails"], [{"ProductUnitId": 9001, "Quantity": 3, "Name": "Latte", "IsMenu": False}])
        self.assertIn("az köpük", body["OrderNote"])
        db.session.expire_all()
        for oid in (o2.id, o3.id):
            row = db.session.get(TableOrder, oid)
            self.assertEqual((row.adisyo_state, row.adisyo_order_id, row.status), ("sent", "55501", "served"))
            self.assertIsNotNone(row.paid_at)
        self.assertNotIn("Açık masa hesapları", self.staff.get("/panel/menu").get_data(as_text=True))
        # yeni sipariş yeni hesap açar
        o5 = menu.create_order(t3, {"items": [{"id": latte.id, "qty": 1}]}, "d5")
        self.assertIn("1 sipariş", self.staff.get("/panel/menu").get_data(as_text=True))
        # Adisyo'da eşleşmemiş masa: masasız (gel-al) sipariş olarak yazılır
        t2 = db.session.get(MenuTable, t2.id)
        menu.create_order(t2, {"items": [{"id": latte.id, "qty": 1}]}, "d4")
        with mock.patch("requests.request", return_value=self._resp({"status": 100, "orderId": 7})) as call:
            self._post(f"/panel/menu/hesap/{t2.id}/kapat", {"adisyo": "1"}, page="/panel/menu")
        body = call.call_args.kwargs["json"]
        self.assertNotIn("TableId", body)
        self.assertEqual(body["OrderType"], 3)
        self.assertEqual(body["CustomerName"], "Masa 2")
        # Adisyo kapalıyken sadece kapatır
        with mock.patch("requests.request") as call:
            self._post(f"/panel/menu/hesap/{t3.id}/kapat", {"adisyo": "0"}, page="/panel/menu")
        call.assert_not_called()
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(TableOrder, o5.id).paid_at)

    def test_item_options(self):
        groups = menu.parse_options("Süt seçimi: Laktozsuz süt, Yulaf sütü +30, Badem sütü +30 TL\nEkstra (çoklu): Çikolata sosu +30")
        self.assertEqual(groups[0], {"name": "Süt seçimi", "multi": False, "required": False, "choices": [
            {"name": "Laktozsuz süt", "price": 0.0}, {"name": "Yulaf sütü", "price": 30.0}, {"name": "Badem sütü", "price": 30.0}]})
        self.assertTrue(groups[1]["multi"])
        with self.assertRaises(ValueError):
            menu.parse_options("Süt seçimi yulaf")
        cat = self._build_menu()
        latte = MenuItem.query.filter_by(name="Latte").one()
        cake = MenuItem.query.filter_by(name="Cheesecake").one()
        page = f"/panel/menu/urun/{latte.id}"
        self._post(page, {"name": "Latte", "price": "95", "category_id": str(cat.id), "is_active": "1", "is_available": "1",
                          "options": "Süt seçimi: Laktozsuz süt, Yulaf sütü +30, Badem sütü +30",
                          "apply_to": str(cake.id)}, page=page)
        db.session.expire_all()
        self.assertEqual(len(menu.item_options(db.session.get(MenuItem, cake.id))), 1)
        self.assertIn("Yulaf sütü +30", self.staff.get(page).get_data(as_text=True))
        self._post(f"/panel/menu/urun/{cake.id}", {"name": "Cheesecake", "price": "120,50", "category_id": str(cat.id),
                   "is_active": "1", "is_available": "1", "options": ""}, page=f"/panel/menu/urun/{cake.id}")
        t = MenuTable.query.filter_by(name="Masa 1").one()
        o = menu.create_order(t, {"items": [{"id": latte.id, "qty": 2, "opts": [[0, 1]]},
                                            {"id": latte.id, "qty": 1, "opts": []},
                                            {"id": latte.id, "qty": 1, "opts": [[0, 1]]}]}, "dx")
        lines = sorted((l.name, l.quantity, float(l.price)) for l in o.lines)
        self.assertEqual(lines, [("Latte", 1, 95.0), ("Latte · Yulaf sütü", 3, 125.0)])
        self.assertEqual(float(o.total), 95 + 3 * 125)
        for bad in ([[0, 9]], [[0, 1], [0, 2]], [["x", 1]]):
            with self.assertRaises(menu.OrderError):
                menu.create_order(t, {"items": [{"id": latte.id, "qty": 1, "opts": bad}]}, "dy")
        # menüde seçenekler görünür (müşteri verisi)
        self.assertIn("Yulaf s\\u00fct\\u00fc", self.app.test_client().get(f"/m/{t.code}").get_data(as_text=True))
        # Adisyo: seçenek ürün notu olarak gider
        latte.adisyo_unit_id = 9001
        db.session.commit()
        payload = menu.account_payload([o], t)
        self.assertIn({"ProductUnitId": 9001, "Quantity": 3, "Name": "Latte", "IsMenu": False,
                       "OrderDetailNote": "Yulaf sütü"}, payload["OrderDetails"])

    def test_item_allergens_and_calories(self):
        cat = self._build_menu()
        latte = MenuItem.query.filter_by(name="Latte").one()
        page = f"/panel/menu/urun/{latte.id}"
        base = {"name": "Latte", "price": "95", "category_id": str(cat.id), "is_active": "1", "is_available": "1"}
        self._post(page, dict(base, allergens=["sut", "gluten", "uydurma"], calories="180", info="350 ml"), page=page)
        db.session.expire_all()
        latte = db.session.get(MenuItem, latte.id)
        self.assertEqual(latte.allergens, "gluten,sut")
        self.assertEqual((latte.calories, latte.info), (180, "350 ml"))
        self.assertEqual([a["key"] for a in menu.item_allergens(latte)], ["gluten", "sut"])
        t = MenuTable.query.filter_by(name="Masa 1").one()
        html = self.app.test_client().get(f"/m/{t.code}").get_data(as_text=True)
        self.assertIn("180 kcal", html)
        self.assertRegex(html, r'"kcal": ?180')
        # geçersiz kalori kaydedilmez
        r = self._post(page, dict(base, calories="abc"), page=page)
        self.assertEqual(r.status_code, 400)
        # boş bırakınca temizlenir
        self._post(page, dict(base), page=page)
        db.session.expire_all()
        latte = db.session.get(MenuItem, latte.id)
        self.assertEqual((latte.allergens, latte.calories, latte.info), (None, None, None))

    def test_menu_settings_toggles(self):
        self._build_menu()
        t = MenuTable.query.filter_by(name="Masa 1").one()
        anon = self.app.test_client()
        self.assertIn('id="qm-call"', anon.get(f"/m/{t.code}").get_data(as_text=True))
        self._post("/panel/menu/ayarlar", {"title": "Pion", "welcome": "", "has_flags": "1", "ordering_open": "1"})
        self.assertNotIn('id="qm-call"', anon.get(f"/m/{t.code}").get_data(as_text=True))
        self.assertEqual(anon.post(f"/m/{t.code}/garson").status_code in (400, 403, 404, 409), True)
        self._post("/panel/menu/ayarlar", {"title": "Pion", "welcome": "", "has_flags": "1", "calls_open": "1"})
        page = anon.get(f"/m/{t.code}").get_data(as_text=True)
        self.assertIn('id="qm-call"', page)
        self.assertIn('data-can-order="0"', page)

    def test_hide_sold_out(self):
        self._build_menu()
        t = MenuTable.query.filter_by(name="Masa 1").one()
        cake = MenuItem.query.filter_by(name="Cheesecake").one()
        cake.is_available = False
        db.session.commit()
        anon = self.app.test_client()
        # varsayılan: tükenen ürün "Tükendi" yazısıyla görünür (eski davranış)
        page = anon.get(f"/m/{t.code}").get_data(as_text=True)
        self.assertIn("Cheesecake", page)
        self.assertIn("Tükendi", page)
        # ayar açılınca tükenen ürün menüde hiç görünmez, diğerleri görünür
        self._post("/panel/menu/ayarlar", {"title": "Pion", "welcome": "", "has_flags": "1", "ordering_open": "1",
                                           "calls_open": "1", "hide_sold_out": "1"})
        self.assertTrue(MenuSetting.query.filter_by(user_id=self.owner.id).one().hide_sold_out)
        page = anon.get(f"/m/{t.code}").get_data(as_text=True)
        self.assertNotIn("Cheesecake", page)
        self.assertIn("Latte", page)
        # tüm ürünleri tükenen kategori de gizlenir
        MenuItem.query.filter_by(name="Latte").one().is_available = False
        db.session.commit()
        page = anon.get(f"/m/{t.code}").get_data(as_text=True)
        self.assertNotIn("Sıcak kahveler", page)
        # ürün tekrar satışa açılınca geri gelir
        cake.is_available = True
        db.session.commit()
        self.assertIn("Cheesecake", anon.get(f"/m/{t.code}").get_data(as_text=True))
        # ayar kapatılınca eski davranışa döner
        self._post("/panel/menu/ayarlar", {"title": "Pion", "welcome": "", "has_flags": "1", "ordering_open": "1",
                                           "calls_open": "1"})
        self.assertIn("Latte", anon.get(f"/m/{t.code}").get_data(as_text=True))

    def test_contact_phone(self):
        self._build_menu()
        setting = MenuSetting.query.filter_by(user_id=self.owner.id).one()
        anon = self.app.test_client()
        self.assertNotIn("qm-contact", anon.get(f"/m/{setting.token}").get_data(as_text=True))
        form = {"title": "Pion", "welcome": "", "has_flags": "1", "ordering_open": "1", "calls_open": "1",
                "contact_phone": "0532 123 45 67", "contact_call": "1", "contact_wa": "1"}
        self._post("/panel/menu/ayarlar", form)
        self.assertEqual(MenuSetting.query.filter_by(user_id=self.owner.id).one().contact_phone, "+905321234567")
        page = anon.get(f"/m/{setting.token}").get_data(as_text=True)
        self.assertIn('href="tel:+905321234567"', page)
        self.assertIn("wa.me/905321234567", page)
        # geçersiz numara kaydedilmez, eskisi kalır
        self._post("/panel/menu/ayarlar", {**form, "contact_phone": "12"})
        self.assertEqual(MenuSetting.query.filter_by(user_id=self.owner.id).one().contact_phone, "+905321234567")
        # boş bırakınca düğmeler kalkar
        self._post("/panel/menu/ayarlar", {**form, "contact_phone": ""})
        self.assertNotIn("qm-contact", anon.get(f"/m/{setting.token}").get_data(as_text=True))

    def test_merge_sizes(self):
        cat = self._build_menu()
        for name, price in (("Latte Büyük", "105"), ("Çay", "50"), ("Çay Büyük", "60")):
            self._post("/panel/menu/urun/yeni", {"name": name, "price": price, "category_id": str(cat.id),
                                                "is_active": "1", "is_available": "1"},
                       page=f"/panel/menu/urun/yeni?kategori={cat.id}")
        self._post("/panel/menu/boylari-birlestir", {})
        latte = MenuItem.query.filter_by(name="Latte").one()
        big = MenuItem.query.filter_by(name="Latte Büyük").one()
        cay, cay_big = MenuItem.query.filter_by(name="Çay").one(), MenuItem.query.filter_by(name="Çay Büyük").one()
        self.assertEqual(big.variant_of, latte.id)
        self.assertEqual(cay_big.variant_of, cay.id)
        t = MenuTable.query.filter_by(name="Masa 1").one()
        page = self.guest.get(f"/m/{t.code}").get_data(as_text=True)
        self.assertNotIn("<h3>Latte Büyük</h3>", page)       # ayrı kart yok
        self.assertIn("'den başlayan", page)
        # büyük boy sepete kendi ürünü olarak girer, fiyatı kendi fiyatı
        order = menu.create_order(t, {"items": [{"id": big.id, "qty": 1}]}, "d-size")
        self.assertEqual(order.lines[0].item_id, big.id)
        self.assertEqual(Decimal(str(order.total)), Decimal("105"))
        # ayır: tekrar ayrı ürün
        self._post(f"/panel/menu/urun/{latte.id}/boylari-ayir", {})
        self.assertIsNone(db.session.get(MenuItem, big.id).variant_of)
        self.assertIn("Latte Büyük", self.guest.get(f"/m/{t.code}").get_data(as_text=True))

    def test_staff_telegram(self):
        from models import StaffChat, User
        import worker
        self._build_menu()
        page = self.staff.get("/panel/menu/personel").get_data(as_text=True)
        setting = MenuSetting.query.one()
        self.assertTrue(setting.staff_tg_token.startswith("p_"))
        # worker /start p_<token> → personel bağlanır, sahibin bağı değişmez
        owner = db.session.get(User, self.owner.id)
        owner.telegram_chat_id = "111"
        db.session.commit()
        upd = [{"update_id": 5, "message": {"text": f"/start {setting.staff_tg_token}", "chat": {"id": 222, "first_name": "Doğa"}}}]
        self.app.config["TELEGRAM_BOT_TOKEN"] = "x"
        with mock.patch("notifications.telegram.get_updates", return_value=upd), \
             mock.patch("notifications.telegram.send_message") as sent:
            worker.poll_telegram_binds(self.app)
            worker.poll_telegram_binds(self.app)   # aynı güncelleme tekrar gelse de çift kayıt olmaz
        self.assertIn("personel bildirimleri açıldı", sent.call_args_list[0].args[2])
        self.assertEqual(StaffChat.query.count(), 1)
        self.assertEqual(StaffChat.query.one().name, "Doğa")
        self.assertEqual(db.session.get(User, owner.id).telegram_chat_id, "111")
        self.assertEqual(menu.staff_targets(owner.id), ["111", "222"])
        self.assertIn("Doğa", self.staff.get("/panel/menu/personel").get_data(as_text=True))
        # sipariş ve çağrı herkese gider
        self.app.config["TESTING"] = False
        t = MenuTable.query.filter_by(name="Masa 1").one()
        latte = MenuItem.query.filter_by(name="Latte").one()
        with mock.patch("notifications.telegram.send_message") as sent, \
             mock.patch("threading.Thread", side_effect=lambda target, **kw: mock.Mock(start=target)):
            menu.create_order(t, {"items": [{"id": latte.id, "qty": 1}]}, "dz")   # bildirimi kendisi gönderir
        self.app.config["TESTING"] = True
        self.assertEqual(sorted(c.args[1] for c in sent.call_args_list), ["111", "222"])
        # link yenile: eski link çalışmaz; kaldır
        old = setting.staff_tg_token
        self._post("/panel/menu/personel", {"action": "renew"}, page="/panel/menu/personel")
        db.session.expire_all()
        self.assertNotEqual(MenuSetting.query.one().staff_tg_token, old)
        self.assertEqual(menu.bind_staff_chat(old, "333", "X"), (None, False))
        self._post("/panel/menu/personel", {"action": "remove", "id": str(StaffChat.query.one().id)}, page="/panel/menu/personel")
        self.assertEqual(StaffChat.query.count(), 0)

if __name__ == "__main__":
    unittest.main()


class QrMenuImprovementsTest(MenuTest):
    def _place(self, table, items, note=""):
        token = self._csrf(self.guest, f"/m/{table.code}")
        r = self.guest.post(f"/m/{table.code}/siparis", data=json.dumps({"items": items, "note": note}),
                            headers={"X-CSRF-Token": token, "Content-Type": "application/json"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()

    def test_suggestions_and_logo(self):
        cat = self._build_menu()
        self._post("/panel/menu/kategori", {"name": "Tatlılar"})
        tatli = MenuCategory.query.filter_by(name="Tatlılar").one()
        for name in ("Browni", "Cookie Pie"):
            self._post("/panel/menu/urun/yeni", {"name": name, "price": "250", "category_id": str(tatli.id),
                                                "is_active": "1", "is_available": "1"},
                       page=f"/panel/menu/urun/yeni?kategori={tatli.id}")
        cookie = MenuItem.query.filter_by(name="Cookie Pie").one()
        browni = MenuItem.query.filter_by(name="Browni").one()
        table = MenuTable.query.filter_by(name="Masa 2").one()
        self._place(table, [{"id": cookie.id, "qty": 2}])          # Cookie Pie en çok satan
        ids = menu.suggestion_ids(self.owner.id, menu.categories(self.owner, public=True))
        self.assertEqual(ids, [cookie.id, browni.id])
        html = self.guest.get(f"/m/{table.code}").get_data(as_text=True)
        self.assertIn(f'data-suggest="{cookie.id},{browni.id}"', html)
        self.assertIn("Yanına ne iyi gider?", html)
        # ayar kapatılınca öneri yok
        self._post("/panel/menu/ayarlar", {"has_flags": "1", "ordering_open": "1", "title": "Pion"})
        self.assertIn('data-suggest=""', self.guest.get(f"/m/{table.code}").get_data(as_text=True))
        # logo
        r = self._post("/panel/menu/ayarlar", {"has_flags": "1", "ordering_open": "1", "suggest_on": "1",
                                               "logo": (self._png((400, 400)), "logo.png")},
                       content_type="multipart/form-data")
        self.assertEqual(r.status_code, 302)
        setting = menu.get_setting(self.owner)
        self.assertTrue(setting.logo_image_id)
        self.assertIn("qm-logo-img", self.guest.get(f"/m/{table.code}").get_data(as_text=True))

    def test_table_order_stamp_claim(self):
        from models import LoyaltyCustomer, LoyaltyOrderClaim, LoyaltyProgram
        self._build_menu()
        program = LoyaltyProgram(user_id=self.owner.id, token="tok123", name="Pion", reward="1 kahve",
                                 stamps_required=6, welcome_stamps=2, stamps_per_visit=1)
        db.session.add(program)
        db.session.commit()
        latte = MenuItem.query.filter_by(name="Latte").one()
        table = MenuTable.query.filter_by(name="Masa 1").one()
        data = self._place(table, [{"id": latte.id, "qty": 1}])
        status = self.guest.get(data["url"]).get_data(as_text=True)
        self.assertIn("Bu siparişin damgasını al", status)
        claim_url = re.search(r'href="(https?://[^"]+/k/tok123/s/[^"]+)"', status).group(1)
        path = claim_url.split("://", 1)[1].split("/", 1)[1]
        page = self.guest.get("/" + path)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Damgamı al", page.get_data(as_text=True))
        token = self._csrf(self.guest, "/" + path)
        self.guest.post("/" + path, data={"_csrf_token": token, "name": "Ayşe", "phone": "0532 123 45 67",
                                          "consent": "1"})
        claim = LoyaltyOrderClaim.query.one()
        self.assertEqual(claim.order_id, -data["order"])
        customer = LoyaltyCustomer.query.one()
        self.assertGreaterEqual(customer.stamps, 3)
