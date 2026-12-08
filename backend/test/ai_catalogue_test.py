"""The seed catalogue (init/init_ai_models.py) stays consistent with the code and tests that rely on it.

Pure checks: no database, no network.
"""

import importlib.util
import os

import pytest

import ai_agent_test
import ai_tools_test
from instacrud.ai.ai_service_embedding import EmbeddingMixin
from instacrud.config import AppSettings
from instacrud.model.system_model import AiModel, AiServiceProvider

_INIT = os.path.join(os.path.dirname(__file__), "..", "init", "init_ai_models.py")
_spec = importlib.util.spec_from_file_location("init_ai_models", _INIT)
_catalogue = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_catalogue)

AI_MODELS = _catalogue.AI_MODELS
BY_ID = {m["model_identifier"]: m for m in AI_MODELS}


def test_identifiers_are_unique():
    ids = [m["model_identifier"] for m in AI_MODELS]
    assert len(ids) == len(set(ids))


def test_default_guardrail_model_is_in_catalogue():
    # The guardrail looks this identifier up in the AiModel collection and silently disables
    # itself when it is missing, so the default must always name a seeded completion model.
    default = AppSettings.model_fields["TOOLS_GUARDRAIL_MODEL"].default
    assert default in BY_ID, f"TOOLS_GUARDRAIL_MODEL default {default!r} is not in the seed catalogue"
    assert BY_ID[default]["completion"] and BY_ID[default]["enabled"]


@pytest.mark.parametrize("model_id", [
    ai_agent_test.CHAT_MODEL, ai_agent_test.REASONING_MODEL, ai_agent_test.CLAUDE_MODEL,
    ai_agent_test.DEEPINFRA_MODEL, ai_agent_test.IMAGE_MODEL, ai_agent_test.EMBEDDING_MODEL,
    ai_tools_test._CLAUDE_HAIKU, ai_tools_test._GPT_SMALL,
])
def test_models_used_by_live_tests_are_in_catalogue(model_id):
    assert model_id in BY_ID, f"{model_id} is used by a live test but missing from the seed catalogue"


def test_reasoning_test_model_is_a_reasoning_model():
    assert BY_ID[ai_agent_test.REASONING_MODEL]["reasoning"] is True


@pytest.mark.parametrize("model", [m for m in AI_MODELS if m["service"] in (AiServiceProvider.OPEN_AI,
                                                                             AiServiceProvider.CLAUDE)],
                         ids=lambda m: m["model_identifier"])
def test_openai_and_claude_models_set_no_temperature(model):
    # Current OpenAI (GPT-5/GPT-6) and Claude (5.x) models reject a temperature override with a 400.
    assert "temperature" not in model


@pytest.mark.parametrize("model", [m for m in AI_MODELS if m["completion"]], ids=lambda m: m["model_identifier"])
def test_chat_credits_follow_the_documented_formula(model):
    # credits = cost of a 4,000-in / 1,000-out chat in USD x 10,000 = round(40 x input + 10 x output)
    expected = round(40 * model["input_tokens_cost"] + 10 * model["output_tokens_cost"])
    assert model["credits"] == expected


@pytest.mark.parametrize("model", [m for m in AI_MODELS if m["embedding"]], ids=lambda m: m["model_identifier"])
def test_every_catalogue_embedder_has_a_client(model, monkeypatch):
    # The catalogue once offered Ollama embedders the code could not call at all.
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    mixin = EmbeddingMixin.__new__(EmbeddingMixin)
    mixin.ai_model = AiModel.model_construct(**model)
    assert mixin._create_embeddings() is not None


def test_exactly_one_default_chat_model():
    enabled_chat = [m for m in AI_MODELS if m["completion"] and m["enabled"]]
    lowest = min(m["rank"] for m in enabled_chat)
    defaults = [m["model_identifier"] for m in enabled_chat if m["rank"] == lowest]
    assert len(defaults) == 1, f"several models share the lowest chat rank: {defaults}"
