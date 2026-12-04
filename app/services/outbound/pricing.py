"""Token pricing and cost conversion for the WhatsApp outbound AI.

Reply-model prices come from the model catalogue (llm_models.py): AWS Bedrock on-demand
(standard tier) list prices for Asia Pacific (Mumbai, ap-south-1). Embeddings:
- Titan Text Embeddings V2:   $0.000024 per 1K input tokens

None of the catalogue models offers prompt caching on Bedrock, so cache tokens are
tracked but priced at the input rate.

The OUTBOUND_LLM_*_PRICE_PER_1K environment variables override the price of the
default model (BEDROCK_LLM_MODEL_ID) only, so a price can be corrected without a code
change; the exchange rate can be overridden the same way.
"""
import os
from typing import Dict

# USD per 1,000 tokens
EMBEDDING_PRICES: Dict[str, float] = {
    "amazon.titan-embed-text-v2:0": 0.000024,
}

# ECB reference rate for 2026-11-25 (1 USD = 92.24 INR)
DEFAULT_USD_INR_RATE = 92.24
DEFAULT_USD_INR_RATE_DATE = "2026-11-25"
PRICE_SOURCE = "AWS Bedrock on-demand list price, ap-south-1 (Mumbai)"


def _env_float(name: str, default: float) -> float:
    try:
        value = os.environ.get(name)
        return float(value) if value not in (None, "") else default
    except ValueError:
        return default


def usd_inr_rate() -> float:
    return _env_float("OUTBOUND_USD_INR_RATE", DEFAULT_USD_INR_RATE)


def usd_inr_rate_date() -> str:
    return os.environ.get("OUTBOUND_USD_INR_RATE_DATE") or DEFAULT_USD_INR_RATE_DATE


def llm_prices(model_id: str) -> Dict[str, float]:
    """USD per 1K tokens for a reply model (env overrides apply to the default model only)."""
    from app.services.outbound.llm_models import get_model, default_model_id

    model = get_model(model_id) or get_model(default_model_id()) or get_model("zai.glm-5")
    input_price = model.input_per_1m / 1000.0
    output_price = model.output_per_1m / 1000.0
    cache_read = cache_write = input_price
    if model.id == default_model_id():
        input_price = _env_float("OUTBOUND_LLM_INPUT_PRICE_PER_1K", input_price)
        output_price = _env_float("OUTBOUND_LLM_OUTPUT_PRICE_PER_1K", output_price)
        cache_read = _env_float("OUTBOUND_LLM_CACHE_READ_PRICE_PER_1K", input_price)
        cache_write = _env_float("OUTBOUND_LLM_CACHE_WRITE_PRICE_PER_1K", input_price)
    return {"input": input_price, "output": output_price, "cache_read": cache_read, "cache_write": cache_write}


def embedding_price(model_id: str) -> float:
    base = EMBEDDING_PRICES.get(model_id, EMBEDDING_PRICES["amazon.titan-embed-text-v2:0"])
    return _env_float("OUTBOUND_EMBEDDING_PRICE_PER_1K", base)


def llm_cost_usd(model_id: str, input_tokens: int, output_tokens: int,
                 cache_read_tokens: int = 0, cache_write_tokens: int = 0) -> float:
    """Cost of one LLM call. Bedrock reports cache tokens separately from inputTokens."""
    p = llm_prices(model_id)
    return (
        input_tokens / 1000.0 * p["input"]
        + output_tokens / 1000.0 * p["output"]
        + cache_read_tokens / 1000.0 * p["cache_read"]
        + cache_write_tokens / 1000.0 * p["cache_write"]
    )


def embedding_cost_usd(model_id: str, tokens: int) -> float:
    return tokens / 1000.0 * embedding_price(model_id)


def to_inr(usd: float) -> float:
    return usd * usd_inr_rate()


def pricing_info(llm_model_id: str, embedding_model_id: str) -> Dict[str, object]:
    """Pricing details shown on the analytics page so every number can be traced."""
    from app.services.outbound.llm_models import get_model

    p = llm_prices(llm_model_id)
    rate = usd_inr_rate()
    model = get_model(llm_model_id)
    model_name = model.name if model else llm_model_id
    return {
        "llm_model": llm_model_id,
        "embedding_model": embedding_model_id,
        "usd_per_1k": {
            "input": p["input"],
            "output": p["output"],
            "cache_read": p["cache_read"],
            "cache_write": p["cache_write"],
            "embedding": embedding_price(embedding_model_id),
        },
        "inr_per_1k": {
            "input": p["input"] * rate,
            "output": p["output"] * rate,
            "cache_read": p["cache_read"] * rate,
            "cache_write": p["cache_write"] * rate,
            "embedding": embedding_price(embedding_model_id) * rate,
        },
        "usd_inr_rate": rate,
        "usd_inr_rate_date": usd_inr_rate_date(),
        "source": PRICE_SOURCE,
        "llm_model_name": model_name,
        "prompt_caching_supported": False,
        "note": (
            f"{model_name} on Bedrock has no prompt caching, so cached tokens stay 0. "
            "Each AI call is priced at the model in use when it ran, so costs stay correct after "
            "switching models. WhatsApp (Meta) conversation charges are billed by Meta and are not included."
        ),
    }
