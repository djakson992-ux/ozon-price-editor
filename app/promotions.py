from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
from time import sleep

import httpx

from app.ozon import SELLER_API, CatalogError, credentials_headers, price_amount, product_id
from app.prices import PriceChange, PriceResult, import_prices, read_price_fields, same_amount, write_failure


@dataclass(frozen=True)
class Promotion:
    product_id: int
    action_id: int
    title: str
    action_type: str
    voucher: bool
    participating: bool
    currency: str | None
    price: str | None
    limit: str | None
    minimum_price: str | None
    current_boost: str | None
    max_boost: str | None
    max_boost_price: str | None
    stock: int
    min_stock: int
    min_boost: str | None = None
    min_boost_price: str | None = None


PROMO_INTENTS = {"join": "Войти в акцию", "leave": "Выйти из акции", "boost": "Повысить буст"}


def seller_client(client_id: str, api_key: str) -> httpx.Client:
    return httpx.Client(base_url=SELLER_API, headers=credentials_headers(client_id, api_key), timeout=15, trust_env=False)


def read_promo(client: httpx.Client, path: str, body: dict | None = None) -> dict:
    for attempt in range(3):
        try:
            response = client.get(path) if body is None else client.post(path, json=body)
        except httpx.RequestError as error:
            raise CatalogError("Не удалось загрузить акции из Ozon.") from error
        if response.status_code != 429 or attempt == 2:
            break
        delay = response.headers.get("Retry-After", "")
        sleep(min(10, int(delay)) if delay.isascii() and delay.isdigit() and len(delay) < 5 else 2 ** (attempt + 1))
    if not response.is_success:
        raise CatalogError(f"Ozon не вернул данные об акциях (HTTP {response.status_code}).")
    try:
        payload = response.json(parse_float=Decimal)
    except ValueError as error:
        raise CatalogError("Ozon вернул некорректные данные об акциях.") from error
    if not isinstance(payload, dict):
        raise CatalogError("Ozon вернул некорректные данные об акциях.")
    return payload


def actions(client: httpx.Client) -> list[dict]:
    items = read_promo(client, "/v1/actions").get("result")
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise CatalogError("Ozon вернул некорректный список акций.")
    active = []
    for item in items:
        end = item.get("date_end")
        if isinstance(end, str):
            try:
                expired = datetime.fromisoformat(end) < datetime.now(timezone.utc)
            except (ValueError, TypeError):
                expired = False
            if expired:
                continue
        active.append(item)
    return active


def action_products(client: httpx.Client, action_id: int, participating: bool) -> Iterator[dict]:
    path = "/v2/actions/products" if participating else "/v2/actions/candidates"
    cursor = ""
    seen = {cursor}
    received = 0
    while True:
        response = read_promo(client, path, {"action_id": action_id, "limit": 100, "last_id": cursor})
        page = response.get("result", response)
        rows = page.get("products") if isinstance(page, dict) else None
        if not isinstance(rows, list) or any(not isinstance(item, dict) for item in rows):
            raise CatalogError("Ozon вернул некорректный список товаров акции.")
        yield from rows
        received += len(rows)
        total = page.get("total")
        cursor = page.get("last_id", "")
        if not rows or not cursor or (type(total) is int and received >= total):
            return
        if not isinstance(cursor, str) or cursor in seen:
            raise CatalogError("Ozon повторил страницу товаров акции.")
        seen.add(cursor)


def parse_promotion(action: dict, item: dict, participating: bool) -> Promotion:
    money = item.get("price")
    currency = money.get("currency") if isinstance(money, dict) else None
    currency = currency if isinstance(currency, str) else None

    def amount(field: str) -> str | None:
        value = item.get(field)
        if not isinstance(value, dict) or currency is None or value.get("currency") != currency:
            return None
        parsed = price_amount(value.get("amount"))
        return parsed if parsed is not None and Decimal(parsed) > 0 else None

    def stock(field: str) -> int:
        value = item.get(field)
        return max(0, int(value)) if isinstance(value, (int, Decimal)) else 0

    return Promotion(
        product_id(item.get("id")), product_id(action.get("id")), str(action.get("title") or "Акция Ozon"),
        str(action.get("action_type") or ""), action.get("is_voucher_action") is True, participating,
        currency, amount("price"), amount("max_action_price") or amount("price_min_elastic"),
        amount("min_seller_price"), price_amount(item.get("current_boost")) if participating else None,
        price_amount(item.get("max_boost")), amount("price_max_elastic"), stock("stock"), stock("min_stock"),
        price_amount(item.get("min_boost")), amount("price_min_elastic"),
    )


def fetch_promotions(client_id: str, api_key: str) -> dict[int, list[dict]]:
    result = defaultdict(dict)
    with seller_client(client_id, api_key) as client:
        for action in actions(client):
            action_id = product_id(action.get("id"))
            for participating, count in ((False, "potential_products_count"), (True, "participating_products_count")):
                if action.get(count) == 0:
                    continue
                for item in action_products(client, action_id, participating):
                    promo = parse_promotion(action, item, participating)
                    result[promo.product_id][action_id] = asdict(promo)
    return {identifier: sorted(rows.values(), key=lambda row: (not row["participating"], row["title"])) for identifier, rows in result.items()}


def participating_promotions(client: httpx.Client, identifier: int) -> dict[int, Promotion]:
    result = {}
    for action in actions(client):
        if action.get("participating_products_count") == 0:
            continue
        action_id = product_id(action.get("id"))
        item = next((row for row in action_products(client, action_id, True)
                     if product_id(row.get("id")) == identifier), None)
        if item is not None:
            result[action_id] = parse_promotion(action, item, True)
    return result


def apply_leave_all(
    client: httpx.Client, change: PriceChange, record_prices: Callable[[str], None],
) -> PriceResult:
    target = change.previous_old_price
    try:
        fields = read_price_fields(client, [change.product_id]).get(change.product_id, {})
    except CatalogError as error:
        return PriceResult("skipped", (str(error),))
    if (target is None or fields.get("currency") != change.currency
            or not same_amount(fields.get("price"), change.previous_price)
            or not same_amount(fields.get("min_price"), change.previous_min_price)):
        return PriceResult("skipped", ("Цены изменились в Ozon. Обновите товары и акции.",))

    if not same_amount(fields.get("price"), target) or not same_amount(fields.get("min_price"), target):
        saved = import_prices(client, [change])[change.product_id]
        if saved.status != "updated":
            return saved
        record_prices(target)
        for attempt in range(3):
            if attempt:
                sleep(0.6)
            try:
                confirmed = read_price_fields(client, [change.product_id]).get(change.product_id, {})
            except CatalogError as error:
                return PriceResult("unknown", (str(error),))
            if (confirmed.get("currency") == change.currency and same_amount(confirmed.get("price"), target)
                    and same_amount(confirmed.get("min_price"), target)):
                break
        else:
            return PriceResult("unknown", ("Ozon пока не показал обе новые цены. Обновите каталог и проверьте участие.",))
    else:
        record_prices(target)

    try:
        active = participating_promotions(client, change.product_id)
    except CatalogError as error:
        return PriceResult("unknown", (str(error),))

    notes = []
    status = "updated"
    for promo in active.values():
        reason = leave_price_error(promo, target)
        if reason or promo.currency != change.currency:
            if promo.current_boost and Decimal(promo.current_boost) > 0:
                reason = f"{reason or 'Валюта акции отличается.'} Буст по данным Ozon {promo.current_boost.replace('.', ',')}%."
            notes.append(f"{promo.title} — {reason or 'валюта акции отличается.'}")
            if status != "unknown":
                status = "partial"
            continue
        plan = {"amount": target, "stock": promo.stock, "method": "deactivate" if promo.voucher else "update"}
        result = update_promotion(client, promo, "leave", plan)
        if result.status == "unknown":
            status = "unknown"
        elif result.status != "updated" and status != "unknown":
            status = "partial"
        notes.extend(f"{promo.title} — {note}" for note in result.notes)
    if status == "updated":
        notes.insert(0, "Товар вышел из всех проверенных акций.")
    else:
        notes.insert(0, "Выход подтверждён не для всех акций. Обновите каталог и проверьте участие.")
    return PriceResult(status, tuple(notes))


def discount_to(price: str | None, target: str | None) -> str | None:
    if not price or not target or Decimal(price) <= Decimal(target):
        return None
    extra = (1 - Decimal(target) / Decimal(price)) * 100
    return f"{extra:.1f}".replace(".", ",") if extra >= Decimal("0.05") else "<0,1"


def leave_price_error(promo: Promotion, old_price: str | None) -> str | None:
    if not old_price or Decimal(old_price) <= 0:
        return "Для выхода нужна зачёркнутая цена из XML-фида."
    if not promo.voucher and promo.action_type not in {"ELASTIC_BOOSTING", "STOCK_DISCOUNT"}:
        return "Для этой акции Seller API не поддерживает выход."
    if not promo.voucher and not promo.limit:
        return "Ozon не вернул порог выхода."
    if not promo.voucher and Decimal(old_price) <= Decimal(promo.limit):
        return "Зачёркнутая цена всё ещё проходит порог акции."
    return None


def update_promotion(client: httpx.Client, promo: Promotion, intent: str, plan: dict) -> PriceResult:
    deactivate = plan["method"] == "deactivate"
    if deactivate:
        path = "/v2/actions/products/deactivate"
        payload = {"action_id": promo.action_id, "product_ids": [promo.product_id]}
    else:
        path = "/v1/actions/products/update"
        item = {"product_id": promo.product_id, "action_price": {"amount": plan["amount"], "currency": promo.currency}}
        if plan["stock"]:
            item["stock"] = str(plan["stock"])
        payload = {"action_id": promo.action_id, "products": [item]}
    try:
        response = client.post(path, json=payload)
    except httpx.RequestError:
        return PriceResult("unknown", ("Связь прервалась. Обновите каталог и проверьте участие в Ozon.",))
    if not response.is_success:
        return write_failure(response)
    try:
        body = response.json()
    except ValueError:
        body = None
    result = body.get("result", body) if isinstance(body, dict) else body
    key = ("product_ids" if deactivate else "deactivated_product_ids") if intent == "leave" else "active_product_ids"
    confirmed = result.get(key) if isinstance(result, dict) else result if deactivate else None
    if isinstance(confirmed, list) and str(promo.product_id) in {str(identifier) for identifier in confirmed}:
        warnings = result.get("warnings", []) if isinstance(result, dict) else []
        notes = []
        if isinstance(warnings, list):
            for item in warnings[:10]:
                if isinstance(item, dict) and str(item.get("product_id", item.get("id"))) == str(promo.product_id):
                    reason = item.get("reason") or item.get("message") or item.get("code")
                    if isinstance(reason, str) and reason:
                        notes.append(reason[:400])
        return PriceResult("updated", tuple(notes))
    if isinstance(result, dict):
        rejected = result.get("rejected", [])
        if isinstance(rejected, list):
            for item in rejected:
                if isinstance(item, dict) and str(item.get("product_id", item.get("id"))) == str(promo.product_id):
                    reason = item.get("reason") or item.get("message") or item.get("code")
                    return PriceResult("rejected", (str(reason)[:400] if reason else "Ozon отклонил изменение.",))
    return PriceResult("unknown", ("Ozon не подтвердил ожидаемый результат. Обновите каталог и проверьте участие.",))
