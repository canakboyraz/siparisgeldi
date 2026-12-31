from datetime import datetime, timedelta

from extensions import db
import menu
import price_plan
from models import MenuCategory, MenuItem, MenuPricePlan
from tests.test_menu import MenuTest as _Base


class PricePlanTest(_Base):
    def _items(self):
        cat = MenuCategory(user_id=self.owner.id, name="Sıcak")
        db.session.add(cat)
        db.session.commit()
        latte = MenuItem(user_id=self.owner.id, category_id=cat.id, name="Latte", price=160)
        small = MenuItem(user_id=self.owner.id, category_id=cat.id, name="Protein Latte", price=250)
        big = MenuItem(user_id=self.owner.id, category_id=cat.id, name="Protein Latte Büyük", price=280, is_active=False)
        db.session.add_all([latte, small, big])
        db.session.commit()
        return latte, small, big

    def _json(self, body):
        token = self._csrf(self.staff, "/panel/menu/urunler")
        return self.staff.post("/panel/menu/fiyat-plani", json=body, headers={"X-CSRF-Token": token})

    def test_plan_waits_then_applies_once(self):
        latte, small, big = self._items()
        at = (datetime.utcnow() + timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M")     # Türkiye saatiyle ~5 saat sonra
        r = self._json({"at": at, "changes": [{"id": latte.id, "price": 210}, {"id": big.id, "price": 280, "show": True,
                        "parent": small.id, "size": "Büyük", "parent_size": "Küçük", "group": "Protein Latte"}]})
        self.assertEqual((r.status_code, r.get_json()["count"]), (200, 2))
        plan = MenuPricePlan.query.one()
        self.assertAlmostEqual((plan.run_at - datetime.utcnow()).total_seconds(), 5 * 3600, delta=120)
        self.assertIn("Planlanan fiyat değişikliği", self.staff.get("/panel/menu/urunler").get_data(as_text=True))
        self.assertEqual(price_plan.run_due(self.app), 0)
        self.assertEqual(float(latte.price), 160)
        self.assertEqual(price_plan.run_due(self.app, plan.run_at), 1)
        db.session.expire_all()
        self.assertEqual((float(latte.price), big.is_active, big.variant_of), (210, True, small.id))
        items = [latte, small, big]
        self.assertEqual([menu.size_label(i, items) for i in menu.size_map(items)[small.id]], ["Küçük", "Büyük"])
        latte.price = 999
        db.session.commit()
        self.assertEqual(price_plan.run_due(self.app, plan.run_at + timedelta(days=1)), 0)
        self.assertEqual(float(latte.price), 999)

    def test_rejects_bad_input(self):
        latte, small, _ = self._items()
        later = "2099-01-01T00:30"
        for body in ({"at": "2020-01-01T00:30", "changes": [{"id": latte.id, "price": 1}]}, {"at": later, "changes": []},
                     {"at": later, "changes": [{"id": 9999, "price": 5}]}, {"at": later, "changes": [{"id": latte.id, "price": "x"}]},
                     {"at": later, "changes": [{"id": latte.id, "price": 0}]}, {"at": "yarın", "changes": [{"id": latte.id, "price": 5}]},
                     {"at": later, "changes": [{"id": latte.id, "price": 5}, {"id": latte.id, "price": 6}]}):
            self.assertEqual(self._json(body).status_code, 400, body)
        self.assertEqual(MenuPricePlan.query.count(), 0)

    def test_cancel(self):
        latte, _, _ = self._items()
        self._json({"at": "2099-01-01T00:30", "changes": [{"id": latte.id, "price": 210}]})
        plan = MenuPricePlan.query.one()
        self._post(f"/panel/menu/fiyat-plani/{plan.id}/iptal", {})
        self.assertEqual(price_plan.run_due(self.app, datetime(2100, 1, 1)), 0)
        self.assertEqual(float(latte.price), 160)


for _name in [n for n in dir(_Base) if n.startswith("test_")]:
    setattr(PricePlanTest, _name, None)
del _Base
