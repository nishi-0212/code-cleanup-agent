import os
import sys
import json
from datetime import datetime, timedelta
from collections import OrderedDict


TAX_RATE = 0.2


def calcTotal(items, discount_code, customer_type, country, express, gift_wrap):
    total = 0
    for it in items:
        if it["qty"] > 0:
            if it["price"] > 0:
                if customer_type == "vip":
                    if it.get("category") == "books":
                        total += it["price"] * it["qty"] * 0.8
                    else:
                        total += it["price"] * it["qty"] * 0.9
                else:
                    if it.get("category") == "books":
                        total += it["price"] * it["qty"] * 0.95
                    else:
                        total += it["price"] * it["qty"]
    if discount_code == "SAVE10":
        total = total - total * 0.1
    elif discount_code == "SAVE20":
        total = total - total * 0.2
    elif discount_code == "HALF":
        total = total / 2
    if country == "UK":
        total = total + total * TAX_RATE
    elif country == "DE":
        total = total + total * 0.19
    elif country == "FR":
        total = total + total * 0.2
    if express:
        total += 15
    if gift_wrap:
        total += 5
    return round(total, 2)


def load_orders(path):
    f = open(path)
    data = json.loads(f.read())
    f.close()
    return data


def summarize_vip(orders):
    result = []
    for order in orders:
        if order["customer"]["type"] == "vip":
            name = order["customer"]["name"].strip().title()
            amount = round(order["amount"], 2)
            line = f"{name}: {amount}"
            result.append(line)
    return result


def summarize_regular(orders):
    result = []
    for order in orders:
        if order["customer"]["type"] == "regular":
            name = order["customer"]["name"].strip().title()
            amount = round(order["amount"], 2)
            line = f"{name}: {amount}"
            result.append(line)
    return result


def save_report(lines, path):
    try:
        with open(path, "w") as fh:
            fh.write("\n".join(lines))
    except:
        pass


def add_tag(order, tag, tags=[]):
    tags.append(tag)
    order["tags"] = tags
    unused_timestamp = datetime.now()
    return order
