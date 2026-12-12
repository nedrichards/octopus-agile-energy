def format_gbp(value, decimals=2):
    rounded_value = round(float(value), decimals)
    sign = "-" if rounded_value < 0 else ""
    return f"{sign}£{abs(rounded_value):.{decimals}f}"


def format_unit_price_gbp(value, decimals=None):
    """Keep hundredths of a penny for rates, with at least two pound decimals."""
    if decimals is not None:
        return f"{format_gbp(value, decimals)}/kWh"
    pounds, fraction = format_gbp(value, 4).split(".")
    return f"{pounds}.{fraction[:2]}{fraction[2:].rstrip('0')}/kWh"
