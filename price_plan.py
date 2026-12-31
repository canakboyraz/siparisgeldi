"""QR menüde ileri tarihli fiyat değişikliği: plan kaydedilir, zamanı gelince sunucu uygular.

changes: [{"id": 41, "price": 240}, …]; isteğe bağlı "show": gizli ürünü menüde göster,
"parent"/"size"/"group": ürünü başka bir ürünün boyu yap (ör. Protein Latte Büyük).
"""
import json
import logging
from datetime import datetime

from extensions import db
from models import MenuItem, MenuPricePlan

log = logging.getLogger("price_plan")


def pending(user):
    return (MenuPricePlan.query.filter_by(user_id=user.id, status="pending")
            .order_by(MenuPricePlan.run_at).all())


def create(user, run_at, changes, now=None):
    """Planı doğrulayıp kaydeder; hatalı tek satırda hiçbir şey kaydedilmez (ValueError)."""
    import menu
    if run_at <= (now or datetime.utcnow()):
        raise ValueError("Tarih geçmişte.")
    if not isinstance(changes, list) or not 1 <= len(changes) <= 500:
        raise ValueError("Değişiklik listesi boş.")
    items = {i.id: i for i in MenuItem.query.filter_by(user_id=user.id).all()}
    rows, seen = [], set()
    for c in changes:
        item = items.get(c.get("id")) if isinstance(c, dict) else None
        if not item or item.id in seen:
            raise ValueError("Listede menünde olmayan ya da iki kez yazılmış ürün var.")
        seen.add(item.id)
        price = menu.money(str(c.get("price")))
        if price <= 0:
            raise ValueError(f"{item.name}: fiyat 0 olamaz.")
        row = {"id": item.id, "price": float(price)}
        if c.get("show"):
            row["show"] = True
        if c.get("parent"):
            parent = items.get(c["parent"])
            if not parent or parent.id == item.id or parent.category_id != item.category_id:
                raise ValueError(f"{item.name}: ana ürün bulunamadı.")
            row.update(parent=parent.id, size=menu.clean(c.get("size"), 30), parent_size=menu.clean(c.get("parent_size"), 30),
                       group=menu.clean(c.get("group"), 80))
        rows.append(row)
    plan = MenuPricePlan(user_id=user.id, run_at=run_at, changes=json.dumps(rows), status="pending")
    db.session.add(plan)
    db.session.commit()
    return plan


def rows(plan):
    """Panelde göstermek için: (ad, şimdiki fiyat, yeni fiyat)."""
    items = {i.id: i for i in MenuItem.query.filter_by(user_id=plan.user_id).all()}
    return [(items[c["id"]].name, items[c["id"]].price, c["price"]) for c in json.loads(plan.changes) if c["id"] in items]


def apply(plan):
    items = {i.id: i for i in MenuItem.query.filter_by(user_id=plan.user_id).all()}
    done = 0
    for c in json.loads(plan.changes):
        item = items.get(c["id"])
        if not item:                       # plan yapıldıktan sonra silinmiş
            continue
        item.price = c["price"]
        if c.get("show"):
            item.is_active = True
        parent = items.get(c.get("parent"))
        if parent:
            item.variant_of, item.size_label = parent.id, c.get("size") or None
            parent.size_label, parent.group_name = c.get("parent_size") or None, c.get("group") or None
        done += 1
    plan.status, plan.applied_at, plan.applied_count = "done", datetime.utcnow(), done
    db.session.commit()
    return done


def run_due(app, now=None):
    """Dakikada bir: zamanı gelen planları uygular."""
    with app.app_context():
        due = MenuPricePlan.query.filter(MenuPricePlan.status == "pending",
                                         MenuPricePlan.run_at <= (now or datetime.utcnow())).order_by(MenuPricePlan.run_at).all()
        for plan in due:
            try:
                log.info("[FİYAT PLANI] %s: %s ürün güncellendi", plan.id, apply(plan))
            except Exception:  # noqa: BLE001 — bir işletmenin hatası diğerlerini durdurmasın; sonraki dakika yeniden denenir
                db.session.rollback()
                log.exception("[FİYAT PLANI] %s uygulanamadı", plan.id)
        return len(due)
