"""Unit tests for Chat Products (website chat product cards).

Pure unit tests — no network, no AWS, no DynamoDB, no app settings/env. Modules under
app/services/ are loaded straight from their files so the app.services package
__init__ (which wires up DynamoDB/Redis-backed services) never runs; S3, DynamoDB and
Redis are replaced with in-memory fakes.
"""

import asyncio
import copy
import importlib.util
import json
import logging
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.conversation import (  # noqa: E402
    ChatProductCard,
    ChatRequest,
    ChatResponse,
    Conversation,
    Message,
)
from app.models.lead import Lead, LeadStatus  # noqa: E402
from app.models.tenant import (  # noqa: E402
    CHAT_PRODUCT_PRICE_MAX_LENGTH,
    CHAT_PRODUCTS_MAX,
    ChatProduct,
    Tenant,
    TenantConfig,
    TenantStatus,
    TenantUpdate,
    is_valid_chat_product_image_id,
)


def _load_module(name: str, relative_path: str):
    """Load a module from its file without importing its parent package __init__."""
    spec = importlib.util.spec_from_file_location(name, ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


product_intent = _load_module("_test_chat_products_intent", "app/services/chat/product_intent.py")
product_images = _load_module("_test_chat_products_images", "app/services/chat/product_images.py")

PID_1 = "a" * 32
PID_2 = "b" * 32
PID_3 = "c" * 32
IMG_1 = "0123456789abcdef0123456789abcdef.png"

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 64
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 64
GIF_BYTES = b"GIF89a" + b"\x00" * 64


def _products(*titles):
    ids = [PID_1, PID_2, PID_3]
    return [ChatProduct(product_id=ids[i], title=title) for i, title in enumerate(titles)]


def _response(answer="How can I help?", transition=None):
    return ChatResponse(
        answer=answer,
        conversation_id="conv-1",
        message_id="msg-1",
        conversational_transition=transition,
    )


# ---------------------------------------------------------------------------
# Intent detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        "What products do you have?",
        "Tell me about your product",
        "Can I see the CATALOG",
        "do you have a catalogue?",
        "which models do you make",
        "what builds are available",
        "Any packages?",
        "your offerings please",
        "show the new collection",
        "So what do you sell?",
        "what  do\tyou   offer",
        "show me something",
        "Can you recommend one?",
        "suggest something for me",
        "Do you have a price list?",
        "what's the pricing",
        # Real visitor phrasings: typos and asking for pictures
        "so some produt image",
        "give me image",
        "show some photos",
        "prodcut list please",
        "any prodects?",
        "can I see pictures",
        "send pics",
    ],
)
def test_intent_keywords_positive(message):
    assert product_intent.has_product_intent(message, []) is True


@pytest.mark.parametrize(
    "message",
    [
        "my budget is 80k",
        "hello",
        "Hi there!",
        "My name is Ravi, 9876543210",
        "Yes, schedule a call",
        "Maybe later",
        "I want to productize my idea",  # whole words only
        "That is overpriced",
        "show",
        "we are arranging a meeting",
        # Broad words that appear in ordinary qualification answers must not pop the cards up
        "My price range is 80k",
        "What options are there for financing?",
        "We have no plans yet",
        "I need it for my services business",
        # Image words and look-alike real words in ordinary answers
        "I do image editing",
        "photo editing and gaming",
        "I produce videos",
        "it should protect my data",
        "",
        "   ",
        None,
    ],
)
def test_intent_negative(message):
    assert product_intent.has_product_intent(message, _products("Solar Max 5kW", "Pro")) is False


def test_intent_title_mention_alone_does_not_trigger():
    # Tapping a card sends "I'm interested in <title>"; replying with every card again would loop.
    products = _products("Solar Max 5kW", "Villa Deluxe", "C++ (Gold)")
    assert product_intent.has_product_intent("I'm interested in Solar Max 5kW", products) is False
    assert product_intent.has_product_intent("is VILLA   DELUXE available?", products) is False
    assert product_intent.has_product_intent("price of c++ (gold)?", products) is False


def test_intent_tolerates_malformed_products():
    products = [None, 42, {"title": None}, {"title": "Solar Max"}, object()]
    assert product_intent.has_product_intent("what products do you have?", products) is True
    assert product_intent.has_product_intent("hello", products) is False


# ---------------------------------------------------------------------------
# Card building + attaching to the chat response
# ---------------------------------------------------------------------------


def test_build_product_cards_keeps_admin_order():
    cards = product_intent.build_product_cards(_products("First", "Second", "Third"))
    assert [c.title for c in cards] == ["First", "Second", "Third"]
    assert all(isinstance(c, ChatProductCard) for c in cards)
    assert cards[0].model_dump() == {
        "product_id": PID_1,
        "title": "First",
        "description": "",
        "price": "",
        "image_id": None,
    }


def test_build_product_cards_skips_malformed():
    products = [
        {"product_id": PID_1, "title": "  Good  ", "description": " desc ", "image_id": IMG_1},
        {"product_id": PID_2, "title": ""},  # empty title
        {"title": "No id"},  # missing product_id
        None,
        "not a product",
        {"product_id": PID_3, "title": "Bad image", "image_id": "../../etc/passwd"},
    ]
    cards = product_intent.build_product_cards(products)
    assert [(c.product_id, c.title) for c in cards] == [(PID_1, "Good"), (PID_3, "Bad image")]
    assert cards[0].description == "desc"
    assert cards[0].image_id == IMG_1
    assert cards[1].image_id is None  # invalid image dropped, card kept


def test_build_product_cards_copies_price():
    products = [
        ChatProduct(product_id=PID_1, title="Villa", price="₹4,500 / night"),
        {"product_id": PID_2, "title": "Plot", "price": "  From $99  "},
        {"product_id": PID_3, "title": "Cabin"},  # stored before the price field
    ]
    cards = product_intent.build_product_cards(products)
    assert [c.price for c in cards] == ["₹4,500 / night", "From $99", ""]


@pytest.mark.parametrize("price", [99, ["$99"], {"amount": 99}, "p" * 41])
def test_build_product_cards_invalid_price_keeps_card(price, caplog):
    with caplog.at_level(logging.WARNING):
        cards = product_intent.build_product_cards([{"product_id": PID_1, "title": "Villa", "price": price}])
    assert [(c.product_id, c.title, c.price) for c in cards] == [(PID_1, "Villa", "")]
    assert "invalid price" in caplog.text


def test_build_product_cards_caps_at_ten():
    products = [{"product_id": f"{i:032x}", "title": f"P{i}"} for i in range(12)]
    cards = product_intent.build_product_cards(products)
    assert len(cards) == 10
    assert [c.title for c in cards] == [f"P{i}" for i in range(10)]  # first ten, in admin order


def test_attach_chat_products_with_intent():
    response = _response("We build homes.")
    result = product_intent.attach_chat_products(response, _products("A", "B"), "what products do you have?", "en")
    assert [c.title for c in result.products] == ["A", "B"]
    assert result.answer == "Here's what we offer — tap one to know more.\n\nWe build homes."


def test_attach_chat_products_without_intent_is_noop():
    response = _response("Great, what's your budget?")
    result = product_intent.attach_chat_products(response, _products("A"), "my budget is 80k", "en")
    assert result.products == []
    assert result.answer == "Great, what's your budget?"


def test_attach_chat_products_without_products_is_noop():
    response = _response("Hi!")
    for products in (None, []):
        result = product_intent.attach_chat_products(response, products, "show me your products", "en")
        assert result.products == []
        assert result.answer == "Hi!"


def test_attach_chat_products_empty_answer():
    result = product_intent.attach_chat_products(_response(""), _products("A"), "products?", "en")
    assert result.answer == "Here's what we offer — tap one to know more."


def test_attach_chat_products_localized_and_fallback():
    hindi = product_intent.attach_chat_products(_response("x"), _products("A"), "products", "hi")
    assert hindi.answer.startswith("यह रहा")
    unknown = product_intent.attach_chat_products(_response("x"), _products("A"), "products", "fr")
    assert unknown.answer.startswith("Here's what we offer")
    no_language = product_intent.attach_chat_products(_response("x"), _products("A"), "products", None)
    assert no_language.answer.startswith("Here's what we offer")


def test_attach_chat_products_keeps_transition_first():
    # The chat client strips conversational_transition from the start of the answer
    transition = "Thanks for sharing!"
    response = _response(f"{transition} What's your budget?", transition=transition)
    result = product_intent.attach_chat_products(response, _products("A"), "and your packages?", "en")
    assert result.answer.startswith(transition)
    assert result.answer[len(transition):].strip() == (
        "Here's what we offer — tap one to know more.\n\nWhat's your budget?"
    )


def test_attach_chat_products_is_idempotent():
    response = _response("Hi")
    product_intent.attach_chat_products(response, _products("A"), "products", "en")
    product_intent.attach_chat_products(response, _products("A"), "products", "en")
    assert response.answer.count("Here's what we offer") == 1


def test_attach_chat_products_never_raises():
    class Exploding:
        def __iter__(self):
            raise RuntimeError("boom")

    response = _response("Hi")
    result = product_intent.attach_chat_products(response, Exploding(), "products", "en")
    assert result is response
    assert result.answer == "Hi"
    assert result.products == []

    # All products malformed -> no cards, answer untouched
    result = product_intent.attach_chat_products(_response("Hi"), [{"title": "X"}, None], "products", "en")
    assert result.products == []
    assert result.answer == "Hi"


def test_chat_response_products_default_empty():
    assert ChatResponse(answer="a", conversation_id="c", message_id="m").products == []


# ---------------------------------------------------------------------------
# ChatProduct / TenantConfig validation
# ---------------------------------------------------------------------------


def test_chat_product_valid_and_normalized():
    product = ChatProduct(
        product_id=PID_1.upper(),
        title="  Solar Max  ",
        description="  Great panel  ",
        image_id=IMG_1,
    )
    assert product.product_id == PID_1
    assert product.title == "Solar Max"
    assert product.description == "Great panel"
    assert product.image_id == IMG_1


def test_chat_product_defaults():
    product = ChatProduct(product_id=PID_1, title="A", description=None, image_id="")
    assert product.description == ""
    assert product.image_id is None


@pytest.mark.parametrize("title", ["", "   ", "x" * 81, None, 5])
def test_chat_product_invalid_title(title):
    with pytest.raises(ValidationError):
        ChatProduct(product_id=PID_1, title=title)


def test_chat_product_title_length_limits():
    assert ChatProduct(product_id=PID_1, title="x" * 80).title == "x" * 80
    assert ChatProduct(product_id=PID_1, title=" " + "x" * 80 + " ").title == "x" * 80  # stripped first


def test_chat_product_description_length_limits():
    assert len(ChatProduct(product_id=PID_1, title="A", description="d" * 300).description) == 300
    with pytest.raises(ValidationError):
        ChatProduct(product_id=PID_1, title="A", description="d" * 301)


def test_chat_product_price_default_and_normalized():
    assert ChatProduct(product_id=PID_1, title="A").price == ""
    assert ChatProduct(product_id=PID_1, title="A", price=None).price == ""
    assert ChatProduct(product_id=PID_1, title="A", price="   ").price == ""
    assert ChatProduct(product_id=PID_1, title="A", price="  ₹4,500 / night  ").price == "₹4,500 / night"


def test_chat_product_price_length_limits():
    assert CHAT_PRODUCT_PRICE_MAX_LENGTH == 40
    assert ChatProduct(product_id=PID_1, title="A", price="p" * 40).price == "p" * 40
    assert ChatProduct(product_id=PID_1, title="A", price=" " + "p" * 40 + " ").price == "p" * 40  # stripped first
    with pytest.raises(ValidationError, match="no more than 40 characters"):
        ChatProduct(product_id=PID_1, title="A", price="p" * 41)


@pytest.mark.parametrize("price", [99, 4.5, ["$99"], {"amount": 99}, True])
def test_chat_product_invalid_price_type(price):
    with pytest.raises(ValidationError, match="price must be a string"):
        ChatProduct(product_id=PID_1, title="A", price=price)


@pytest.mark.parametrize("product_id", ["", "abc", "g" * 32, "a" * 31, "a" * 33, "a" * 8 + "-" + "a" * 23, None])
def test_chat_product_invalid_product_id(product_id):
    with pytest.raises(ValidationError):
        ChatProduct(product_id=product_id, title="A")


@pytest.mark.parametrize(
    "image_id",
    [
        "0123456789abcdef0123456789abcdef.gif",
        "0123456789ABCDEF0123456789ABCDEF.png",
        "0123456789abcdef0123456789abcdef.PNG",
        "0123456789abcdef0123456789abcdef.jpeg",
        "0123456789abcdef0123456789abcde.png",
        "../0123456789abcdef0123456789abcdef.png",
        "0123456789abcdef0123456789abcdef.png/x",
        "0123456789abcdef0123456789abcdef",
        "x.png",
    ],
)
def test_chat_product_invalid_image_id(image_id):
    with pytest.raises(ValidationError):
        ChatProduct(product_id=PID_1, title="A", image_id=image_id)


@pytest.mark.parametrize(
    ("image_id", "expected"),
    [
        ("0123456789abcdef0123456789abcdef.png", True),
        ("0123456789abcdef0123456789abcdef.jpg", True),
        ("0123456789abcdef0123456789abcdef.webp", True),
        ("0123456789abcdef0123456789abcdef.jpeg", False),
        ("0123456789abcdef0123456789abcdef.gif", False),
        ("0123456789ABCDEF0123456789ABCDEF.png", False),
        ("0123456789abcdef0123456789abcdef.png\n", False),
        ("../0123456789abcdef0123456789abcdef.png", False),
        ("", False),
        (None, False),
        (123, False),
    ],
)
def test_is_valid_chat_product_image_id(image_id, expected):
    assert is_valid_chat_product_image_id(image_id) is expected


def test_tenant_config_without_chat_products_loads():
    # Existing tenants stored before the feature have no chat_products key
    config = TenantConfig(**{"plan": "S2", "bot_name": "Helper", "url_slug": "acme"})
    assert config.chat_products == []
    assert TenantConfig(chat_products=None).chat_products == []


def test_tenant_config_chat_products_max_ten():
    assert CHAT_PRODUCTS_MAX == 10

    ten = [{"product_id": f"{i:032x}", "title": f"P{i}"} for i in range(10)]
    assert len(TenantConfig(chat_products=ten).chat_products) == 10

    eleven = ten + [{"product_id": f"{10:032x}", "title": "P10"}]
    with pytest.raises(ValidationError):
        TenantConfig(chat_products=eleven)


def test_tenant_config_chat_products_unique_ids():
    with pytest.raises(ValidationError):
        TenantConfig(chat_products=[{"product_id": PID_1, "title": "A"}, {"product_id": PID_1, "title": "B"}])


def test_tenant_config_chat_products_round_trip():
    config = TenantConfig(chat_products=[{"product_id": PID_1, "title": " A ", "image_id": IMG_1}])
    dumped = config.model_dump(mode="json")
    assert dumped["chat_products"] == [
        {"product_id": PID_1, "title": "A", "description": "", "price": "", "image_id": IMG_1}
    ]
    assert TenantConfig(**dumped).chat_products == config.chat_products


def test_tenant_config_chat_products_price_round_trip():
    config = TenantConfig(chat_products=[{"product_id": PID_1, "title": "A", "price": " From $99 "}])
    dumped = config.model_dump(mode="json")
    assert dumped["chat_products"][0]["price"] == "From $99"
    assert TenantConfig(**dumped).chat_products == config.chat_products


def test_tenant_config_chat_products_without_price_load():
    # Products stored before the price field have no price key
    config = TenantConfig(chat_products=[{"product_id": PID_1, "title": "A", "description": "d", "image_id": IMG_1}])
    assert config.chat_products[0].price == ""


def test_tenant_update_only_carries_chat_products_when_sent():
    without = TenantUpdate(config={"bot_name": "Helper"}).model_dump(exclude_unset=True, mode="json")
    assert "chat_products" not in without["config"]

    cleared = TenantUpdate(config={"bot_name": "Helper", "chat_products": []}).model_dump(
        exclude_unset=True, mode="json"
    )
    assert cleared["config"]["chat_products"] == []


# ---------------------------------------------------------------------------
# Tenant update keeps / replaces chat_products (DynamoDB + Redis faked)
# ---------------------------------------------------------------------------


@pytest.fixture
def tenant_service(monkeypatch):
    """TenantServiceDynamoDB backed by an in-memory item store (no AWS, no Redis, no settings)."""
    store = {}

    def get_item(pk, sk):
        item = store.get((pk, sk))
        return copy.deepcopy(item) if item else None

    def update_item(pk, sk, updates):
        store.setdefault((pk, sk), {}).update(copy.deepcopy(updates))
        return copy.deepcopy(store[(pk, sk)])

    dynamodb_stub = types.ModuleType("app.core.dynamodb")
    dynamodb_stub.get_item = get_item
    dynamodb_stub.update_item = update_item
    for name in ("put_item", "delete_item", "query_items", "get_dynamodb_table"):
        setattr(dynamodb_stub, name, MagicMock(name=name))

    redis_stub = types.ModuleType("app.core.redis_client")
    redis_stub.redis_client = MagicMock(**{"keys.return_value": []})

    encryption_stub = types.ModuleType("app.utils.encryption")
    encryption_stub.encrypt_secret = lambda value: f"enc:{value}"
    encryption_stub.is_encrypted = lambda value: str(value).startswith("enc:")

    config_stub = types.ModuleType("app.core.config")
    config_stub.get_settings = MagicMock(name="get_settings")

    monkeypatch.setitem(sys.modules, "app.core.dynamodb", dynamodb_stub)
    monkeypatch.setitem(sys.modules, "app.core.redis_client", redis_stub)
    monkeypatch.setitem(sys.modules, "app.utils.encryption", encryption_stub)
    if "app.core.config" not in sys.modules:
        monkeypatch.setitem(sys.modules, "app.core.config", config_stub)

    module = _load_module(
        "_test_chat_products_tenant_service", "app/services/tenant/tenant_service_dynamodb.py"
    )
    store[("TENANT#t1", "PROFILE")] = {
        "PK": "TENANT#t1",
        "SK": "PROFILE",
        "tenant_id": "t1",
        "name": "Acme",
        "status": "Active",
        "is_active": True,
        "is_deleted": False,
        "created_at": "2026-01-01T00:00:00+00:00",
        "config": {
            "bot_name": "Helper",
            "api_key": "key-1",
            "chat_products": [
                {"product_id": PID_1, "title": "Solar Max", "description": "Panel", "image_id": IMG_1}
            ],
        },
    }
    return module.TenantServiceDynamoDB(), store


def test_existing_tenant_without_chat_products_loads(tenant_service):
    service, store = tenant_service
    del store[("TENANT#t1", "PROFILE")]["config"]["chat_products"]
    tenant = service.get_tenant("t1")
    assert tenant.config.chat_products == []


def test_existing_tenant_chat_products_without_price_load(tenant_service):
    # The stored product predates the price field (no price key in DynamoDB)
    service, store = tenant_service
    assert "price" not in store[("TENANT#t1", "PROFILE")]["config"]["chat_products"][0]
    tenant = service.get_tenant("t1")
    assert [(p.title, p.price) for p in tenant.config.chat_products] == [("Solar Max", "")]


def test_update_without_chat_products_keeps_them(tenant_service):
    service, store = tenant_service
    tenant = service.update_tenant("t1", TenantUpdate(config={"bot_name": "Renamed"}))
    assert tenant.config.bot_name == "Renamed"
    assert [p.title for p in tenant.config.chat_products] == ["Solar Max"]
    assert tenant.config.chat_products[0].image_id == IMG_1
    assert tenant.config.api_key == "key-1"


def test_update_with_chat_products_replaces_them(tenant_service):
    service, store = tenant_service
    update = TenantUpdate(
        config={
            "bot_name": "Helper",
            "chat_products": [
                {"product_id": PID_2, "title": "  Villa  ", "description": "3BHK"},
                {"product_id": PID_3, "title": "Plot", "image_id": IMG_1, "price": "On request"},
            ],
        }
    )
    tenant = service.update_tenant("t1", update)
    assert [(p.product_id, p.title) for p in tenant.config.chat_products] == [(PID_2, "Villa"), (PID_3, "Plot")]
    assert [p.price for p in tenant.config.chat_products] == ["", "On request"]
    stored = store[("TENANT#t1", "PROFILE")]["config"]["chat_products"]
    assert stored[0] == {"product_id": PID_2, "title": "Villa", "description": "3BHK", "price": ""}  # None image_id stripped
    assert stored[1]["price"] == "On request"


def test_update_with_empty_chat_products_clears_them(tenant_service):
    service, _ = tenant_service
    tenant = service.update_tenant("t1", TenantUpdate(config={"bot_name": "Helper", "chat_products": []}))
    assert tenant.config.chat_products == []


def test_update_with_too_many_chat_products_is_rejected():
    products = [{"product_id": f"{i:032x}", "title": f"P{i}"} for i in range(11)]
    with pytest.raises(ValidationError):
        TenantUpdate(config={"chat_products": products})


# ---------------------------------------------------------------------------
# Image upload validation + S3 (mocked)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "expected"),
    [(PNG_BYTES, "png"), (JPEG_BYTES, "jpg"), (WEBP_BYTES, "webp"), (GIF_BYTES, None), (b"", None), (b"RIFF", None)],
)
def test_sniff_image_extension(data, expected):
    assert product_images.sniff_image_extension(data) == expected


@pytest.mark.parametrize(
    ("data", "content_type", "expected"),
    [
        (PNG_BYTES, "image/png", "png"),
        (JPEG_BYTES, "image/jpeg", "jpg"),
        (WEBP_BYTES, "image/webp", "webp"),
        (PNG_BYTES, "IMAGE/PNG; charset=binary", "png"),
    ],
)
def test_validate_chat_product_image_ok(data, content_type, expected):
    assert product_images.validate_chat_product_image(data, content_type) == expected


@pytest.mark.parametrize(
    ("data", "content_type"),
    [
        (GIF_BYTES, "image/gif"),  # type not allowed
        (PNG_BYTES, "application/octet-stream"),
        (PNG_BYTES, None),
        (JPEG_BYTES, "image/png"),  # magic bytes don't match declared type
        (b"<svg></svg>", "image/png"),
        (b"", "image/png"),  # empty
        (b"\x89PNG\r\n\x1a\n" + b"\x00" * (2 * 1024 * 1024), "image/png"),  # > 2 MB
    ],
)
def test_validate_chat_product_image_rejects(data, content_type):
    with pytest.raises(product_images.ChatProductImageError):
        product_images.validate_chat_product_image(data, content_type)


def test_validate_chat_product_image_max_size_allowed():
    data = PNG_BYTES[:8] + b"\x00" * (2 * 1024 * 1024 - 8)
    assert product_images.validate_chat_product_image(data, "image/png") == "png"


def test_store_chat_product_image_uploads_to_s3_key():
    storage = MagicMock()
    image_id = product_images.store_chat_product_image(storage, "tenant-1", WEBP_BYTES, "image/webp")

    assert is_valid_chat_product_image_id(image_id)
    assert image_id.endswith(".webp")
    storage.upload_file.assert_called_once()
    file_obj, key = storage.upload_file.call_args.args
    assert key == f"chat-products/tenant-1/{image_id}"
    assert file_obj.read() == WEBP_BYTES
    assert storage.upload_file.call_args.kwargs == {"content_type": "image/webp"}


def test_store_chat_product_image_invalid_does_not_upload():
    storage = MagicMock()
    with pytest.raises(product_images.ChatProductImageError):
        product_images.store_chat_product_image(storage, "tenant-1", GIF_BYTES, "image/gif")
    storage.upload_file.assert_not_called()


def _s3_error(code):
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "HeadObject")


def test_get_chat_product_image_url_presigns_existing_object():
    storage = MagicMock(bucket_name="bucket")
    storage.generate_presigned_url.return_value = "https://s3.example/signed"

    url = product_images.get_chat_product_image_url(storage, "tenant-1", IMG_1)

    assert url == "https://s3.example/signed"
    storage.s3_client.head_object.assert_called_once_with(Bucket="bucket", Key=f"chat-products/tenant-1/{IMG_1}")
    storage.generate_presigned_url.assert_called_once_with(f"chat-products/tenant-1/{IMG_1}", expiration=3600)


@pytest.mark.parametrize("code", ["404", "NoSuchKey", "NotFound", "403"])
def test_get_chat_product_image_url_missing_object(code):
    storage = MagicMock(bucket_name="bucket")
    storage.s3_client.head_object.side_effect = _s3_error(code)
    assert product_images.get_chat_product_image_url(storage, "tenant-1", IMG_1) is None
    storage.generate_presigned_url.assert_not_called()


def test_get_chat_product_image_url_invalid_id_skips_s3():
    storage = MagicMock(bucket_name="bucket")
    assert product_images.get_chat_product_image_url(storage, "tenant-1", "../secret.png") is None
    storage.s3_client.head_object.assert_not_called()


def test_get_chat_product_image_url_unexpected_errors_raise():
    storage = MagicMock(bucket_name="bucket")
    storage.s3_client.head_object.side_effect = _s3_error("InternalError")
    with pytest.raises(ClientError):
        product_images.get_chat_product_image_url(storage, "tenant-1", IMG_1)

    with pytest.raises(RuntimeError):
        product_images.get_chat_product_image_url(MagicMock(bucket_name=""), "tenant-1", IMG_1)


# ---------------------------------------------------------------------------
# "I'm interested" taps: resolving the product, conversation storage, lead metadata
# ---------------------------------------------------------------------------


def _picked(pid, title, selected_at="2026-12-04T10:00:00+00:00"):
    return {"product_id": pid, "title": title, "selected_at": selected_at}


def test_resolve_product_click_by_id_ignores_client_title():
    products = _products("Solar Max 5kW", "Villa Deluxe")
    is_click, product = product_intent.resolve_product_click(
        products, "I'm interested in Solar Max 5kW", f"  {PID_2.upper()} "
    )
    assert is_click is True
    assert (product.product_id, product.title) == (PID_2, "Villa Deluxe")


def test_resolve_product_click_unknown_id_is_still_a_click():
    products = _products("Solar Max 5kW")
    assert product_intent.resolve_product_click(products, "I'm interested in Solar Max 5kW", PID_3) == (True, None)
    assert product_intent.resolve_product_click([], "anything", PID_1) == (True, None)


@pytest.mark.parametrize(
    "message",
    [
        "I'm interested in Solar Max 5kW",
        "  i'm INTERESTED in solar max 5KW  ",
        "I’m interested in Solar Max 5kW",  # curly apostrophe
        "I'm interested in Solar  Max 5kW",
    ],
)
def test_resolve_product_click_legacy_text(message):
    products = _products("Solar Max 5kW", "Villa Deluxe")
    for selected_product_id in (None, "", "   "):
        is_click, product = product_intent.resolve_product_click(products, message, selected_product_id)
        assert is_click is True
        assert product.product_id == PID_1


@pytest.mark.parametrize(
    "message",
    [
        "I'm interested in something else",
        "I'm interested in Solar Max 5kW and Villa Deluxe",
        "I'm interested in Solar Max 5kW?",
        "Tell me about Solar Max 5kW",
        "Im interested in Solar Max 5kW",
        "Solar Max 5kW",
        "",
        None,
    ],
)
def test_resolve_product_click_ordinary_messages(message):
    products = _products("Solar Max 5kW", "Villa Deluxe")
    assert product_intent.resolve_product_click(products, message, None) == (False, None)


def test_resolve_product_click_never_raises():
    class Exploding:
        def __iter__(self):
            raise RuntimeError("boom")

    assert product_intent.resolve_product_click(Exploding(), "I'm interested in A", None) == (False, None)


def test_record_product_selection_last_click_wins_and_dedupes():
    solar, villa = product_intent.build_product_cards(_products("Solar Max 5kW", "Villa Deluxe"))
    data = {"name": "Ravi", "Q1": "80k"}

    product_intent.record_product_selection(data, solar)
    product_intent.record_product_selection(data, villa)
    result = product_intent.record_product_selection(data, solar, selected_at="2026-12-04T10:00:00+00:00")

    assert result is data
    assert data["_selected_product"] == _picked(PID_1, "Solar Max 5kW")
    assert data["_products_of_interest"] == [
        {"product_id": PID_1, "title": "Solar Max 5kW"},
        {"product_id": PID_2, "title": "Villa Deluxe"},
    ]
    assert data["name"] == "Ravi" and data["Q1"] == "80k"  # other keys untouched


def test_record_product_selection_default_timestamp_is_utc_iso():
    (solar,) = product_intent.build_product_cards(_products("Solar Max 5kW"))
    data = product_intent.record_product_selection({}, solar)
    selected_at = datetime.fromisoformat(data["_selected_product"]["selected_at"])
    assert selected_at.utcoffset() == timedelta(0)
    assert abs(datetime.now(timezone.utc) - selected_at) < timedelta(minutes=1)


def test_product_lead_metadata_shapes():
    one = {"_selected_product": _picked(PID_1, "Solar Max 5kW"),
           "_products_of_interest": [{"product_id": PID_1, "title": "Solar Max 5kW"}]}
    assert product_intent.product_lead_metadata(one) == {
        "selected_product": {"label": "Chosen product", "answer": "Solar Max 5kW", "order": 0, "product_id": PID_1},
    }

    two = {"_selected_product": _picked(PID_2, "Villa Deluxe"),
           "_products_of_interest": [{"product_id": PID_1, "title": "Solar Max 5kW"},
                                     {"product_id": PID_2, "title": "Villa Deluxe"}]}
    assert product_intent.product_lead_metadata(two) == {
        "selected_product": {"label": "Chosen product", "answer": "Villa Deluxe", "order": 0, "product_id": PID_2},
        "products_of_interest": {"label": "Products of interest", "answer": "Solar Max 5kW, Villa Deluxe", "order": 0},
    }


@pytest.mark.parametrize(
    "data",
    [None, {}, {"name": "Ravi"}, {"_selected_product": "junk", "_products_of_interest": "junk"},
     {"_selected_product": {"product_id": PID_1}, "_products_of_interest": [None, 5]}],
)
def test_product_lead_metadata_empty_or_malformed(data):
    assert product_intent.product_lead_metadata(data) == {}


def test_product_selected_and_noted_messages_localized():
    assert product_intent.get_product_selected_message("en", "Solar Max") == "Great choice — Solar Max!"
    assert product_intent.get_product_selected_message("hi", "Solar Max") == "बढ़िया चुनाव — Solar Max!"
    assert product_intent.get_product_selected_message("ta", "Solar Max") == "சிறந்த தேர்வு — Solar Max!"
    assert product_intent.get_product_selected_message("fr", "Solar Max") == "Great choice — Solar Max!"
    assert product_intent.get_product_selected_message(None, "{weird} title") == "Great choice — {weird} title!"
    assert product_intent.get_product_noted_message("en").startswith("I've noted your interest")
    assert product_intent.get_product_noted_message("hi").startswith("मैंने आपकी रुचि")


# ---------------------------------------------------------------------------
# Chat route (app/routes/v1/chat.py) with in-memory conversations, leads and tenants
# ---------------------------------------------------------------------------

QUESTIONS = [
    {"id": "Q1", "label": "Budget", "instruction": "What's your budget?",
     "quick_replies": [{"id": "1", "text": "Under 50k"}, {"id": "2", "text": "50k+"}]},
    {"id": "Q2", "label": "Timeline", "instruction": "When do you plan to buy?"},
]
SOFT_DQ_PROMPT = "Based on what you shared, this might not be the right time. Would you like us to reconnect later?"
CONTACT_ASK = "To get started, could you please share your name and phone number?"
CONTACT = {"name": "Ravi", "phone": "9876543210"}


def _stub_module(monkeypatch, name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def _load_s3_machine_module(monkeypatch):
    """The real S3 state machine module (stub app.core.logging_config and the LLM service first)."""
    monkeypatch.setitem(
        sys.modules, "app.services.chat.text_cleaners",
        _load_module("_test_chat_products_text_cleaners", "app/services/chat/text_cleaners.py"),
    )
    return _load_module("_test_chat_products_s3_machine", "app/services/chat/s3_state_machine.py")


class _FakeConversations:
    """In-memory stand-in for the DynamoDB conversation service."""

    def __init__(self):
        self.conversations = {}
        self.messages = []
        self.extracted_updates = []
        self.state_updates = []

    def add(self, conversation):
        self.conversations[conversation.conversation_id] = conversation
        return conversation

    def get_conversation(self, conversation_id):
        conversation = self.conversations.get(conversation_id)
        return conversation.model_copy(deep=True) if conversation else None

    def create_conversation(self, tenant_id, user_identifier=None):
        conversation = Conversation(conversation_id=f"conv-new-{len(self.conversations)}", tenant_id=tenant_id)
        return self.add(conversation).model_copy(deep=True)

    def add_message(self, conversation_id, role, content, sources=[]):
        self.messages.append({"conversation_id": conversation_id, "role": role, "content": content})
        return Message(message_id=f"msg-{len(self.messages)}", conversation_id=conversation_id, role=role, content=content)

    def get_context_history(self, conversation_id, max_messages=10, truncate_length=500):
        messages = [m for m in self.messages if m["conversation_id"] == conversation_id][-max_messages:]
        return [{"role": m["role"], "content": m["content"][:truncate_length]} for m in messages]

    def update_extracted_data(self, conversation_id, data):
        self.extracted_updates.append(copy.deepcopy(data))
        self.conversations[conversation_id].extracted_lead_data = copy.deepcopy(data)

    def update_conversation_state(self, conversation_id, current_state, step_index, ignore_count=0, name_ask_count=0):
        self.state_updates.append(current_state)
        conversation = self.conversations[conversation_id]
        conversation.current_state = current_state
        conversation.current_step_index = step_index

    def mark_lead_captured(self, conversation_id, name="", phone=""):
        self.conversations[conversation_id].lead_captured = True

    def data(self, conversation_id="conv-1"):
        return self.conversations[conversation_id].extracted_lead_data


class _FakeLeads:
    """In-memory stand-in for the DynamoDB lead service (update_lead_details replaces fields, like the real one)."""

    def __init__(self):
        self.leads = {}

    def add(self, conversation_id, metadata, status=LeadStatus.QUALIFIED):
        lead = Lead(lead_id=f"lead-{len(self.leads) + 1}", tenant_id="t1", conversation_id=conversation_id,
                    name="Ravi", phone="9876543210", status=status, created_at=datetime.now(timezone.utc),
                    metadata=copy.deepcopy(metadata))
        self.leads[lead.lead_id] = lead
        return lead

    def create_lead(self, lead_create):
        data = lead_create.model_dump()
        data["status"] = data["status"] or LeadStatus.NEW
        lead = Lead(lead_id=f"lead-{len(self.leads) + 1}", created_at=datetime.now(timezone.utc), **copy.deepcopy(data))
        self.leads[lead.lead_id] = lead
        return lead

    def get_conversation_lead(self, conversation_id):
        lead = next((lead for lead in self.leads.values() if lead.conversation_id == conversation_id), None)
        return lead.model_copy(deep=True) if lead else None

    def update_lead_details(self, lead_id, updates):
        lead = self.leads[lead_id]
        for key, value in updates.items():
            if key in ("name", "phone", "message", "metadata") and value is not None:
                setattr(lead, key, copy.deepcopy(value))
        return lead

    def update_lead_status(self, lead_id, status):
        self.leads[lead_id].status = status
        return self.leads[lead_id]

    def only(self):
        assert len(self.leads) == 1
        return next(iter(self.leads.values()))


def _s3_result(**overrides):
    """Shape of S3StateMachineResult as the chat route reads it."""
    result = {
        "next_state": "s3_qualifying", "action": "adaptive_ask", "step_index": 0, "question_to_ask": None,
        "rag_query": None, "summary_data": None, "quick_replies": [], "show_actions": False,
        "extracted_data": {}, "increment_name_ask": False, "conversational_transition": None,
        "s3_lead_output": None,
    }
    result.update(overrides)
    return types.SimpleNamespace(**result)


@pytest.fixture
def chat_route(monkeypatch):
    """The real chat route module; services, state machines, LLM and CRM replaced with fakes."""
    conversations = _FakeConversations()
    leads = _FakeLeads()
    tenants = {}
    machines = {
        name: MagicMock(name=name)
        for name in ("state_machine", "s2_state_machine", "s3_state_machine", "s3_international_state_machine",
                     "s3_max_state_machine", "s3_mapping_state_machine")
    }
    lqc_evaluator = MagicMock(name="lqc_evaluator", **{"evaluate_criteria.return_value": True})
    push_lead_to_bitrix = MagicMock(name="push_lead_to_bitrix")

    _stub_module(monkeypatch, "app.core.logging_config", get_logger=logging.getLogger)
    _stub_module(
        monkeypatch, "app.services",
        conversation_service=conversations,
        tenant_service=types.SimpleNamespace(get_tenant=tenants.get, validate_api_key=lambda key: None),
        lead_service=leads,
    )
    _stub_module(monkeypatch, "app.services.ai.rag_service", rag_service=MagicMock(name="rag_service"))
    _stub_module(monkeypatch, "app.services.ai.llm_service", llm_service=MagicMock(name="llm_service"))
    _stub_module(monkeypatch, "app.services.chat",
                 s3_international_state_machine=machines["s3_international_state_machine"])
    # The real S3 phone rule and reserved key; the S3 machine itself is a mock
    s3_module = _load_s3_machine_module(monkeypatch)
    for name, machine in machines.items():
        _stub_module(monkeypatch, f"app.services.chat.{name}", **{name: machine})
    s3_stub = sys.modules["app.services.chat.s3_state_machine"]
    s3_stub.extract_indian_phone = s3_module.extract_indian_phone
    s3_stub.LAST_TRANSITION_KEY = s3_module.LAST_TRANSITION_KEY
    monkeypatch.setitem(sys.modules, "app.services.chat.product_intent", product_intent)
    _stub_module(monkeypatch, "app.services.lead.lqc_evaluator", lqc_evaluator=lqc_evaluator)
    _stub_module(monkeypatch, "app.services.crm.bitrix_service", push_lead_to_bitrix=push_lead_to_bitrix)
    _stub_module(monkeypatch, "app.utils.dependencies", get_current_user=lambda: None,
                 validate_tenant_access=MagicMock(name="validate_tenant_access"))

    module = _load_module("_test_chat_products_route", "app/routes/v1/chat.py")

    def set_tenant(plan="S3", status=TenantStatus.ACTIVE, **config):
        config.setdefault("qualification_questions", QUESTIONS)
        config.setdefault("chat_products", [{"product_id": PID_1, "title": "Solar Max 5kW"},
                                            {"product_id": PID_2, "title": "Villa Deluxe"}])
        tenants["t1"] = Tenant(tenant_id="t1", name="Acme", status=status,
                               config=TenantConfig(plan=plan, company_name="Acme", **config))
        return tenants["t1"]

    def start(state="s3_qualifying", step=0, data=None, lead_captured=False, bot_message="What's your budget?"):
        conversations.add(Conversation(
            conversation_id="conv-1", tenant_id="t1", current_state=state, current_step_index=step,
            extracted_lead_data=copy.deepcopy(CONTACT if data is None else data), lead_captured=lead_captured,
        ))
        if bot_message:
            conversations.add_message("conv-1", "assistant", bot_message)

    def send(query, selected_product_id=None, conversation_id="conv-1"):
        request = ChatRequest(query=query, tenant_id="t1", conversation_id=conversation_id,
                              selected_product_id=selected_product_id)
        return asyncio.run(module.chat(request, api_key=None))

    set_tenant()
    return types.SimpleNamespace(
        module=module, conversations=conversations, leads=leads, s3=machines["s3_state_machine"],
        s2=machines["s2_state_machine"], lqc=lqc_evaluator, bitrix=push_lead_to_bitrix,
        set_tenant=set_tenant, start=start, send=send,
    )


def test_click_in_s3_qualifying_is_not_recorded_as_answer(chat_route):
    chat_route.start(state="s3_qualifying", step=0)

    response = chat_route.send("I'm interested in Solar Max 5kW", selected_product_id=PID_1)

    chat_route.s3.process_message.assert_not_called()
    assert response.answer == "Great choice — Solar Max 5kW!\n\nWhat's your budget?"
    assert response.quick_replies == ["Under 50k", "50k+"]
    assert (response.current_state, response.current_step_index, response.total_steps) == ("s3_qualifying", 0, 2)
    assert response.products == []

    data = chat_route.conversations.data()
    assert "Q1" not in data  # the tap is not the budget answer
    assert data["name"] == "Ravi" and data["phone"] == "9876543210"
    assert {k: v for k, v in data["_selected_product"].items() if k != "selected_at"} == {
        "product_id": PID_1, "title": "Solar Max 5kW"}
    assert data["_products_of_interest"] == [{"product_id": PID_1, "title": "Solar Max 5kW"}]
    conversation = chat_route.conversations.conversations["conv-1"]
    assert (conversation.current_state, conversation.current_step_index) == ("s3_qualifying", 0)
    assert chat_route.conversations.state_updates == []
    # Both turns are in the transcript
    assert chat_route.conversations.messages[-2:] == [
        {"conversation_id": "conv-1", "role": "user", "content": "I'm interested in Solar Max 5kW"},
        {"conversation_id": "conv-1", "role": "assistant", "content": response.answer},
    ]


def test_second_click_replaces_selected_product(chat_route):
    chat_route.start(state="s3_qualifying", step=0)

    chat_route.send("I'm interested in Solar Max 5kW", selected_product_id=PID_1)
    response = chat_route.send("I'm interested in Villa Deluxe", selected_product_id=PID_2)

    chat_route.s3.process_message.assert_not_called()
    # The earlier acknowledgement is not repeated in front of the question
    assert response.answer == "Great choice — Villa Deluxe!\n\nWhat's your budget?"
    data = chat_route.conversations.data()
    assert data["_selected_product"]["product_id"] == PID_2
    assert data["_selected_product"]["title"] == "Villa Deluxe"
    assert data["_products_of_interest"] == [
        {"product_id": PID_1, "title": "Solar Max 5kW"},
        {"product_id": PID_2, "title": "Villa Deluxe"},
    ]

    chat_route.send("I'm interested in Solar Max 5kW", selected_product_id=PID_1)
    data = chat_route.conversations.data()
    assert data["_selected_product"]["product_id"] == PID_1  # last click wins
    assert [p["product_id"] for p in data["_products_of_interest"]] == [PID_1, PID_2]  # no duplicates


def test_legacy_click_without_product_id(chat_route):
    chat_route.start(state="s3_qualifying", step=0)

    response = chat_route.send("i’m interested in villa deluxe")

    chat_route.s3.process_message.assert_not_called()
    assert response.answer == "Great choice — Villa Deluxe!\n\nWhat's your budget?"
    assert chat_route.conversations.data()["_selected_product"]["product_id"] == PID_2


def test_unknown_product_id_saves_nothing_and_skips_state_machine(chat_route):
    chat_route.start(state="s3_qualifying", step=0)

    response = chat_route.send("I'm interested in Old Product", selected_product_id=PID_3)

    chat_route.s3.process_message.assert_not_called()
    assert response.answer == "What's your budget?"
    assert response.quick_replies == ["Under 50k", "50k+"]
    assert chat_route.conversations.extracted_updates == []
    assert "_selected_product" not in chat_route.conversations.data()
    assert chat_route.conversations.messages[-1]["content"] == "What's your budget?"


def test_click_in_soft_dq_does_not_disqualify(chat_route):
    chat_route.start(state="s3_soft_dq", step=3, bot_message=SOFT_DQ_PROMPT)

    response = chat_route.send("I'm interested in Solar Max 5kW", selected_product_id=PID_1)

    chat_route.s3.process_message.assert_not_called()
    assert response.answer == f"Great choice — Solar Max 5kW!\n\n{SOFT_DQ_PROMPT}"
    assert response.current_state == "s3_soft_dq"
    assert response.quick_replies == []
    assert "_s3_status" not in chat_route.conversations.data()
    assert chat_route.conversations.conversations["conv-1"].current_state == "s3_soft_dq"
    assert chat_route.leads.leads == {}


def test_click_in_contact_reasks_for_contact(chat_route):
    chat_route.start(state="contact", step=0, data={}, bot_message=CONTACT_ASK)

    response = chat_route.send("I'm interested in Villa Deluxe", selected_product_id=PID_2)

    chat_route.s3.process_message.assert_not_called()
    assert response.answer == f"Great choice — Villa Deluxe!\n\n{CONTACT_ASK}"
    assert response.current_state == "contact"
    assert chat_route.conversations.data()["_selected_product"]["product_id"] == PID_2


def test_click_as_first_message_asks_for_contact(chat_route):
    chat_route.start(state="greeting", step=0, data={}, bot_message=None)

    response = chat_route.send("I'm interested in Villa Deluxe", selected_product_id=PID_2)

    chat_route.s3.process_message.assert_not_called()
    assert response.answer == f"Great choice — Villa Deluxe!\n\n{CONTACT_ASK}"


def test_click_after_product_request_does_not_stack_intro(chat_route):
    chat_route.start(state="contact", step=0, data={}, bot_message=CONTACT_ASK)

    shown = chat_route.send("what products do you have?")
    clicked = chat_route.send("I'm interested in Solar Max 5kW", selected_product_id=PID_1)
    shown_again = chat_route.send("show me your products again")

    chat_route.s3.process_message.assert_not_called()
    intro = "Here's what we offer — tap one to know more."
    assert shown.answer == f"{intro}\n\n{CONTACT_ASK}"
    assert [c.product_id for c in shown.products] == [PID_1, PID_2]
    assert clicked.answer == f"Great choice — Solar Max 5kW!\n\n{CONTACT_ASK}"
    assert clicked.products == []
    assert shown_again.answer == f"{intro}\n\n{CONTACT_ASK}"


@pytest.mark.parametrize("answer", ["Custom builds", "Ready-built models", "Not sure, suggest one"])
def test_s3_qualifying_answers_with_product_words_reach_state_machine(chat_route, answer):
    # Intercepting these in s3_qualifying repeated the same question forever
    chat_route.start(state="s3_qualifying", step=0)
    chat_route.s3.process_message.return_value = _s3_result(
        step_index=1, question_to_ask="When do you plan to buy?",
        extracted_data={**CONTACT, "Q1": answer},
    )

    chat_route.send(answer)

    chat_route.s3.process_message.assert_called_once()


def test_click_never_falls_through_when_saving_the_reply_fails(chat_route, monkeypatch):
    chat_route.start(state="s3_qualifying", step=0)
    real_add_message = chat_route.conversations.add_message

    def add_message(conversation_id, role, content, sources=[]):
        if role == "assistant":
            raise RuntimeError("DynamoDB throttled")
        return real_add_message(conversation_id, role, content, sources)

    monkeypatch.setattr(chat_route.conversations, "add_message", add_message)

    response = chat_route.send("I'm interested in Solar Max 5kW", selected_product_id=PID_1)

    chat_route.s3.process_message.assert_not_called()  # the tap is not recorded as the budget
    assert response.answer == "Great choice — Solar Max 5kW!"
    assert response.current_state == "s3_qualifying"
    data = chat_route.conversations.data()
    assert "Q1" not in data
    assert data["_selected_product"]["product_id"] == PID_1


def test_click_after_lead_captured_merges_into_lead_metadata(chat_route):
    existing = {
        "name": "Ravi", "phone": "9876543210",
        "q1": {"label": "Budget", "answer": "80k", "order": 1},
        "s3_lead_output": {"lead_priority": "High"},
        "call_requested": True,
        "call_booking": {"slot": "2026-12-05T10:00"},
    }
    chat_route.start(state="completed", step=2, lead_captured=True,
                     data={**CONTACT, "Q1": "80k"}, bot_message="Thank you! Here's what I've noted: ...")
    lead = chat_route.leads.add("conv-1", existing)

    first = chat_route.send("I'm interested in Solar Max 5kW", selected_product_id=PID_1)
    second = chat_route.send("I'm interested in Villa Deluxe", selected_product_id=PID_2)

    chat_route.s3.process_message.assert_not_called()
    assert first.answer == (
        "Great choice — Solar Max 5kW! I've noted your interest, and our team will share the details with you."
    )
    assert second.current_state == "completed" and second.quick_replies == []
    metadata = chat_route.leads.leads[lead.lead_id].metadata
    assert metadata == {
        **existing,
        "selected_product": {"label": "Chosen product", "answer": "Villa Deluxe", "order": 0, "product_id": PID_2},
        "products_of_interest": {"label": "Products of interest", "answer": "Solar Max 5kW, Villa Deluxe", "order": 0},
    }


def test_lead_created_with_selected_product(chat_route):
    chat_route.set_tenant(lead_qualification_criteria="Budget above 50k")
    picked = {
        **CONTACT, "Q1": "80k",
        "_selected_product": _picked(PID_2, "Villa Deluxe"),
        "_products_of_interest": [{"product_id": PID_1, "title": "Solar Max 5kW"},
                                  {"product_id": PID_2, "title": "Villa Deluxe"}],
        "_last_transition": "No worries, let's move on.",
    }
    chat_route.start(state="s3_qualifying", step=1, data=picked, bot_message="When do you plan to buy?")
    summary = {**CONTACT, "q1": {"label": "Budget", "answer": "80k", "order": 1},
               "q2": {"label": "Timeline", "answer": "3 months", "order": 2}}
    chat_route.s3.process_message.side_effect = lambda conversation, user_message, tenant_config, history: _s3_result(
        next_state="completed", action="show_summary", step_index=2, summary_data=summary, show_actions=True,
        s3_lead_output={"lead_priority": "High"},
        extracted_data={**conversation.extracted_lead_data, "Q2": "3 months"},
    )

    response = chat_route.send("In 3 months")

    chat_route.s3.process_message.assert_called_once()
    assert "lead_captured" in response.suggested_actions
    lead = chat_route.leads.only()
    assert lead.status == LeadStatus.QUALIFIED
    assert lead.metadata["selected_product"] == {
        "label": "Chosen product", "answer": "Villa Deluxe", "order": 0, "product_id": PID_2,
    }
    assert lead.metadata["products_of_interest"] == {
        "label": "Products of interest", "answer": "Solar Max 5kW, Villa Deluxe", "order": 0,
    }
    assert lead.metadata["q2"] == summary["q2"] and lead.metadata["s3_lead_output"] == {"lead_priority": "High"}
    # Reserved conversation keys never reach the lead as-is
    assert not any(key.startswith("_") for key in lead.metadata)
    assert chat_route.bitrix.call_args.kwargs["metadata"]["selected_product"]["answer"] == "Villa Deluxe"
    # ... and they stay on the conversation
    assert chat_route.conversations.data()["_selected_product"]["product_id"] == PID_2


def test_lead_created_without_click_has_no_product_keys(chat_route):
    chat_route.start(state="s3_qualifying", step=1, data={**CONTACT, "Q1": "80k"}, bot_message="When?")
    chat_route.s3.process_message.return_value = _s3_result(
        next_state="completed", action="show_summary", step_index=2, summary_data=dict(CONTACT),
        extracted_data={**CONTACT, "Q1": "80k", "Q2": "soon"},
    )

    chat_route.send("soon")

    metadata = chat_route.leads.only().metadata
    assert "selected_product" not in metadata and "products_of_interest" not in metadata


def test_lead_update_after_capture_merges_metadata(chat_route):
    existing = {
        "name": "Ravi", "phone": "9876543210",
        "q1": {"label": "Budget", "answer": "80k", "order": 1},
        "call_requested": True,
        "call_booking": {"slot": "2026-12-05T10:00"},
        "selected_product": {"label": "Chosen product", "answer": "Villa Deluxe", "order": 0, "product_id": PID_2},
    }
    chat_route.start(state="completed", step=2, lead_captured=True, data={**CONTACT, "Q1": "80k"})
    lead = chat_route.leads.add("conv-1", existing)
    new_summary = {"name": "Ravi", "phone": "9123456789", "q1": {"label": "Budget", "answer": "90k", "order": 1}}
    chat_route.s3.process_message.return_value = _s3_result(
        next_state="completed", action="show_summary", step_index=2, summary_data=new_summary,
        extracted_data={**CONTACT, "Q1": "90k", "phone": "9123456789"},
        s3_lead_output={"lead_priority": "Medium"},
    )

    chat_route.send("my new number is 9123456789")

    updated = chat_route.leads.leads[lead.lead_id]
    assert updated.phone == "9123456789"
    assert updated.metadata == {
        **existing, **new_summary, "s3_lead_output": {"lead_priority": "Medium"},
    }
    assert updated.metadata["call_requested"] is True
    assert updated.metadata["selected_product"]["product_id"] == PID_2


def test_paused_tenant_click_is_not_handled(chat_route):
    chat_route.set_tenant(status=TenantStatus.PAUSED)
    chat_route.start(state="s3_qualifying", step=0)

    response = chat_route.send("I'm interested in Solar Max 5kW", selected_product_id=PID_1)

    assert response.current_state == "paused"
    assert chat_route.conversations.extracted_updates == []


def test_click_reply_is_s3_only(chat_route):
    for plan in ("S1", "S2", "S3_INTERNATIONAL", "S3_MAX", "S3_MAPPING"):
        tenant = chat_route.set_tenant(plan=plan)
        conversation = Conversation(conversation_id="conv-1", tenant_id="t1", current_state="qualifying")
        request = ChatRequest(query="I'm interested in Solar Max 5kW", tenant_id="t1", selected_product_id=PID_1)
        assert chat_route.module._product_click_reply(conversation, tenant.config, request, 2) is None


def test_chat_request_selected_product_id_is_optional():
    assert ChatRequest(query="hi", tenant_id="t1").selected_product_id is None
    assert ChatRequest(query="hi", tenant_id="t1", selected_product_id=PID_1).selected_product_id == PID_1


# ---------------------------------------------------------------------------
# S3: the product cards follow the visitor's contact details
# ---------------------------------------------------------------------------

INTRO = "Here's what we offer — tap one to know more."
CONTACT_TRANSITION = "Perfect! Let's learn more about what you're looking for. "
FIRST_QUESTION = "What's your budget?"


def _first_question(**overrides):
    """S3 result of the turn that takes the contact details and asks the first qualification question."""
    result = dict(next_state="s3_qualifying", action="ask_question", step_index=0, question_to_ask=FIRST_QUESTION,
                  conversational_transition=CONTACT_TRANSITION, quick_replies=["Under 50k", "50k+"],
                  extracted_data=dict(CONTACT))
    result.update(overrides)
    return _s3_result(**result)


def _shown(response):
    """The answer as the chat client displays it: it strips the conversational transition by prefix."""
    answer = response.answer.strip()
    transition = response.conversational_transition
    if transition and answer.startswith(transition):
        answer = answer[len(transition):].strip()
    return answer


@pytest.fixture
def contact_turn(chat_route, monkeypatch):
    # The first question is asked as-is (no LLM rephrasing)
    monkeypatch.setattr(chat_route.module, "_generate_question_response", lambda question, **_: question)
    return chat_route


def test_products_follow_contact_form_submission(contact_turn):
    products = [{"product_id": pid, "title": title}
                for pid, title in ((PID_1, "Solar Max 5kW"), (PID_2, "Villa Deluxe"), (PID_3, "Eco Home"))]
    tenant = contact_turn.set_tenant(chat_products=products)
    contact_turn.start(state="contact", step=0, data={}, bot_message=CONTACT_ASK)
    contact_turn.s3.process_message.return_value = _first_question()

    response = contact_turn.send("Ravi, 9876543210")

    contact_turn.s3.process_message.assert_called_once()
    assert response.products == product_intent.build_product_cards(tenant.config.chat_products)
    assert [c.product_id for c in response.products] == [PID_1, PID_2, PID_3]
    # Composed like a product-intent reply: the transition stays first so the client can strip it
    assert response.answer == f"{CONTACT_TRANSITION}\n\n{INTRO}\n\n{FIRST_QUESTION}"
    assert _shown(response) == f"{INTRO}\n\n{FIRST_QUESTION}"
    assert (response.current_state, response.quick_replies) == ("s3_qualifying", ["Under 50k", "50k+"])
    assert contact_turn.conversations.data()["phone"] == "9876543210"


def test_products_follow_contact_typed_in_greeting(contact_turn):
    contact_turn.start(state="greeting", step=0, data={}, bot_message=None)
    contact_turn.s3.process_message.return_value = _first_question(conversational_transition="Thanks, Ravi! ")

    response = contact_turn.send("Hi, I'm Ravi, 9876543210")

    assert [c.product_id for c in response.products] == [PID_1, PID_2]
    assert response.answer == f"Thanks, Ravi! \n\n{INTRO}\n\n{FIRST_QUESTION}"
    assert _shown(response) == f"{INTRO}\n\n{FIRST_QUESTION}"


def test_products_follow_name_given_after_phone(contact_turn):
    # Phone first: S3 stays in "contact" to ask the name; the cards come with the first question
    contact_turn.start(state="greeting", step=0, data={}, bot_message=None)
    contact_turn.s3.process_message.side_effect = [
        _s3_result(next_state="contact", action="ask_name", question_to_ask="Got it! And your name?",
                   extracted_data={"phone": "9876543210"}, increment_name_ask=True),
        _first_question(),
    ]

    asked_name = contact_turn.send("9876543210")
    first_question = contact_turn.send("Ravi")

    assert (asked_name.answer, asked_name.products) == ("Got it! And your name?", [])
    assert [c.product_id for c in first_question.products] == [PID_1, PID_2]
    assert _shown(first_question) == f"{INTRO}\n\n{FIRST_QUESTION}"


@pytest.mark.parametrize("state, result", [
    # Phone changed once the chat is over
    ("completed", dict(next_state="completed", action="show_summary", summary_data=dict(CONTACT, phone="9123456789"))),
    # Mid-qualification
    ("s3_qualifying", dict(action="ask_question", step_index=1, question_to_ask="When do you plan to buy?")),
    # Back from the soft-disqualify prompt
    ("s3_soft_dq", dict(action="ask_question", step_index=1, question_to_ask="When do you plan to buy?",
                        conversational_transition="Great, let's continue then! ")),
])
def test_products_not_reshown_once_contact_is_on_file(contact_turn, state, result):
    contact_turn.start(state=state, step=0)  # name + phone already on file
    contact_turn.s3.process_message.return_value = _s3_result(
        **result, extracted_data={**CONTACT, "phone": "9123456789"})

    response = contact_turn.send("my new number is 9123456789")

    contact_turn.s3.process_message.assert_called_once()
    assert response.products == []
    assert INTRO not in response.answer


def test_no_products_when_contact_completes_the_chat(contact_turn):
    # No qualification questions: the contact reply is the summary and the chat is over
    contact_turn.set_tenant(qualification_questions=[])
    contact_turn.start(state="contact", step=0, data={}, bot_message=CONTACT_ASK)
    contact_turn.s3.process_message.return_value = _s3_result(
        next_state="completed", action="show_summary", summary_data=dict(CONTACT), show_actions=True,
        extracted_data=dict(CONTACT))

    response = contact_turn.send("Ravi, 9876543210")

    assert response.products == []
    assert INTRO not in response.answer
    assert response.show_actions is True and "lead_captured" in response.suggested_actions


@pytest.mark.parametrize("plan, chat_products", [
    ("S3", []),
    ("S1", None),
    ("S2", None),
    ("S3_INTERNATIONAL", None),
])
def test_no_products_after_contact_without_products_or_outside_s3(contact_turn, plan, chat_products):
    tenant = {"plan": plan} if chat_products is None else {"plan": plan, "chat_products": chat_products}
    contact_turn.set_tenant(**tenant)
    contact_turn.start(state="contact", step=0, data={}, bot_message=CONTACT_ASK)
    machine = {"S1": "state_machine", "S2": "s2_state_machine", "S3": "s3_state_machine",
               "S3_INTERNATIONAL": "s3_international_state_machine"}[plan]
    getattr(contact_turn.module, machine).process_message.return_value = _first_question()

    response = contact_turn.send("Ravi, 9876543210")

    assert response.products == []
    assert response.answer == f"{CONTACT_TRANSITION} {FIRST_QUESTION}"


def test_click_after_products_follow_contact(contact_turn):
    contact_turn.start(state="contact", step=0, data={}, bot_message=CONTACT_ASK)
    contact_turn.s3.process_message.return_value = _first_question()

    shown = contact_turn.send("Ravi, 9876543210")
    clicked = contact_turn.send("I'm interested in Villa Deluxe", selected_product_id=PID_2)

    contact_turn.s3.process_message.assert_called_once()  # the tap is not taken as the budget
    assert [c.product_id for c in shown.products] == [PID_1, PID_2]
    # The intro is shown, not saved: the transcript keeps the question as asked (transition included)
    saved = [m["content"] for m in contact_turn.conversations.messages if m["role"] == "assistant"]
    assert saved == [CONTACT_ASK, f"{CONTACT_TRANSITION} {FIRST_QUESTION}", clicked.answer]
    # ... so the click repeats the pending question without the intro stacked in front of it,
    # nor the transition the client hid the first time
    assert clicked.answer == f"Great choice — Villa Deluxe!\n\n{FIRST_QUESTION}"
    assert INTRO not in clicked.answer
    assert (clicked.products, clicked.quick_replies) == ([], ["Under 50k", "50k+"])
    assert contact_turn.conversations.data()["_selected_product"]["product_id"] == PID_2


@pytest.mark.parametrize("transition", [
    "No worries, let's move on. ",
    "Great, let's continue then! ",
    "उत्तम! आइए आप जो खोज रहे हैं उसके बारे में और जानें।. ",
])
def test_click_repeats_question_without_its_transition(contact_turn, transition):
    contact_turn.start(state="s3_qualifying", step=0)
    contact_turn.s3.process_message.return_value = _s3_result(
        action="ask_question", step_index=1, question_to_ask="When do you plan to buy?",
        conversational_transition=transition, extracted_data={**CONTACT, "Q1": "Not provided"})

    contact_turn.send("hmm")
    clicked = contact_turn.send("I'm interested in Villa Deluxe", selected_product_id=PID_2)
    clicked_again = contact_turn.send("I'm interested in Solar Max 5kW", selected_product_id=PID_1)

    contact_turn.s3.process_message.assert_called_once()
    assert clicked.answer == "Great choice — Villa Deluxe!\n\nWhen do you plan to buy?"
    assert clicked_again.answer == "Great choice — Solar Max 5kW!\n\nWhen do you plan to buy?"
    # The transcript keeps the question as asked (the S3 LLM reads it)
    saved = [m["content"] for m in contact_turn.conversations.messages if m["role"] == "assistant"]
    assert saved[1] == f"{transition} When do you plan to buy?"


def test_transition_note_follows_the_latest_reply(contact_turn):
    def reply(**result):
        # Like the real machine: the conversation's data comes back, reserved keys included
        return lambda conversation, user_message, tenant_config, history: _s3_result(
            **result, extracted_data={**conversation.extracted_lead_data, "Q1": "Not provided"})

    contact_turn.start(state="s3_qualifying", step=0)
    contact_turn.s3.process_message.side_effect = reply(
        action="ask_question", step_index=0, question_to_ask=FIRST_QUESTION,
        conversational_transition="No worries, let's move on. ")
    contact_turn.send("hmm")
    assert contact_turn.conversations.data()["_last_transition"] == "No worries, let's move on."

    # A reply without a transition (here the LLM merged one into the question) clears the note,
    # so the click repeats that reply whole
    merged = f"No worries, let's move on. {FIRST_QUESTION}"
    contact_turn.s3.process_message.side_effect = reply(action="adaptive_ask", step_index=0, question_to_ask=merged)
    contact_turn.send("hmm")
    clicked = contact_turn.send("I'm interested in Villa Deluxe", selected_product_id=PID_2)

    assert "_last_transition" not in contact_turn.conversations.data()
    assert clicked.answer == f"Great choice — Villa Deluxe!\n\n{merged}"


def test_product_request_with_contact_gets_cards_once(contact_turn):
    contact_turn.start(state="greeting", step=0, data={}, bot_message=None)
    contact_turn.s3.process_message.return_value = _first_question()

    response = contact_turn.send("I'm Ravi, 9876543210 - show me your products")

    contact_turn.s3.process_message.assert_called_once()
    assert [c.product_id for c in response.products] == [PID_1, PID_2]
    assert response.answer == f"{CONTACT_TRANSITION}\n\n{INTRO}\n\n{FIRST_QUESTION}"
    assert response.answer.count(INTRO) == 1


def test_product_request_with_phone_in_contact_saves_contact(contact_turn):
    # Not intercepted as a product request mid-contact: that dropped the name and phone
    contact_turn.start(state="contact", step=0, data={}, bot_message=CONTACT_ASK)
    contact_turn.s3.process_message.return_value = _first_question()

    response = contact_turn.send("Ravi, 9876543210, show me your products")

    contact_turn.s3.process_message.assert_called_once()
    data = contact_turn.conversations.data()
    assert (data["name"], data["phone"]) == ("Ravi", "9876543210")
    assert contact_turn.conversations.conversations["conv-1"].current_state == "s3_qualifying"
    # Cards once, intro once, then the first question
    assert [c.product_id for c in response.products] == [PID_1, PID_2]
    assert response.answer == f"{CONTACT_TRANSITION}\n\n{INTRO}\n\n{FIRST_QUESTION}"
    assert response.answer.count(INTRO) == 1
    assert _shown(response) == f"{INTRO}\n\n{FIRST_QUESTION}"
    assert (response.current_state, response.quick_replies) == ("s3_qualifying", ["Under 50k", "50k+"])


@pytest.mark.parametrize("message", [
    "show me your products",
    "Ravi here, show me your products",
    "my number is 12345, show me your products",  # not a phone under S3's rule
])
def test_product_request_without_phone_in_contact_reasks_for_contact(contact_turn, message):
    contact_turn.start(state="contact", step=0, data={}, bot_message=CONTACT_ASK)

    response = contact_turn.send(message)

    contact_turn.s3.process_message.assert_not_called()
    assert [c.product_id for c in response.products] == [PID_1, PID_2]
    assert response.answer == f"{INTRO}\n\n{CONTACT_ASK}"
    assert response.current_state == "contact"
    assert contact_turn.conversations.extracted_updates == []


def test_products_after_contact_guards(chat_route, monkeypatch):
    config = chat_route.set_tenant().config
    attach = chat_route.module._attach_products_after_contact

    def reply(state="s3_qualifying"):
        return ChatResponse(answer=FIRST_QUESTION, conversation_id="conv-1", message_id="m", current_state=state)

    assert len(attach(reply(), config, "contact", "ask_question", CONTACT).products) == 2
    assert len(attach(reply(), config, "greeting", "ask_question", CONTACT).products) == 2
    assert attach(reply(), config, "s3_qualifying", "ask_question", CONTACT).products == []  # contact already in
    assert attach(reply(), config, "contact", "answer_and_ask", CONTACT).products == []  # not the first question
    assert attach(reply("completed"), config, "contact", "ask_question", CONTACT).products == []
    assert attach(reply("contact"), config, "contact", "ask_question", CONTACT).products == []
    assert attach(reply(), config, "contact", "ask_question", {"name": "Ravi"}).products == []  # no phone
    assert attach(reply(), config, "contact", "ask_question", None).products == []

    # Failure-safe: the reply goes out unchanged
    def explode(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(chat_route.module, "attach_chat_products", explode)
    unchanged = attach(reply(), config, "contact", "ask_question", CONTACT)
    assert (unchanged.answer, unchanged.products) == (FIRST_QUESTION, [])


def test_attach_chat_products_force_skips_intent_check():
    forced = product_intent.attach_chat_products(_response("Q?"), _products("A", "B"), "Ravi, 9876543210", "en",
                                                 force=True)
    assert [c.title for c in forced.products] == ["A", "B"]
    assert forced.answer == f"{INTRO}\n\nQ?"
    assert product_intent.attach_chat_products(_response("Q?"), [], "x", "en", force=True).products == []
    assert product_intent.attach_chat_products(_response("Q?"), _products("A"), "Ravi, 9876543210", "en").products == []


# ---------------------------------------------------------------------------
# Real S3 state machine: the reserved product keys survive its handlers and stay out of
# question answers and the summary (LLM replaced with a mock)
# ---------------------------------------------------------------------------


@pytest.fixture
def s3_machine(monkeypatch):
    llm = MagicMock(name="llm_service")
    llm.generate_response.return_value = "80k"
    llm.analyze_lead_priority.return_value = {
        "lead_priority": "Medium", "reasoning_summary": "ok", "key_objections": [], "recommended_next_step": "call",
    }
    _stub_module(monkeypatch, "app.core.logging_config", get_logger=logging.getLogger)
    _stub_module(monkeypatch, "app.services.ai.llm_service", llm_service=llm)
    return _load_s3_machine_module(monkeypatch).S3ChatStateMachine(), llm


def test_s3_handlers_keep_product_keys(s3_machine):
    machine, llm = s3_machine
    config = TenantConfig(plan="S3", qualification_questions=QUESTIONS)
    reserved = {
        "_selected_product": _picked(PID_2, "Villa Deluxe"),
        "_products_of_interest": [{"product_id": PID_1, "title": "Solar Max 5kW"},
                                  {"product_id": PID_2, "title": "Villa Deluxe"}],
    }
    conversation = Conversation(conversation_id="c", tenant_id="t1", current_state="s3_qualifying",
                                current_step_index=0, extracted_lead_data={**CONTACT, **copy.deepcopy(reserved)})

    answered = machine.process_message(conversation, "Around 80k", config, history=[])
    assert (answered.action, answered.step_index) == ("adaptive_ask", 1)  # budget not skipped/derailed
    assert answered.extracted_data["Q1"] == "80k"
    assert {k: answered.extracted_data[k] for k in reserved} == reserved

    soft_dq = conversation.model_copy(update={"current_state": "s3_soft_dq",
                                              "extracted_lead_data": answered.extracted_data})
    resumed = machine.process_message(soft_dq, "yes, continue", config, history=[])
    assert resumed.next_state == "s3_qualifying"
    assert {k: resumed.extracted_data[k] for k in reserved} == reserved

    closed = machine.process_message(soft_dq, "no thanks", config, history=[])
    assert closed.next_state == "completed"
    assert {k: closed.extracted_data[k] for k in reserved} == reserved
    assert set(closed.summary_data) == {"name", "phone", "q1", "q2"}  # no product keys in the summary
    sent = llm.analyze_lead_priority.call_args.kwargs["extracted_data"]
    assert json.loads(json.dumps(sent))["_selected_product"]["title"] == "Villa Deluxe"  # prompt JSON still works


def test_s3_transition_note_stays_out_of_lead_priority_input_and_summary(s3_machine):
    machine, llm = s3_machine
    config = TenantConfig(plan="S3", qualification_questions=QUESTIONS)
    conversation = Conversation(conversation_id="c", tenant_id="t1", current_state="s3_soft_dq", current_step_index=1,
                                extracted_lead_data={**CONTACT, "Q1": "80k",
                                                     "_last_transition": "Great, let's continue then!"})

    closed = machine.process_message(conversation, "no thanks", config, history=[])

    assert closed.next_state == "completed"
    sent = llm.analyze_lead_priority.call_args.kwargs["extracted_data"]
    assert "_last_transition" not in sent and sent["Q1"] == "80k"
    assert set(closed.summary_data) == {"name", "phone", "q1", "q2"}
