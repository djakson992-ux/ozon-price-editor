import csv
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from io import StringIO
from time import sleep
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.sale_costs import FEE_FIELDS, SCHEMES

SELLER_API = "https://api-seller.ozon.ru"
logger = logging.getLogger(__name__)
STATUS_TABS = {
    "ALL": "Все",
    "IN_SALE": "В продаже",
    "TO_SUPPLY": "Готовы к продаже",
    "STATE_FAILED": "Ошибки",
    "PARTIAL_APPROVED": "На доработку",
    "REMOVED_FROM_SALE": "Сняты с продажи",
    "ARCHIVED": "Архив",
}
STATUS_FLAGS = {
    status: 1 << index
    for index, status in enumerate(status for status in STATUS_TABS if status not in {"ALL", "ARCHIVED"})
}


def credentials_headers(client_id: str, api_key: str) -> dict[str, str]:
    return {"Client-Id": client_id, "Api-Key": api_key}


@dataclass(frozen=True)
class ConnectionCheck:
    status: str
    message: str
    expires_at: str | None = None


def check_connection(client_id: str, api_key: str) -> ConnectionCheck:
    try:
        response = httpx.post(
            f"{SELLER_API}/v1/roles",
            headers=credentials_headers(client_id, api_key),
            json={},
            timeout=8,
            trust_env=False,
        )
    except httpx.RequestError:
        return ConnectionCheck("unavailable", "Не удалось связаться с Ozon. Повторите проверку позже.")

    if response.status_code in {400, 401, 403}:
        return ConnectionCheck("rejected", "Ozon отклонил запрос. Проверьте Client ID, API-ключ и срок его действия.")
    if response.status_code == 429:
        return ConnectionCheck("unavailable", "Ozon ограничил число запросов. Повторите проверку позже.")
    if not response.is_success:
        return ConnectionCheck("unavailable", f"Ozon вернул ошибку HTTP {response.status_code}. Повторите проверку позже.")

    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get("roles"), list):
        return ConnectionCheck("unavailable", "Ozon вернул неожиданный ответ. Повторите проверку позже.")

    expires_at = payload.get("expires_at")
    if isinstance(expires_at, str):
        try:
            expiry = datetime.fromisoformat(expires_at)
            expires_at = expiry.isoformat() if expiry.tzinfo else None
        except ValueError:
            expires_at = None
    else:
        expires_at = None

    return ConnectionCheck("ok", "Ozon подтвердил подключение.", expires_at)


@dataclass(frozen=True)
class Product:
    product_id: int
    offer_id: str
    archived: bool
    name: str | None = None
    price: str | None = None
    promotion_price: str | None = None
    currency: str | None = None
    is_discounted: bool | None = None
    status_name: str | None = None
    status_description: str | None = None
    status_flags: int = 0
    min_price: str | None = None
    category_name: str | None = None
    brand: str | None = None
    stock_total: int | None = None
    sale_costs: dict | None = None
    sku: int | None = None
    image_url: str | None = None
    storefront_price: str | None = None


class CatalogError(Exception):
    pass


def catalog_request(client: httpx.Client, path: str, body: dict[str, Any]) -> dict[str, Any]:
    try:
        response = client.post(path, json=body)
    except httpx.RequestError as error:
        raise CatalogError("Не удалось связаться с Ozon. Повторите загрузку позже.") from error

    if response.status_code in {401, 403}:
        raise CatalogError("Ozon отклонил доступ к товарам или ценам. Проверьте права и срок действия API-ключа в настройках.")
    if response.status_code == 429:
        raise CatalogError("Ozon ограничил число запросов. Повторите загрузку позже.")
    if not response.is_success:
        raise CatalogError(f"Ошибка Ozon при загрузке каталога (HTTP {response.status_code}). Повторите загрузку позже.")

    try:
        payload = response.json(parse_float=Decimal)
    except ValueError as error:
        raise CatalogError("Ozon вернул некорректный ответ.") from error
    if not isinstance(payload, dict):
        raise CatalogError("Ozon вернул некорректный ответ.")
    return payload


def get_items(payload: object) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise CatalogError("Ozon вернул некорректный список товаров или цен.")
    items = payload["items"]
    if any(not isinstance(item, dict) for item in items):
        raise CatalogError("Ozon вернул некорректную запись в каталоге.")
    return items


def catalog_pages(
    client: httpx.Client, visibility: str, *, prices: bool, identifiers: list[int] | None = None,
) -> Iterator[dict[str, Any]]:
    path, cursor_field = ("/v5/product/info/prices", "cursor") if prices else ("/v3/product/list", "last_id")
    filters: dict[str, Any] = {"visibility": visibility}
    if identifiers is not None:
        filters["product_id"] = [str(identifier) for identifier in identifiers]
    cursor = ""
    seen = set()
    while True:
        payload = catalog_request(client, path, {"filter": filters, "limit": 1000, cursor_field: cursor})
        page = payload if prices else payload.get("result")
        items = get_items(page)
        yield from items
        cursor = page.get(cursor_field, "")
        if not isinstance(cursor, str) or (cursor and (cursor in seen or not items)):
            raise CatalogError("Ozon вернул некорректный указатель страницы каталога.")
        if not cursor:
            return
        seen.add(cursor)


def product_id(value: object) -> int:
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 19:
        value = int(value)
    if type(value) is not int or not 0 < value <= 2**63 - 1:
        raise CatalogError("Ozon вернул некорректный идентификатор товара.")
    return value


def product_sku(item: dict[str, Any]) -> int | None:
    sources = item.get("sources")
    candidates = [item.get("sku")]
    if isinstance(sources, list):
        candidates.extend(source.get("sku") for source in sources if isinstance(source, dict))
    for candidate in candidates:
        try:
            return product_id(candidate)
        except CatalogError:
            continue
    return None


def product_image_url(item: dict[str, Any]) -> str | None:
    for field in ("primary_image", "images"):
        images = item.get(field)
        candidates = images if isinstance(images, list) else [images]
        for url in candidates:
            if not isinstance(url, str) or len(url) > 2048 or re.search(r"[\\\s\x00-\x1f\x7f]", url):
                continue
            try:
                parts = urlsplit(url)
            except ValueError:
                continue
            if parts.scheme != "https" or not re.fullmatch(r"(?:ir-\d+|cdn\d*)\.ozone\.ru", parts.netloc):
                continue
            # Ozon CDN serves small thumbnails from a size segment before the filename.
            if re.fullmatch(r"/s3/multimedia-[a-z0-9-]+/[^/]+\.(?:jpg|jpeg|png|webp)", parts.path, re.I):
                folder, filename = parts.path.rsplit("/", 1)
                return urlunsplit(parts._replace(path=f"{folder}/wc100/{filename}"))
            return url
    return None


def price_amount(value: object) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, (Decimal, int, str)) or isinstance(value, bool):
        raise CatalogError("Ozon вернул некорректную цену товара.")
    try:
        amount = Decimal(value)
    except InvalidOperation as error:
        raise CatalogError("Ozon вернул некорректную цену товара.") from error
    if not amount.is_finite() or amount < 0 or abs(amount.adjusted()) > 20 or amount.as_tuple().exponent < -20:
        raise CatalogError("Ozon вернул некорректную цену товара.")
    return format(amount, "f")


def category_leaf_names(client: httpx.Client) -> dict[tuple[int, int], str]:
    roots = catalog_request(client, "/v1/description-category/tree", {"language": "RU"}).get("result")
    if not isinstance(roots, list):
        raise CatalogError("Ozon вернул некорректное дерево категорий.")
    names = {}
    nodes = [(None, root) for root in roots]
    while nodes:
        parent_id, node = nodes.pop()
        if not isinstance(node, dict):
            raise CatalogError("Ozon вернул некорректную категорию.")
        category_id = node.get("description_category_id") or parent_id
        type_id = node.get("type_id")
        name = node.get("type_name")
        if category_id and type_id and isinstance(name, str) and name:
            names[product_id(category_id), product_id(type_id)] = name
        children = node.get("children", [])
        if not isinstance(children, list):
            raise CatalogError("Ozon вернул некорректное дерево категорий.")
        nodes.extend((category_id, child) for child in children)
    return names


def stock_summary(item: dict[str, Any]) -> tuple[int | None, list[str]]:
    stock = item.get("stocks")
    entries = stock.get("stocks") if isinstance(stock, dict) else None
    if not isinstance(entries, list):
        return None, []
    total = 0
    schemes = {}
    for entry in entries:
        if not isinstance(entry, dict):
            return None, []
        present, reserved = entry.get("present"), entry.get("reserved")
        if type(present) is not int or type(reserved) is not int or reserved < 0:
            return None, []
        available = max(0, present - reserved)
        total += available
        source = entry.get("source")
        if available and isinstance(source, str) and source in SCHEMES:
            schemes[source] = schemes.get(source, 0) + available
    return (total, sorted(schemes, key=lambda scheme: (-schemes[scheme], scheme))) if total <= 2**63 - 1 else (None, [])


def sale_cost_snapshot(
    item: dict[str, Any], current: str | None, seller: str | None, currency: str | None, stock_schemes: list[str],
) -> dict | None:
    commissions = item.get("commissions")
    if not isinstance(commissions, dict) or not current or Decimal(current) <= 0 or not currency:
        return None
    fees = {}
    for key in FEE_FIELDS:
        try:
            amount = price_amount(item.get(key) if key == "acquiring" else commissions.get(key))
        except CatalogError:
            continue
        if amount is not None and (not key.startswith("sales_percent_") or Decimal(amount) <= 100):
            fees[key] = amount
    if not any(f"sales_percent_{scheme}" in fees for scheme in SCHEMES):
        return None
    return {
        "fees": fees, "stock_schemes": stock_schemes, "reference_price": current,
        "base_price": seller if seller and Decimal(seller) > 0 else current, "currency": currency,
    }


def product_brands(client: httpx.Client, identifiers: list[int]) -> Iterator[tuple[int, str | None]]:
    filters = {"product_id": [str(identifier) for identifier in identifiers], "visibility": "ALL"}
    cursor = ""
    seen = set()
    while True:
        page = catalog_request(client, "/v4/product/info/attributes", {"filter": filters, "limit": 500, "last_id": cursor})
        items = get_items({"items": page.get("result")})
        for item in items:
            names = {}
            for attribute in item.get("attributes") or []:
                if not isinstance(attribute, dict):
                    continue
                attribute_id = attribute.get("id")
                if attribute_id not in (85, 31):
                    continue
                for entry in attribute.get("values") or []:
                    value = entry.get("value") if isinstance(entry, dict) else None
                    if isinstance(value, str) and value.strip():
                        names[attribute_id] = value.strip()
                        break
            yield product_id(item.get("id")), names.get(85) or names.get(31)
        cursor = page.get("last_id", "")
        if not isinstance(cursor, str) or (cursor and (cursor in seen or not items)):
            raise CatalogError("Ozon вернул некорректный указатель страницы атрибутов.")
        if not cursor:
            return
        seen.add(cursor)


def report_storefront_prices(content: bytes) -> dict[tuple[int, str], str]:
    try:
        report = StringIO(content.decode("utf-8-sig"), newline="")
        dialect = csv.Sniffer().sniff(report.readline(), delimiters=";,\t")
        report.seek(0)
        rows = csv.DictReader(report, dialect=dialect)
        if not {"Артикул", "Ozon Product ID", "Цена на сайте, ₽"}.issubset(rows.fieldnames or []):
            raise CatalogError("В отчёте Ozon нет колонки с ценой на сайте.")
        prices = {}
        for row in rows:
            raw = row.get("Цена на сайте, ₽") or ""
            if not raw.strip():
                continue
            try:
                amount = price_amount("".join(raw.split()).replace(",", "."))
                identifier = product_id(row.get("Ozon Product ID"))
            except CatalogError:
                continue
            offer_id = row.get("Артикул")
            if offer_id and amount and Decimal(amount) > 0:
                prices[identifier, offer_id] = amount
        return prices
    except (UnicodeError, csv.Error) as error:
        raise CatalogError("Ozon вернул некорректный отчёт по товарам.") from error


def fetch_storefront_prices(client: httpx.Client) -> dict[tuple[int, str], str]:
    created = catalog_request(client, "/v1/report/products/create", {"language": "RU", "visibility": "ALL"})
    result = created.get("result")
    code = result.get("code") if isinstance(result, dict) else None
    if not isinstance(code, str) or not code:
        raise CatalogError("Ozon не вернул код отчёта по товарам.")
    for attempt in range(10):
        if attempt:
            sleep(2)
        result = catalog_request(client, "/v1/report/info", {"code": code}).get("result")
        if not isinstance(result, dict) or result.get("status") in {"failed", "error"}:
            raise CatalogError("Ozon не сформировал отчёт по товарам.")
        file_url = result.get("file")
        if isinstance(file_url, str) and file_url:
            break
    else:
        raise CatalogError("Отчёт по товарам ещё не готов.")

    try:
        url = httpx.URL(file_url)
        if (url.scheme != "https" or not re.fullmatch(r"ir-\d+\.ozone\.ru", url.host)
                or url.port is not None or url.userinfo):
            raise CatalogError("Ozon вернул неизвестный адрес файла отчёта.")
        with httpx.Client(timeout=20, trust_env=False) as download:
            with download.stream("GET", url) as response:
                response.raise_for_status()
                content = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    content.extend(chunk)
                    if len(content) > 16 * 1024 * 1024:
                        raise CatalogError("Отчёт по товарам превышает допустимый размер.")
    except (httpx.HTTPError, httpx.InvalidURL) as error:
        raise CatalogError("Не удалось скачать файл отчёта Ozon.") from error
    return report_storefront_prices(bytes(content))


def fetch_catalog(client_id: str, api_key: str) -> list[Product]:
    products: dict[int, Product] = {}
    stock_schemes: dict[int, list[str]] = {}
    with httpx.Client(base_url=SELLER_API, headers=credentials_headers(client_id, api_key), timeout=20, trust_env=False) as client:
        for visibility in ("ALL", "ARCHIVED"):
            for item in catalog_pages(client, visibility, prices=False):
                identifier = product_id(item.get("product_id"))
                offer_id = item.get("offer_id", "")
                if not isinstance(offer_id, str):
                    raise CatalogError("Ozon вернул некорректный артикул товара.")
                markdown = item.get("is_discounted")
                products[identifier] = Product(
                    identifier, offer_id, visibility == "ARCHIVED" or item.get("archived") is True,
                    is_discounted=markdown if isinstance(markdown, bool) else None,
                )

        if products:
            for visibility, flag in STATUS_FLAGS.items():
                for item in catalog_pages(client, visibility, prices=False):
                    identifier = product_id(item.get("product_id"))
                    product = products.get(identifier)
                    if product is not None and not product.archived:
                        products[identifier] = replace(product, status_flags=product.status_flags | flag)

        identifiers = list(products)
        category_names = category_leaf_names(client) if identifiers else {}
        for offset in range(0, len(identifiers), 500):
            batch = identifiers[offset:offset + 500]
            details = catalog_request(client, "/v3/product/info/list", {"product_id": [str(identifier) for identifier in batch]})
            for item in get_items(details):
                identifier = product_id(item.get("id"))
                if identifier in products:
                    name = item.get("name")
                    statuses = item.get("statuses")
                    status_name = statuses.get("status_name") if isinstance(statuses, dict) else None
                    description = statuses.get("status_description") if isinstance(statuses, dict) else None
                    markdown = item.get("is_discounted")
                    product = products[identifier]
                    stock_total, stock_schemes[identifier] = stock_summary(item)
                    products[identifier] = replace(
                        product,
                        name=name if isinstance(name, str) else None,
                        status_name=status_name if isinstance(status_name, str) else None,
                        status_description=description if isinstance(description, str) else None,
                        category_name=category_names.get((item.get("description_category_id"), item.get("type_id"))),
                        stock_total=stock_total,
                        sku=product_sku(item),
                        image_url=product_image_url(item),
                        is_discounted=product.is_discounted if product.is_discounted is not None else (
                            markdown if isinstance(markdown, bool) else None
                        ),
                    )
            for identifier, brand in product_brands(client, batch):
                if identifier in products:
                    products[identifier] = replace(products[identifier], brand=brand)

        if products:
            for visibility in ("ALL", "ARCHIVED"):
                for item in catalog_pages(client, visibility, prices=True):
                    identifier = product_id(item.get("product_id"))
                    product = products.get(identifier)
                    price = item.get("price")
                    if product is not None and price is not None:
                        if not isinstance(price, dict):
                            raise CatalogError("Ozon вернул некорректную цену товара.")
                        raw_currency = price.get("currency_code")
                        currency = raw_currency if isinstance(raw_currency, str) else None
                        current = price_amount(price.get("price"))
                        seller = price_amount(price.get("marketing_seller_price"))
                        products[identifier] = replace(
                            product,
                            price=current,
                            promotion_price=seller,
                            currency=currency,
                            min_price=price_amount(price.get("min_price")),
                            sale_costs=sale_cost_snapshot(item, current, seller, currency, stock_schemes.get(identifier, [])),
                        )

            try:
                storefront_prices = fetch_storefront_prices(client)
            except CatalogError as error:
                logger.warning("Не удалось обновить цены на сайте из отчёта Ozon: %s", error)
            else:
                for (identifier, offer_id), amount in storefront_prices.items():
                    product = products.get(identifier)
                    if product is not None and product.offer_id == offer_id and product.currency == "RUB":
                        products[identifier] = replace(product, storefront_price=amount)

    return list(products.values())
