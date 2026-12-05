"""Plugin discovery + typed tool registry (P2).

Adapters register via entry points (see pyproject.toml) or directly in code.
The registry matches requested ToolNames to implementations with declared
capabilities.
"""
from __future__ import annotations

import importlib
import logging
from typing import Any

from proef.core.contracts import ToolInvocation, ToolName, ToolResult

log = logging.getLogger(__name__)


class Registry:
    """Holds BioTool implementations keyed by declared capability."""

    def __init__(self) -> None:
        self._tools: dict[ToolName, list[Any]] = {}
        self._model_providers: dict[str, Any] = {}
        self._default_provider: str | None = None

    # ---- tools

    def register_tool(self, tool: Any) -> None:
        for cap in tool.capabilities:
            self._tools.setdefault(ToolName(cap), []).append(tool)

    def resolve(self, tool: ToolName) -> Any:
        tools = self._tools.get(ToolName(tool))
        if not tools:
            raise LookupError(f"no tool registered for capability '{tool}'")
        if len(tools) == 1:
            return tools[0]
        # several implementations: an explicit integer `priority` attribute
        # (higher wins) decides; a tie falls back to registration order and
        # says so — a silent first-wins hid which adapter actually ran
        ranked = sorted(tools, key=lambda t: -int(getattr(t, "priority", 0)))
        if int(getattr(ranked[0], "priority", 0)) == \
                int(getattr(ranked[1], "priority", 0)):
            log.warning("capability '%s' has %d implementations with equal "
                        "priority; using %s (first registered). Set a "
                        "`priority` attribute to choose explicitly.",
                        tool, len(tools), type(ranked[0]).__name__)
        return ranked[0]

    def tool_paths(self) -> list[str]:
        """'module:Class' of every registered tool, so a sandbox worker can
        rebuild the SAME tool set (tools registered in code, not just entry
        points, would otherwise vanish inside the sandbox)."""
        seen: dict[str, None] = {}
        for tools in self._tools.values():
            for t in tools:
                seen[f"{type(t).__module__}:{type(t).__qualname__}"] = None
        return list(seen)

    def invoke(self, invocation: ToolInvocation) -> ToolResult:
        tool = self.resolve(invocation.tool)
        return tool.invoke(invocation)

    # ---- model providers

    def register_model(self, provider: Any, default: bool = False) -> None:
        self._model_providers[provider.name] = provider
        if default or self._default_provider is None:
            self._default_provider = provider.name

    @property
    def model(self) -> Any:
        if self._default_provider is None:
            raise LookupError("no model provider registered")
        return self._model_providers[self._default_provider]

    # ---- entry-point discovery

    def load_entry_points(self, group_prefix: str = "proef") -> int:
        """Discover installed adapters. Returns count loaded. Optional deps
        that aren't installed are skipped, never fatal."""
        try:
            from importlib.metadata import entry_points
        except ImportError:  # pragma: no cover
            return 0
        eps = entry_points()
        loaded = 0
        if hasattr(eps, "select"):  # py3.10+
            for group, setter in (
                (f"{group_prefix}.models", self._ep_model),
                (f"{group_prefix}.labs", self._ep_tool),
                (f"{group_prefix}.tools", self._ep_tool),
            ):
                for ep in eps.select(group=group):
                    try:
                        setter(ep)
                        loaded += 1
                    except Exception:  # noqa: BLE001 (an entry point with a missing optional dependency is skipped)
                        log.debug("entry point %s skipped", getattr(ep, "name", ep), exc_info=True)
                        continue  # optional dep missing — skip, never fatal
        return loaded

    def _ep_model(self, ep: Any) -> None:
        cls = ep.load()
        self.register_model(cls())

    def _ep_tool(self, ep: Any) -> None:
        cls = ep.load()
        self.register_tool(cls())


def import_string(path: str) -> Any:
    """Resolve 'module:attr' or 'module.attr' to an object."""
    mod_path, _, attr = path.partition(":")
    if not attr:
        mod_path, _, attr = path.rpartition(".")
    module = importlib.import_module(mod_path)
    return getattr(module, attr)
