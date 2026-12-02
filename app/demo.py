import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from app.ozon import STATUS_FLAGS, ConnectionCheck, Product
from app.price_feed import FeedOffers
from app.prices import PriceChange, PriceResult, same_amount
from app.promotions import Promotion
from app.storage import SettingsStore


DEMO_ACCOUNT = "demo"
DEMO_PRODUCTS = (
    Product(
        901, "KPI-01", False, name="Настольная лампа «Подсветка KPI»",
        price="2990", min_price="2990", currency="RUB", is_discounted=False,
        status_name="Продаётся", status_flags=STATUS_FLAGS["IN_SALE"], stock_total=73,
        category_name="Освещение отчётности", brand="CTR & Свет", image_url="/static/demo/kpi-lamp.png",
    ),
    Product(
        902, "CR-02", False, name="Кружка «График вниз»",
        price="1490", min_price="1490", currency="RUB", is_discounted=False,
        status_name="Продаётся", status_flags=STATUS_FLAGS["IN_SALE"], stock_total=128,
        category_name="Посуда для A/B-тестов", brand="КонверсиЯ", image_url="/static/demo/chart-mug.png",
    ),
    Product(
        903, "AI-03", False, name="Кнопка «Внедрить ИИ»",
        price="3990", min_price="3990", currency="RUB", is_discounted=False,
        status_name="Продаётся", status_flags=STATUS_FLAGS["IN_SALE"], stock_total=42,
        category_name="Автоматизация совещаний", brand="НейроСозвон", image_url="/static/demo/ai-button.png",
    ),
)
REFERENCE_PRICES = {"KPI-01": ("4590", "RUB"), "CR-02": ("2190", "RUB"), "AI-03": ("5990", "RUB")}


def amount(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def refresh_demo_snapshot(connection: sqlite3.Connection) -> None:
    promos = {}
    now = datetime.now(timezone.utc).isoformat()
    for row in connection.execute("SELECT product_id, offer_id, price, stock_total FROM ozon_products WHERE client_id=?", (DEMO_ACCOUNT,)):
        price = Decimal(row["price"])
        old_price = Decimal(REFERENCE_PRICES[row["offer_id"]][0])
        entry_price = old_price * Decimal("0.78")
        max_boost_price = old_price * Decimal("0.60")
        participating = price <= entry_price
        boost = min(Decimal(55), 15 + (entry_price - price) * 40 / (entry_price - max_boost_price))
        promo = Promotion(
            product_id=row["product_id"], action_id=1, title="Кликбейт недели",
            action_type="ELASTIC_BOOSTING", voucher=False, participating=participating,
            currency="RUB", price=row["price"], limit=amount(entry_price), minimum_price=None,
            current_boost=amount(boost) if participating else None, max_boost="55",
            max_boost_price=amount(max_boost_price), stock=row["stock_total"], min_stock=1,
            min_boost="15", min_boost_price=amount(entry_price),
        )
        fees = {
            "acquiring": amount(price / 100),
            "sales_percent_fbs": "24", "sales_percent_fbo": "22", "sales_percent_rfbs": "27",
            "fbs_direct_flow_trans_min_amount": "90", "fbs_direct_flow_trans_max_amount": "165",
            "fbo_direct_flow_trans_min_amount": "70", "fbo_direct_flow_trans_max_amount": "150",
            "fbs_deliv_to_customer_amount": "25", "fbo_deliv_to_customer_amount": "25",
            "fbs_return_flow_amount": "120", "fbo_return_flow_amount": "110",
            "fbs_first_mile_min_amount": "0", "fbs_first_mile_max_amount": "15",
        }
        snapshot = {
            "fees": fees, "stock_schemes": ["fbs", "fbo"], "reference_price": row["price"],
            "base_price": row["price"], "currency": "RUB",
        }
        connection.execute(
            "UPDATE ozon_products SET storefront_price=?, sale_costs=? WHERE client_id=? AND product_id=?",
            (amount(price * Decimal("0.94")), json.dumps(snapshot), DEMO_ACCOUNT, row["product_id"]),
        )
        promos[row["product_id"]] = [asdict(promo)]
    connection.execute("""
        INSERT INTO ozon_promotions (client_id, synced_at, items) VALUES (?, ?, ?)
        ON CONFLICT(client_id) DO UPDATE SET synced_at=excluded.synced_at, items=excluded.items
    """, (DEMO_ACCOUNT, now, json.dumps(promos, ensure_ascii=False)))
    connection.execute("DELETE FROM ozon_promo_stale WHERE client_id=?", (DEMO_ACCOUNT,))


def open_demo_store(database: Path, key_path: Path) -> SettingsStore:
    store = SettingsStore(database, key_path)
    saved = store.get()
    if saved is None:
        store.save(DEMO_ACCOUNT, "synthetic-demo-placeholder", ConnectionCheck("ok", "Демо"))
        saved = store.get()
    existing = store.get_products(DEMO_ACCOUNT, [product.product_id for product in DEMO_PRODUCTS])
    missing = [product for product in DEMO_PRODUCTS if product.product_id not in existing]
    if missing:
        store.save_catalog(DEMO_ACCOUNT, saved["encrypted_key"], missing, preserve_existing=True)
    if missing or store.price_feed() is None or any(row["old_price"] is None for row in existing.values()):
        store.save_price_feed("demo", FeedOffers(REFERENCE_PRICES, {}))
    store.recover_price_batches()
    with closing(store.connect()) as connection, connection:
        refresh_demo_snapshot(connection)
    return store


def simulate_price_changes(store: SettingsStore, changes: list[PriceChange]) -> dict[int, PriceResult]:
    current = store.get_products(DEMO_ACCOUNT, [change.product_id for change in changes])
    results = {}
    for change in changes:
        item = current.get(change.product_id)
        if (item is None or item["offer_id"] != change.offer_id or item["currency"] != change.currency
                or not same_amount(item["price"], change.previous_price)
                or not same_amount(item["min_price"], change.previous_min_price)):
            results[change.product_id] = PriceResult("skipped", ("Цена уже изменилась. Подготовьте изменение заново.",))
        else:
            results[change.product_id] = PriceResult("updated")
    return results
