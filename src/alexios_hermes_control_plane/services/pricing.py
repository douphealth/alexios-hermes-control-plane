"""Model cost accounting from operator-supplied prices only.

MODEL_PRICING_JSON maps a model id to USD per million tokens:
  {"gpt-x": {"input_per_mtok": 1.25, "output_per_mtok": 10.0, "cached_input_per_mtok": 0.125}}
cached_input_per_mtok is optional and prices the input tokens the provider reports as served from
its prompt cache; without it they cost the full input price, so spend is never under-counted.
A model without a configured price, or a call without token counts, has an unknown (NULL) cost:
no default or guessed price is ever applied.
"""

import json
from decimal import Decimal, InvalidOperation
from typing import NamedTuple

_MTOK = Decimal(1_000_000)


class Price(NamedTuple):
    input: Decimal
    output: Decimal
    cached_input: Decimal


def parse_pricing(raw: str | None) -> dict[str, Price]:
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("MODEL_PRICING_JSON must be an object keyed by model id")
    out: dict[str, Price] = {}
    for model, entry in data.items():
        if not isinstance(entry, dict):
            raise ValueError(f"MODEL_PRICING_JSON[{model!r}] must be an object")
        try:
            input_price = Decimal(str(entry["input_per_mtok"]))
            output_price = Decimal(str(entry["output_per_mtok"]))
            cached = entry.get("cached_input_per_mtok")
            cached_price = input_price if cached is None else Decimal(str(cached))
        except (KeyError, InvalidOperation) as exc:
            raise ValueError(
                f"MODEL_PRICING_JSON[{model!r}] needs numeric input_per_mtok and output_per_mtok"
                " (and a numeric cached_input_per_mtok if given)"
            ) from exc
        if (
            not all(p.is_finite() for p in (input_price, output_price, cached_price))
            or min(input_price, output_price, cached_price) < 0
        ):
            raise ValueError(f"MODEL_PRICING_JSON[{model!r}] prices must be >= 0")
        out[str(model)] = Price(input_price, output_price, cached_price)
    return out


def usd(
    input_tokens: int, output_tokens: int, price: Price, cached_input_tokens: int | None = None
) -> Decimal:
    """Cost of one call. Cached input tokens are part of input_tokens (as providers report them)
    and are clamped to it; unknown cached tokens are charged at the full input price."""
    cached = min(max(cached_input_tokens or 0, 0), max(input_tokens, 0))
    total = (
        Decimal(input_tokens - cached) * price.input
        + Decimal(cached) * price.cached_input
        + Decimal(output_tokens) * price.output
    ) / _MTOK
    return total.quantize(Decimal("0.000001"))


def cost_usd(
    model: str,
    input_tokens: object,
    output_tokens: object,
    pricing: dict[str, Price],
    cached_input_tokens: object = None,
) -> Decimal | None:
    price = pricing.get(model)
    if price is None or not isinstance(input_tokens, int) or not isinstance(output_tokens, int):
        return None
    cached = cached_input_tokens if isinstance(cached_input_tokens, int) else None
    return usd(input_tokens, output_tokens, price, cached)
