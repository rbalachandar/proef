"""Every environment variable Proef reads, in one typed place.

`get_settings()` reads the environment each time it is called (it is a few microseconds, and tests and operators change
the environment while the process runs), so nothing is cached here. A blank value counts as unset, and a flag is on only
for `1`, `true`, `yes` or `on` (a stray `0` or `no` no longer switches something on).

What is NOT here, on purpose: the model-provider presets (`PROEF_LLM_PRESET` names which environment variables hold the
endpoint and key, so those names are data; see `adapters/models/from_env.py`), and `proef.core`, whose contracts stay
free of this dependency.
"""
from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

from pydantic import AliasChoices, BeforeValidator, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_TRUE = {"1", "true", "yes", "on"}


def _blank_is_none(v: Any) -> Any:
    return None if isinstance(v, str) and not v.strip() else v


def _flag(v: Any) -> bool:
    return v if isinstance(v, bool) else str(v).strip().lower() in _TRUE


Text = Annotated[str | None, BeforeValidator(_blank_is_none)]
Flag = Annotated[bool, BeforeValidator(_flag)]


def _env(*names: str) -> Any:
    return Field(None, validation_alias=AliasChoices(*names))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PROEF_", extra="ignore", populate_by_name=True, frozen=True)

    # -- where state lives
    data_dir: Path = Path(".data")                      # PROEF_DATA_DIR
    evals_dir: Text = None                              # PROEF_EVALS_DIR

    # -- the API's guard (see api/app.py)
    allow_remote: Flag = False                          # PROEF_ALLOW_REMOTE: serve non-local clients (tokens required)
    api_token: Text = None                              # PROEF_API_TOKEN: one shared token, acts as user "operator"
    api_tokens: Text = None                             # PROEF_API_TOKENS: "alice:tok1,bob:tok2", one identity each
    authz: Text = None                                  # PROEF_AUTHZ: the authorization matrix

    # -- what a running campaign knows about its launch (set by the launcher for the child process)
    program: Text = None                                # PROEF_PROGRAM
    campaign_id: Text = None                            # PROEF_CAMPAIGN_ID

    # -- sandboxes and tools
    allow_unsandboxed_tools: Flag = False               # PROEF_ALLOW_UNSANDBOXED_TOOLS
    skip_docker: Flag = False                           # PROEF_SKIP_DOCKER
    require_docker: Flag = False                        # PROEF_REQUIRE_DOCKER
    sandbox_image: Text = None                          # PROEF_SANDBOX_IMAGE

    # -- models. The PROEF_ names win; the ANTHROPIC_* names are the Anthropic client's own.
    llm_model: Text = None                              # PROEF_LLM_MODEL
    llm_base_url: Text = None                           # PROEF_LLM_BASE_URL
    llm_token: Text = None                              # PROEF_LLM_TOKEN
    advisory_llm: Flag = False                          # PROEF_ADVISORY_LLM: let a model advise the safety review
    anthropic_model_sonnet: Text = _env("ANTHROPIC_DEFAULT_SONNET_MODEL")
    anthropic_model_haiku: Text = _env("ANTHROPIC_DEFAULT_HAIKU_MODEL")
    anthropic_base_url: Text = _env("ANTHROPIC_BASE_URL")
    anthropic_auth_token: Text = _env("ANTHROPIC_AUTH_TOKEN")

    # -- the MCP server (see mcp_server.py)
    mcp_approved: Text = None                           # PROEF_MCP_APPROVED: "tool1,tool2"
    mcp_gate: Text = None                               # PROEF_MCP_GATE: "ic50_um<=20"
    mcp_modality: Text = None                           # PROEF_MCP_MODALITY

    # -- outside services
    ncbi_api_key: Text = _env("NCBI_API_KEY")
    alphagenome_api_key: Text = _env("ALPHAGENOME_API_KEY")
    mhs_url: Text = _env("MHS_URL")

    # -- resolved views: the same fallback chain, written once ------------------------------------------------------
    def resolved_llm_model(self) -> str | None:
        return self.llm_model or self.anthropic_model_sonnet or self.anthropic_model_haiku

    def resolved_llm_base_url(self) -> str:
        return (self.llm_base_url or self.anthropic_base_url or "").rstrip("/")

    def resolved_llm_token(self) -> str:
        return self.llm_token or self.anthropic_auth_token or ""

    def api_token_users(self) -> dict[str, str]:
        """token -> person, from PROEF_API_TOKENS ("alice:tok1,bob:tok2") and PROEF_API_TOKEN (user "operator")."""
        out: dict[str, str] = {}
        for part in (self.api_tokens or "").split(","):
            name, sep, tok = part.strip().partition(":")
            if sep and name and tok:
                out[tok] = name
        if self.api_token:
            out.setdefault(self.api_token, "operator")
        return out

    def mcp_approved_tools(self) -> set[str]:
        return {c.strip() for c in (self.mcp_approved or "").split(",") if c.strip()}


def get_settings() -> Settings:
    return Settings()
