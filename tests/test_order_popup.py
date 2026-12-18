import unittest

from app import create_app
from extensions import db
from models import Order, User


class TestConfig:
    TESTING = True
    SECRET_KEY = "test-only"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    RUN_SCHEDULER = False


class OrderPopupTest(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig, start_scheduler=False)
        self.context = self.app.app_context()
        self.context.push()
        user = User(email="pop@example.invalid", name="Pop", password_hash="x")
        db.session.add(user)
        db.session.flush()
        self.uid = user.id
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["_user_id"] = str(user.id)
            session["_fresh"] = True

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def add(self, ext, status):
        o = Order(user_id=self.uid, platform="trendyolgo", external_id=ext, status=status, total_price=100)
        db.session.add(o)
        db.session.commit()
        return o

    def poll(self, **params):
        return self.client.get("/panel/aktif-siparisler/yeni-kontrol", query_string=params).get_json()

    def test_only_unaccepted_orders_pop_up(self):
        self.add("a", "Created")
        self.add("b", "Picking")      # Trendyol arayüzünden kabul edilmiş
        self.add("c", "Prepared")
        data = self.poll(since_id=0)
        self.assertEqual([o["order_number"] for o in data["orders"]], ["a"])

    def test_unknown_since_id_does_not_replay_history(self):
        self.add("a", "Created")
        data = self.poll(since_id=-1)
        self.assertEqual(data["orders"], [])
        self.assertGreater(data["latest_id"], 0)

    def test_shown_order_accepted_elsewhere_reports_not_pending(self):
        o = self.add("a", "Created")
        o.status = "Picking"
        db.session.commit()
        data = self.poll(since_id=o.id, watch_id=o.id)
        self.assertIs(data["watch_pending"], False)


if __name__ == "__main__":
    unittest.main()


class ActiveOrdersPrintTest(OrderPopupTest):
    def test_active_ticket_has_one_click_print_button(self):
        o = self.add("p1", "Picking")
        html = self.client.get("/panel/aktif-siparisler").get_data(as_text=True)
        self.assertIn('class="btn btn-ghost btn-sm ticket-print"', html)
        self.assertIn(f'data-print-url="/panel/siparis/{o.id}?yazdir=1"', html)
        self.assertIn('id="ticket-board"', html)
        self.assertIn("refreshBoard", html)

    def test_detail_prints_itself_only_when_asked(self):
        o = self.add("p2", "Picking")
        plain = self.client.get(f"/panel/siparis/{o.id}").get_data(as_text=True)
        auto = self.client.get(f"/panel/siparis/{o.id}?yazdir=1").get_data(as_text=True)
        self.assertNotIn("window.print(); }, 300", plain)
        self.assertIn("window.print(); }, 300", auto)
        self.assertIn("window.self !== window.top", auto)


class AutoPrintTest(OrderPopupTest):
    def test_auto_print_toggle_and_ticket_ids(self):
        o = self.add("ap1", "Picking")
        html = self.client.get("/panel/aktif-siparisler").get_data(as_text=True)
        self.assertIn('id="auto-print-toggle"', html)
        self.assertIn(f'data-order-id="{o.id}" class="ticket', html)
        self.assertIn("var onActiveTab = true;", html)
        self.assertIn("--kiosk-printing", html)
        other = self.client.get("/panel/aktif-siparisler?durum=iptal").get_data(as_text=True)
        self.assertIn("var onActiveTab = false;", other)
