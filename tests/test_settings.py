"""Configuration: one typed place, read fresh, with the fallbacks written once."""
from __future__ import annotations

import pytest

from proef.settings import Settings, get_settings

_ALL = ("PROEF_ALLOW_REMOTE", "PROEF_API_TOKEN", "PROEF_API_TOKENS", "PROEF_PROGRAM", "PROEF_LLM_MODEL",
        "PROEF_LLM_BASE_URL", "PROEF_LLM_TOKEN", "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "PROEF_ALLOW_UNSANDBOXED_TOOLS", "PROEF_MCP_APPROVED", "NCBI_API_KEY")


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for k in _ALL:
        monkeypatch.delenv(k, raising=False)


def test_defaults_are_safe_and_unset():
    s = get_settings()
    assert s.allow_remote is False and s.allow_unsandboxed_tools is False
    assert s.api_token_users() == {} and s.resolved_llm_model() is None and s.resolved_llm_base_url() == ""


@pytest.mark.parametrize("value,expected", [("1", True), ("true", True), ("YES", True), ("on", True),
                                            ("0", False), ("false", False), ("no", False), ("", False), ("maybe", False)])
def test_a_flag_is_on_only_for_an_explicit_yes(monkeypatch, value, expected):
    """`PROEF_ALLOW_REMOTE=0` used to switch remote access ON (any non-empty string was truthy)."""
    monkeypatch.setenv("PROEF_ALLOW_REMOTE", value)
    assert get_settings().allow_remote is expected


def test_the_environment_is_read_each_time_not_cached(monkeypatch):
    assert get_settings().program is None
    monkeypatch.setenv("PROEF_PROGRAM", "EGFR")
    assert get_settings().program == "EGFR"


def test_a_blank_value_counts_as_unset(monkeypatch):
    monkeypatch.setenv("PROEF_LLM_MODEL", "   ")
    monkeypatch.setenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", "haiku-x")
    assert get_settings().resolved_llm_model() == "haiku-x"


def test_the_model_fallback_chain_is_written_once(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", "haiku")
    assert get_settings().resolved_llm_model() == "haiku"
    monkeypatch.setenv("ANTHROPIC_DEFAULT_SONNET_MODEL", "sonnet")
    assert get_settings().resolved_llm_model() == "sonnet"
    monkeypatch.setenv("PROEF_LLM_MODEL", "mine")
    assert get_settings().resolved_llm_model() == "mine", "the PROEF_ name wins"
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://a.example/")
    assert get_settings().resolved_llm_base_url() == "https://a.example"
    monkeypatch.setenv("PROEF_LLM_BASE_URL", "https://b.example")
    assert get_settings().resolved_llm_base_url() == "https://b.example"


def test_api_tokens_map_each_token_to_a_person(monkeypatch):
    monkeypatch.setenv("PROEF_API_TOKENS", "alice:t1, bob:t2 ,broken,:nobody,carol:")
    monkeypatch.setenv("PROEF_API_TOKEN", "shared")
    assert get_settings().api_token_users() == {"t1": "alice", "t2": "bob", "shared": "operator"}


def test_mcp_approved_tools_are_split_and_trimmed(monkeypatch):
    monkeypatch.setenv("PROEF_MCP_APPROVED", " predict , ,check_synthesis")
    assert get_settings().mcp_approved_tools() == {"predict", "check_synthesis"}


def test_outside_service_keys_use_their_own_names(monkeypatch):
    monkeypatch.setenv("NCBI_API_KEY", "k")
    assert get_settings().ncbi_api_key == "k"


def test_settings_are_immutable():
    with pytest.raises(Exception):  # noqa: B017 - pydantic raises its own ValidationError type
        Settings().allow_remote = True
