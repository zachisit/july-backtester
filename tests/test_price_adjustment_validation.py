# tests/test_price_adjustment_validation.py
"""
#303: a misspelled price_adjustment must fail loudly, not silently switch the
Polygon request to as-traded prices.
"""
import pytest

from helpers.config_validator import validate_price_adjustment
from services import polygon_service as ps


@pytest.mark.parametrize("value", ["total_return", "none"])
def test_known_values_pass(value):
    assert validate_price_adjustment({"price_adjustment": value}) == []


def test_missing_key_passes():
    assert validate_price_adjustment({}) == []


@pytest.mark.parametrize("value", ["Total_Return", "total-return", "adjusted", ""])
def test_typo_is_an_error_naming_the_accepted_values(value):
    errors = validate_price_adjustment({"price_adjustment": value})
    assert len(errors) == 1
    assert "'total_return'" in errors[0] and "'none'" in errors[0]


def test_polygon_adjusted_flag_for_known_values():
    assert ps._wants_adjusted({"price_adjustment": "total_return"}, is_index=False) is True
    assert ps._wants_adjusted({"price_adjustment": "none"}, is_index=False) is False
    assert ps._wants_adjusted({"price_adjustment": "total_return"}, is_index=True) is False
    assert ps._wants_adjusted({}, is_index=False) is False


def test_polygon_refuses_an_unknown_value_instead_of_as_traded():
    with pytest.raises(ValueError, match="price_adjustment"):
        ps._wants_adjusted({"price_adjustment": "Total_Return"}, is_index=False)
