"""Reply models a client can choose for the WhatsApp outbound AI (AI Settings page).

Prices are AWS Bedrock on-demand (standard tier) list prices for Asia Pacific (Mumbai,
ap-south-1), from the AWS public price list (offers/v1.0/aws/AmazonBedrock, updated
2026-12-01), in USD per 1 million tokens.

Every model here was tested on 2026-12-04 through the agent's real flow on Bedrock in
ap-south-1: tool call -> tool result -> final reply ending with the <state> line, plus
Hindi and Tamil replies. Add a model only after the same check.
"""
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import get_settings

# Measured on a real conversation with GLM 5: 17,000 input and 724 output tokens over
# 5 AI replies (9 LLM calls, including tool calls and detail capture).
AVG_INPUT_TOKENS_PER_REPLY = 3400
AVG_OUTPUT_TOKENS_PER_REPLY = 145


@dataclass(frozen=True)
class LLMModel:
    id: str                       # Bedrock model id passed to Converse
    name: str
    provider: str
    input_per_1m: float           # USD per 1M input tokens
    output_per_1m: float          # USD per 1M output tokens
    badge: str                    # short label shown on the card
    summary: str
    good_for: Tuple[str, ...]
    watch_out: str
    speed: str
    # Tokens this model uses for the same turn, relative to GLM 5 (input, output);
    # measured in the 2026-12-04 test. Tokenizers and answer lengths differ.
    token_factor: Tuple[float, float] = (1.0, 1.0)
    # Extra Converse fields (additionalModelRequestFields) the model needs.
    request_fields: Dict[str, Any] = field(default_factory=dict)


LLM_MODELS: Tuple[LLMModel, ...] = (
    LLMModel(
        id="qwen.qwen3-235b-a22b-2507-v1:0",
        name="Qwen3 235B",
        provider="Alibaba Qwen",
        input_per_1m=0.26,
        output_per_1m=1.04,
        badge="Recommended",
        summary="Best balance of reply quality and cost for WhatsApp sales chats.",
        good_for=(
            "Accurate with prices, budgets and product facts",
            "Natural Hindi, Tamil and mixed-language replies",
            "Short, WhatsApp-style answers",
            "Reliable tool use (bookings, product and document search)",
        ),
        watch_out="No prompt caching on Bedrock.",
        speed="Fast · about 1–2 s",
        token_factor=(0.92, 0.98),
    ),
    LLMModel(
        id="openai.gpt-oss-120b-1:0",
        name="GPT-OSS 120B",
        provider="OpenAI (open-weight)",
        input_per_1m=0.18,
        output_per_1m=0.71,
        badge="Lowest cost",
        summary="Cheapest option that still handles the full sales flow well.",
        good_for=(
            "Lowest cost per reply",
            "Fastest replies in testing",
            "Follows instructions and uses tools reliably",
            "High-volume campaigns on a tight budget",
        ),
        watch_out="Thinks briefly before answering; that thinking is billed as output (kept on the low setting).",
        speed="Very fast · under 1 s",
        token_factor=(0.80, 0.63),
        request_fields={"reasoning_effort": "low"},
    ),
    LLMModel(
        id="minimax.minimax-m2.5",
        name="MiniMax M2.5",
        provider="MiniMax",
        input_per_1m=0.36,
        output_per_1m=1.44,
        badge="Detailed replies",
        summary="Warmer, more detailed answers at a low price.",
        good_for=(
            "Friendly, detailed explanations",
            "Handling objections with more context",
            "Good Hindi and Tamil",
        ),
        watch_out="Longer replies and slower; uses more output tokens than the others.",
        speed="Moderate · about 2–3 s",
        token_factor=(1.11, 1.62),
    ),
    LLMModel(
        id="deepseek.v3.2",
        name="DeepSeek V3.2",
        provider="DeepSeek",
        input_per_1m=0.74,
        output_per_1m=2.22,
        badge="Strong reasoning",
        summary="Stronger reasoning for complex, multi-step questions.",
        good_for=(
            "Complex product comparisons and calculations",
            "Multi-step questions in one message",
            "Good Hindi and Tamil",
        ),
        watch_out="Can be slow at busy times (one test reply took 20 s).",
        speed="Variable · 1–20 s",
        token_factor=(1.42, 0.84),
    ),
    LLMModel(
        id="zai.glm-5",
        name="GLM 5",
        provider="Z.ai",
        input_per_1m=1.20,
        output_per_1m=3.84,
        badge="Highest cost",
        summary="Capable general model; the most expensive of these options.",
        good_for=(
            "Strong general reasoning",
            "Reliable tool use",
        ),
        watch_out="About 4–5× the cost of Qwen3 235B. In testing it once said a price fitted a customer's budget when it did not.",
        speed="Fast · about 1–2 s",
    ),
)

_BY_ID: Dict[str, LLMModel] = {m.id: m for m in LLM_MODELS}


def default_model_id() -> str:
    """Model used when a client has not chosen one (BEDROCK_LLM_MODEL_ID)."""
    return getattr(get_settings(), "BEDROCK_LLM_MODEL_ID", None) or "zai.glm-5"


def get_model(model_id: Optional[str]) -> Optional[LLMModel]:
    return _BY_ID.get(model_id or "")


def is_selectable(model_id: str) -> bool:
    return model_id in _BY_ID


def resolve_model_id(model_id: Optional[str]) -> str:
    """The model to call: the client's choice if it is in the catalogue, else the default."""
    return model_id if model_id in _BY_ID else default_model_id()


def model_for_settings(agent_settings: Any) -> str:
    """Model for a tenant, from its OutboundAgentSettings (or None)."""
    return resolve_model_id(getattr(agent_settings, "llm_model_id", None) if agent_settings else None)


def request_fields(model_id: str) -> Dict[str, Any]:
    model = _BY_ID.get(model_id)
    return dict(model.request_fields) if model else {}


def estimated_cost_per_reply_usd(model: LLMModel) -> float:
    """Typical cost of one AI reply (all LLM calls behind it) at list price."""
    fin, fout = model.token_factor
    return (
        AVG_INPUT_TOKENS_PER_REPLY * fin * model.input_per_1m
        + AVG_OUTPUT_TOKENS_PER_REPLY * fout * model.output_per_1m
    ) / 1_000_000


def catalog_for_tenant(selected_model_id: Optional[str]) -> Dict[str, Any]:
    """What the AI Settings page shows: every model with prices in USD and INR."""
    from app.services.outbound.pricing import usd_inr_rate, usd_inr_rate_date, PRICE_SOURCE

    rate = usd_inr_rate()
    default_id = default_model_id()
    models: List[Dict[str, Any]] = []
    for m in LLM_MODELS:
        per_reply = estimated_cost_per_reply_usd(m)
        models.append({
            "id": m.id,
            "name": m.name,
            "provider": m.provider,
            "badge": m.badge,
            "summary": m.summary,
            "good_for": list(m.good_for),
            "watch_out": m.watch_out,
            "speed": m.speed,
            "is_default": m.id == default_id,
            "usd_per_1m": {"input": m.input_per_1m, "output": m.output_per_1m},
            "inr_per_1m": {"input": m.input_per_1m * rate, "output": m.output_per_1m * rate},
            "est_inr_per_100_replies": per_reply * 100 * rate,
        })
    return {
        "default_model_id": default_id,
        "selected_model_id": selected_model_id if selected_model_id in _BY_ID else None,
        "effective_model_id": resolve_model_id(selected_model_id),
        "models": models,
        "usd_inr_rate": rate,
        "usd_inr_rate_date": usd_inr_rate_date(),
        "price_source": PRICE_SOURCE,
        "estimate_basis": (
            f"Estimate per 100 AI replies assumes about {AVG_INPUT_TOKENS_PER_REPLY:,} input and "
            f"{AVG_OUTPUT_TOKENS_PER_REPLY} output tokens per reply (measured on a real conversation), "
            "adjusted for each model's token use. Your real cost depends on your prompt, knowledge base "
            "and how long chats run. WhatsApp (Meta) charges are separate."
        ),
    }
