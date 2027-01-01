"""Numeric coercion for labelled one-dimensional data."""

from typing import Literal

import pandas as pd


def numeric_series(values: object, *, errors: Literal["raise", "coerce"] = "coerce") -> pd.Series:
    """Keep the source index and coerce unparseable entries to missing values."""
    if not isinstance(values, pd.Series):
        raise TypeError("Expected a pandas Series")
    result = pd.to_numeric(values, errors=errors)
    if not isinstance(result, pd.Series):
        raise TypeError("Numeric conversion lost the series index")
    return result


def normalized_dates(values: object) -> pd.DatetimeIndex:
    """Normalize timestamps through the Series accessor, retaining timezone and index name."""
    index = pd.DatetimeIndex(values)
    return pd.DatetimeIndex(index.to_series().dt.normalize(), name=index.name)
