"""Chat and conversation routes - State Machine Architecture."""

import re
import uuid
from typing import List, Optional, Dict

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi import Request

from app.models.conversation import (
    ChatRequest,
    ChatResponse,
    Conversation,
    Message,
    ConversationState,
)
from app.models.user import UserResponse
from app.models.tenant import Plan
from app.services import conversation_service, tenant_service
from app.services.ai.rag_service import rag_service
from app.services.ai.llm_service import llm_service
from app.services.chat import s3_international_state_machine
from app.services.chat.state_machine import state_machine
from app.services.chat.s2_state_machine import s2_state_machine
from app.services.chat.s3_state_machine import (
    LAST_TRANSITION_KEY,
    extract_indian_phone,
    s3_state_machine,
)
from app.services.chat.s3_international_state_machine import (
    s3_international_state_machine,
)
from app.services.chat.s3_max_state_machine import s3_max_state_machine
from app.services.chat.s3_mapping_state_machine import s3_mapping_state_machine
from app.services.chat.product_intent import (
    attach_chat_products,
    build_product_cards,
    get_product_noted_message,
    get_product_selected_message,
    get_products_intro,
    has_product_intent,
    product_lead_metadata,
    record_product_selection,
    resolve_product_click,
)
from app.utils.dependencies import get_current_user, validate_tenant_access
from app.utils.localization import get_message, get_language_name
from app.core.logging_config import get_logger

router = APIRouter(prefix="/api/chat", tags=["Chat"])
logger = get_logger(__name__)

# Internal/system turns never get product cards: the paused notice and the
# button-driven terminal actions ("Yes, schedule a call" / "Maybe later" / chat ended).
_NO_PRODUCT_CARD_ACTIONS = {"paused", "schedule_call", "disqualify_lead", "ended"}


def _attach_chat_products(
    response: ChatResponse, config, query: str, action: Optional[str] = None
) -> ChatResponse:
    """Attach the tenant's chat product cards when the visitor asks about products.

    Applied to every ChatResponse the chat endpoint returns. Failure-safe: on any
    error the response is returned unchanged.
    """
    try:
        if action in _NO_PRODUCT_CARD_ACTIONS:
            return response
        # Chat products are an S3-plan feature only
        plan = getattr(getattr(config, "plan", None), "value", getattr(config, "plan", None))
        if plan != "S3":
            return response
        return attach_chat_products(
            response,
            getattr(config, "chat_products", None),
            query,
            getattr(config, "language", None),
        )
    except Exception as e:
        logger.warning(f"Chat products skipped: {e}")
        return response


# Before the visitor's contact details are in (S3 asks for name + phone first)
_CONTACT_STATES = {ConversationState.GREETING.value, ConversationState.AWAITING_CONTACT.value}


def _attach_products_after_contact(
    response: ChatResponse, config, previous_state: Optional[str], action: Optional[str], data: Optional[dict]
) -> ChatResponse:
    """S3 only: show every chat product card right after the visitor shares their contact details.

    On the turn the S3 flow leaves contact collection (greeting/contact) for the qualification
    questions with a phone on file, the reply (the first question) carries the cards and the
    products intro, composed like a product-intent reply (conversational transition first).
    Not when the chat ends on this turn (no questions: the reply is the summary and the cards
    would be dead), not twice when the message itself asked for products, and only once per
    conversation — a later phone change never re-shows them.
    Failure-safe: on any error the response is returned unchanged.
    """
    try:
        plan = getattr(getattr(config, "plan", None), "value", getattr(config, "plan", None))
        if plan != "S3" or response.products:
            return response
        if previous_state not in _CONTACT_STATES:
            return response
        if action != "ask_question" or response.current_state != "s3_qualifying":
            return response
        if not (data or {}).get("phone"):
            return response
        response = attach_chat_products(
            response,
            getattr(config, "chat_products", None),
            "",
            getattr(config, "language", None),
            force=True,
        )
        if response.products:
            logger.info(f"Chat products shown after contact capture for conversation {response.conversation_id}")
        return response
    except Exception as e:
        logger.warning(f"Chat products after contact skipped: {e}")
        return response


# States where the bot is waiting for an answer; a product request there is not an answer.
# S3's qualifying state ("s3_qualifying") is deliberately NOT here: its answers often contain
# product words ("Custom builds", "Ready-built models", "suggest one"), and intercepting them
# would repeat the same question forever. Card clicks are handled separately (_product_click_reply).
_PRODUCT_INTERRUPT_STATES = {"contact", "qualifying"}
_QUALIFYING_STATES = {"qualifying", "s3_qualifying"}
# The chat is over: a product click there is only acknowledged
_PRODUCT_CLICK_DONE_STATES = {ConversationState.COMPLETED.value, ConversationState.ENDED.value}


def _strip_leading(text: str, prefix: str) -> Optional[str]:
    """`text` without `prefix` at its start (runs of whitespace may differ), or None if it doesn't start with it."""
    words = prefix.split() if isinstance(prefix, str) else []
    if not words:
        return None
    match = re.match(r"\s+".join(re.escape(word) for word in words), text)
    return text[match.end():].strip() if match else None


def _pending_prompt(conversation, config) -> str:
    """The question the bot is waiting on: the latest assistant message (the user's message is
    already saved), minus the products intro / product acknowledgement that earlier product
    interruptions put in front of it, so those don't stack up, and minus the S3 conversational
    transition it starts with (_remember_transition): the chat client hid it the first time."""
    history = conversation_service.get_context_history(
        conversation.conversation_id, max_messages=6, truncate_length=2000
    )
    pending = next(
        (m.get("content") or "" for m in reversed(history) if m.get("role") == "assistant"), ""
    ).strip()
    language = getattr(config, "language", None)
    prefixes = [get_products_intro(language)] + [
        get_product_selected_message(language, card.title)
        for card in build_product_cards(getattr(config, "chat_products", None))
    ]
    prefixes.append((conversation.extracted_lead_data or {}).get(LAST_TRANSITION_KEY))
    stripped = True
    while stripped and pending:
        stripped = False
        for prefix in prefixes:
            rest = _strip_leading(pending, prefix)
            if rest is not None:
                pending = rest
                stripped = True
    return pending


def _remember_transition(data: dict, answer: Optional[str], transition: Optional[str]) -> None:
    """S3: note in the conversation's data (in place) the conversational transition this reply starts
    with, or clear it. The transition stays in the saved message (the S3 LLM reads the transcript);
    _pending_prompt leaves it out when the question is repeated after a product tap."""
    transition = (transition or "").strip()
    if transition and (answer or "").startswith(transition):
        data[LAST_TRANSITION_KEY] = transition
    else:
        data.pop(LAST_TRANSITION_KEY, None)


def _pending_quick_replies(conversation, config) -> List[str]:
    """Quick replies of the qualification question the bot is waiting on (none outside qualifying)."""
    questions = config.qualification_questions or []
    step = conversation.current_step_index
    if conversation.current_state in _QUALIFYING_STATES and 0 <= step < len(questions):
        return [qr.text for qr in (questions[step].quick_replies or [])]
    return []


def _product_request_reply(conversation, config, query: str, total_steps: int) -> Optional[ChatResponse]:
    """S3 only: the visitor asked for products while the bot was waiting for an answer.

    Reply with the product cards and repeat the pending question, WITHOUT running the state
    machine — otherwise the request ("show me products") would be recorded as the answer
    (e.g. as the budget). Returns None to fall through to the normal flow, also when the
    request comes with the visitor's phone during contact collection. Failure-safe.
    """
    try:
        plan = getattr(getattr(config, "plan", None), "value", getattr(config, "plan", None))
        products = getattr(config, "chat_products", None) or []
        if plan != "S3" or not products:
            return None
        if conversation.current_state not in _PRODUCT_INTERRUPT_STATES:
            return None
        if not has_product_intent(query, products):
            return None
        # "Ravi, 9876543210, show me your products": the state machine must take the contact
        # details (same phone rule as its contact handler); its reply still gets the cards once
        # (_attach_chat_products; _attach_products_after_contact skips a reply that has them)
        if conversation.current_state in _CONTACT_STATES and extract_indian_phone(query):
            return None
        cards = build_product_cards(products)
        if not cards:
            return None

        intro = get_products_intro(getattr(config, "language", None))
        pending = _pending_prompt(conversation, config)
        answer = f"{intro}\n\n{pending}" if pending else intro

        quick_replies = _pending_quick_replies(conversation, config)
        step = conversation.current_step_index

        assistant_message = conversation_service.add_message(
            conversation.conversation_id, role="assistant", content=answer
        )
        logger.info(
            f"Chat products shown mid-flow for conversation {conversation.conversation_id} "
            f"(state={conversation.current_state}, step={step})"
        )
        return ChatResponse(
            answer=answer,
            conversation_id=conversation.conversation_id,
            message_id=assistant_message.message_id,
            current_state=conversation.current_state,
            current_step_index=step,
            total_steps=total_steps,
            quick_replies=quick_replies,
            products=cards,
        )
    except Exception as e:
        logger.warning(f"Chat products mid-flow reply skipped: {e}")
        return None


def _merge_products_into_lead(conversation_id: str, data: dict) -> None:
    """Merge selected_product / products_of_interest into the existing lead's metadata (other keys kept)."""
    try:
        from app.services import lead_service

        lead = lead_service.get_conversation_lead(conversation_id)
        if not lead:
            return
        metadata = dict(lead.metadata or {})
        metadata.update(product_lead_metadata(data))
        lead_service.update_lead_details(lead.lead_id, {"metadata": metadata})
        logger.info(f"Lead {lead.lead_id} updated with the chat product chosen")
    except Exception as e:
        logger.warning(f"Chat product not saved on lead for conversation {conversation_id}: {e}")


def _fallback_prompt(conversation, config) -> str:
    """What to ask when there is no earlier bot message to repeat (e.g. the click is the first message)."""
    questions = config.qualification_questions or []
    step = conversation.current_step_index
    if conversation.current_state in _QUALIFYING_STATES and 0 <= step < len(questions):
        return questions[step].instruction or ""
    if conversation.current_state in {ConversationState.GREETING.value, ConversationState.AWAITING_CONTACT.value}:
        return get_message(getattr(config, "language", None) or "en", "ask_contact")
    return ""


def _product_click_reply(conversation, config, request: ChatRequest, total_steps: int) -> Optional[ChatResponse]:
    """S3 only: the visitor tapped "I'm interested" on a chat product card.

    The tap is not an answer to the pending question, so the state machine does NOT run (it would
    record "I'm interested in X" as e.g. the budget, or close a soft-disqualified chat on it). The
    product is remembered on the conversation (_selected_product: last click wins;
    _products_of_interest: every product clicked) and merged into the lead's metadata if a lead
    exists. The reply acknowledges the choice and repeats the pending question (contact ask,
    qualification question with its quick replies, soft-disqualify prompt); once the chat is over
    it only acknowledges. An unknown product id (e.g. a deleted product) saves nothing and just
    repeats the pending question. No product cards on this reply. Returns None to fall through to
    the normal flow (not a product click, not S3). Once the message IS a click it never falls
    through, even if saving fails: the state machine would record the tap as the pending answer.
    """
    try:
        plan = getattr(getattr(config, "plan", None), "value", getattr(config, "plan", None))
        if plan != "S3":
            return None
        is_click, product = resolve_product_click(
            getattr(config, "chat_products", None), request.query, request.selected_product_id
        )
    except Exception as e:
        logger.warning(f"Chat product click check skipped: {e}")
        return None
    if not is_click:
        return None

    language = getattr(config, "language", None)
    state = conversation.current_state
    ack = ""
    try:
        if product is not None:
            data = record_product_selection(dict(conversation.extracted_lead_data or {}), product)
            conversation_service.update_extracted_data(conversation.conversation_id, data)
            conversation.extracted_lead_data = data
            if conversation.lead_captured:
                _merge_products_into_lead(conversation.conversation_id, data)
            ack = get_product_selected_message(language, product.title)
        else:
            logger.info(
                f"Chat product click with unknown product id for conversation {conversation.conversation_id}"
            )

        quick_replies: List[str] = []
        if state in _PRODUCT_CLICK_DONE_STATES:
            answer = f"{ack} {get_product_noted_message(language)}".strip()
        else:
            pending = _pending_prompt(conversation, config) or _fallback_prompt(conversation, config)
            answer = "\n\n".join(part for part in (ack, pending) if part)
            quick_replies = _pending_quick_replies(conversation, config)
        answer = answer or get_product_noted_message(language)

        assistant_message = conversation_service.add_message(
            conversation.conversation_id, role="assistant", content=answer
        )
        logger.info(
            f"Chat product click for conversation {conversation.conversation_id} "
            f"(state={state}, product={product.product_id if product else None})"
        )
        return ChatResponse(
            answer=answer,
            conversation_id=conversation.conversation_id,
            message_id=assistant_message.message_id,
            current_state=state,
            current_step_index=conversation.current_step_index,
            total_steps=total_steps,
            quick_replies=quick_replies,
        )
    except Exception as e:
        # Still a click: answer without the state machine rather than record the tap as an answer
        logger.error(f"Chat product click reply failed for conversation {conversation.conversation_id}: {e}")
        return ChatResponse(
            answer=ack or get_product_noted_message(language),
            conversation_id=conversation.conversation_id,
            message_id=f"unsaved-{uuid.uuid4().hex}",
            current_state=state,
            current_step_index=conversation.current_step_index,
            total_steps=total_steps,
        )


@router.post("", response_model=ChatResponse)
async def chat(
    request: ChatRequest, api_key: Optional[str] = Header(None, alias="X-API-Key")
):
    """
    Chat with the bot using State Machine Architecture.

    Key Principles:
    - Backend controls flow via state machine
    - LLM only generates natural language responses
    - Phone number is STRICTLY MANDATORY
    - Summary is created by backend, not LLM
    """
    try:
        # Validate authentication
        if api_key:
            tenant_id_from_key = tenant_service.validate_api_key(api_key)
            if not tenant_id_from_key:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key"
                )
            request.tenant_id = tenant_id_from_key

        # Get or create conversation
        if request.conversation_id:
            conversation = conversation_service.get_conversation(
                request.conversation_id
            )
            if not conversation:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Conversation not found",
                )
        else:
            conversation = conversation_service.create_conversation(
                request.tenant_id, request.user_identifier
            )

        # Add user message
        conversation_service.add_message(
            conversation.conversation_id, role="user", content=request.query
        )

        # Fetch Tenant Config
        tenant = tenant_service.get_tenant(request.tenant_id)
        if not tenant:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Tenant not found",
            )

        config = tenant.config
        questions = config.qualification_questions or []
        total_steps = len(questions)

        # Check Tenant Status
        from app.models.tenant import TenantStatus

        if tenant.status == TenantStatus.INACTIVE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This service is currently inactive.",
            )

        if tenant.status == TenantStatus.PAUSED:
            # Return maintenance/paused response
            # Construct standard ChatResponse (flat structure, not nested Message)
            import uuid

            chat_response = ChatResponse(
                conversation_id=conversation.conversation_id,
                message_id=str(uuid.uuid4()),
                answer="Our automated assistant is temporarily paused. Please contact support or try again later.",
                current_state="paused",
                sources=[],
                suggested_actions=[],
            )
            return _attach_chat_products(chat_response, config, request.query, "paused")

        # S3 "I'm interested" tap on a product card: remember the product, acknowledge it and
        # repeat the pending question; the state machine must not take the tap as an answer.
        # Checked first: a title such as "Product X" would otherwise look like a product request.
        click_reply = _product_click_reply(conversation, config, request, total_steps)
        if click_reply is not None:
            return click_reply

        # S3 chat products asked for mid-qualification: show the cards and repeat the
        # pending question instead of letting the state machine record the request as an answer
        product_reply = _product_request_reply(conversation, config, request.query, total_steps)
        if product_reply is not None:
            return product_reply

        # ============================================================
        # STATE MACHINE PROCESSING - Route based on tenant plan
        # ============================================================

        # Select state machine based on plan (S1 vs S2)
        if config.plan == Plan.S2:
            logger.info(f"Using S2 state machine for tenant plan: {config.plan}")

            # Fetch history for context awareness (S2 only)
            history = conversation_service.get_context_history(
                conversation.conversation_id, max_messages=10
            )

            state_result = s2_state_machine.process_message(
                conversation=conversation,
                user_message=request.query,
                tenant_config=config,
                history=history,
            )
        elif config.plan == Plan.S3:
            logger.info(f"Using S3 state machine for tenant plan: {config.plan}")

            # Fetch history for context awareness
            history = conversation_service.get_context_history(
                conversation.conversation_id, max_messages=10
            )

            state_result = s3_state_machine.process_message(
                conversation=conversation,
                user_message=request.query,
                tenant_config=config,
                history=history,
            )
        elif config.plan == Plan.S3_INTERNATIONAL:
            logger.info(f"Using S3 state machine for tenant plan: {config.plan}")

            # Fetch history for context awareness
            history = conversation_service.get_context_history(
                conversation.conversation_id, max_messages=10
            )

            state_result = s3_international_state_machine.process_message(
                conversation=conversation,
                user_message=request.query,
                tenant_config=config,
                history=history,
            )

        elif config.plan == Plan.S3_MAX:
            logger.info(f"Using S3 Max (agentic) state machine for tenant plan: {config.plan}")

            # Fetch history for context awareness
            history = conversation_service.get_context_history(
                conversation.conversation_id, max_messages=20
            )

            state_result = s3_max_state_machine.process_message(
                conversation=conversation,
                message=request.query,
                tenant_config=config,
                conversation_messages=history,
            )

            # S3 Max: The bot_response is fully generated by the graph
            # Skip the normal action-based response generation
            answer = state_result.bot_response
            sources = []

            # Persist s3_max_state for next message
            if state_result.updated_s3_max_state:
                conversation_service.update_s3_max_state(
                    conversation.conversation_id,
                    state_result.updated_s3_max_state,
                )

            # Update extracted data
            current_data = dict(conversation.extracted_lead_data)
            if state_result.extracted_data:
                current_data.update(state_result.extracted_data)
                conversation_service.update_extracted_data(
                    conversation.conversation_id, current_data
                )

            # Update conversation state
            conversation_service.update_conversation_state(
                conversation_id=conversation.conversation_id,
                current_state=state_result.next_state,
                step_index=state_result.step_index,
                ignore_count=0,
                name_ask_count=conversation.name_ask_count,
            )

            # Lead capture for S3 Max
            suggested_actions = []
            if state_result.is_complete and state_result.lead_verdict:
                if not conversation.lead_captured:
                    from app.services import lead_service
                    from app.models.lead import LeadCreate, LeadStatus

                    lead_status = (
                        LeadStatus.QUALIFIED
                        if state_result.lead_verdict == "QUALIFIED"
                        else LeadStatus.DISQUALIFIED
                    )

                    lead_metadata = dict(state_result.summary_data or {})
                    if state_result.s3_max_lead_output:
                        lead_metadata["s3_max_lead_output"] = state_result.s3_max_lead_output

                    lead_create = LeadCreate(
                        tenant_id=request.tenant_id,
                        conversation_id=conversation.conversation_id,
                        name=current_data.get("name"),
                        phone=current_data.get("phone"),
                        message="Lead captured via S3 Max agentic qualification",
                        status=lead_status,
                        metadata=lead_metadata,
                    )
                    lead_service.create_lead(lead_create)
                    conversation_service.mark_lead_captured(conversation.conversation_id)

                    if lead_status == LeadStatus.QUALIFIED:
                        from app.services.crm.bitrix_service import push_lead_to_bitrix
                        push_lead_to_bitrix(
                            company_name=config.company_name or tenant.name,
                            name=current_data.get("name"),
                            phone=current_data.get("phone"),
                            metadata=lead_metadata,
                        )

                    logger.info(
                        f"S3 Max lead created: {lead_status.value}, "
                        f"priority={state_result.s3_max_lead_output.get('lead_priority', 'N/A') if state_result.s3_max_lead_output else 'N/A'}"
                    )

                suggested_actions.append("lead_captured")
                suggested_actions.append("chat_ended")

            # Save assistant message
            assistant_message = conversation_service.add_message(
                conversation.conversation_id,
                role="assistant",
                content=answer,
                sources=sources,
            )

            chat_response = ChatResponse(
                answer=answer,
                conversation_id=conversation.conversation_id,
                message_id=assistant_message.message_id,
                sources=sources,
                suggested_actions=suggested_actions,
                current_state=state_result.next_state,
                current_step_index=state_result.step_index,
                total_steps=0,  # Dynamic — no fixed total
                summary_data=state_result.summary_data,
                show_actions=state_result.show_actions,
                quick_replies=state_result.quick_replies,
                s3_max_lead_output=state_result.s3_max_lead_output,
                estimated_progress=state_result.estimated_progress,
            )
            return _attach_chat_products(chat_response, config, request.query, state_result.action)

        elif config.plan == Plan.S3_MAPPING:
            logger.info(f"Using S3 Mapping state machine for tenant plan: {config.plan}")

            state_result = s3_mapping_state_machine.process_message(
                message=request.query,
                conversation=conversation,
                config=config,
            )

            # S3 Mapping: response fully built by the state machine
            answer = state_result.bot_response
            sources = []

            # Persist mapping state for next message
            if state_result.updated_mapping_state:
                conversation_service.update_s3_mapping_state(
                    conversation.conversation_id,
                    state_result.updated_mapping_state,
                )

            # Lead capture on summary/disqualified
            if state_result.action in ("show_summary", "disqualified") and state_result.lead_output:
                import uuid
                lead_output = state_result.lead_output
                name = lead_output.get("name", "")
                phone = lead_output.get("phone", "")

                if phone and not conversation.lead_captured:
                    from app.services import lead_service
                    from app.models.lead import LeadStatus, LeadCreate

                    priority_str = lead_output.get("lead_priority", "MEDIUM")
                    is_disqualified = lead_output.get("disqualified", False)

                    lead_status = (
                        LeadStatus.DISQUALIFIED if is_disqualified else LeadStatus.QUALIFIED
                    )

                    lead_metadata = {
                        "source": "s3_mapping",
                        "lead_priority": priority_str,
                        "s3_mapping_lead_output": lead_output,
                    }

                    lead_service.create_lead(LeadCreate(
                        tenant_id=request.tenant_id,
                        conversation_id=conversation.conversation_id,
                        name=name or None,
                        phone=phone,
                        status=lead_status,
                        metadata=lead_metadata,
                        message=f"S3 Mapping lead: {priority_str}",
                    ))
                    conversation_service.mark_lead_captured(
                        conversation.conversation_id, name=name, phone=phone
                    )
                    logger.info(
                        f"S3 Mapping lead captured: priority={priority_str}, "
                        f"total_questions={lead_output.get('total_questions')}"
                    )

            # Handle terminal button actions for S3 Mapping (after lead already captured)
            if state_result.action == "disqualify_lead":
                from app.services import lead_service
                from app.models.lead import LeadStatus
                lead = lead_service.get_conversation_lead(conversation.conversation_id)
                if lead:
                    lead_service.update_lead_status(lead.lead_id, LeadStatus.DISQUALIFIED)
                    logger.info(f"S3 Mapping: Lead {lead.lead_id} DISQUALIFIED via 'Maybe later'")

            if state_result.action == "schedule_call":
                from app.services import lead_service
                lead = lead_service.get_conversation_lead(conversation.conversation_id)
                if lead:
                    updates = {"metadata": dict(lead.metadata or {})}
                    updates["metadata"]["call_requested"] = True
                    lead_service.update_lead_details(lead.lead_id, updates)
                    logger.info(f"S3 Mapping: Lead {lead.lead_id} requested call via button")


            # Save assistant message
            assistant_message = conversation_service.add_message(
                conversation.conversation_id,
                role="assistant",
                content=answer,
                sources=sources,
            )

            # Determine if this is a terminal state — tell frontend to end the session
            TERMINAL_ACTIONS = {"show_summary", "disqualified", "ended", "schedule_call", "disqualify_lead"}
            s3_mapping_suggested_actions = []
            if state_result.action in TERMINAL_ACTIONS:
                s3_mapping_suggested_actions.append("chat_ended")

            # Build and return response immediately
            chat_response = ChatResponse(
                conversation_id=conversation.conversation_id,
                message_id=assistant_message.message_id,
                answer=answer,
                sources=[],
                current_state=state_result.next_state,
                current_step_index=0,
                total_steps=len(config.question_map or []),
                quick_replies=state_result.quick_replies,
                show_actions=state_result.show_actions,
                summary_data=state_result.summary_data,
                s3_lead_output=state_result.lead_output,
                estimated_progress=None,
                suggested_actions=s3_mapping_suggested_actions,
            )
            return _attach_chat_products(chat_response, config, request.query, state_result.action)

        else:
            # S1 (default)
            logger.info(f"Using S1 state machine for tenant plan: {config.plan}")
            state_result = state_machine.process_message(
                conversation=conversation,
                user_message=request.query,
                tenant_config=config,
            )

        logger.info(
            f"State machine result: action={state_result.action}, next_state={state_result.next_state}"
        )

        # Generate response based on state machine decision
        answer = ""
        sources = []

        if state_result.action == "ask_contact":
            # Simple greeting + ask for contact info
            answer = state_result.question_to_ask

        elif state_result.action == "ask_question":
            # Ask qualification question naturally
            answer = _generate_question_response(
                question=state_result.question_to_ask,
                step_index=state_result.step_index,
                total_steps=total_steps,
                config=config,
            )

            # S3 provides a conversational transition that must be prepended
            # so it gets saved to the database history correctly
            transition = getattr(state_result, "conversational_transition", "") or ""
            if transition:
                answer = f"{transition} {answer}"

        elif state_result.action == "answer_and_ask":

            rag_answer, rag_sources = rag_service.answer_query_simple(

                query=state_result.rag_query,

                tenant_id=request.tenant_id,

                language=config.language

            )

            sources = rag_sources

            transition = getattr(state_result, "conversational_transition", None)

            parts = []

            if rag_answer:
                parts.append(rag_answer)

            if transition:
                parts.append(transition)

            if state_result.question_to_ask:
                parts.append(state_result.question_to_ask)

                answer = "\n\n".join(parts) if parts else ""
            else:
                answer = state_result.question_to_ask

        elif state_result.action == "show_summary":
            # Generate summary message from backend data
            answer = _generate_summary_message(state_result.summary_data, config)

        elif state_result.action == "ask_name":
            # Asking for name specifically (after phone was collected)
            answer = state_result.question_to_ask

        elif state_result.action == "acknowledge":
            # Simple acknowledgment for completed state
            answer = "Thank you! Would you like to schedule a call with our team?"

        elif state_result.action == "ended":
            answer = "Thank you for chatting with us! Have a great day."

        elif state_result.action == "disqualify_lead":
            # Explicit functionality for "Maybe later" button
            from app.services import lead_service
            from app.models.lead import LeadStatus

            lead = lead_service.get_conversation_lead(conversation.conversation_id)
            if lead:
                lead_service.update_lead_status(lead.lead_id, LeadStatus.DISQUALIFIED)
                logger.info(
                    f"Lead {lead.lead_id} explicitly DISQUALIFIED via 'Maybe later'"
                )

                # Also update metadata with downgraded S3 lead output if available
                s3_out = getattr(state_result, "s3_lead_output", None)
                if s3_out:
                    updated_metadata = dict(lead.metadata or {})
                    updated_metadata["s3_lead_output"] = s3_out
                    lead_service.update_lead_details(
                        lead.lead_id, {"metadata": updated_metadata}
                    )
                    logger.info(
                        f"Lead {lead.lead_id} metadata updated with downgraded priority: {s3_out.get('lead_priority')}"
                    )

            answer = "No problem at all. Feel free to reach out whenever you're ready."

        elif state_result.action == "schedule_call":
            # Explicit functionality for "Yes, schedule a call"
            from app.services import lead_service

            lead = lead_service.get_conversation_lead(conversation.conversation_id)
            if lead:
                # Update metadata to note the explicit call request, but keep status as is
                # (LQC should have already determined if they are QUALIFIED)
                updates = {"metadata": dict(lead.metadata or {})}
                updates["metadata"]["call_requested"] = True
                lead_service.update_lead_details(lead.lead_id, updates)
                logger.info(f"Lead {lead.lead_id} requested call via button")

            answer = "Thank you for confirming. Our team will contact you shortly to schedule the call."

        # S2/S3-specific actions
        elif state_result.action == "adaptive_ask":
            # S2/S3: Adaptive question with conversational transition
            transition = getattr(state_result, "conversational_transition", "") or ""
            question = state_result.question_to_ask or ""

            if transition:
                # Legacy behavior: combine transition + instruction
                answer = f"{transition} {question}"
            else:
                # New behavior: S2 LLM already generated the full, natural question
                answer = question

        elif state_result.action == "soft_disqualify":
            # S2: Soft disqualification - polite de-prioritization
            answer = (
                state_result.question_to_ask
                or "Based on what you shared, this might not be the right time. Would you like us to reconnect later?"
            )

        # Update extracted data and get the updated version
        current_data = dict(conversation.extracted_lead_data)
        if state_result.extracted_data:
            current_data.update(state_result.extracted_data)
            if config.plan == Plan.S3:
                # Rides on this write: an S3 reply with a transition always carries the visitor's data
                _remember_transition(
                    current_data, answer, getattr(state_result, "conversational_transition", None)
                )
            conversation_service.update_extracted_data(
                conversation.conversation_id, current_data
            )

            # If lead was already captured, update the Lead record too
            if conversation.lead_captured:
                from app.services import lead_service

                lead = lead_service.get_conversation_lead(conversation.conversation_id)
                if lead:
                    updates = {}
                    # Check for phone/name updates
                    if (
                        "phone" in state_result.extracted_data
                        and state_result.extracted_data["phone"]
                    ):
                        updates["phone"] = state_result.extracted_data["phone"]
                    if (
                        "name" in state_result.extracted_data
                        and state_result.extracted_data["name"]
                    ):
                        updates["name"] = state_result.extracted_data["name"]
                    # Update metadata with latest summary and S3 output — merged, so keys set
                    # elsewhere (call_requested, selected_product, ...) are kept
                    if state_result.summary_data:
                        new_metadata = dict(lead.metadata or {})
                        new_metadata.update(state_result.summary_data)
                        if (
                            hasattr(state_result, "s3_lead_output")
                            and state_result.s3_lead_output
                        ):
                            new_metadata["s3_lead_output"] = state_result.s3_lead_output
                        if (
                            hasattr(state_result, "s2_lead_output")
                            and state_result.s2_lead_output
                        ):
                            new_metadata["s2_lead_output"] = state_result.s2_lead_output
                        updates["metadata"] = new_metadata

                    if updates:
                        lead_service.update_lead_details(lead.lead_id, updates)
                        logger.info(
                            f"Updated lead {lead.lead_id} with: {list(updates.keys())}"
                        )

        # Calculate name_ask_count for next state
        # Increment if state machine signals we should (asked for name)
        new_name_ask_count = conversation.name_ask_count
        if state_result.increment_name_ask:
            new_name_ask_count += 1

        # Update state machine fields
        conversation_service.update_conversation_state(
            conversation_id=conversation.conversation_id,
            current_state=state_result.next_state,
            step_index=state_result.step_index,
            ignore_count=0
            if state_result.action == "ask_question"
            else conversation.step_ignore_count + 1,
            name_ask_count=new_name_ask_count,
        )

        # ============================================================
        # LEAD CAPTURE - Backend controlled, not LLM-dependent
        # ============================================================

        suggested_actions = []

        if (
            state_result.next_state == ConversationState.COMPLETED.value
            and state_result.summary_data
        ):
            # Create lead from backend-generated summary
            if not conversation.lead_captured:
                from app.services import lead_service
                from app.models.lead import LeadCreate, LeadStatus
                from app.services.lead.lqc_evaluator import lqc_evaluator

                # CRITICAL: ALWAYS evaluate against LQC criteria
                # No more auto-qualification just because they have phone
                has_phone = bool(current_data.get("phone"))

                if not has_phone:
                    # Missing mandatory phone - cannot create lead yet
                    lead_status = LeadStatus.NEW
                    logger.warning("Cannot create lead - missing phone number")
                else:
                    # Has phone - now evaluate against LQC
                    if config.lead_qualification_criteria:
                        # Criteria defined - MUST evaluate
                        logger.info(
                            f"Evaluating LQC: {config.lead_qualification_criteria}"
                        )

                        is_qualified = lqc_evaluator.evaluate_criteria(
                            answers=current_data,
                            questions=questions,
                            criteria=config.lead_qualification_criteria,
                        )

                        if is_qualified:
                            lead_status = LeadStatus.QUALIFIED
                            logger.info("LQC Result: QUALIFIED ✅")
                        else:
                            lead_status = LeadStatus.DISQUALIFIED
                            logger.info("LQC Result: DISQUALIFIED ❌")
                    else:
                        # NO criteria defined - treat as DISQUALIFIED
                        # Tenant MUST define criteria to qualify leads
                        lead_status = LeadStatus.DISQUALIFIED
                        logger.warning(
                            "No LQC criteria defined - marking as DISQUALIFIED"
                        )

                # Prepare metadata with S3 output if available
                lead_metadata = dict(state_result.summary_data or {})
                if (
                    hasattr(state_result, "s3_lead_output")
                    and state_result.s3_lead_output
                ):
                    lead_metadata["s3_lead_output"] = state_result.s3_lead_output
                if (
                    hasattr(state_result, "s2_lead_output")
                    and state_result.s2_lead_output
                ):
                    lead_metadata["s2_lead_output"] = state_result.s2_lead_output
                # Chat product(s) the visitor tapped "I'm interested" on (S3 product cards)
                lead_metadata.update(product_lead_metadata(current_data))

                # Create lead with determined status
                lead_create = LeadCreate(
                    tenant_id=request.tenant_id,
                    conversation_id=conversation.conversation_id,
                    name=current_data.get("name"),
                    phone=current_data.get("phone"),
                    message="Lead captured via chat",
                    status=lead_status,
                    metadata=lead_metadata,
                )
                lead_service.create_lead(lead_create)
                conversation_service.mark_lead_captured(conversation.conversation_id)

                # Push QUALIFIED leads to Bitrix24 CRM (global — all tenants)
                if lead_status == LeadStatus.QUALIFIED:
                    from app.services.crm.bitrix_service import push_lead_to_bitrix
                    push_lead_to_bitrix(
                        company_name=config.company_name or tenant.name,
                        name=current_data.get("name"),
                        phone=current_data.get("phone"),
                        metadata=lead_metadata,
                    )

                    if config.plan in [Plan.S1, Plan.S2]:
                        suggested_actions.append("schedule_call")

            suggested_actions.append("lead_captured")

        assistant_message = conversation_service.add_message(
            conversation.conversation_id,
            role="assistant",
            content=answer,
            sources=sources,
        )

        chat_response = ChatResponse(
            answer=answer,
            conversation_id=conversation.conversation_id,
            message_id=assistant_message.message_id,
            sources=sources,
            suggested_actions=suggested_actions,
            # Explicit state info - frontend uses these, no more text parsing!
            current_state=state_result.next_state,
            current_step_index=state_result.step_index,
            total_steps=total_steps,
            summary_data=state_result.summary_data,
            show_actions=state_result.show_actions,
            quick_replies=state_result.quick_replies,
            # S3-specific fields
            s3_lead_output=getattr(state_result, "s3_lead_output", None),
            conversational_transition=getattr(
                state_result, "conversational_transition", None
            ),
        )
        chat_response = _attach_chat_products(chat_response, config, request.query, state_result.action)
        # S3: the product cards also follow the visitor's contact details (`conversation` is the
        # pre-turn snapshot, so its state is where this message was received)
        return _attach_products_after_contact(
            chat_response, config, conversation.current_state, state_result.action, current_data
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Chat error: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e)
        )


def _translate_text(text: str, language_name: str) -> str:
    """Translate text to target language."""
    try:
        prompt = f"""
Translate the following text to {language_name}.

Text:
{text}

Return ONLY the translated text.
"""

        return llm_service.generate_response(prompt).strip()

    except Exception as e:
        logger.error(f"Translation failed: {e}")
        return text

def _generate_question_response(
    question: str, step_index: int, total_steps: int, config
) -> str:
    """Generate a natural response that asks the qualification question."""
    try:
        # Varied conversation starters based on step position
        if step_index == 0:
            context = "This is the first question, so be welcoming and warm."
        elif step_index == total_steps - 1:
            context = "This is the last question, so acknowledge they're almost done."
        else:
            context = "This is a middle question, so keep the flow natural."

        language_name = get_language_name(config.language)
        translated_question = _translate_text(question, language_name)

        prompt = f"""You're a friendly sales assistant having a natural chat. Ask this question in a conversational way.
CRITICAL LANGUAGE RULE:
You MUST respond ONLY in {language_name}.
Do NOT use English.
Do NOT translate to English.
Entire response must be in {language_name} only.

Question to ask: "{translated_question}"
Context: {context}

CRITICAL RULES:
1. DO NOT use phrases like "Just curious", "I was wondering", "Quick question" - these sound robotic when repeated
2. Keep it to 1-2 short sentences maximum
3. Be warm and friendly, like talking to a friend
4. Vary your approach - sometimes be direct, sometimes add a brief friendly comment
5. End with the question naturally
6. No emojis unless absolutely natural
7. Respond ONLY in {language_name}

Now write your response (1-2 sentences max):"""

        response = llm_service.generate_response(prompt)
        return response.strip()
    except Exception as e:
        logger.error(f"Failed to generate question response: {e}")
        return question  # Fallback to raw question



def _weave_answer_and_question(rag_answer: str, question: str, config) -> str:
    """Weave RAG answer with qualification question into one natural response."""
    try:
        language_name = get_language_name(config.language)

        # Translate both answer and question first
        translated_rag = _translate_text(rag_answer, language_name)
        translated_question = _translate_text(question, language_name)

        prompt = f"""
You are a friendly sales assistant.

CRITICAL LANGUAGE RULE:
You MUST respond ONLY in {language_name}.
Do NOT use English.
Do NOT mix languages.
Entire response must be fully in {language_name}.

The user's question was answered with:
"{translated_rag}"

Now ask this follow-up question naturally:
"{translated_question}"

RULES:
1. Keep total response under 4 sentences
2. First answer the user's question briefly
3. Then naturally ask the follow-up question
4. Sound human and conversational
5. Avoid robotic transitions
6. Output ONLY in {language_name}

Response:
"""

        response = llm_service.generate_response(prompt)
        return response.strip()

    except Exception as e:
        logger.error(f"Failed to weave response: {e}")
        return f"{rag_answer} {question}"

def _generate_summary_message(summary_data: dict, config) -> str:
    """Generate a friendly summary message from the backend-created summary."""
    lang = config.language or "en"
    l = get_message(lang, "summary")

    if not summary_data:
        return f"{l['intro']} {l['outro']}"

    # Build summary text
    parts = []
    parts.append(f"**{l['name']}**: {summary_data.get('name', l['not_provided'])}")
    parts.append(f"**{l['phone']}**: {summary_data.get('phone', l['not_provided'])}")

    # Add question answers
    for key, value in summary_data.items():
        if key.startswith("q") and isinstance(value, dict):
            parts.append(
                f"**{value.get('label', key)}**: {value.get('answer', l['not_provided'])}"
            )

    summary_text = "\n".join(parts)

    return f"{l['intro']}\n\n{summary_text}\n\n{l['outro']}"


# =============================================
# Conversation Management Endpoints
# =============================================


@router.get("/conversations/{conversation_id}", response_model=Conversation)
async def get_conversation(
    conversation_id: str,
    current_user: UserResponse = Depends(get_current_user),
):
    """Get conversation by ID."""
    conversation = conversation_service.get_conversation(conversation_id)
    if not conversation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found"
        )

    # Validate user has access to this tenant
    await validate_tenant_access(conversation.tenant_id, current_user)

    return conversation


@router.get("/conversations/{conversation_id}/messages", response_model=List[Message])
async def get_conversation_messages(
    conversation_id: str,
    limit: int = 50,
    current_user: UserResponse = Depends(get_current_user),
):
    """Get messages for a conversation (requires auth)."""
    try:
        # Validate user has access to this conversation's tenant
        conversation = conversation_service.get_conversation(conversation_id)
        if not conversation:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found"
            )

        await validate_tenant_access(conversation.tenant_id, current_user)

        return conversation_service.get_messages(conversation_id, limit=limit)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e)
        )


@router.get("/tenants/{tenant_id}/conversations", response_model=List[Conversation])
async def get_tenant_conversations(
    tenant_id: str,
    skip: int = 0,
    limit: int = 10000,
    current_user: UserResponse = Depends(get_current_user),
):
    """Get all conversations for a tenant (requires auth and tenant access)."""
    try:
        await validate_tenant_access(tenant_id, current_user)
        return conversation_service.get_tenant_conversations(
            tenant_id, skip=skip, limit=limit
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e)
        )


@router.get("/tenants/{tenant_id}/conversations/count")
async def get_tenant_conversations_count(
    tenant_id: str,
    current_user: UserResponse = Depends(get_current_user),
):
    """Get total count of all conversations for a tenant."""
    try:
        await validate_tenant_access(tenant_id, current_user)
        count = conversation_service.get_tenant_conversation_count(tenant_id)
        return {"count": count}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e)
        )


@router.post("/tenants/conversations/counts/bulk")
async def get_bulk_tenant_conversation_counts(
    payload: Dict[str, List[str]],
    current_user: UserResponse = Depends(get_current_user),
):
    """Get total conversation counts for multiple tenants in a single fast call."""
    tenant_ids = payload.get("tenant_ids", [])
    counts = {}
    from app.services import analytics_service
    for tenant_id in tenant_ids:
        try:
            stats = analytics_service.get_tenant_stats(tenant_id)
            counts[tenant_id] = stats.get("conversations", 0)
        except Exception:
            try:
                counts[tenant_id] = conversation_service.get_tenant_conversation_count(tenant_id)
            except Exception:
                counts[tenant_id] = 0
    return {"counts": counts}

@router.post("/widget/validate")
async def validate_widget(
    request: Request,
    widget_key: str = Header(..., alias="X-Widget-Key"),
    tenant_id: str = Header(..., alias="X-Tenant-Id"),
):
    print(widget_key)
    # Get tenant
    tenant = tenant_service.get_tenant(tenant_id)
    print(tenant)
    if not tenant:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Tenant not found",
        )

    # Validate widget key
    if tenant.config.api_key != widget_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid widget key",
        )

    # Validate origin
    origin = request.headers.get("origin")

    if not origin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Missing origin header",
        )

    if origin not in tenant.config.allowed_origins:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Unauthorized domain",
        )

    return {
        "success": True,
        "tenant_name": tenant.name,
    }

# === SESSION MANAGEMENT ENDPOINTS ===
# Deprecated: DynamoDB service is stateless regarding "sessions" but preserves history.
# Endpoints removed as part of MongoDB cleanup.
