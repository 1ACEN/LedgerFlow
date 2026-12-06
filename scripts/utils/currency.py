"""
LedgerFlow: Currency Minor Units, Validation, and Dated FX Resolution

Provides ISO-4217 currency validation, exact Decimal minor-unit conversions
(including 0-decimal currencies such as JPY/KRW and 3-decimal currencies such
as KWD/BHD), and dated FX rate lookup with source attribution.

Convention:
    fx_rate represents USD per 1 major unit of source currency.
    For example:
      - USD: 1.0     -> 10000 minor units (cents) * 1.0 / 100   = $100.00
      - EUR: 1.0870  -> 10000 minor units (cents) * 1.087 / 100 = $108.70
      - JPY: 0.0067  -> 10000 minor units (yen)   * 0.0067 / 1  = $67.00
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

ZERO_DECIMAL_CURRENCIES: frozenset[str] = frozenset(
    {
        "BIF",
        "CLP",
        "DJF",
        "GNF",
        "ISK",
        "JPY",
        "KMF",
        "KRW",
        "PYG",
        "RWF",
        "UGX",
        "VND",
        "VUV",
        "XAF",
        "XOF",
        "XPF",
    }
)

THREE_DECIMAL_CURRENCIES: frozenset[str] = frozenset(
    {"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"}
)

SUPPORTED_CURRENCIES: frozenset[str] = frozenset(
    {
        "USD",
        "EUR",
        "GBP",
        "CAD",
        "AUD",
        "JPY",
        "CHF",
        "CNY",
        "INR",
        "SGD",
        "KRW",
        "BHD",
        "KWD",
        "OMR",
    }
)

# Reference rates (USD per 1 major unit of source currency) used only to seed
# initial dated fx_rates rows in development/test initialization.
REFERENCE_SEED_RATES: dict[str, tuple[float, str]] = {
    "USD": (1.0, "base_usd"),
    "EUR": (1.0870, "ecb_reference"),
    "GBP": (1.2658, "boe_reference"),
    "CAD": (0.7300, "boc_reference"),
    "AUD": (0.6500, "rba_reference"),
    "JPY": (0.0067, "boj_reference"),
    "CHF": (1.1300, "snb_reference"),
    "CNY": (0.1380, "pboc_reference"),
    "INR": (0.0119, "rbi_reference"),
    "SGD": (0.7450, "mas_reference"),
    "KRW": (0.00072, "bok_reference"),
    "BHD": (2.6525, "cbb_reference"),
    "KWD": (3.2500, "cbk_reference"),
    "OMR": (2.5974, "cbo_reference"),
}


def validate_currency(currency: str) -> str:
    """Normalize and validate an ISO-4217 currency code against supported currencies."""
    code = (currency or "").strip().upper()
    if len(code) != 3 or code not in SUPPORTED_CURRENCIES:
        raise ValueError(
            f"Unsupported currency '{currency}'. Supported: {', '.join(sorted(SUPPORTED_CURRENCIES))}"
        )
    return code


def get_minor_unit_exponent(currency: str) -> int:
    """Return minor-unit decimal places (0, 2, or 3) for a supported currency."""
    code = validate_currency(currency)
    if code in ZERO_DECIMAL_CURRENCIES:
        return 0
    if code in THREE_DECIMAL_CURRENCIES:
        return 3
    return 2


def get_minor_unit_divisor(currency: str) -> int:
    """Return integer divisor (1, 100, or 1000) to convert minor units to major units."""
    return 10 ** get_minor_unit_exponent(currency)


def to_minor_units(amount_major: float | int | str | Decimal, currency: str) -> int:
    """Convert a major-unit monetary value to integer minor units using HALF_UP rounding."""
    code = validate_currency(currency)
    exp = get_minor_unit_exponent(code)
    dec = Decimal(str(amount_major))
    scale = Decimal(10) ** exp
    return int((dec * scale).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def from_minor_units(amount_minor: int, currency: str) -> Decimal:
    """Convert integer minor units to exact major-unit Decimal."""
    code = validate_currency(currency)
    exp = get_minor_unit_exponent(code)
    scale = Decimal(10) ** exp
    return (Decimal(int(amount_minor)) / scale).quantize(
        Decimal(1) / scale if exp > 0 else Decimal("1"),
        rounding=ROUND_HALF_UP,
    )


def minor_to_usd(
    amount_minor: int,
    currency: str,
    fx_rate: float | Decimal,
    *,
    precision: str = "0.01",
) -> Decimal:
    """Convert minor units in source currency to USD using explicit fx_rate."""
    major = from_minor_units(amount_minor, currency)
    usd = major * Decimal(str(fx_rate))
    return usd.quantize(Decimal(precision), rounding=ROUND_HALF_UP)


def resolve_fx_rate(
    conn: Any,
    currency: str,
    as_of: date | datetime | None = None,
) -> tuple[float, str, date]:
    """
    Look up the latest dated FX rate (USD per 1 unit of currency) on or before `as_of`.

    Never assigns a universal conversion rate of 1.0 for non-USD currencies; raises
    ValueError if no dated rate is available.
    """
    code = validate_currency(currency)
    if isinstance(as_of, datetime):
        as_of_date = as_of.date()
    elif isinstance(as_of, date):
        as_of_date = as_of
    else:
        as_of_date = datetime.now(UTC).date()

    if code == "USD":
        return 1.0, "base_usd", as_of_date

    row = conn.execute(
        """
        SELECT rate, source, rate_date
        FROM fx_rates
        WHERE currency = %s
          AND quote_currency = 'USD'
          AND rate_date <= %s
        ORDER BY rate_date DESC, created_at DESC
        LIMIT 1
        """,
        [code, as_of_date],
    ).fetchone()

    if not row:
        raise ValueError(
            f"No dated USD FX rate found for currency '{code}' on or before {as_of_date}"
        )

    return float(row[0]), str(row[1]), row[2]
