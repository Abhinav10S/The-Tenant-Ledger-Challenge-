from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


@dataclass(frozen=True)
class CurrencySpec:
    code: str
    minor_units: int
    large_threshold_minor: int


SUPPORTED_CURRENCIES: dict[str, CurrencySpec] = {
    "USD": CurrencySpec("USD", 2, 100_000_00),
    "EUR": CurrencySpec("EUR", 2, 100_000_00),
    "GBP": CurrencySpec("GBP", 2, 100_000_00),
    "CAD": CurrencySpec("CAD", 2, 100_000_00),
    "AUD": CurrencySpec("AUD", 2, 100_000_00),
    "CHF": CurrencySpec("CHF", 2, 100_000_00),
    "SGD": CurrencySpec("SGD", 2, 100_000_00),
    "JPY": CurrencySpec("JPY", 0, 15_000_000),
}


def get_currency_spec(currency: str) -> CurrencySpec:
    """Validate and return currency specification, raising ValueError if unsupported."""
    if not isinstance(currency, str):
        raise ValueError("Currency must be a string")
    code = currency.strip().upper()
    spec = SUPPORTED_CURRENCIES.get(code)
    if spec is None:
        raise ValueError(f"Unsupported currency: {currency!r}")
    return spec


def parse_amount_to_minor(raw_amount: str | int | Decimal, currency: str) -> int:
    """Convert a positive decimal/string/int amount to exact integer minor units.

    Rejects floats, NaN/Inf, zero/negative values, and sub-minor-unit precision
    so amounts are never silently rounded.
    """
    spec = get_currency_spec(currency)
    if isinstance(raw_amount, float) or isinstance(raw_amount, bool):
        raise ValueError("Amount must be a decimal string or integer, not float or bool")

    try:
        dec = Decimal(str(raw_amount).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid amount format: {raw_amount!r}") from exc

    if not dec.is_finite():
        raise ValueError("Amount must be finite")
    if dec <= 0:
        raise ValueError("Amount must be strictly positive")

    scale_factor = Decimal(10) ** spec.minor_units
    scaled = dec * scale_factor
    if scaled != scaled.to_integral_value():
        raise ValueError(
            f"Amount {raw_amount!r} exceeds {spec.minor_units} decimal places for {spec.code}"
        )

    return int(scaled)


def format_minor_to_decimal_str(amount_minor: int, currency: str) -> str:
    """Format signed integer minor units as a fixed-scale decimal string."""
    spec = get_currency_spec(currency)
    if spec.minor_units == 0:
        return str(amount_minor)
    divisor = Decimal(10) ** spec.minor_units
    value = (Decimal(amount_minor) / divisor).quantize(Decimal(10) ** -spec.minor_units)
    return f"{value:f}"
