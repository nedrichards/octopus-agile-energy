"""Round money only at the point of display, in the unit being shown."""
from decimal import ROUND_HALF_UP, Decimal

_HUNDREDTH = Decimal("0.01")


def _rounded(value, decimals=2):
    unit = _HUNDREDTH if decimals == 2 else Decimal(1).scaleb(-decimals)
    amount = Decimal(str(value)).quantize(unit, rounding=ROUND_HALF_UP)
    return amount.copy_abs() if not amount else amount


def format_gbp(value, decimals=2):
    amount = _rounded(value, decimals)
    sign = "-" if amount < 0 else ""
    return f"{sign}£{abs(amount):f}"


def format_unit_price_gbp(value, decimals=2):
    return f"{format_gbp(value, decimals)}/kWh"


def format_pence(value):
    return f"{_rounded(value):.2f}p"


def format_unit_price_pence(value):
    return f"{format_pence(value)}/kWh"


def price_difference_pence(price_gbp, reference_gbp):
    # Subtract before rounding so sub-penny savings survive the pound display.
    return _rounded((Decimal(str(price_gbp)) - Decimal(str(reference_gbp))) * 100)
