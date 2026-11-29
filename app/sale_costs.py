import json
from dataclasses import dataclass
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal

from app.price_feed import retail_price


SCHEMES = {"fbs": "FBS", "fbo": "FBO", "rfbs": "realFBS"}
PAYOUT_COMPARE = "compare"
FEE_FIELDS = (
    "acquiring",
    *(f"sales_percent_{scheme}" for scheme in SCHEMES),
    *(f"{scheme}_{field}" for scheme in ("fbo", "fbs") for field in (
        "direct_flow_trans_min_amount", "direct_flow_trans_max_amount", "deliv_to_customer_amount", "return_flow_amount",
    )),
    "fbs_first_mile_min_amount", "fbs_first_mile_max_amount",
)


@dataclass(frozen=True)
class CostLine:
    label: str
    low: str | None
    high: str | None
    rate: str | None = None
    forecast_field: str | None = None


@dataclass(frozen=True)
class SchemeCosts:
    name: str
    lines: list[CostLine]
    total_low: str
    total_high: str
    partial: bool
    return_cost: str | None
    payout_low: str | None
    payout_high: str | None
    forecast: dict[str, str | None]


def current_sale_snapshot(raw: str | None, price: str | None, currency: str | None) -> dict | None:
    if not raw or not price:
        return None
    snapshot = json.loads(raw)
    if snapshot["currency"] == currency and Decimal(snapshot["reference_price"]) == Decimal(price):
        return snapshot
    return None


def payout_rrp_range(scheme: SchemeCosts | None, rrp: str | None) -> tuple[str, str] | None:
    if not scheme or scheme.payout_low is None or scheme.payout_high is None or not rrp or Decimal(rrp) <= 0:
        return None
    # Keep displayed percentages and numeric filtering at the same precision.
    rates = [(Decimal(payout) * 100 / Decimal(rrp)).quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
             for payout in (scheme.payout_low, scheme.payout_high)]
    return format(rates[0], "f"), format(rates[1], "f")


def catalog_payout_rrp(
    raw: str | None, price: str | None, currency: str | None, old_price: str | None, markup: str | None,
    payout_scheme: str = "",
) -> float | None:
    if not old_price or markup is None:
        return None
    snapshot = current_sale_snapshot(raw, price, currency)
    if snapshot is None:
        return None
    primary, schemes = estimate_sale_costs(snapshot)
    scheme = select_payout_scheme(primary, schemes, payout_scheme)
    rates = payout_rrp_range(scheme, retail_price(old_price, markup))
    return float(rates[0]) if rates else None


def estimate_sale_costs(snapshot: dict) -> tuple[SchemeCosts | None, list[SchemeCosts]]:
    fees = snapshot["fees"]
    base = Decimal(snapshot["base_price"])
    estimates = {}

    for scheme, label in SCHEMES.items():
        rate = fees.get(f"sales_percent_{scheme}")
        if rate is None:
            continue
        commission = format((base * Decimal(rate) / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
        acquiring = fees.get("acquiring")
        lines = [
            CostLine("Комиссия за продажу", commission, commission, rate, "commission"),
            CostLine("Эквайринг", acquiring, acquiring, forecast_field="acquiring"),
        ]
        if scheme != "rfbs":
            lines.append(CostLine("Прямая логистика", fees.get(f"{scheme}_direct_flow_trans_min_amount"),
                                  fees.get(f"{scheme}_direct_flow_trans_max_amount")))
            last_mile = fees.get(f"{scheme}_deliv_to_customer_amount")
            lines.append(CostLine("Доставка до места выдачи", last_mile, last_mile))
        if scheme == "fbs":
            lines.append(CostLine("Обработка отправления", fees.get("fbs_first_mile_min_amount"),
                                  fees.get("fbs_first_mile_max_amount")))

        fixed = [line for line in lines[2:] if line.low is not None and line.high is not None]
        fixed_low = sum((Decimal(line.low) for line in fixed), Decimal(0))
        fixed_high = sum((Decimal(line.high) for line in fixed), Decimal(0))
        variable = Decimal(commission) + Decimal(acquiring or "0")
        low, high = fixed_low + variable, fixed_high + variable
        partial = acquiring is None or len(fixed) != len(lines) - 2
        estimates[scheme] = SchemeCosts(
            label, lines, format(low, "f"), format(high, "f"), partial, fees.get(f"{scheme}_return_flow_amount"),
            None if partial else format(base - high, "f"), None if partial else format(base - low, "f"),
            {"rate": rate, "acquiring": acquiring, "fixed_low": format(fixed_low, "f"), "fixed_high": format(fixed_high, "f")},
        )

    order = [scheme for scheme in dict.fromkeys([*snapshot["stock_schemes"], "fbs", "fbo", "rfbs"])
             if scheme in estimates]
    ordered = [estimates[scheme] for scheme in order]
    return (ordered[0] if ordered else None), ordered


def select_payout_scheme(
    primary: SchemeCosts | None, schemes: list[SchemeCosts], choice: str,
) -> SchemeCosts | None:
    if choice in {"", PAYOUT_COMPARE}:
        return primary
    return next((scheme for scheme in schemes if scheme.name == SCHEMES.get(choice)), None)
