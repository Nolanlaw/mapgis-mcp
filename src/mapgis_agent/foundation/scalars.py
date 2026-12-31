"""Scalar normalization without importing a dataframe implementation."""
import math
from typing import Any


def scalar(value: Any) -> Any:
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def safe_scalar(value: Any) -> Any:
    if value is None:
        return None
    # pandas.NA cannot be truth-tested. NaT, Decimal NaN and NumPy NaT
    # compare unequal to themselves before item()/isoformat() conversion.
    cls = type(value)
    if cls.__name__ in {"NAType", "NaTType"} and cls.__module__.startswith("pandas."):
        return None
    try:
        if value != value:
            return None
    except (ValueError, TypeError, ArithmeticError):
        pass
    return scalar(value)
