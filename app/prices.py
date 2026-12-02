from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx

from app.ozon import SELLER_API, CatalogError, catalog_pages, credentials_headers, price_amount, product_id


@dataclass(frozen=True)
class PriceChange:
    product_id: int
    offer_id: str
    name: str
    currency: str
    previous_price: str
    new_price: str | None
    discount_percent: int | None = None
    previous_old_price: str | None = None
    new_old_price: str | None = None
    previous_min_price: str | None = None
    new_min_price: str | None = None
    promotion: dict[str, Any] | None = None
    percent_from_old: str | None = None
    restore_from: str | None = None


@dataclass(frozen=True)
class PriceResult:
    status: str
    notes: tuple[str, ...] = ()
    accepted_price: str | None = None


def item_notes(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    notes = []
    for item in value[:6]:
        if isinstance(item, dict):
            parts = [item.get(field) for field in ("code", "message")]
            text = ": ".join(part[:400] for part in parts if isinstance(part, str) and part)
            if text:
                notes.append(text)
    return tuple(notes)


def write_failure(response: httpx.Response) -> PriceResult:
    status = response.status_code
    if status in {401, 403}:
        return PriceResult("rejected", ("Ozon отклонил доступ. Проверьте права API-ключа на изменение цен.",))
    if status == 429:
        return PriceResult("rejected", ("Ozon ограничил число запросов (HTTP 429).",))
    if status in {400, 404, 409, 422}:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        detail = payload.get("message") if isinstance(payload, dict) else None
        message = f"Ozon отклонил запрос (HTTP {status})."
        return PriceResult("rejected", (message, detail[:400]) if isinstance(detail, str) and detail else (message,))
    return PriceResult("unknown", (f"Ozon вернул HTTP {status}. Проверьте результат перед новой отправкой.",))


def import_prices(client: httpx.Client, changes: list[PriceChange]) -> dict[int, PriceResult]:
    rows = []
    for change in changes:
        item = {"product_id": change.product_id, "price": change.new_price or change.previous_price, "currency_code": change.currency}
        if change.restore_from is not None:
            item["min_price"] = change.new_min_price
        elif change.new_price is not None:
            item["min_price"] = change.new_price
        elif change.new_min_price is not None:
            item["min_price"] = change.new_min_price
        rows.append(item)
    body = {"prices": rows}
    try:
        response = client.post("/v1/product/import/prices", json=body)
    except httpx.RequestError:
        result = PriceResult("unknown", ("Связь прервалась. Проверьте цену в Ozon перед новой отправкой.",))
        return {item.product_id: result for item in changes}

    if not response.is_success:
        result = write_failure(response)
        return {item.product_id: result for item in changes}

    try:
        payload = response.json()
    except ValueError:
        payload = None
    items = payload.get("result") if isinstance(payload, dict) else None
    by_id: dict[int, list[dict[str, Any]]] = defaultdict(list)
    if isinstance(items, list):
        for entry in items:
            if not isinstance(entry, dict):
                continue
            try:
                identifier = product_id(entry.get("product_id"))
            except CatalogError:
                continue
            by_id[identifier].append(entry)

    results = {}
    missing = PriceResult("unknown", ("Нет однозначного ответа Ozon по товару. Проверьте цену перед новой отправкой.",))
    for change in changes:
        entries = by_id[change.product_id]
        if len(entries) != 1 or type(entries[0].get("updated")) is not bool:
            results[change.product_id] = missing
            continue
        entry = entries[0]
        errors = entry.get("errors")
        if entry["updated"] and not errors:
            results[change.product_id] = PriceResult("updated", item_notes(entry.get("warnings")))
        elif not entry["updated"]:
            results[change.product_id] = PriceResult("rejected", item_notes(errors) or ("Ozon не обновил цену.",))
        else:
            results[change.product_id] = missing
    return results


def update_discount(client: httpx.Client, change: PriceChange) -> PriceResult:
    try:
        response = client.post("/v1/product/update/discount", json={
            "product_id": change.product_id, "discount": change.discount_percent,
        })
    except httpx.RequestError:
        return PriceResult("unknown", ("Связь прервалась. Проверьте скидку в Ozon перед новой отправкой.",))
    if not response.is_success:
        return write_failure(response)
    try:
        payload = response.json()
    except ValueError:
        payload = None
    result = payload.get("result") if isinstance(payload, dict) else None
    if result is True:
        return PriceResult("updated", ("Скидка установлена. Обновите каталог, чтобы увидеть цену из Ozon.",))
    if result is False:
        return PriceResult("rejected", ("Ozon не установил скидку.",))
    return PriceResult("unknown", ("Ozon не подтвердил скидку. Проверьте её перед новой отправкой.",))


def read_price_fields(client: httpx.Client, identifiers: list[int]) -> dict[int, dict[str, str | None]]:
    prices = {}
    for entry in catalog_pages(client, "ALL", prices=True, identifiers=identifiers):
        fields = entry.get("price")
        if isinstance(fields, dict):
            currency = fields.get("currency_code")
            prices[product_id(entry.get("product_id"))] = {
                **{field: price_amount(fields.get(field)) for field in ("price", "min_price")},
                "currency": currency if isinstance(currency, str) else None,
            }
    return prices


def same_amount(left: str | None, right: str | None) -> bool:
    return Decimal(left or "0") == Decimal(right or "0")


def send_price_changes(client_id: str, api_key: str, changes: list[PriceChange]) -> dict[int, PriceResult]:
    with httpx.Client(base_url=SELLER_API, headers=credentials_headers(client_id, api_key), timeout=20, trust_env=False) as client:
        identifiers = [change.product_id for change in changes]
        markdown = {}
        try:
            for entry in catalog_pages(client, "ALL", prices=False, identifiers=identifiers):
                if entry.get("archived") is not True:
                    markdown[product_id(entry.get("product_id"))] = entry.get("is_discounted")
            current = read_price_fields(client, identifiers)
        except CatalogError as error:
            result = PriceResult("skipped", (f"Не удалось сверить товары и цены перед отправкой. {error}",))
            return {identifier: result for identifier in identifiers}

        ready = []
        discounts = []
        results = {}
        for change in changes:
            fields = current.get(change.product_id, {})
            amount = fields.get("price")
            is_markdown = change.discount_percent is not None
            edits = [
                (fields.get(field), previous, target)
                for field, previous, target in (
                    ("price", change.previous_price, change.new_price),
                    ("min_price", change.previous_min_price, change.new_min_price),
                ) if target is not None
            ]
            if markdown.get(change.product_id) is not is_markdown:
                results[change.product_id] = PriceResult("skipped", ("Товар недоступен или тип уценки изменился. Обновите каталог.",))
            elif amount is None or fields.get("currency") != change.currency:
                results[change.product_id] = PriceResult("skipped", ("Ozon не вернул текущую цену в ожидаемой валюте. Обновите каталог.",))
            elif edits and all(same_amount(value, target) for value, _, target in edits):
                results[change.product_id] = PriceResult("already", ("Эти значения уже указаны в Ozon.",))
            elif (not same_amount(amount, change.previous_price) and not same_amount(amount, change.new_price)) or any(
                not same_amount(value, previous) and not same_amount(value, target) for value, previous, target in edits
            ):
                results[change.product_id] = PriceResult("skipped", ("Цены или ограничение изменились в Ozon. Обновите каталог и проверьте значения.",))
            elif is_markdown:
                discounts.append(change)
            else:
                ready.append(change)

        if ready:
            results.update(import_prices(client, ready))
        for change in discounts:
            results[change.product_id] = update_discount(client, change)
        return results
