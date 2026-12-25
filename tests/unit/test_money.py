from decimal import Decimal

import pytest

from supplier_service.common.money import rupees


@pytest.mark.parametrize(
    ("amount", "text"),
    [
        (Decimal("0"), "₹0.00"),
        (Decimal("5.5"), "₹5.50"),
        (Decimal("999"), "₹999.00"),
        (Decimal("1000"), "₹1,000.00"),
        (Decimal("11800"), "₹11,800.00"),
        (Decimal("112000"), "₹1,12,000.00"),
        (Decimal("1234567.89"), "₹12,34,567.89"),
        (Decimal("99999999.99"), "₹9,99,99,999.99"),
        (Decimal("0.005"), "₹0.01"),  # to the paisa, half up
        (12000.0, "₹12,000.00"),
        (Decimal("-2500.5"), "-₹2,500.50"),
    ],
)
def test_rupees_are_written_with_indian_grouping_and_two_decimals(amount, text):
    assert rupees(amount) == text
