import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from cryptography.fernet import Fernet

from app.catalog_filters import CATALOG_STATUS, EXACT_FIELDS, NUMERIC_FIELDS, OPERATORS, SORT_FIELDS, TEXT_FIELDS, CatalogFilters
from app.ozon import STATUS_FLAGS, STATUS_TABS, ConnectionCheck, Product
from app.price_feed import DEFAULT_FEED_MARKUP, FeedOffers, retail_price
from app.prices import PriceChange, PriceResult
from app.sale_costs import catalog_payout_rrp


class SettingsStore:
    def __init__(self, database: Path, key_path: Path) -> None:
        self.database = database
        if not key_path.exists():
            with NamedTemporaryFile(dir=key_path.parent, delete=False) as key_file:
                key_file.write(Fernet.generate_key())
                temporary_key = Path(key_file.name)
            try:
                key_path.hardlink_to(temporary_key)
            except FileExistsError:
                pass
            finally:
                temporary_key.unlink()

        self.cipher = Fernet(key_path.read_bytes())
        with closing(self.connect()) as connection, connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS ozon_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    client_id TEXT NOT NULL,
                    encrypted_key BLOB NOT NULL,
                    status TEXT NOT NULL,
                    checked_at TEXT NOT NULL,
                    expires_at TEXT
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS ozon_products (
                    client_id TEXT NOT NULL,
                    product_id INTEGER NOT NULL,
                    offer_id TEXT NOT NULL,
                    archived INTEGER NOT NULL,
                    name TEXT,
                    price TEXT,
                    promotion_price TEXT,
                    currency TEXT,
                    PRIMARY KEY (client_id, product_id)
                )
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS ozon_products_display
                ON ozon_products (client_id, archived, product_id)
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS ozon_catalog_sync (
                    client_id TEXT PRIMARY KEY,
                    synced_at TEXT NOT NULL
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS ozon_price_batches (
                    id TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    page INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    changes TEXT NOT NULL,
                    results TEXT,
                    submitted_at TEXT
                )
            """)
            product_columns = {row["name"] for row in connection.execute("PRAGMA table_info(ozon_products)")}
            for name, definition in (
                ("is_discounted", "INTEGER"),
                ("status_name", "TEXT"),
                ("status_description", "TEXT"),
                ("status_flags", "INTEGER NOT NULL DEFAULT 0"),
                ("old_price", "TEXT"),
                ("min_price", "TEXT"),
                ("category_name", "TEXT"),
                ("brand", "TEXT"),
                ("stock_total", "INTEGER"),
                ("sale_costs", "TEXT"),
                ("sku", "INTEGER"),
                ("image_url", "TEXT"),
                ("storefront_price", "TEXT"),
            ):
                if name not in product_columns:
                    connection.execute(f"ALTER TABLE ozon_products ADD COLUMN {name} {definition}")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS price_feed (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    url TEXT NOT NULL,
                    synced_at TEXT NOT NULL,
                    error TEXT
                )
            """)
            feed_columns = {row["name"] for row in connection.execute("PRAGMA table_info(price_feed)")}
            if "markup_percent" not in feed_columns:
                connection.execute(f"ALTER TABLE price_feed ADD COLUMN markup_percent TEXT NOT NULL DEFAULT '{DEFAULT_FEED_MARKUP}'")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS price_feed_offers (
                    offer_id TEXT PRIMARY KEY,
                    old_price TEXT NOT NULL,
                    currency TEXT
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS price_feed_links (
                    offer_id TEXT PRIMARY KEY,
                    product_url TEXT NOT NULL
                )
            """)
            catalog_columns = {row["name"] for row in connection.execute("PRAGMA table_info(ozon_catalog)")}
            if catalog_columns and not {"sale_costs", "sku", "site_url", "image_url", "storefront_price"}.issubset(catalog_columns):
                connection.execute("DROP VIEW ozon_catalog")
            connection.execute("""
                CREATE VIEW IF NOT EXISTS ozon_catalog AS
                SELECT p.client_id, p.product_id, p.offer_id, p.archived, p.name, p.price, p.promotion_price,
                    p.currency, p.is_discounted, p.status_name, p.status_description, p.status_flags,
                    f.old_price, p.min_price, p.category_name, p.brand, p.stock_total, p.sale_costs,
                    p.sku, links.product_url AS site_url, p.image_url, p.storefront_price
                FROM ozon_products p LEFT JOIN price_feed_offers f
                    ON f.offer_id = p.offer_id AND (f.currency IS NULL OR f.currency = p.currency)
                LEFT JOIN price_feed_links links ON links.offer_id = p.offer_id
            """)
            batch_columns = {row["name"] for row in connection.execute("PRAGMA table_info(ozon_price_batches)")}
            if "catalog_status" not in batch_columns:
                connection.execute("ALTER TABLE ozon_price_batches ADD COLUMN catalog_status TEXT NOT NULL DEFAULT 'ALL'")
            if "only_discounted" not in batch_columns:
                connection.execute("ALTER TABLE ozon_price_batches ADD COLUMN only_discounted INTEGER NOT NULL DEFAULT 0")
            if "search" not in batch_columns:
                connection.execute("ALTER TABLE ozon_price_batches ADD COLUMN search TEXT NOT NULL DEFAULT ''")
            if "filter_query" not in batch_columns:
                connection.execute("ALTER TABLE ozon_price_batches ADD COLUMN filter_query TEXT NOT NULL DEFAULT ''")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS ozon_promotions (
                    client_id TEXT PRIMARY KEY, synced_at TEXT NOT NULL, items TEXT NOT NULL
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS ozon_promo_stale (
                    client_id TEXT NOT NULL, product_id INTEGER NOT NULL, PRIMARY KEY (client_id, product_id)
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS ozon_promo_requests (
                    id TEXT PRIMARY KEY, client_id TEXT NOT NULL, details TEXT NOT NULL, result TEXT
                )
            """)

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database)
        connection.row_factory = sqlite3.Row
        connection.create_function("casefold", 1, lambda value: (value or "").casefold(), deterministic=True)
        connection.create_function("payout_rrp", 6, catalog_payout_rrp, deterministic=True)
        connection.create_function("retail_price", 2, retail_price, deterministic=True)
        return connection

    def get(self) -> sqlite3.Row | None:
        with closing(self.connect()) as connection:
            return connection.execute("SELECT * FROM ozon_settings WHERE id = 1").fetchone()

    def price_feed(self) -> sqlite3.Row | None:
        with closing(self.connect()) as connection:
            return connection.execute("SELECT * FROM price_feed WHERE id = 1").fetchone()

    def price_feed_counts(self) -> tuple[int, int]:
        with closing(self.connect()) as connection:
            return tuple(connection.execute("""
                SELECT (SELECT COUNT(*) FROM price_feed_offers),
                    (SELECT COUNT(*) FROM ozon_catalog WHERE archived = 0 AND old_price IS NOT NULL
                        AND client_id = (SELECT client_id FROM ozon_settings WHERE id = 1))
            """).fetchone())

    def save_price_feed(
        self, url: str, offers: FeedOffers, *, markup_percent: str | None = None,
    ) -> None:
        with closing(self.connect()) as connection, connection:
            connection.execute("DELETE FROM price_feed_offers")
            connection.executemany("INSERT INTO price_feed_offers (offer_id, old_price, currency) VALUES (?, ?, ?)",
                                   ((offer_id, *price) for offer_id, price in offers.prices.items()))
            connection.execute("DELETE FROM price_feed_links")
            connection.executemany("INSERT INTO price_feed_links (offer_id, product_url) VALUES (?, ?)", offers.links.items())
            connection.execute("""
                INSERT INTO price_feed (id, url, synced_at, error) VALUES (1, ?, ?, NULL)
                ON CONFLICT(id) DO UPDATE SET url = excluded.url, synced_at = excluded.synced_at, error = NULL
            """, (url, datetime.now(timezone.utc).isoformat()))
            if markup_percent is not None:
                connection.execute("UPDATE price_feed SET markup_percent = ? WHERE id = 1", (markup_percent,))

    def save_feed_markup(self, markup_percent: str) -> bool:
        with closing(self.connect()) as connection, connection:
            cursor = connection.execute("UPDATE price_feed SET markup_percent = ? WHERE id = 1", (markup_percent,))
            return cursor.rowcount == 1

    def record_price_feed_error(self, error: str) -> None:
        with closing(self.connect()) as connection, connection:
            connection.execute("UPDATE price_feed SET error = ? WHERE id = 1", (error,))

    def save(self, client_id: str, api_key: str, check: ConnectionCheck) -> None:
        encrypted_key = self.cipher.encrypt(api_key.encode("ascii"))
        checked_at = datetime.now(timezone.utc).isoformat()
        with closing(self.connect()) as connection, connection:
            connection.execute("""
                INSERT INTO ozon_settings VALUES (1, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    client_id = excluded.client_id,
                    encrypted_key = excluded.encrypted_key,
                    status = excluded.status,
                    checked_at = excluded.checked_at,
                    expires_at = excluded.expires_at
            """, (client_id, encrypted_key, check.status, checked_at, check.expires_at))

    def update_check(self, encrypted_key: bytes, check: ConnectionCheck) -> bool:
        checked_at = datetime.now(timezone.utc).isoformat()
        with closing(self.connect()) as connection, connection:
            cursor = connection.execute("""
                UPDATE ozon_settings SET status = ?, checked_at = ?,
                    expires_at = CASE WHEN ? = 'ok' THEN ? ELSE expires_at END
                WHERE id = 1 AND encrypted_key = ?
            """, (check.status, checked_at, check.status, check.expires_at, encrypted_key))
            return cursor.rowcount == 1

    def catalog_page(
        self, page: int, page_size: int | None, status: str = "ALL", only_discounted: bool = False, search: str = "",
        view: CatalogFilters | None = None,
    ) -> tuple[str | None, str | None, int, int, int, list[sqlite3.Row]]:
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN")
            account = connection.execute("SELECT client_id FROM ozon_settings WHERE id = 1").fetchone()
            if account is None:
                return None, None, 0, 0, 1, []
            account_id = (account["client_id"],)
            sync = connection.execute("SELECT synced_at FROM ozon_catalog_sync WHERE client_id = ?", account_id).fetchone()
            archived = status == "ARCHIVED"
            flag = STATUS_FLAGS.get(status, 0)
            query = search.casefold()
            parameters = [*account_id, archived, only_discounted, flag, flag, query, query, query]
            conditions = ["""client_id = ? AND archived = ?
                    AND (? = 0 OR is_discounted = 1) AND (? = 0 OR (status_flags & ?) != 0)
                    AND (instr(casefold(offer_id), ?) > 0 OR instr(casefold(name), ?) > 0 OR instr(CAST(product_id AS TEXT), ?) > 0)"""]
            ordering = "product_id"
            order_parameters = ()
            if view is not None:
                if view.errors:
                    return account["client_id"], sync["synced_at"] if sync else None, 0, 0, 1, []
                for key, column in TEXT_FIELDS.items():
                    if key in view.values:
                        conditions.append(f"instr(casefold({column}), ?) > 0")
                        parameters.append(view.values[key].casefold())
                for key, column in EXACT_FIELDS.items():
                    if key in view.values:
                        conditions.append(f"casefold({column}) = ?")
                        parameters.append(view.values[key].casefold())
                if view.states:
                    placeholders = ", ".join("?" for _ in view.states)
                    conditions.append(f"casefold({CATALOG_STATUS}) IN ({placeholders})")
                    parameters.extend(value.casefold() for value in view.states)
                for key, (operator, limits) in view.rules.items():
                    comparison = "BETWEEN ? AND ?" if operator == "between" else f"{OPERATORS[operator][1]} ?"
                    conditions.append(f"({NUMERIC_FIELDS[key][1]}) {comparison}")
                    if key == "payout_rrp":
                        parameters.append(view.payout_scheme)
                    parameters.extend(limits)
                if view.sort:
                    direction = "ASC" if view.direction == "asc" else "DESC"
                    expression = (NUMERIC_FIELDS[view.sort][1] if view.sort in NUMERIC_FIELDS
                                  else f"replace(casefold(NULLIF({SORT_FIELDS[view.sort]}, '')), 'ё', 'е')")
                    if view.sort in SORT_FIELDS:
                        expression = f"NULLIF({expression}, '')"
                    ordering = f"({expression}) IS NULL, ({expression}) {direction}, product_id"
                    if view.sort == "payout_rrp":
                        order_parameters = (view.payout_scheme, view.payout_scheme)
            where = " AND ".join(conditions)
            count, selectable_count = connection.execute(f"""
                SELECT COUNT(*), COUNT(CASE WHEN archived = 0 AND is_discounted = 0
                    AND price IS NOT NULL AND COALESCE(currency, '') != '' AND CAST(old_price AS REAL) > 0 THEN 1 END)
                FROM ozon_catalog WHERE {where}
            """, parameters).fetchone()
            page = min(page, max(1, (count + page_size - 1) // page_size)) if page_size else 1
            rows = connection.execute(f"""
                SELECT product_id, offer_id, archived, name, price, promotion_price, currency,
                    is_discounted, status_name, status_description, old_price, min_price, category_name, brand, stock_total, sale_costs,
                    sku, site_url, image_url, storefront_price
                FROM ozon_catalog WHERE {where}
                ORDER BY {ordering} LIMIT ? OFFSET ?
            """, (*parameters, *order_parameters, page_size or -1, (page - 1) * (page_size or 0))).fetchall()
            return account["client_id"], sync["synced_at"] if sync else None, count, selectable_count, page, rows

    def catalog_filter_options(self, account: str, archived: bool) -> tuple[list[str], list[str], list[str]]:
        with closing(self.connect()) as connection:
            brands, categories = (
                [row[0] for row in connection.execute(f"""
                    SELECT MIN({column}) FROM ozon_products WHERE client_id = ? AND COALESCE({column}, '') != ''
                    GROUP BY casefold({column}) ORDER BY replace(casefold({column}), 'ё', 'е'), casefold({column})
                """, (account,))]
                for column in ("brand", "category_name")
            )
            states = connection.execute("""
                SELECT DISTINCT status_name FROM ozon_products
                WHERE client_id = ? AND archived = 0 AND COALESCE(status_name, '') != ''
                ORDER BY casefold(status_name)
            """, (account,)).fetchall() if not archived else []
        return brands, categories, ["В архиве"] if archived else [row[0] for row in states]

    def catalog_counts(self, client_id: str, only_discounted: bool) -> dict[str, int]:
        counts = dict.fromkeys(STATUS_TABS, 0)
        with closing(self.connect()) as connection:
            groups = connection.execute("""
                SELECT archived, status_flags, COUNT(*) AS count FROM ozon_products
                WHERE client_id = ? AND (? = 0 OR is_discounted = 1)
                GROUP BY archived, status_flags
            """, (client_id, only_discounted))
            for group in groups:
                count = group["count"]
                if group["archived"]:
                    counts["ARCHIVED"] += count
                else:
                    counts["ALL"] += count
                    for status, flag in STATUS_FLAGS.items():
                        if group["status_flags"] & flag:
                            counts[status] += count
        return counts

    def save_catalog(
        self, client_id: str, encrypted_key: bytes, products: list[Product], *, preserve_existing: bool = False,
    ) -> bool:
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            account = connection.execute("SELECT client_id, encrypted_key FROM ozon_settings WHERE id = 1").fetchone()
            if account is None or account["client_id"] != client_id or account["encrypted_key"] != encrypted_key:
                return False
            if not preserve_existing:
                connection.execute("DELETE FROM ozon_products WHERE client_id = ?", (client_id,))
            on_conflict = "ON CONFLICT(client_id, product_id) DO NOTHING" if preserve_existing else ""
            connection.executemany(f"""
                INSERT INTO ozon_products (client_id, product_id, offer_id, archived, name, price, promotion_price,
                    currency, is_discounted, status_name, status_description, status_flags, min_price,
                    category_name, brand, stock_total, sale_costs, sku, image_url, storefront_price)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                {on_conflict}
            """, (
                (client_id, item.product_id, item.offer_id, item.archived, item.name, item.price, item.promotion_price,
                 item.currency, item.is_discounted, item.status_name, item.status_description, item.status_flags,
                 item.min_price, item.category_name, item.brand, item.stock_total,
                 json.dumps(item.sale_costs) if item.sale_costs is not None else None, item.sku, item.image_url, item.storefront_price)
                for item in products
            ))
            connection.execute("""
                INSERT INTO ozon_catalog_sync (client_id, synced_at) VALUES (?, ?)
                ON CONFLICT(client_id) DO UPDATE SET synced_at = excluded.synced_at
            """, (client_id, datetime.now(timezone.utc).isoformat()))
            return True

    def stage_prices(
        self, client_id: str, page: int, changes: list[PriceChange],
        status: str = "ALL", only_discounted: bool = False, search: str = "", filter_query: str = "",
    ) -> str | None:
        batch_id = uuid4().hex
        with closing(self.connect()) as connection, connection:
            cursor = connection.execute("""
                INSERT INTO ozon_price_batches (id, client_id, page, state, changes, catalog_status, only_discounted, search, filter_query)
                SELECT ?, client_id, ?, 'draft', ?, ?, ?, ?, ? FROM ozon_settings WHERE id = 1 AND client_id = ?
            """, (batch_id, page, json.dumps([asdict(item) for item in changes], ensure_ascii=False),
                  status, only_discounted, search, filter_query, client_id))
            return batch_id if cursor.rowcount else None

    def price_batch(self, batch_id: str) -> sqlite3.Row | None:
        with closing(self.connect()) as connection:
            return connection.execute("""
                SELECT * FROM ozon_price_batches WHERE id = ?
                    AND client_id = (SELECT client_id FROM ozon_settings WHERE id = 1)
            """, (batch_id,)).fetchone()

    def price_history(self, page: int, page_size: int) -> tuple[int, int, list[sqlite3.Row]]:
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN")
            scope = """FROM ozon_price_batches
                       WHERE client_id = (SELECT client_id FROM ozon_settings WHERE id = 1)
                         AND submitted_at IS NOT NULL"""
            count = connection.execute(f"SELECT COUNT(*) {scope}").fetchone()[0]
            pages = max(1, (count + page_size - 1) // page_size)
            page = min(page, pages)
            rows = connection.execute(f"""
                SELECT id, state, submitted_at, json_array_length(changes) AS product_count,
                    (SELECT COUNT(*) FROM json_each(results)
                     WHERE json_extract(value, '$.status') IN ('updated', 'already')) AS confirmed
                {scope}
                ORDER BY submitted_at DESC, id DESC LIMIT ? OFFSET ?
            """, (page_size, (page - 1) * page_size)).fetchall()
            return page, pages, rows

    def claim_prices(self, batch_id: str, client_id: str, encrypted_key: bytes) -> sqlite3.Row | None:
        with closing(self.connect()) as connection, connection:
            return connection.execute("""
                UPDATE ozon_price_batches SET state = 'sending', submitted_at = ?
                WHERE id = ? AND client_id = ? AND state = 'draft'
                    AND EXISTS (SELECT 1 FROM ozon_settings WHERE id = 1 AND client_id = ? AND encrypted_key = ?)
                RETURNING *
            """, (datetime.now(timezone.utc).isoformat(), batch_id, client_id, client_id, encrypted_key)).fetchone()

    def finish_prices(
        self, batch_id: str, client_id: str, changes: list[PriceChange], results: dict[int, PriceResult],
        *, refresh_snapshot: Callable[[sqlite3.Connection], None] | None = None,
    ) -> None:
        with closing(self.connect()) as connection, connection:
            cursor = connection.execute("""
                UPDATE ozon_price_batches SET state = 'finished', results = ? WHERE id = ? AND state = 'sending'
            """, (json.dumps({key: asdict(result) for key, result in results.items()}, ensure_ascii=False), batch_id))
            if cursor.rowcount:
                connection.executemany("""
                    UPDATE ozon_products SET price = COALESCE(?, price), min_price = COALESCE(?, min_price),
                        promotion_price = CASE WHEN ? IS NULL THEN promotion_price ELSE NULL END
                    WHERE client_id = ? AND product_id = ?
                """, (
                    (item.new_price, item.new_min_price if item.restore_from else item.new_price or item.new_min_price,
                     item.new_price, client_id, item.product_id) for item in changes
                    if item.discount_percent is None and results[item.product_id].status in {"updated", "already"}
                ))
                connection.executemany("INSERT OR IGNORE INTO ozon_promo_stale VALUES (?, ?)", (
                    (client_id, item.product_id) for item in changes
                    if results[item.product_id].status in {"updated", "already", "unknown"}
                ))
                if refresh_snapshot is not None:
                    refresh_snapshot(connection)

    def recover_price_batches(self) -> None:
        with closing(self.connect()) as connection, connection:
            connection.execute("UPDATE ozon_price_batches SET state = 'interrupted' WHERE state = 'sending'")
            connection.execute("""
                INSERT OR IGNORE INTO ozon_promo_stale (client_id, product_id)
                SELECT client_id, json_extract(details, '$.promo.product_id')
                FROM ozon_promo_requests WHERE result IS NULL
            """)
            connection.execute("""
                UPDATE ozon_promo_requests SET result = ? WHERE result IS NULL
            """, (json.dumps(asdict(PriceResult("unknown", ("Приложение прервало отправку. Обновите каталог и проверьте участие в Ozon.",))), ensure_ascii=False),))

    def record_batch_prices(self, batch_id: str, client_id: str, product_id: int, amount: str) -> None:
        interim = PriceResult("unknown", (f"Ozon принял обе цены ({amount}). Итог по акции уточняется.",), accepted_price=amount)
        with closing(self.connect()) as connection, connection:
            connection.execute("""
                UPDATE ozon_price_batches SET results = json_set(COALESCE(results, '{}'), ?, json(?))
                WHERE id = ? AND client_id = ? AND state = 'sending'
            """, (f'$."{product_id}"', json.dumps(asdict(interim), ensure_ascii=False), batch_id, client_id))
            connection.execute("UPDATE ozon_products SET price = ?, min_price = ?, promotion_price = NULL WHERE client_id = ? AND product_id = ?", (
                amount, amount, client_id, product_id,
            ))
            connection.execute("INSERT OR IGNORE INTO ozon_promo_stale VALUES (?, ?)", (client_id, product_id))

    def save_promotions(self, client_id: str, encrypted_key: bytes, items: dict[int, list[dict]]) -> bool:
        with closing(self.connect()) as connection, connection:
            cursor = connection.execute("""
                INSERT INTO ozon_promotions (client_id, synced_at, items)
                SELECT client_id, ?, ? FROM ozon_settings WHERE id = 1 AND client_id = ? AND encrypted_key = ?
                ON CONFLICT(client_id) DO UPDATE SET synced_at = excluded.synced_at, items = excluded.items
            """, (datetime.now(timezone.utc).isoformat(), json.dumps(items, ensure_ascii=False), client_id, encrypted_key))
            if cursor.rowcount:
                connection.execute("DELETE FROM ozon_promo_stale WHERE client_id = ?", (client_id,))
            return cursor.rowcount == 1

    def promotion_snapshot(self, client_id: str) -> tuple[str | None, dict, set[int]]:
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN")
            row = connection.execute("SELECT synced_at, items FROM ozon_promotions WHERE client_id = ?", (client_id,)).fetchone()
            stale = connection.execute("SELECT product_id FROM ozon_promo_stale WHERE client_id = ?", (client_id,))
            return row["synced_at"] if row else None, json.loads(row["items"]) if row else {}, {item[0] for item in stale}

    def get_product(self, client_id: str, product_id: int) -> sqlite3.Row | None:
        with closing(self.connect()) as connection:
            return connection.execute("SELECT * FROM ozon_catalog WHERE client_id = ? AND product_id = ?", (client_id, product_id)).fetchone()

    def get_products(self, client_id: str, product_ids: list[int]) -> dict[int, sqlite3.Row]:
        with closing(self.connect()) as connection:
            rows = connection.execute("""
                SELECT ozon_catalog.* FROM json_each(?) AS selected
                JOIN ozon_catalog ON product_id = selected.value
                WHERE client_id = ?
            """, (json.dumps(product_ids), client_id))
            return {row["product_id"]: row for row in rows}

    def claim_promotion(self, request_id: str, client_id: str, encrypted_key: bytes, details: dict) -> bool:
        with closing(self.connect()) as connection, connection:
            cursor = connection.execute("""
                INSERT OR IGNORE INTO ozon_promo_requests (id, client_id, details)
                SELECT ?, client_id, ? FROM ozon_settings WHERE id = 1 AND client_id = ? AND encrypted_key = ?
            """, (request_id, json.dumps(details, ensure_ascii=False), client_id, encrypted_key))
            return cursor.rowcount == 1

    def finish_promotion(self, request_id: str, client_id: str, product_id: int, amount: str | None, result: PriceResult) -> None:
        with closing(self.connect()) as connection, connection:
            connection.execute("UPDATE ozon_promo_requests SET result = ? WHERE id = ? AND client_id = ?", (
                json.dumps(asdict(result), ensure_ascii=False), request_id, client_id,
            ))
            if result.status in {"updated", "unknown", "skipped"}:
                connection.execute("INSERT OR IGNORE INTO ozon_promo_stale VALUES (?, ?)", (client_id, product_id))
            if result.status == "updated" and amount is not None:
                connection.execute("UPDATE ozon_products SET price = ?, min_price = ?, promotion_price = NULL WHERE client_id = ? AND product_id = ?", (
                    amount, amount, client_id, product_id,
                ))

    def save_promotion_prices(self, request_id: str, client_id: str, product_id: int, price: str) -> None:
        with closing(self.connect()) as connection, connection:
            connection.execute("UPDATE ozon_promo_requests SET details = json_set(details, '$.prices_saved', ?) WHERE id = ? AND client_id = ?", (
                price, request_id, client_id,
            ))
            connection.execute("UPDATE ozon_products SET price = ?, min_price = ?, promotion_price = NULL WHERE client_id = ? AND product_id = ?", (price, price, client_id, product_id))
            connection.execute("INSERT OR IGNORE INTO ozon_promo_stale VALUES (?, ?)", (client_id, product_id))

    def promotion_result(self, client_id: str, request_id: str) -> sqlite3.Row | None:
        with closing(self.connect()) as connection:
            return connection.execute("SELECT * FROM ozon_promo_requests WHERE id = ? AND client_id = ?", (request_id, client_id)).fetchone()
