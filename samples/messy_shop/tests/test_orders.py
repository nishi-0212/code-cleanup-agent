from shop.orders import calcTotal, summarize_vip, summarize_regular, add_tag


ITEMS = [
    {"price": 10.0, "qty": 2, "category": "books"},
    {"price": 5.0, "qty": 1},
    {"price": 0, "qty": 3},
]


def test_regular_customer_no_discount():
    assert calcTotal(ITEMS, None, "regular", "US", False, False) == 24.0


def test_vip_with_discount_and_tax():
    assert calcTotal(ITEMS, "SAVE10", "vip", "UK", True, True) == 42.14


def test_half_price_de():
    assert calcTotal(ITEMS, "HALF", "regular", "DE", False, True) == 19.28


def test_summaries():
    orders = [
        {"customer": {"type": "vip", "name": " ada lovelace "}, "amount": 10.456},
        {"customer": {"type": "regular", "name": "alan turing"}, "amount": 3},
    ]
    assert summarize_vip(orders) == ["Ada Lovelace: 10.46"]
    assert summarize_regular(orders) == ["Alan Turing: 3"]


def test_add_tag():
    assert add_tag({}, "a", [])["tags"] == ["a"]
