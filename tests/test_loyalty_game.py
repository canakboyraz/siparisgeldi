from datetime import datetime, timedelta

from extensions import db
import loyalty
import loyalty_game
from models import LoyaltyCustomer, LoyaltyPlay, LoyaltyRequest
from tests.test_loyalty import LoyaltyTest as _Base


class LoyaltyGameTest(_Base):
    def _ready(self, limit=3, approve=True):
        program = self._start_program()
        self._join(program)
        customer = LoyaltyCustomer.query.one()
        if approve:
            loyalty.approve(LoyaltyRequest.query.one())
        loyalty_game.save(program, True, 2, limit)
        return program, customer

    def _post(self, program, path, body=None):
        self.phone.get(f"/k/{program.token}/oyun")
        with self.phone.session_transaction() as s:
            token = s.get("_csrf_token", "")
        return self.phone.post(f"/k/{program.token}/oyun/{path}", json=body or {}, headers={"X-CSRF-Token": token})

    @staticmethod
    def _holds(rounds, off=5):
        return [(r["low"] + r["high"]) / 2 + off for r in rounds]

    def _age(self, seconds=30):
        play = LoyaltyPlay.query.order_by(LoyaltyPlay.id.desc()).first()
        play.started_at = datetime.utcnow() - timedelta(seconds=seconds)
        db.session.commit()

    def test_off_by_default(self):
        program = self._start_program()
        self._join(program)
        loyalty.approve(LoyaltyRequest.query.one())
        self.assertEqual(loyalty_game.state(program, LoyaltyCustomer.query.one()), "off")
        self.assertEqual(self.phone.get(f"/k/{program.token}/oyun").status_code, 302)
        self.assertEqual(self._post(program, "basla").status_code, 409)

    def test_scan_opens_game_without_approval(self):
        program, customer = self._ready(approve=False)
        self.assertEqual(loyalty_game.state(program, customer), "ready")
        self.assertIn("hakkın gitmez", self.phone.get(f"/k/{program.token}/kart").get_data(as_text=True))
        rounds = self._post(program, "basla").get_json()["rounds"]
        self._age()
        self.assertTrue(self._post(program, "bitir", {"holds": self._holds(rounds)}).get_json()["won"])
        db.session.refresh(customer)
        self.assertEqual(customer.stamps, 6)
        loyalty.approve(LoyaltyRequest.query.filter_by(kind="welcome").one())     # sonradan onaylanan damga kaybolmaz
        self.assertEqual(customer.stamps, 8)

    def test_locked_without_scan_or_when_rejected(self):
        program, customer = self._ready(approve=False)
        req = LoyaltyRequest.query.one()
        loyalty.reject(req)
        self.assertEqual(loyalty_game.state(program, customer), "locked")
        req.status, req.created_at = "expired", datetime.utcnow() - timedelta(days=2)
        db.session.commit()
        self.assertEqual(loyalty_game.state(program, customer), "locked")
        self.assertEqual(self._post(program, "basla").status_code, 409)

    def test_one_play_per_device(self):
        program, customer = self._ready()
        self.assertEqual(self._post(program, "basla").status_code, 200)
        other = LoyaltyCustomer(program_id=program.id, name="Sahte", phone="5329999999")
        db.session.add(other)
        db.session.commit()
        loyalty.request_stamp(program, other, "welcome")
        from routes.loyalty import card_key
        with self.app.test_request_context():
            key = card_key(program, other)
        self.assertEqual(loyalty_game.state(program, other), "ready")
        with self.phone.session_transaction() as s:
            token = s.get("_csrf_token", "")
        r = self.phone.post(f"/k/{program.token}/oyun/basla?a={key}", json={}, headers={"X-CSRF-Token": token})
        self.assertEqual(r.status_code, 409)

    def test_win_fills_card_once(self):
        program, customer = self._ready()
        rounds = self._post(program, "basla").get_json()["rounds"]
        self._age()
        holds = self._holds(rounds)
        data = self._post(program, "bitir", {"holds": holds}).get_json()
        self.assertEqual(data, {"won": True, "cups": 5, "stamps": 4})
        db.session.refresh(customer)
        self.assertEqual(customer.stamps, 6)
        self.assertTrue(self._post(program, "bitir", {"holds": holds}).get_json()["won"])   # yinelenen istek
        db.session.refresh(customer)
        self.assertEqual((customer.stamps, customer.lifetime_stamps), (6, 6))
        self.assertEqual(LoyaltyRequest.query.filter_by(kind="game", status="approved").count(), 1)
        self.assertEqual(self._post(program, "basla").status_code, 409)
        self.assertIn("Oyunu kazandı", self.staff.get("/panel/sadakat/hareketler").get_data(as_text=True))
        self.assertTrue(loyalty.redeem(program, customer))

    def test_miss_loses_and_uses_the_day(self):
        program, customer = self._ready()
        rounds = self._post(program, "basla").get_json()["rounds"]
        self._age()
        holds = self._holds(rounds)
        holds[2:] = [rounds[2]["high"] + 1, rounds[2]["low"] - 1, holds[2], holds[3], holds[4]]      # aynı bardak iki kez kaçtı
        self.assertEqual(self._post(program, "bitir", {"holds": holds}).get_json(), {"won": False, "cups": 2, "stamps": 0})
        db.session.refresh(customer)
        self.assertEqual(customer.stamps, 2)
        self.assertEqual(loyalty_game.state(program, customer), "played")

    def test_one_life_saves_one_miss(self):
        program, customer = self._ready()
        page = self.phone.get(f"/k/{program.token}/oyun").get_data(as_text=True)
        self.assertIn("1 canın var", page)
        rounds = self._post(program, "basla").get_json()["rounds"]
        self._age()
        holds = self._holds(rounds)
        holds.insert(3, rounds[3]["low"] - 40)                    # 4. bardağı kaçırdı, aynısını yeniden doldurdu
        self.assertEqual(self._post(program, "bitir", {"holds": holds}).get_json(), {"won": True, "cups": 5, "stamps": 4})

    def test_life_is_spent_once(self):
        rounds = loyalty_game.plan("abc", 2)
        good, miss = self._holds(rounds), rounds[0]["high"] + 50
        self.assertEqual(loyalty_game.score("abc", 2, [miss] + good), 5)
        self.assertEqual(loyalty_game.score("abc", 2, [miss, miss] + good), 0)
        self.assertEqual(loyalty_game.score("abc", 2, [miss] + good[:1] + [good[1] + 500] + good[1:]), 1)
        self.assertEqual(loyalty_game.score("abc", 2, [-1] + good), 0)
        self.assertEqual(loyalty_game.judge("abc", 2, [miss] + good)[1], [miss] + good)      # kaçan basış da süreye sayılır

    def test_cheats_are_rejected(self):
        rounds = loyalty_game.plan("abc", 2)
        self.assertEqual(loyalty_game.score("abc", 2, self._holds(rounds, 0)), 0)       # kusursuz robot
        self.assertEqual(loyalty_game.score("abc", 2, [True, "x", None]), 0)
        self.assertEqual(loyalty_game.score("abc", 2, [float("nan")] * 5), 0)
        self.assertEqual(loyalty_game.score("abc", 2, "12345"), 0)
        program, customer = self._ready()
        rounds = self._post(program, "basla").get_json()["rounds"]
        self.assertFalse(self._post(program, "bitir", {"holds": self._holds(rounds)}).get_json()["won"])  # süre geçmeden

    def test_garbage_after_valid_cup(self):
        program, customer = self._ready()
        rounds = self._post(program, "basla").get_json()["rounds"]
        self._age()
        r = self._post(program, "bitir", {"holds": [self._holds(rounds)[0], "x", None]})
        self.assertEqual((r.status_code, r.get_json()["cups"]), (200, 1))

    def test_expired_play_loses(self):
        program, customer = self._ready()
        rounds = self._post(program, "basla").get_json()["rounds"]
        self._age(3600)
        self.assertFalse(self._post(program, "bitir", {"holds": self._holds(rounds)}).get_json()["won"])

    def test_weekly_limit(self):
        program, customer = self._ready(limit=1)
        db.session.add(LoyaltyPlay(program_id=program.id, customer_id=999, day="x", seed="s", result="won", finished_at=datetime.utcnow()))
        db.session.commit()
        self.assertEqual(loyalty_game.state(program, customer), "full")

    def test_practice_keeps_the_daily_right(self):
        program, customer = self._ready()
        for _ in range(3):
            rounds = self.phone.get(f"/k/{program.token}/oyun/deneme").get_json()["rounds"]
            self.assertEqual(len(rounds), 5)
        self.assertEqual((LoyaltyPlay.query.count(), loyalty_game.state(program, customer)), (0, "ready"))
        loyalty_game.save(program, False, 2, 3)
        self.assertEqual(self.phone.get(f"/k/{program.token}/oyun/deneme").status_code, 404)

    def test_landing_page_explains_the_prize(self):
        program = self._start_program()
        self.assertNotIn("Oyunu kazan", self.phone.get(f"/k/{program.token}").get_data(as_text=True))
        loyalty_game.save(program, True, 2, 3)
        self.assertIn("Oyunu kazan: 1 kahve bedava", self.phone.get(f"/k/{program.token}").get_data(as_text=True))

    def test_settings_and_trial(self):
        program = self._start_program()
        token = self._csrf(self.staff, "/panel/sadakat")
        self.staff.post("/panel/sadakat/oyun", data={"_csrf_token": token, "enabled": "1", "difficulty": "3", "weekly_limit": "2"})
        game = loyalty_game.settings(program)
        self.assertEqual((game.enabled, game.difficulty, game.weekly_limit), (True, 3, 2))
        self.assertIn("Bu bir önizleme", self.staff.get("/panel/sadakat/oyun/dene").get_data(as_text=True))
        self.assertEqual(len(self.staff.get("/panel/sadakat/oyun/dene?yeni=1").get_json()["rounds"]), 5)
        self.assertEqual(LoyaltyPlay.query.count(), 0)


for _name in [n for n in dir(_Base) if n.startswith("test_")]:   # yalnız oyun testleri çalışsın
    setattr(LoyaltyGameTest, _name, None)
del _Base
