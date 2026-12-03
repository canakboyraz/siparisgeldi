import unittest

from integrations import migros


def _order(name=None, description=None, is_online=None):
    ptype = {}
    if name is not None:
        ptype["name"] = name
    if description is not None:
        ptype["description"] = description
    if is_online is not None:
        ptype["isOnlinePayment"] = is_online
    return {
        "id": 123,
        "store": {"name": "Pion Coffee"},
        "customer": {"fullName": "Test Müşteri"},
        "prices": {"total": {"text": "250,00 TL", "amountAsPenny": 25000}},
        "items": [{"name": "Latte", "amount": 1}],
        "payment": {"type": ptype},
    }


class MigrosPaymentTest(unittest.TestCase):
    def test_money_yemek_webhook_is_online(self):
        p = _order("MONEY_YEMEK_MAIN", "Online Ödeme", is_online=True)
        self.assertIs(migros.payment_is_online(p), True)
        self.assertEqual(migros.payment_label(p), "Online – Money Yemek (ödendi)")

    def test_money_yemek_without_flag_is_still_online(self):
        p = _order("MONEY_YEMEK_MAIN", "Money Yemek ile ödeme yapabilirsiniz.")
        self.assertIs(migros.payment_is_online(p), True)
        self.assertEqual(migros.payment_label(p), "Online – Money Yemek (ödendi)")

    def test_on_delivery_types(self):
        p = _order("MULTINET_ON_DELIVERY", "Sipariş tesliminde Multinet ile ödeme alınır.")
        self.assertIs(migros.payment_is_online(p), False)
        self.assertEqual(migros.payment_label(p), "Kapıda – Multinet (tahsil edilecek)")
        p = _order("CREDIT_CARD_ON_DELIVERY")
        self.assertEqual(migros.payment_label(p, emoji=True),
                         "🚪 Kapıda – Kredi/Banka Kartı (tahsil edilecek)")

    def test_flag_wins_over_name(self):
        p = _order("SOME_NEW_TYPE", "Yeni Ödeme", is_online=True)
        self.assertEqual(migros.payment_label(p), "Online – Yeni Ödeme (ödendi)")
        p = _order("SOME_NEW_TYPE", "Yeni Kapıda", is_online=False)
        self.assertEqual(migros.payment_label(p), "Kapıda – Yeni Kapıda (tahsil edilecek)")

    def test_unknown_type_keeps_old_behavior(self):
        p = _order("SOME_NEW_TYPE", "Bilinmeyen açıklama")
        self.assertIsNone(migros.payment_is_online(p))
        self.assertEqual(migros.payment_label(p), "Bilinmeyen açıklama")
        self.assertEqual(migros.payment_label(_order("SOME_NEW_TYPE")), "SOME_NEW_TYPE")
        self.assertEqual(migros.payment_label({}), "-")
        self.assertEqual(migros.payment_label({"payment": None}), "-")

    def test_db_payment_type_unchanged(self):
        fields = migros.extract_order_fields(_order("MONEY_YEMEK_MAIN", "Online Ödeme", True))
        self.assertEqual(fields["payment_type"], "MONEY_YEMEK_MAIN")
        self.assertEqual(fields["total_price"], 250.0)

    def test_new_order_message_shows_label(self):
        msg = migros.format_order_created(_order("MONEY_YEMEK_MAIN", "Online Ödeme", True))
        self.assertIn("💳 <b>Ödeme:</b> Online – Money Yemek (ödendi)", msg)
        self.assertIn("#123", msg)


if __name__ == "__main__":
    unittest.main()
