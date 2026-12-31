from extensions import db
import menu
from models import MenuCategory, MenuItem
from tests.test_menu import MenuTest as _Base


class MenuJsonTest(_Base):
    def test_json_matches_qr_menu(self):
        setting = menu.get_setting(self.owner, create=True)
        setting.hide_sold_out = True
        cat = MenuCategory(user_id=self.owner.id, name="Sıcak")
        empty = MenuCategory(user_id=self.owner.id, name="Boş")
        db.session.add_all([cat, empty])
        db.session.commit()
        mk = lambda **k: MenuItem(user_id=self.owner.id, category_id=cat.id, **k)     # noqa: E731
        small, big = mk(name="Latte Küçük", price=210, allergens="sut"), mk(name="Latte Büyük", price=240)
        db.session.add_all([small, big, mk(name="Gizli", price=5, is_active=False),
                            mk(name="Tükenen", price=6, is_available=False), mk(name="Espresso", price=120)])
        db.session.commit()
        menu.merge_sizes(self.owner)
        r = self.app.test_client().get(f"/m/{setting.token}/menu.json")
        self.assertEqual((r.status_code, r.headers["Access-Control-Allow-Origin"]), (200, "*"))
        cats = r.get_json()["categories"]
        self.assertEqual([c["name"] for c in cats], ["Sıcak"])
        items = {i["name"]: i for i in cats[0]["items"]}
        self.assertEqual(set(items), {"Latte", "Espresso"})
        self.assertEqual([(s["label"], s["price"]) for s in items["Latte"]["sizes"]], [("Küçük", 210), ("Büyük", 240)])
        self.assertEqual((items["Latte"]["price"], items["Espresso"]["price"]), (210, 120))
        self.assertEqual(self.app.test_client().get("/m/yok/menu.json").status_code, 404)


del _Base
