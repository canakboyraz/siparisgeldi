import unittest
from datetime import datetime, timedelta

from app import create_app
from extensions import db
from models import Order, User
from routes.dashboard import _build_heatmap


class TestConfig:
    TESTING = True
    SECRET_KEY = "test-only"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    RUN_SCHEDULER = False


class HeatmapTest(unittest.TestCase):
    def test_build_heatmap_levels_and_morning(self):
        counts = [[0] * 24 for _ in range(7)]
        totals = [[0.0] * 24 for _ in range(7)]
        counts[0][9] = 2; totals[0][9] = 400
        counts[4][20] = 8; totals[4][20] = 3200
        hm = _build_heatmap(counts, totals, [2] * 7, ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"])
        self.assertEqual(hm["hours"][0], 8)
        self.assertEqual(hm["best"], {"day": "Cuma", "hour": 20, "count": 8})
        self.assertEqual(hm["morning_count"], 2)
        self.assertAlmostEqual(hm["morning_share"], 20.0)
        friday = hm["rows"][4]["cells"][hm["hours"].index(20)]
        self.assertEqual(friday["level"], 5)
        self.assertEqual(friday["per_week"], 4)

    def test_page_renders_heatmap(self):
        app = create_app(TestConfig, start_scheduler=False)
        with app.app_context():
            user = User(email="hm@example.invalid", name="Hm", password_hash="x")
            db.session.add(user)
            db.session.flush()
            db.session.add(Order(user_id=user.id, platform="trendyolgo", external_id="h1", status="Delivered",
                                 total_price=250, created_at=datetime.utcnow() - timedelta(hours=1)))
            db.session.commit()
            client = app.test_client()
            with client.session_transaction() as s:
                s["_user_id"] = str(user.id)
                s["_fresh"] = True
            html = client.get("/panel/istatistikler").get_data(as_text=True)
            self.assertIn("Gün ve saate göre sipariş haritası", html)
            self.assertIn('class="heatmap"', html)
            db.session.remove()
            db.drop_all()
