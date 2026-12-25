from decimal import ROUND_HALF_UP, Decimal

_PAISE = Decimal("0.01")


def rupees(amount) -> str:
    """An amount as text for people to read, as the app writes money: the rupee sign, Indian digit grouping (the last
    three digits, then pairs: 1,12,000) and two decimals, e.g. "₹1,12,000.00". For the texts this service composes
    (notifications); JSON carries amounts as numbers. The retailer service has the same function."""
    value = Decimal(str(amount)).quantize(_PAISE, rounding=ROUND_HALF_UP)
    whole, fraction = f"{abs(value):.2f}".split(".")
    groups = [whole[-3:]]
    head = whole[:-3]
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return f"{'-' if value < 0 else ''}₹{','.join(groups)}.{fraction}"
