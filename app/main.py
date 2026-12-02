import json
import re
import sqlite3
from asyncio import CancelledError, create_task, sleep
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from hashlib import sha256
from os import getenv
from pathlib import Path
from threading import Lock
from typing import Annotated
from uuid import UUID
from urllib.parse import urlencode

from cryptography.fernet import InvalidToken
from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import TypeAdapter
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import QueryParams
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.auth import ATTEMPT_WINDOW, SESSION_COOKIE, SESSION_LIFETIME, LoginSessions
from app.catalog_filters import CATALOG_PAGE_SIZES, NUMERIC_FIELDS, OPERATORS, PRICE_FIELDS, CatalogFilters
from app.demo import open_demo_store, refresh_demo_snapshot, simulate_price_changes
from app.ozon import STATUS_TABS, CatalogError, ConnectionCheck, check_connection, fetch_catalog
from app.price_feed import (
    DEFAULT_FEED_MARKUP, FEED_INTERVAL_MINUTES, FeedError, feed_markup_percent, fetch_feed, retail_price,
)
from app.prices import PriceChange, PriceResult, same_amount, send_price_changes
from app.promotions import (
    PROMO_INTENTS, Promotion, apply_leave_all, discount_to, fetch_promotions, leave_price_error, seller_client,
)
from app.sale_costs import SCHEMES, current_sale_snapshot, estimate_sale_costs, payout_rrp_range, select_payout_scheme
from app.storage import SettingsStore


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.settings = SettingsStore(Path("/data/settings.sqlite3"), Path("/keys/settings.key"))
    app.state.settings.recover_price_batches()
    app.state.demo = open_demo_store(Path("/data/demo.sqlite3"), Path("/keys/demo.key"))
    feed_task = create_task(refresh_feed_periodically(app.state.settings))
    try:
        yield
    finally:
        feed_task.cancel()
        with suppress(CancelledError):
            await feed_task


app = FastAPI(title="Ozon Price Editor", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
public_host = getenv("OZON_EDITOR_PUBLIC_HOST")
login_username = getenv("OZON_EDITOR_LOGIN", "")
password_verifier = getenv("OZON_EDITOR_PASSWORD_HASH", "")
login_required = bool(public_host or login_username or password_verifier)
login_sessions = LoginSessions(login_username, password_verifier) if login_required else LoginSessions()
secure_session = bool(public_host)
session_cookie = SESSION_COOKIE if secure_session else "ozon-editor"
allowed_hosts = ["127.0.0.1", "localhost"]
if public_host:
    allowed_hosts.append(public_host)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts, www_redirect=False)
root = Path(__file__).parent
app.mount("/static", StaticFiles(directory=root / "static"), name="static")
templates = Jinja2Templates(directory=root / "templates")
templates.env.globals["static_versions"] = {
    filename: sha256((root / "static" / filename).read_bytes()).hexdigest()[:12]
    for filename in ("products.js", "settings.css")
}
catalog_sync = Lock()
price_draft_rows = TypeAdapter(list[tuple[int, bool, str, str, str, str]])
page_headers = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self' https://*.ozone.ru; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
}


@app.middleware("http")
async def require_session(request: Request, call_next):
    path = request.url.path
    if path not in {"/login", "/health"} and not path.startswith("/static/"):
        mode = login_sessions.demo_mode(request.cookies.get(session_cookie, ""))
        if login_required and mode is None:
            return RedirectResponse("/login", status_code=303, headers={"Cache-Control": "no-store"})
        request.state.signed_in = mode is not None
        request.state.demo = mode is True
        request.state.local_mode_switch = not login_required and mode is None
        request.state.settings = request.app.state.demo if mode is True else request.app.state.settings
        if mode is True and (path == "/settings" or path.startswith("/settings/")) and request.method not in {"GET", "HEAD"}:
            return PlainTextResponse("Настройки подключения недоступны в демо-режиме.", status_code=403)
    return await call_next(request)


def format_date(value: str) -> str:
    moscow = timezone(timedelta(hours=3))
    return datetime.fromisoformat(value).astimezone(moscow).strftime("%d.%m.%Y, %H:%M МСК")


templates.env.filters["moscow_date"] = format_date


def format_price(value: str | None, currency: str | None) -> str:
    if value is None:
        return "—"
    whole, _, fraction = value.partition(".")
    sign = "−" if whole.startswith("-") else ""
    number = sign + f"{int(whole.lstrip('-')):,}".replace(",", "\u202f")
    fraction = fraction.rstrip("0")
    if fraction:
        number += f",{fraction}"
    if currency:
        number += f"\u00a0{'₽' if currency == 'RUB' else currency}"
    return number


templates.env.filters["price"] = format_price
templates.env.tests["same_amount"] = same_amount
templates.env.filters["discount_to"] = discount_to


def format_cost_range(low: str | None, high: str | None, currency: str | None) -> str:
    if low is None or high is None:
        return "—"
    if same_amount(low, high):
        return format_price(low, currency)
    return f"{format_price(low, None)}–{format_price(high, currency)}"


templates.env.filters["cost_range"] = format_cost_range


def money_input(raw: str) -> str:
    raw = re.sub(r"[ \u00a0\u202f]", "", raw.strip().removesuffix("₽"))
    if not re.fullmatch(r"[0-9]{1,12}(?:[.,][0-9]{1,2})?", raw):
        raise ValueError
    amount = Decimal(raw.replace(",", "."))
    if not amount:
        raise ValueError
    return format(amount, "f")


def catalog_url(
    page: int = 1, status: str = "ALL", only_discounted: bool = False, q: str = "", view_query: str = "",
) -> str:
    query = urlencode({"page": page, "status": status, "only_discounted": str(only_discounted).lower(), "q": q})
    return "/products?" + query + ("&" + view_query if view_query else "")


templates.env.globals["catalog_url"] = catalog_url


def require_same_origin(request: Request) -> None:
    scheme = "https" if public_host and request.url.hostname == public_host else "http"
    if request.headers.get("origin") != f"{scheme}://{request.url.netloc}":
        raise HTTPException(403, "Откройте форму на странице приложения.")


def refresh_saved_feed(store: SettingsStore) -> None:
    feed = store.price_feed()
    if feed is None:
        return
    try:
        offers = fetch_feed(feed["url"])
    except FeedError as error:
        store.record_price_feed_error(str(error))
    else:
        store.save_price_feed(feed["url"], offers)


def refresh_feed_when_idle(store: SettingsStore) -> bool:
    if not catalog_sync.acquire(blocking=False):
        return False
    try:
        refresh_saved_feed(store)
        return True
    finally:
        catalog_sync.release()


async def refresh_feed_periodically(store: SettingsStore) -> None:
    while True:
        refreshed = await run_in_threadpool(refresh_feed_when_idle, store)
        await sleep(FEED_INTERVAL_MINUTES * 60 if refreshed else 30)


def render_settings(
    request: Request,
    *,
    error: str | None = None,
    client_id: str | None = None,
    feed_error: str | None = None,
    feed_url: str | None = None,
    markup: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    store: SettingsStore = request.state.settings
    saved = store.get()
    feed = store.price_feed()
    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context={
            "saved": saved,
            "client_id": client_id if client_id is not None else saved["client_id"] if saved else "",
            "error": error,
            "feed": feed,
            "feed_url": feed_url if feed_url is not None else feed["url"] if feed else "",
            "feed_markup": markup if markup is not None else (feed["markup_percent"] if feed else DEFAULT_FEED_MARKUP).replace(".", ","),
            "feed_error": feed_error or (feed["error"] if feed else None),
            "feed_counts": store.price_feed_counts() if feed else (0, 0),
            "feed_interval": FEED_INTERVAL_MINUTES,
        },
        status_code=status_code,
        headers=page_headers,
    )


@app.exception_handler(RequestValidationError)
async def invalid_form(request: Request, exc: RequestValidationError) -> PlainTextResponse:
    return PlainTextResponse("Не удалось прочитать форму.", status_code=422)


@app.get("/")
def home() -> RedirectResponse:
    return RedirectResponse("/products", status_code=303)


def render_login(request: Request, *, error: str | None = None, status_code: int = 200, demo: bool = False) -> HTMLResponse:
    headers = dict(page_headers)
    if status_code == 429:
        headers["Retry-After"] = str(ATTEMPT_WINDOW)
    return templates.TemplateResponse(
        request=request, name="login.html", context={"error": error, "demo": demo, "login_required": login_required},
        headers=headers, status_code=status_code,
    )


@app.get("/login", response_model=None)
def login_page(request: Request) -> HTMLResponse | RedirectResponse:
    if login_sessions.demo_mode(request.cookies.get(session_cookie, "")) is not None:
        return RedirectResponse("/products", status_code=303, headers={"Cache-Control": "no-store"})
    return render_login(request)


@app.post("/login", response_model=None, dependencies=[Depends(require_same_origin)])
def login(
    request: Request, username: Annotated[str, Form(max_length=128)] = "",
    password: Annotated[str, Form(max_length=256)] = "", demo: Annotated[bool, Form()] = False,
) -> HTMLResponse | RedirectResponse:
    # The VPS publishes the app on loopback and NPMplus overwrites X-Real-IP.
    proxy_address = request.headers.get("x-real-ip") if public_host else None
    address = proxy_address or (request.client.host if request.client else "")
    if login_required:
        if not login_sessions.allow_attempt(address):
            return render_login(request, error="Слишком много попыток. Попробуйте через минуту.", status_code=429, demo=demo)
        if not login_sessions.verify(username, password):
            return render_login(request, error="Неверный логин или пароль.", status_code=401, demo=demo)
    login_sessions.end(request.cookies.get(session_cookie, ""))
    response = RedirectResponse("/products", status_code=303, headers={"Cache-Control": "no-store"})
    if login_required or demo:
        response.set_cookie(session_cookie, login_sessions.start(demo=demo), max_age=SESSION_LIFETIME,
                            secure=secure_session, httponly=True, samesite="lax")
    else:
        response.delete_cookie(session_cookie, httponly=True, samesite="lax")
    return response


@app.post("/logout", dependencies=[Depends(require_same_origin)])
def logout(request: Request) -> RedirectResponse:
    login_sessions.end(request.cookies.get(session_cookie, ""))
    response = RedirectResponse("/login", status_code=303, headers={"Cache-Control": "no-store"})
    response.delete_cookie(session_cookie, secure=secure_session, httponly=True, samesite="lax")
    return response


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request) -> HTMLResponse:
    if request.state.demo:
        return templates.TemplateResponse(request=request, name="demo_settings.html", headers=page_headers)
    return render_settings(request)


@app.post("/settings", response_class=HTMLResponse, response_model=None, dependencies=[Depends(require_same_origin)])
def save_settings(
    request: Request,
    client_id: Annotated[str, Form()] = "",
    api_key: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    client_id = client_id.strip()
    api_key = api_key.strip()
    if not re.fullmatch(r"[0-9]{1,32}", client_id) or int(client_id) == 0:
        return render_settings(request, error="Введите числовой Client ID из Ozon Seller.", client_id="", status_code=422)
    if not re.fullmatch(r"[!-~]{1,512}", api_key):
        return render_settings(request, error="Введите API-ключ из Ozon Seller.", client_id=client_id, status_code=422)

    check = check_connection(client_id, api_key)
    if check.status != "ok":
        return render_settings(request, error=check.message, client_id=client_id, status_code=422 if check.status == "rejected" else 503)

    request.state.settings.save(client_id, api_key, check)
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/check", response_class=HTMLResponse, response_model=None, dependencies=[Depends(require_same_origin)])
def recheck_settings(request: Request) -> HTMLResponse | RedirectResponse:
    store: SettingsStore = request.state.settings
    saved = store.get()
    if saved is None:
        return render_settings(request, error="Сначала сохраните подключение.", status_code=409)
    encrypted_key = saved["encrypted_key"]
    try:
        api_key = store.cipher.decrypt(encrypted_key).decode("ascii")
    except InvalidToken:
        check = ConnectionCheck("unavailable", "Введите и сохраните API-ключ повторно.")
    else:
        check = check_connection(saved["client_id"], api_key)

    if not store.update_check(encrypted_key, check):
        return render_settings(request, error="Настройки изменились во время проверки. Повторите проверку.", status_code=409)
    if check.status != "ok":
        return render_settings(request, error=check.message, status_code=422 if check.status == "rejected" else 503)
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/feed", response_class=HTMLResponse, response_model=None, dependencies=[Depends(require_same_origin)])
def save_feed_settings(
    request: Request, url: Annotated[str, Form(max_length=2048)],
    markup: Annotated[str | None, Form(max_length=20)] = None,
) -> HTMLResponse | RedirectResponse:
    url = url.strip()
    try:
        markup_percent = feed_markup_percent(markup) if markup is not None else None
    except ValueError as error:
        return render_settings(request, feed_url=url, markup=markup, feed_error=str(error), status_code=422)
    if not catalog_sync.acquire(blocking=False):
        return render_settings(request, feed_url=url, markup=markup, feed_error="Дождитесь окончания операции с каталогом.", status_code=409)
    try:
        store: SettingsStore = request.state.settings
        try:
            offers = fetch_feed(url)
        except FeedError as error:
            current = store.price_feed()
            if current and current["url"] == url:
                store.record_price_feed_error(str(error))
            return render_settings(request, feed_url=url, markup=markup, feed_error=str(error), status_code=422)
        store.save_price_feed(url, offers, markup_percent=markup_percent)
        return RedirectResponse("/settings#price-feed", status_code=303)
    finally:
        catalog_sync.release()


@app.post("/settings/feed/markup", response_class=HTMLResponse, response_model=None, dependencies=[Depends(require_same_origin)])
def save_feed_markup(request: Request, markup: Annotated[str, Form(max_length=20)]) -> HTMLResponse | RedirectResponse:
    try:
        markup_percent = feed_markup_percent(markup)
    except ValueError as error:
        return render_settings(request, markup=markup, feed_error=str(error), status_code=422)
    if not request.state.settings.save_feed_markup(markup_percent):
        return render_settings(request, markup=markup, feed_error="Сначала подключите XML-фид.", status_code=409)
    return RedirectResponse("/settings#price-feed", status_code=303)


def prices_after_submission(change: dict, result: dict) -> tuple[str | None, str | None]:
    if change.get("discount_percent") is not None:
        return None, None
    accepted = result.get("accepted_price")
    if accepted:
        return accepted, accepted
    if result.get("status") in {"updated", "already", "partial"}:
        return (
            change.get("new_price") or change["previous_price"],
            change.get("new_min_price") or change.get("previous_min_price"),
        )
    # Older promotion results recorded price acceptance in their leading note.
    if change.get("promotion") and change.get("new_price"):
        amount = change["new_price"]
        first_note = next(iter(result.get("notes") or ()), "")
        if first_note in {
            f"Предельная цена и ограничение в Ozon — {format_price(amount, change['currency'])}.",
            f"Ozon принял обе цены ({amount}). Итог по акции уточняется.",
        }:
            return amount, amount
    return None, None


def price_restorations(batch: sqlite3.Row, changes: dict[int, dict], results: dict, products: dict[int, sqlite3.Row]) -> dict[int, PriceChange]:
    if batch["state"] not in {"finished", "interrupted"}:
        return {}
    restorations = {}
    for identifier, change in changes.items():
        item = products.get(identifier)
        if (item is None or item["archived"] or item["is_discounted"] != 0 or not item["price"]
                or item["currency"] != change["currency"] or item["offer_id"] != change["offer_id"]
                or not re.fullmatch(r"[A-Z]{3}", change["currency"] or "")):
            continue
        after_price, after_minimum = prices_after_submission(change, results.get(str(identifier), {}))
        if after_price is None:
            continue
        try:
            price = money_input(change["previous_price"] or "")
            minimum = money_input(change.get("previous_min_price") or "")
        except ValueError:
            continue
        if Decimal(minimum) > Decimal(price) or (same_amount(price, after_price) and same_amount(minimum, after_minimum)):
            continue
        restorations[identifier] = PriceChange(
            identifier, item["offer_id"], item["name"] or change["name"], item["currency"], item["price"], price,
            previous_min_price=item["min_price"], new_min_price=minimum, restore_from=batch["id"],
        )
    return restorations


def render_products(
    request: Request, page: int = 1, *, error: str | None = None,
    status_code: int = 200, entered: dict[int, dict[str, str]] | None = None,
    status: str = "ALL", only_discounted: bool = False,
    q: str = "", batch: sqlite3.Row | None = None, view: CatalogFilters | None = None, history_page: int | None = None,
) -> HTMLResponse:
    store: SettingsStore = request.state.settings
    view = view or CatalogFilters()
    page_size = CATALOG_PAGE_SIZES[view.page_size]
    account, synced_at, count, selectable_count, page, rows = store.catalog_page(
        page, page_size if not batch else 1, status, only_discounted, q, view,
    )
    brands, categories, states = store.catalog_filter_options(account, status == "ARCHIVED") if account and not batch else ([], [], [])
    batch_changes = {item["product_id"]: item for item in json.loads(batch["changes"])} if batch else {}
    batch_results = json.loads(batch["results"]) if batch and batch["results"] else {}
    submitted_result = bool(batch and batch["submitted_at"])
    restorable_ids = set()
    if batch and account:
        products = store.get_products(account, list(batch_changes))
        if submitted_result and history_page:
            restorable_ids = set(price_restorations(batch, batch_changes, batch_results, products))
        rows = [products.get(identifier) or {
            "product_id": identifier, "name": change["name"], "offer_id": change["offer_id"], "currency": change["currency"],
            "price": change["previous_price"], "min_price": change.get("previous_min_price"), "old_price": None,
            "category_name": None, "brand": None, "stock_total": None,
            "sale_costs": None, "sku": None, "site_url": None, "image_url": None,
        } for identifier, change in batch_changes.items()]
    editable_ids = {row["product_id"] for row in rows if not row["archived"] and row["currency"]
                    and row["price"] is not None and row["is_discounted"] is not None} if not batch else set()
    promo_at, promos, stale = store.promotion_snapshot(account) if account else (None, {}, set())
    feed = store.price_feed()
    summaries = {}
    sale_costs = {}
    rrp_prices = {}
    for row in rows:
        identifier = row["product_id"]
        rrp = retail_price(row["old_price"], feed["markup_percent"]) if feed else None
        rrp_prices[identifier] = rrp
        if row["sale_costs"]:
            snapshot = current_sale_snapshot(row["sale_costs"], row["price"], row["currency"])
            if snapshot:
                primary, schemes = estimate_sale_costs(snapshot)
                sale_costs[identifier] = {
                    "primary": primary, "schemes": schemes, "base": snapshot["base_price"],
                    "by_scheme": {scheme.name: scheme for scheme in schemes},
                    "payout_scheme": select_payout_scheme(primary, schemes, view.payout_scheme),
                    "forecast": {scheme.name: scheme.forecast for scheme in schemes},
                    "rrp_ranges": {scheme.name: payout_rrp_range(scheme, rrp) for scheme in schemes},
                }
            else:
                sale_costs[identifier] = {"stale": True}
        available = promos.get(str(identifier), [])
        participants = [item for item in available if item["participating"]]
        boost = max((item for item in participants if item["current_boost"] is not None and Decimal(item["current_boost"]) > 0),
                    key=lambda item: Decimal(item["current_boost"]), default=None)
        offers = [Promotion(**item) for item in available if item["currency"] == row["currency"]]
        target = next((item for item in offers if item.action_type == "ELASTIC_BOOSTING" and item.max_boost_price
                       and item.max_boost and item.limit and Decimal(item.max_boost_price) <= Decimal(item.limit)), None)
        exit_warning = None
        for entry in participants:
            promo = Promotion(**entry)
            reason = leave_price_error(promo, row["old_price"])
            if reason or promo.currency != row["currency"]:
                exit_warning = f"{promo.title} — {reason or 'валюта акции отличается от валюты товара.'}"
                break
        summaries[identifier] = {"participating": participants, "target": target, "boost": boost,
                                 "stale": identifier in stale, "exit_warning": exit_warning,
                                 "forecast": [{"limit": item.limit,
                                               "min_boost": item.min_boost, "max_boost": item.max_boost,
                                               "min_price": item.min_boost_price, "max_price": item.max_boost_price}
                                              for item in offers if item.action_type == "ELASTIC_BOOSTING"]
                                             if identifier not in stale else []}
    return templates.TemplateResponse(
        request=request,
        name="products.html",
        context={
            "connected": account is not None,
            "account": account,
            "synced_at": synced_at,
            "count": count,
            "rows": rows,
            "page": page,
            "page_sizes": CATALOG_PAGE_SIZES,
            "page_size": page_size or 1,
            "selectable_count": selectable_count,
            "editable_ids": editable_ids,
            "bulk_available": any(row["product_id"] in editable_ids and row["is_discounted"] == 0 and row["old_price"]
                                  for row in rows),
            "pages": (count + page_size - 1) // page_size if page_size else 1,
            "error": error,
            "entered": entered or {},
            "status": status,
            "status_tabs": STATUS_TABS,
            "status_counts": store.catalog_counts(account, only_discounted) if account is not None else {},
            "only_discounted": only_discounted,
            "promo_at": promo_at,
            "feed": feed,
            "summaries": summaries,
            "sale_costs": sale_costs,
            "rrp_prices": rrp_prices,
            "q": q,
            "view": view,
            "view_query": view.query,
            "payout_schemes": SCHEMES,
            "active_filters": view.active_columns,
            "brand_options": brands,
            "category_options": categories,
            "state_options": states,
            "numeric_fields": NUMERIC_FIELDS,
            "price_fields": PRICE_FIELDS,
            "filter_operators": OPERATORS,
            "batch": batch,
            "history_page": history_page,
            "restorable_ids": restorable_ids,
            "restore_from": next(iter(batch_changes.values()), {}).get("restore_from"),
            "batch_changes": batch_changes,
            "batch_results": batch_results,
            "submitted_result": submitted_result,
            "after_prices": {
                identifier: prices_after_submission(change, batch_results.get(str(identifier), {}))
                for identifier, change in batch_changes.items()
            } if submitted_result else {},
            "obsolete": bool(batch and batch["state"] == "draft" and outdated_price_batch(list(batch_changes.values()))),
        },
        status_code=status_code,
        headers=page_headers,
    )


@app.get("/products", response_class=HTMLResponse)
def products(
    request: Request, page: Annotated[int, Query(ge=1)] = 1,
    status: str = "ALL", only_discounted: bool = False,
    q: Annotated[str, Query(max_length=100)] = "", batch: UUID | None = None, edit: UUID | None = None,
) -> HTMLResponse:
    if batch:
        record = request.state.settings.price_batch(batch.hex)
        if record is None:
            raise HTTPException(404, "Изменения цен не найдены.")
        return render_price_batch(request, record)
    if status not in STATUS_TABS:
        raise HTTPException(422, "Неизвестный статус каталога.")
    entered = {}
    if edit:
        record = request.state.settings.price_batch(edit.hex)
        if record and record["state"] == "draft" and not outdated_price_batch(json.loads(record["changes"])):
            for item in json.loads(record["changes"]):
                if item.get("restore_from"):
                    continue
                entered[item["product_id"]] = {
                    "price": str(item["discount_percent"]) if item.get("discount_percent") is not None else (item["new_price"] or ""),
                    "percent": item.get("percent_from_old") or "",
                    "min": item.get("new_min_price") or "" if item["new_price"] is None else "",
                    "choice": "leave_all" if item.get("promotion") else "price",
                }
    view = CatalogFilters.parse(
        request.query_params, default_page_size=request.cookies.get("ozon_editor_page_size", "50"),
    )
    return render_products(request, page, status=status, only_discounted=only_discounted, q=q.strip(),
                           entered=entered, view=view)


@app.post("/products/sync", response_class=HTMLResponse, response_model=None, dependencies=[Depends(require_same_origin)])
def sync_products(
    request: Request, status: Annotated[str, Form()] = "ALL",
    only_discounted: Annotated[bool, Form()] = False,
    q: Annotated[str, Form(max_length=100)] = "",
    view_query: Annotated[str, Form(max_length=16384)] = "",
) -> HTMLResponse | RedirectResponse:
    if status not in STATUS_TABS:
        raise HTTPException(422, "Неизвестный статус каталога.")
    view = CatalogFilters.parse(QueryParams(view_query))
    scope = {"status": status, "only_discounted": only_discounted, "q": q.strip(), "view": view}
    if request.state.demo:
        return RedirectResponse(catalog_url(status=status, only_discounted=only_discounted, q=q.strip(),
                                            view_query=view.query), status_code=303)
    if not catalog_sync.acquire(blocking=False):
        return render_products(request, error="Дождитесь окончания текущей операции с каталогом.", status_code=409, **scope)
    try:
        store: SettingsStore = request.state.settings
        saved = store.get()
        if saved is None:
            return render_products(request, error="Сначала подключите кабинет Ozon в настройках.", status_code=409, **scope)
        try:
            api_key = store.cipher.decrypt(saved["encrypted_key"]).decode("ascii")
        except InvalidToken:
            return render_products(request, error="Сохраните API-ключ повторно в настройках.", status_code=409, **scope)
        try:
            catalog = fetch_catalog(saved["client_id"], api_key)
        except CatalogError as error:
            return render_products(request, error=str(error), status_code=502, **scope)
        if not store.save_catalog(saved["client_id"], saved["encrypted_key"], catalog):
            return render_products(request, error="Подключение изменилось во время загрузки. Запустите её повторно.", status_code=409, **scope)
        refresh_saved_feed(store)
        try:
            promotions = fetch_promotions(saved["client_id"], api_key)
        except CatalogError as error:
            return render_products(request, error=f"Цены обновлены. {error}", status_code=502, **scope)
        if not store.save_promotions(saved["client_id"], saved["encrypted_key"], promotions):
            return render_products(request, error="Подключение изменилось во время загрузки акций.", status_code=409, **scope)
        return RedirectResponse(catalog_url(status=status, only_discounted=only_discounted, q=q.strip(),
                                            view_query=view.query), status_code=303)
    finally:
        catalog_sync.release()


@app.post("/products/prices/review", response_model=None, dependencies=[Depends(require_same_origin)])
def review_prices(
    request: Request,
    page: Annotated[int, Form(ge=1)],
    account: Annotated[str, Form(max_length=32)],
    drafts: Annotated[list[str] | None, Form()] = None,
    product_ids: Annotated[list[int] | None, Form()] = None,
    new_prices: Annotated[list[str] | None, Form()] = None,
    discount_modes: Annotated[list[bool] | None, Form()] = None,
    status: Annotated[str, Form()] = "ALL",
    only_discounted: Annotated[bool, Form()] = False,
    new_old_prices: Annotated[list[str] | None, Form()] = None,
    new_min_prices: Annotated[list[str] | None, Form()] = None,
    percentages: Annotated[list[str] | None, Form()] = None,
    promo_choices: Annotated[list[str] | None, Form()] = None,
    q: Annotated[str, Form(max_length=100)] = "",
    view_query: Annotated[str, Form(max_length=16384)] = "",
) -> HTMLResponse | RedirectResponse:
    if status not in STATUS_TABS:
        raise HTTPException(422, "Неизвестный статус каталога.")
    q = q.strip()
    view = CatalogFilters.parse(QueryParams(view_query))
    scope = {"status": status, "only_discounted": only_discounted, "q": q, "view": view}
    store: SettingsStore = request.state.settings
    current_account, _, _, _, actual_page, rows = store.catalog_page(
        page, CATALOG_PAGE_SIZES[view.page_size], status, only_discounted, q, view,
    )
    if current_account != account or actual_page != page:
        return render_products(request, page, error="Каталог изменился. Введите значения на открывшейся странице.", status_code=409, **scope)
    try:
        if drafts is not None:
            entries = [entry for chunk in drafts for entry in price_draft_rows.validate_json(chunk)]
        else:
            product_ids = product_ids or []
            count = len(product_ids)
            entries = list(zip(product_ids, discount_modes or [], new_prices or [],
                               new_min_prices if new_min_prices is not None else [""] * count,
                               percentages if percentages is not None else [""] * count,
                               promo_choices if promo_choices is not None else ["price"] * count, strict=True))
        if len(entries) > len(rows) or len({entry[0] for entry in entries}) != len(entries):
            raise ValueError
    except ValueError:
        return render_products(request, page, error="Не удалось сопоставить товары и изменения. Повторите ввод.", status_code=422, **scope)
    if new_old_prices and any(value.strip() for value in new_old_prices):
        return render_products(request, page, error="Зачёркнутая цена доступна для просмотра. Введите изменения заново.", status_code=422, **scope)

    entered = {
        identifier: {"price": price.strip()[:40], "min": minimum.strip()[:40], "percent": percent.strip()[:10], "choice": choice[:32]}
        for identifier, _, price, minimum, percent, choice in entries
    }
    by_id = {row["product_id"]: row for row in rows}
    _, promos, _ = store.promotion_snapshot(account)
    changes = []
    for identifier, discount_mode, *_ in entries:
        values = entered[identifier]
        raw, minimum, percent, choice = (values[key] for key in ("price", "min", "percent", "choice"))
        if not (raw or minimum or percent or choice != "price"):
            continue
        item = by_id.get(identifier)
        if (item is None or item["archived"] or item["is_discounted"] is None or item["price"] is None
                or bool(item["is_discounted"]) != discount_mode or not re.fullmatch(r"[A-Z]{3}", item["currency"] or "")):
            return render_products(request, page, error="Товар недоступен для редактирования. Обновите каталог.", status_code=409, entered=entered, **scope)
        name = item["name"] or item["offer_id"] or str(identifier)
        label = item["offer_id"] or identifier
        if item["is_discounted"]:
            if minimum or percent or choice != "price" or not re.fullmatch(r"[0-9]{1,3}", raw) or int(raw) > 100:
                return render_products(request, page, error=f"Товар {label}. Введите целый процент скидки от 0 до 100.", status_code=422, entered=entered, **scope)
            changes.append(PriceChange(identifier, item["offer_id"], name, item["currency"], item["price"], None, int(raw),
                                       previous_min_price=item["min_price"]))
            continue
        try:
            if choice not in {"price", "leave_all"}:
                raise ValueError("Действие изменилось. Откройте таблицу заново.")
            price = money_input(raw) if raw and not percent and choice == "price" else None
            rate_value = None
            promo = None
            if choice == "leave_all":
                price = item["old_price"]
                if not price or Decimal(price) <= 0:
                    raise ValueError("Для выхода нужна зачёркнутая цена из XML-фида.")
                promo = {"intent": "leave_all", "actions": [
                    {"action_id": entry["action_id"], "title": entry["title"]}
                    for entry in promos.get(str(identifier), []) if entry["participating"]
                ]}
            elif percent:
                rate = Decimal(money_input(percent.removesuffix("%").strip()))
                if rate >= 100 or not item["old_price"] or Decimal(item["old_price"]) <= 0:
                    raise ValueError("Для скидки нужна зачёркнутая цена из XML-фида и процент больше нуля и меньше 100.")
                discounted_price = (Decimal(item["old_price"]) * (1 - rate / 100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if discounted_price <= 0:
                    raise ValueError("Цена после скидки должна быть больше нуля.")
                price = format(discounted_price, "f")
                rate_value = format(rate.normalize(), "f")
            if promo is None and same_amount(price, item["price"]):
                price = None
            min_price = price if price is not None else money_input(minimum) if minimum else None
        except ValueError as error:
            reason = str(error) or "Введите положительную сумму с точностью до двух знаков."
            return render_products(request, page, error=f"Товар {label}. {reason}", status_code=422, entered=entered, **scope)
        effective_price = Decimal(price or item["price"])
        if min_price is not None and Decimal(min_price) > effective_price:
            return render_products(request, page, error=f"Товар {label}. Ограничение должно быть не выше предельной цены.", status_code=422, entered=entered, **scope)
        if price is None and same_amount(min_price, item["min_price"]):
            min_price = None
        if price is not None or min_price is not None:
            changes.append(PriceChange(
                identifier, item["offer_id"], name, item["currency"], item["price"], price,
                previous_old_price=item["old_price"] if rate_value or promo else None, previous_min_price=item["min_price"],
                new_min_price=min_price, promotion=promo, percent_from_old=rate_value,
            ))

    if not changes:
        return render_products(request, page, error="Введите новую цену или скидку хотя бы для одного товара.", status_code=422, entered=entered, **scope)
    batch_id = store.stage_prices(account, page, changes, status, only_discounted, q, view.query)
    if batch_id is None:
        return render_products(request, page, error="Подключение изменилось. Повторите ввод.", status_code=409, **scope)
    return RedirectResponse(f"/products?batch={batch_id}", status_code=303)


def render_price_batch(
    request: Request, batch: sqlite3.Row, *, error: str | None = None, status_code: int = 200,
    history_page: int | None = None,
) -> HTMLResponse:
    return render_products(request, batch["page"], status=batch["catalog_status"], only_discounted=bool(batch["only_discounted"]),
                           q=batch["search"], batch=batch, error=error, status_code=status_code,
                           view=CatalogFilters.parse(QueryParams(batch["filter_query"])), history_page=history_page)


@app.get("/history", response_class=HTMLResponse)
def history(request: Request, page: Annotated[int, Query(ge=1)] = 1) -> HTMLResponse:
    store: SettingsStore = request.state.settings
    page, pages, batches = store.price_history(page, 30)
    return templates.TemplateResponse(
        request=request,
        name="history.html",
        context={"page": page, "pages": pages, "batches": batches},
        headers=page_headers,
    )


@app.get("/history/{batch_id}", response_class=HTMLResponse)
def history_result(request: Request, batch_id: UUID, page: Annotated[int, Query(ge=1)] = 1) -> HTMLResponse:
    store: SettingsStore = request.state.settings
    batch = store.price_batch(batch_id.hex)
    if batch is None or (batch["submitted_at"] is None
                         and not next(iter(json.loads(batch["changes"])), {}).get("restore_from")):
        raise HTTPException(404, "Отправка не найдена.")
    return render_price_batch(request, batch, history_page=page)


@app.post("/history/{batch_id}/restore", response_model=None, dependencies=[Depends(require_same_origin)])
def review_restoration(
    request: Request, batch_id: UUID, page: Annotated[int, Query(ge=1)] = 1,
    product_ids: Annotated[list[int] | None, Form()] = None,
) -> HTMLResponse | RedirectResponse:
    store: SettingsStore = request.state.settings
    batch = store.price_batch(batch_id.hex)
    if batch is None or batch["submitted_at"] is None:
        raise HTTPException(404, "Отправка не найдена.")
    if not product_ids:
        return render_price_batch(request, batch, history_page=page, status_code=422, error="Выберите товары для возврата цен.")
    changes = {item["product_id"]: item for item in json.loads(batch["changes"])}
    selected = set(product_ids)
    candidates = {identifier: change for identifier, change in changes.items() if identifier in selected}
    current = store.get_products(batch["client_id"], list(candidates))
    restores = price_restorations(batch, candidates, json.loads(batch["results"] or "{}"), current)
    if selected != restores.keys():
        return render_price_batch(request, batch, history_page=page, status_code=409,
                                  error="Некоторые выбранные товары недоступны для возврата. Проверьте выбор.")
    draft_id = store.stage_prices(batch["client_id"], batch["page"], list(restores.values()),
                                  batch["catalog_status"], bool(batch["only_discounted"]), batch["search"], batch["filter_query"])
    if draft_id is None:
        return render_products(request, error="Подключение изменилось. Проверьте каталог.", status_code=409)
    return RedirectResponse(f"/history/{draft_id}?page={page}", status_code=303)


def outdated_price_batch(changes: list[dict]) -> bool:
    return any((item.get("promotion") and item["promotion"]["intent"] != "leave_all")
               or item.get("new_old_price") is not None or (not item.get("restore_from") and item.get("new_price") is not None
               and not same_amount(item["new_price"], item.get("new_min_price"))) for item in changes)


@app.get("/products/prices/{batch_id}", response_class=HTMLResponse)
def price_batch(request: Request, batch_id: UUID) -> HTMLResponse:
    store: SettingsStore = request.state.settings
    batch = store.price_batch(batch_id.hex)
    if batch is None:
        raise HTTPException(404, "Изменения цен не найдены.")
    return render_price_batch(request, batch)


@app.post("/products/prices/{batch_id}/confirm", response_model=None, dependencies=[Depends(require_same_origin)])
def confirm_prices(
    request: Request, batch_id: UUID, history_page: Annotated[int | None, Query(ge=1)] = None,
) -> HTMLResponse | RedirectResponse:
    store: SettingsStore = request.state.settings
    batch = store.price_batch(batch_id.hex)
    if batch is None:
        raise HTTPException(404, "Изменения цен не найдены.")
    draft_changes = json.loads(batch["changes"])
    history_page = (history_page or 1) if next(iter(draft_changes), {}).get("restore_from") else None
    result_url = f"/history/{batch_id.hex}?page={history_page}" if history_page else f"/products?batch={batch_id.hex}"
    if batch["state"] != "draft":
        return RedirectResponse(result_url, status_code=303)
    if outdated_price_batch(draft_changes):
        return render_price_batch(request, batch, status_code=409, history_page=history_page)
    if not catalog_sync.acquire(blocking=False):
        return render_price_batch(request, batch, error="Дождитесь окончания текущей операции с каталогом и повторите подтверждение.", status_code=409, history_page=history_page)
    try:
        saved = store.get()
        if saved is None or saved["client_id"] != batch["client_id"]:
            return render_products(request, error="Подключение изменилось. Проверьте каталог.", status_code=409)
        if request.state.demo:
            claimed = store.claim_prices(batch_id.hex, saved["client_id"], saved["encrypted_key"])
            if claimed is not None:
                changes = [PriceChange(**item) for item in json.loads(claimed["changes"])]
                store.finish_prices(batch_id.hex, saved["client_id"], changes, simulate_price_changes(store, changes),
                                    refresh_snapshot=refresh_demo_snapshot)
            return RedirectResponse(result_url, status_code=303)
        try:
            api_key = store.cipher.decrypt(saved["encrypted_key"]).decode("ascii")
        except InvalidToken:
            return render_price_batch(request, batch, error="Сохраните API-ключ повторно в настройках.", status_code=409, history_page=history_page)
        claimed = store.claim_prices(batch_id.hex, saved["client_id"], saved["encrypted_key"])
        if claimed is not None:
            changes = [PriceChange(**item) for item in json.loads(claimed["changes"])]
            results = {}
            ready = []
            for item in changes:
                if item.previous_old_price is not None:
                    current = store.get_product(saved["client_id"], item.product_id)
                    if (current is None or current["offer_id"] != item.offer_id
                            or not same_amount(current["old_price"], item.previous_old_price)):
                        results[item.product_id] = PriceResult("skipped", ("Зачёркнутая цена в XML-фиде изменилась или пропала. Подготовьте изменение заново.",))
                        continue
                ready.append(item)
            regular = [item for item in ready if item.promotion is None]
            # Keep the same request size as before the catalog supported larger pages.
            for offset in range(0, len(regular), 50):
                results.update(send_price_changes(saved["client_id"], api_key, regular[offset:offset + 50]))
            for item in ready:
                if item.promotion is not None:
                    results[item.product_id] = send_table_promotion(store, batch_id.hex, saved["client_id"], api_key, item)
            store.finish_prices(batch_id.hex, saved["client_id"], changes, results)
        return RedirectResponse(result_url, status_code=303)
    finally:
        catalog_sync.release()


def send_table_promotion(store: SettingsStore, batch_id: str, client_id: str, api_key: str, change: PriceChange) -> PriceResult:
    current = store.get_product(client_id, change.product_id)
    if current is None or current["archived"] or current["is_discounted"] != 0:
        return PriceResult("skipped", ("Товар недоступен для изменения цен. Обновите каталог.",))
    accepted = None

    def record(amount: str) -> None:
        nonlocal accepted
        accepted = amount
        store.record_batch_prices(batch_id, client_id, change.product_id, amount)

    with seller_client(client_id, api_key) as client:
        result = apply_leave_all(client, change, record)
    if accepted and result.status != "updated":
        note = f"Предельная цена и ограничение в Ozon — {format_price(accepted, change.currency)}."
        return PriceResult(result.status, (note, *result.notes), accepted_price=accepted)
    return result


@app.get("/products/{identifier}/promotions")
def product_promotions(identifier: int) -> RedirectResponse:
    return RedirectResponse(catalog_url(q=str(identifier)) + f"#product-{identifier}", status_code=303)


@app.post("/promotions/confirm", dependencies=[Depends(require_same_origin)])
def confirm_promotion() -> RedirectResponse:
    return RedirectResponse("/products", status_code=303)


@app.get("/promotions/result/{request_id}", response_class=HTMLResponse)
def promotion_result(request: Request, request_id: UUID) -> HTMLResponse:
    store: SettingsStore = request.state.settings
    saved = store.get()
    row = store.promotion_result(saved["client_id"], request_id.hex) if saved else None
    if row is None:
        raise HTTPException(404, "Результат не найден.")
    details = json.loads(row["details"])
    return templates.TemplateResponse(request=request, name="promotion_result.html", context={
        "promo": details["promo"], "action": PROMO_INTENTS[details["intent"]],
        "result": json.loads(row["result"]) if row["result"] else None,
        "limit_saved": details.get("limit_saved"),
        "prices_saved": details.get("prices_saved"),
    }, headers=page_headers)
