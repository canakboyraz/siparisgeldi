from datetime import date, datetime, timedelta

from extensions import db
import shift
import stock
from models import ShiftCheck, ShiftDay, ShiftTask
from tests.test_stock import StockTest as _Base

LIST = "# Genel\nKapı açıldı\nIşıklar açıldı\n# Temizlik\nZemin süpürüldü"


class ShiftTest(_Base):
    def setUp(self):
        super().setUp()
        self.token = stock.get_setting(self.owner, create=True).token
        shift.save_list(self.owner.id, "open", LIST)
        shift.save_list(self.owner.id, "close", "Kapı kilitlendi")
        self.url = f"/s/{self.token}/vardiya/acilis"

    def _send(self, action, slug="acilis", client=None, **body):
        c = client or self.barista
        token = self._csrf(c, f"/s/{self.token}/vardiya/{slug}")
        body = {"day": shift.business_day().isoformat(), "who": "Ayşe", **body}
        return c.post(f"/s/{self.token}/vardiya/{slug}/{action}", json=body, headers={"X-CSRF-Token": token})

    def test_business_day_and_default_shift(self):
        self.assertEqual(shift.business_day(datetime(2027, 1, 2, 0, 40)), date(2027, 1, 1))
        self.assertEqual(shift.business_day(datetime(2027, 1, 2, 5, 0)), date(2027, 1, 2))
        self.assertEqual([shift.default_shift(datetime(2027, 1, 2, h)) for h in (1, 9, 23)], ["close", "open", "close"])

    def test_tick_cash_sign_and_panel(self):
        tasks = shift.tasks(self.owner.id, "open")
        self.assertEqual([(t.section, t.name) for t in tasks],
                         [("Genel", "Kapı açıldı"), ("Genel", "Işıklar açıldı"), ("Temizlik", "Zemin süpürüldü")])
        for _ in range(2):
            self.assertEqual(self._send("tik", task=tasks[0].id, done=True).status_code, 200)
        self.assertEqual(ShiftCheck.query.count(), 1)
        self._send("tik", task=tasks[1].id, done=True)
        self._send("tik", task=tasks[1].id, done=False)
        r = self._send("kasa", counts={"5": "1", "10": "2", "20": "3", "50": "4", "100": "5", "200": "6", "7": "9"})
        self.assertEqual(r.get_json()["total"], 5 + 20 + 60 + 200 + 500 + 1200)
        self.assertEqual(self._send("tamamla", note="Süt az").get_json()["by"], "Ayşe")
        html = self.barista.get(self.url).get_data(as_text=True)
        self.assertIn("itibarıyla tamamladı", html)
        self.assertEqual(html.count("checked>"), 1)
        panel = self.staff.get("/panel/acilis-kapanis").get_data(as_text=True)
        self.assertIn("1/3", panel)
        self.assertIn("1.985 TL", panel)
        detail = self.staff.get(f"/panel/acilis-kapanis/{shift.business_day().isoformat()}").get_data(as_text=True)
        for text in ("200 TL × 6", "Süt az", "Yapılmadı", "✓ Ayşe"):
            self.assertIn(text, detail)

    def test_bad_requests(self):
        task = shift.tasks(self.owner.id, "open")[0].id
        self.assertEqual(self._send("tik", task=task, done=True, who=" ").status_code, 400)
        self.assertEqual(self._send("tik", task=task, done=True, day="2020-01-01").status_code, 409)
        self.assertEqual(self._send("tik", slug="kapanis", task=task, done=True).status_code, 400)
        for bad in ("-1", "1,5", "abc", "99999"):
            self.assertEqual(self._send("kasa", counts={"5": bad}).status_code, 400)
        self.assertEqual(self._send("kasa", counts=["x"]).status_code, 200)
        self.assertEqual(self.barista.get(f"/s/{self.token}/vardiya/oglen").status_code, 404)
        self.assertEqual(self.barista.post(self.url + "/tik", json={}).status_code, 400)
        self.assertIsNone(ShiftDay.query.one().cash_total)

    def test_pin_protects_and_returns_to_shift(self):
        self._post(self.staff, "/panel/sayim/ayarlar", {"action": "pin", "pin": "4321"})
        self.assertIn('value="vardiya"', self.barista.get(self.url).get_data(as_text=True))
        self.assertEqual(self._send("tik", task=1, done=True).status_code, 403)
        token = self._csrf(self.barista, self.url)
        r = self.barista.post(f"/s/{self.token}/pin", data={"_csrf_token": token, "pin": "4321", "nxt": "vardiya"})
        self.assertTrue(r.headers["Location"].endswith("/vardiya"))
        self.assertIn("Kapı açıldı", self.barista.get(self.url).get_data(as_text=True))

    def test_edit_keeps_ids_history_and_difference(self):
        first = shift.tasks(self.owner.id, "open")[0]
        yesterday, today = shift.business_day() - timedelta(days=1), shift.business_day()
        shift.save_cash(self.owner.id, yesterday, "close", {"200": 5}, "Can")
        shift.set_check(self.owner.id, today, "open", first.id, True, "Can")
        shift.save_cash(self.owner.id, today, "open", {"200": 4, "50": 1}, "Can")
        self._post(self.staff, "/panel/acilis-kapanis/liste", {"open": "Yeni iş\nkapı açıldı", "close": ""},
                   page="/panel/acilis-kapanis/liste")
        self.assertEqual([t.name for t in shift.tasks(self.owner.id, "open")], ["Yeni iş", "kapı açıldı"])
        self.assertEqual(shift.tasks(self.owner.id, "open")[1].id, first.id)
        self.assertEqual(shift.history(self.owner.id)[0]["diff"], -150)
        self.assertIn("−150 TL", self.staff.get("/panel/acilis-kapanis").get_data(as_text=True))
        other = self.app.test_client()
        self._login(other, "baska@kafe.com")
        self.assertNotIn("150 TL", other.get("/panel/acilis-kapanis").get_data(as_text=True))
        self.assertIn("Espresso makinesi", other.get("/panel/acilis-kapanis/liste").get_data(as_text=True))
        self.assertEqual(ShiftTask.query.filter_by(shift="close").count(), 0)


del _Base
