"""Shared Pydantic Decimal types and helpers for inventory and transaction quantities."""

from decimal import Decimal
from typing import Annotated, Optional, Union

from pydantic import PlainSerializer, WithJsonSchema


def serialize_quantity_json(value: Optional[Union[Decimal, int, float]]) -> Optional[Union[int, float]]:
    """Serialize a quantity value as a JSON number.

    Integral values (including ``Decimal('43.0000')``) emit ``int`` (``43``).
    Fractional values (such as ``Decimal('2.5000')``) emit normalized ``float`` (``2.5``).
    """
    if value is None:
        return None
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    normalized = dec.normalize()
    if normalized == normalized.to_integral_value():
        return int(normalized)
    return float(normalized)


def to_decimal_quantity(value: Optional[Union[Decimal, int, float, str]], default: str = "0") -> Decimal:
    """Safely convert numeric/string input to Decimal without intermediate float conversion."""
    if value is None:
        return Decimal(default)
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


QuantityDecimal = Annotated[
    Decimal,
    PlainSerializer(serialize_quantity_json, return_type=Union[int, float], when_used="json"),
    WithJsonSchema({"type": "number"}, mode="serialization"),
]

OptionalQuantityDecimal = Annotated[
    Optional[Decimal],
    PlainSerializer(serialize_quantity_json, return_type=Optional[Union[int, float]], when_used="json"),
    WithJsonSchema({"type": ["number", "null"]}, mode="serialization"),
]
