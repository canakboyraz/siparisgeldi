import unittest
from datetime import datetime
from unittest import mock

import reviews as rv
from app import create_app
from extensions import db
from models import Integration, PlatformReview, User


class TestConfig:
    TESTING = True
    SECRET_KEY = "test-only"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    RUN_SCHEDULER = False
    ENCRYPTION_KEY = "M0dkZ3VvQ1ZqZ0x2b3pXVmJ6a1FwR3hJb1N5c3h6Zkk="


def raw(rid, avg, text=None, answer=None, created=1766000000000, delivery=5):
    comment = {}
    if text:
        comment["text"] = text
    if answer:
        comment["restaurantAnswer"] = answer
    return {"reviewId": rid, "orderParentId": 11950000000, "createdDate": created,
            "rating": {"flavorScore": avg, "serviceScore": avg, "deliveryScore": delivery, "average": avg},
            "products": [{"productId": "1", "name": "Latte", "modifierProducts": []}], "comment": comment}


class ReviewsTest(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig, start_scheduler=False)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.user = User(email="rv@example.invalid", name="Rv", password_hash="x",
                         receipt_footer="Bir aksilik olduysa lütfen bizi arayın.\n0507 499 87 85 · Pion Coffee")
        db.session.add(self.user)
        db.session.flush()
        self.intg = Integration(user_id=self.user.id, platform="trendyolgo", is_active=True,
                                tgo_supplier_id="1", tgo_store_id="2", tgo_api_key="k", tgo_api_secret="s")
        db.session.add(self.intg)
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

    def test_parse_and_upsert_is_idempotent(self):
        with mock.patch.object(rv.tgo, "get_reviews", return_value=[raw("a", 5, "harika"), raw("b", 2, "kahve soğuk geldi")]):
            self.assertEqual(len(rv.sync_trendyol(self.intg)), 2)
            self.assertEqual(len(rv.sync_trendyol(self.intg)), 0)
        b = PlatformReview.query.filter_by(review_id="b").one()
        self.assertEqual((b.rating, b.products, b.comment), (2.0, "Latte", "kahve soğuk geldi"))
        self.assertTrue(rv.is_low(b))

    def test_draft_mentions_problem_and_phone(self):
        r = PlatformReview(rating=2, comment="Kahve soğuk ve geç geldi", products="Latte", delivery_score=2, flavor_score=2)
        text = rv.draft_answer(r, self.user)
        self.assertIn("üzgünüz", text)
        self.assertIn("sıcaklıkta", text)
        self.assertIn("gecikmesi", text)
        self.assertIn("0507 499 87 85", text)
        good = rv.draft_answer(PlatformReview(rating=5, comment="çok iyi", products="Latte"), self.user)
        self.assertIn("Latte siparişinizi beğenmenize", good)

    def test_answer_flow_requires_user_post(self):
        with mock.patch.object(rv.tgo, "get_reviews", return_value=[raw("c", 3, "fena değil")]):
            rv.sync_trendyol(self.intg)
        review = PlatformReview.query.filter_by(review_id="c").one()
        html = self.client.get("/panel/yorumlar").get_data(as_text=True)
        self.assertIn("fena değil", html)
        self.assertIn("Cevabı gönder", html)
        from routes import dashboard
        with mock.patch.object(dashboard.tgo, "answer_review") as send:
            self.client.post("/panel/yorumlar", data={"_csrf_token": "test", "action": "answer", "id": review.id,
                                                      "text": "Teşekkürler"})
        self.assertEqual(send.call_count, 1)
        db.session.refresh(review)
        self.assertEqual(review.answer_status, "WAITING_FOR_APPROVE")
        # Trendyol henüz cevabı göstermese de sonraki senkron gönderilen cevabı silmez
        with mock.patch.object(rv.tgo, "get_reviews", return_value=[raw("c", 3, "fena değil")]):
            rv.sync_trendyol(self.intg)
        db.session.refresh(review)
        self.assertEqual(review.answer_text, "Teşekkürler")

    def test_worker_notifies_new_low_scores_but_not_on_first_sync(self):
        import worker
        with mock.patch.object(rv.tgo, "get_reviews", return_value=[raw("old", 1, "kötü")]), \
             mock.patch.object(worker, "send_to_user") as send:
            worker.sync_reviews(self.app)
        self.assertEqual(send.call_count, 0)
        with mock.patch.object(rv.tgo, "get_reviews", return_value=[raw("old", 1, "kötü"), raw("new", 2, "eksik geldi")]), \
             mock.patch.object(worker, "send_to_user") as send:
            worker.sync_reviews(self.app)
            worker.sync_reviews(self.app)
        self.assertEqual(send.call_count, 1)
        self.assertIn("eksik geldi", send.call_args[0][1])
