"""Model cost accounting from operator-supplied prices only.

MODEL_PRICING_JSON maps a model id to USD per million tokens:
  {"gpt-x": {"input_per_mtok": 1.25, "output_per_mtok": 10.0}}
A model without a configured price, or a call without token counts, has an unknown (NULL) cost:
no default or guessed price is ever applied.
"""

import json
from decimal import Decimal, InvalidOperation

Price = tuple[Decimal, Decimal]
_MTOK = Decimal(1_000_000)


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
            prices = (
                Decimal(str(entry["input_per_mtok"])),
                Decimal(str(entry["output_per_mtok"])),
            )
        except (KeyError, InvalidOperation) as exc:
            raise ValueError(
                f"MODEL_PRICING_JSON[{model!r}] needs numeric input_per_mtok and output_per_mtok"
            ) from exc
        if min(prices) < 0:
            raise ValueError(f"MODEL_PRICING_JSON[{model!r}] prices must be >= 0")
        out[str(model)] = prices
    return out


def cost_usd(
    model: str, input_tokens: object, output_tokens: object, pricing: dict[str, Price]
) -> Decimal | None:
    price = pricing.get(model)
    if price is None or not isinstance(input_tokens, int) or not isinstance(output_tokens, int):
        return None
    total = (Decimal(input_tokens) * price[0] + Decimal(output_tokens) * price[1]) / _MTOK
    return total.quantize(Decimal("0.000001"))
