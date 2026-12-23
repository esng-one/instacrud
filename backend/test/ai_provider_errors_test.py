"""AI provider failures map to honest statuses, and OpenAI calls use the token cap current models accept.

The endpoint test patches the provider client in-process, so it only runs in mock mode.
"""

import secrets

import anthropic
import httpx
import openai
import pytest
from fastapi import HTTPException
from langchain_core.messages import AIMessage, HumanMessage

from conftest import delete_users
from instacrud.ai.ai_service import AiServiceClient
from instacrud.ai.ai_service_completion import CompletionMixin, output_token_cap
from instacrud.api import ai_api
from instacrud.api.ai_api import provider_error
from instacrud.api.system_api import pwd_context
from instacrud.model.system_model import AiModel, AiServiceProvider, Role, User

_REQUEST = httpx.Request("POST", "https://provider.invalid/v1/chat/completions")
_LEAK = "org-SECRET-account-id"


def _openai_status(status: int) -> openai.APIStatusError:
    response = httpx.Response(status, request=_REQUEST)
    return openai.APIStatusError(f"upstream said {status} for {_LEAK}", response=response, body=None)


def _anthropic_status(status: int) -> anthropic.APIStatusError:
    response = httpx.Response(status, request=_REQUEST)
    return anthropic.APIStatusError(f"upstream said {status} for {_LEAK}", response=response, body=None)


@pytest.mark.parametrize("make_status", [_openai_status, _anthropic_status])
@pytest.mark.parametrize("upstream,expected", [
    (400, 400), (413, 400), (422, 400),
    (401, 502), (403, 502), (404, 502),
    (429, 503),
    (500, 502), (529, 502),
])
def test_provider_status_errors_map_to_honest_statuses(make_status, upstream, expected):
    err = provider_error("Completion", make_status(upstream))
    assert isinstance(err, HTTPException)
    assert err.status_code == expected
    assert _LEAK not in err.detail
    assert err.detail.startswith("Completion failed: ")


@pytest.mark.parametrize("exc,expected", [
    (openai.APITimeoutError(request=_REQUEST), 504),
    (anthropic.APITimeoutError(request=_REQUEST), 504),
    (openai.APIConnectionError(request=_REQUEST), 502),
    (anthropic.APIConnectionError(request=_REQUEST), 502),
    (openai.OpenAIError(f"The api_key client option must be set ({_LEAK})"), 503),
    (anthropic.AnthropicError(f"Could not resolve authentication method ({_LEAK})"), 503),
    (RuntimeError(f"something internal {_LEAK}"), 500),
])
def test_provider_transport_and_config_errors(exc, expected):
    err = provider_error("Chat", exc)
    assert err.status_code == expected
    assert _LEAK not in err.detail


def _openai_model(identifier: str, reasoning: bool = True) -> AiModel:
    return AiModel.model_construct(service=AiServiceProvider.OPEN_AI, name=identifier, model_identifier=identifier,
                                   max_tokens=4096, reasoning=reasoning, temperature=None)


@pytest.mark.parametrize("identifier", ["gpt-6.2-sol", "gpt-6-luna", "gpt-6.1-terra", "gpt-5-mini", "gpt-4o-mini"])
def test_openai_chat_request_sends_max_completion_tokens(identifier, monkeypatch):
    # GPT-5/GPT-6 reasoning models reject max_tokens with a 400; all current models accept the new name.
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    model = AiServiceClient(ai_model=_openai_model(identifier))._create_model()
    payload = model._get_request_payload([("user", "hi")])
    assert payload.get("max_completion_tokens") == 4096
    assert "max_tokens" not in payload


@pytest.mark.parametrize("identifier", ["gpt-6.2-sol", "gpt-6-luna", "gpt-6.1-terra"])
def test_openai_reasoning_stream_uses_max_completion_tokens(identifier, monkeypatch):
    # This path calls the OpenAI SDK directly, so nothing rewrites the parameter name for us.
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    mixin = CompletionMixin.__new__(CompletionMixin)
    mixin.ai_model = _openai_model(identifier)
    _, key = mixin._get_openai_client_for_reasoning()
    assert key == "max_completion_tokens"


@pytest.mark.parametrize("service,window,expected", [
    (AiServiceProvider.DEEP_INFRA, 256000, 32768),   # Seed 2.0 Pro rejects anything above 131072
    (AiServiceProvider.DEEP_INFRA, 8192, 8192),
    (AiServiceProvider.OLLAMA, 131072, 32768),
    (AiServiceProvider.OPEN_AI, 128000, 128000),
    (AiServiceProvider.CLAUDE, 128000, 128000),
])
def test_output_token_cap_clamps_proxied_providers(service, window, expected):
    model = AiModel.model_construct(service=service, model_identifier="m", max_tokens=window)
    assert output_token_cap(model) == expected


@pytest.mark.parametrize("identifier", ["ByteDance/Seed-2.0-pro", "Qwen/Qwen4-Max"])
async def test_deepinfra_reasoning_stream_sends_clamped_cap(identifier, monkeypatch):
    sent = {}

    class FakeCompletions:
        async def create(self, **kwargs):
            sent.update(kwargs)
            raise RuntimeError("stop after capturing the request")

    class FakeClient:
        chat = type("Chat", (), {"completions": FakeCompletions()})()

    mixin = CompletionMixin.__new__(CompletionMixin)
    mixin.ai_model = AiModel.model_construct(service=AiServiceProvider.DEEP_INFRA, model_identifier=identifier,
                                             max_tokens=1000000, reasoning=True)
    monkeypatch.setattr(mixin, "_get_openai_client_for_reasoning", lambda: (FakeClient(), "max_tokens"))

    with pytest.raises(RuntimeError):
        async for _ in mixin._stream_with_reasoning([HumanMessage(content="hi")]):
            pass
    assert sent["max_tokens"] == 32768


def _event(kind, **fields):
    from types import SimpleNamespace
    return SimpleNamespace(type=kind, **{k: SimpleNamespace(**v) if isinstance(v, dict) else v
                                         for k, v in fields.items()})


async def test_claude_reasoning_stream_asks_for_visible_thinking_and_skips_empty_blocks(monkeypatch):
    # Claude 5.x omits thinking text unless display is "summarized", and may still send an empty
    # thinking block; neither may turn into an empty reasoning section in the chat.
    sent = []
    events = [
        _event("content_block_start", content_block={"type": "thinking"}),
        _event("content_block_delta", delta={"thinking": ""}),
        _event("content_block_stop"),
        _event("content_block_start", content_block={"type": "thinking"}),
        _event("content_block_delta", delta={"thinking": "Weighing it up."}),
        _event("content_block_stop"),
        _event("content_block_start", content_block={"type": "text"}),
        _event("content_block_delta", delta={"text": "391"}),
        _event("content_block_stop"),
    ]

    class FakeStream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def __aiter__(self):
            async def gen():
                for e in events:
                    yield e
            return gen()

    class FakeAnthropic:
        def __init__(self, *args, **kwargs):
            self.messages = self

        def stream(self, **kwargs):
            sent.append(kwargs)
            return FakeStream()

    monkeypatch.setattr(anthropic, "AsyncAnthropic", FakeAnthropic)
    client = AiServiceClient.__new__(AiServiceClient)
    client.ai_model = AiModel.model_construct(service=AiServiceProvider.CLAUDE, model_identifier="claude-test",
                                              max_tokens=128000, reasoning=True)

    out = [c async for c in client._stream_with_claude_thinking([HumanMessage(content="17*23?")])]

    assert sent[0]["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert "".join(out) == "[REASONING]Weighing it up.[/REASONING]391"


@pytest.fixture
async def admin_headers(http_client, test_mode):
    if test_mode != "mock":
        pytest.skip("Patches the provider client in-process; only applies in mock mode")
    password = secrets.token_urlsafe(24)
    admin = User(email=f"provider-errors-{secrets.token_hex(6)}@example.com", role=Role.ADMIN,
                 hashed_password=pwd_context.hash(password))
    await admin.insert()
    try:
        login = await http_client.post("/api/v1/signin", json={"email": admin.email, "password": password})
        assert login.status_code == 200, login.text
        yield {"Authorization": f"Bearer {login.json()['access_token']}"}
    finally:
        await delete_users(admin.id)


async def test_completion_with_retired_upstream_model_returns_502_without_leaking(http_client, admin_headers,
                                                                                    monkeypatch):
    model = _openai_model("gpt-retired-test", reasoning=False)

    async def find_one(*_args, **_kwargs):
        return model

    class RetiredProviderClient:
        def __init__(self, *args, **kwargs):
            pass

        async def _check_tier_access(self):
            return None

        async def get_completion(self, _prompt):
            response = httpx.Response(404, request=_REQUEST)
            raise openai.NotFoundError(f"The model has been deprecated ({_LEAK})", response=response, body=None)

    monkeypatch.setattr(ai_api.AiModel, "find_one", find_one)
    monkeypatch.setattr(ai_api, "AiServiceClient", RetiredProviderClient)

    resp = await http_client.post("/api/v1/completion", headers=admin_headers,
                                  json={"model_id": "gpt-retired-test", "prompt": "hello", "stream": False})
    assert resp.status_code == 502, resp.text
    assert _LEAK not in resp.text
    assert "no longer serves this model" in resp.text


async def test_tool_chat_returns_visible_text_not_content_blocks(http_client, admin_headers, monkeypatch):
    # GPT-6 tool calls go through the Responses API and Claude 5.x thinks in blocks: both return
    # a list of content blocks. The answer must be the visible text only, with no repr and no thinking.
    model = _openai_model("gpt-tools-test", reasoning=False)

    async def find_one(*_args, **_kwargs):
        return model

    blocks = [
        {"type": "thinking", "thinking": "internal chain of thought", "signature": "SIG-should-not-leak"},
        {"type": "text", "text": "The client is Zephyr.", "annotations": [], "id": "msg_1"},
    ]

    class FakeBound:
        async def ainvoke(self, _messages):
            return AIMessage(content=blocks)

    class ToolChatClient(CompletionMixin):
        def __init__(self, *args, **kwargs):
            self.model = type("M", (), {"bind_tools": lambda _self, _tools: FakeBound()})()

        async def _check_tier_access(self):
            return None

    monkeypatch.setattr(ai_api.AiModel, "find_one", find_one)
    monkeypatch.setattr(ai_api, "AiServiceClient", ToolChatClient)

    resp = await http_client.post("/api/v1/chat", headers=admin_headers, json={
        "model_id": "gpt-tools-test", "prompt": "Which client is there?", "tools": "*"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["content"] == "The client is Zephyr."


def _streaming_client(chunks_before_failure: list[str], failure: Exception):
    class StreamingProviderClient:
        def __init__(self, *args, **kwargs):
            pass

        async def _check_tier_access(self):
            return None

        async def get_completion_streaming(self, _prompt, reasoning=False):
            for chunk in chunks_before_failure:
                yield chunk
            raise failure

    return StreamingProviderClient


async def test_stream_failing_before_first_token_returns_status_not_empty_200(http_client, admin_headers,
                                                                               monkeypatch):
    model = _openai_model("gpt-stream-test", reasoning=True)

    async def find_one(*_args, **_kwargs):
        return model

    rejected = openai.BadRequestError(f"max_tokens above maximum ({_LEAK})",
                                      response=httpx.Response(400, request=_REQUEST), body=None)
    monkeypatch.setattr(ai_api.AiModel, "find_one", find_one)
    monkeypatch.setattr(ai_api, "AiServiceClient", _streaming_client([], rejected))

    resp = await http_client.post("/api/v1/completion", headers=admin_headers, json={
        "model_id": "gpt-stream-test", "prompt": "hi", "stream": True, "reasoning": True})
    assert resp.status_code == 400, resp.text
    assert "rejected the request" in resp.text
    assert _LEAK not in resp.text


async def test_stream_failing_midway_is_marked_not_silently_cut(http_client, admin_headers, monkeypatch):
    model = _openai_model("gpt-stream-test", reasoning=False)

    async def find_one(*_args, **_kwargs):
        return model

    dropped = openai.APIConnectionError(request=_REQUEST)
    monkeypatch.setattr(ai_api.AiModel, "find_one", find_one)
    monkeypatch.setattr(ai_api, "AiServiceClient", _streaming_client(["Par", "is"], dropped))

    resp = await http_client.post("/api/v1/completion", headers=admin_headers, json={
        "model_id": "gpt-stream-test", "prompt": "hi", "stream": True})
    assert resp.status_code == 200
    assert resp.text.startswith("Paris")
    assert resp.text.endswith(ai_api.STREAM_INTERRUPTED)
