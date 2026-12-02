import re
from dataclasses import dataclass, field
from urllib.parse import urlencode

from starlette.datastructures import QueryParams

from app.sale_costs import PAYOUT_COMPARE, SCHEMES


TEXT_FIELDS = {
    "article": "offer_id",
    "category": "category_name",
    "name": "name",
    "brand_text": "brand",
}
EXACT_FIELDS = {"brand": "brand", "category_exact": "category_name"}
CATALOG_STATUS = "CASE WHEN archived THEN 'В архиве' ELSE status_name END"
CATALOG_PAGE_SIZES = {"50": 50, "100": 100, "200": 200, "500": 500, "all": None}
PRICE_FIELDS = {
    "price": ("Предельная цена", "NULLIF(CAST(price AS REAL), 0)"),
    "min_price": ("Ограничение", "NULLIF(CAST(min_price AS REAL), 0)"),
    "old_price": ("Зачёркнутая цена", "NULLIF(CAST(old_price AS REAL), 0)"),
    "storefront_price": ("Цена на сайте", "NULLIF(CAST(storefront_price AS REAL), 0)"),
}
NUMERIC_FIELDS = {
    **PRICE_FIELDS,
    "rrp": ("РРЦ цена", "CAST(retail_price(old_price, (SELECT markup_percent FROM price_feed WHERE id = 1)) AS REAL)"),
    "discount": ("Итоговая скидка", """CASE WHEN CAST(old_price AS REAL) > 0 AND CAST(price AS REAL) > 0
        THEN ROUND(MAX(0, (1 - CAST(price AS REAL) / CAST(old_price AS REAL)) * 100), 1) END"""),
    "payout_rrp": ("К перечислению от РРЦ",
                   "payout_rrp(sale_costs, price, currency, old_price, (SELECT markup_percent FROM price_feed WHERE id = 1), ?)"),
    "stock": ("Остаток", "stock_total"),
}
SORT_FIELDS = {
    "category": "category_name", "name": "name", "brand": "brand", "state": CATALOG_STATUS,
}
OPERATORS = {
    "eq": ("Равно", "="), "gte": ("Больше или равно", ">="), "lte": ("Меньше или равно", "<="),
    "gt": ("Больше", ">"), "lt": ("Меньше", "<"), "between": ("От и до", "BETWEEN"),
}


def numeric_value(value: str, field: str) -> float:
    cleaned = re.sub(r"\s+", "", value.strip().replace(",", "."))
    pattern = r"[0-9]{1,15}" if field == "stock" else r"[0-9]{1,12}(?:\.[0-9]{1,2})?"
    if field == "payout_rrp":
        pattern = "-?" + pattern
    if not re.fullmatch(pattern, cleaned):
        raise ValueError
    number = float(cleaned)
    if field == "discount" and number > 100:
        raise ValueError
    return number


@dataclass
class CatalogFilters:
    values: dict[str, str] = field(default_factory=dict)
    states: tuple[str, ...] = ()
    sort: str = ""
    direction: str = ""
    payout_scheme: str = ""
    page_size: str = "50"
    rules: dict[str, tuple[str, tuple[float, ...]]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    @classmethod
    def parse(cls, params: QueryParams, *, default_page_size: str = "50") -> "CatalogFilters":
        filters = cls()
        page_size = params.get("page_size", default_page_size)
        if page_size in CATALOG_PAGE_SIZES:
            filters.page_size = page_size
        payout_scheme = params.get("payout_scheme", "")
        if payout_scheme in SCHEMES or payout_scheme == PAYOUT_COMPARE:
            filters.payout_scheme = payout_scheme
        for key in (*TEXT_FIELDS, *EXACT_FIELDS):
            value = params.get(key, "").strip()[:120]
            if value:
                filters.values[key] = value
        states = (value.strip()[:120] for value in params.getlist("state")[:30])
        filters.states = tuple(dict.fromkeys(value for value in states if value))
        sort = params.get("sort", "")
        direction = params.get("dir", "")
        if (sort in SORT_FIELDS or sort in NUMERIC_FIELDS) and direction in {"asc", "desc"}:
            filters.sort, filters.direction = sort, direction
        for key, (label, _) in NUMERIC_FIELDS.items():
            operator = params.get(f"{key}_op", "gte")
            operator = operator if operator in OPERATORS else "gte"
            value = params.get(f"{key}_value", "").strip()[:24]
            end = params.get(f"{key}_end", "").strip()[:24] if operator == "between" else ""
            if not value and not end:
                continue
            filters.values.update({f"{key}_op": operator, f"{key}_value": value, f"{key}_end": end})
            try:
                start = numeric_value(value, key)
                limits = (start, numeric_value(end, key)) if operator == "between" else (start,)
                if limits[-1] < start:
                    raise ValueError
            except ValueError:
                filters.errors.append(f"{label} — проверьте число или границы диапазона.")
                continue
            filters.rules[key] = operator, limits
        return filters

    @property
    def query(self) -> str:
        items = list(self.values.items()) + [("state", value) for value in self.states]
        if self.sort:
            items.extend((("sort", self.sort), ("dir", self.direction)))
        if self.payout_scheme:
            items.append(("payout_scheme", self.payout_scheme))
        items.append(("page_size", self.page_size))
        return urlencode(items)

    @property
    def compare_payouts(self) -> bool:
        return self.payout_scheme == PAYOUT_COMPARE

    @property
    def active_columns(self) -> set[str]:
        columns = {key for key in TEXT_FIELDS if key in self.values}
        if "brand" in self.values or "brand_text" in columns:
            columns.discard("brand_text")
            columns.add("brand")
        if "category_exact" in self.values:
            columns.add("category")
        if self.states:
            columns.add("state")
        return columns | {key for key in NUMERIC_FIELDS if f"{key}_value" in self.values}
