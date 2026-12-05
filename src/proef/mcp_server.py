"""Proef MCP server, expose the framework as tools for any MCP client
(Claude Desktop, Cursor, Claude Code...). Stdio transport, newline-delimited
JSON-RPC 2.0, implemented on the stdlib only (P1).

Run:  proef mcp
"""
from __future__ import annotations

import json
import sys
from typing import Any

PROTOCOL_VERSION = "2025-06-18"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "generate_candidates",
        "description": "Generate candidate molecules for a target using the configured model (offline stub unless OPENAI_BASE_URL is set).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string"},
                "n": {"type": "integer", "minimum": 1, "maximum": 12, "default": 6},
            },
            "required": ["target"],
        },
    },
    {
        "name": "run_assay",
        "description": "Run an assay on the virtual lab (dose-response series, replicates, controls). Returns per-compound responses and fitted IC50 (uM).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "compounds": {"type": "array", "items": {"type": "string"}},
                "assay": {"type": "string", "enum": ["binding", "enzymatic", "cytotoxicity", "counterscreen"]},
                "concentrations": {"type": "array", "items": {"type": "string"},
                                   "default": ["0.5uM", "2uM", "10uM", "40uM"]},
            },
            "required": ["compounds", "assay"],
        },
    },
    {
        "name": "propose_hypothesis",
        "description": "Record a falsifiable hypothesis (proposed state) into the provenance chain.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "statement": {"type": "string"},
                "candidate": {"type": "string"},
                "assay_type": {"type": "string"},
                "predicted": {"type": "string"},
            },
            "required": ["statement", "candidate", "assay_type", "predicted"],
        },
    },
    {
        "name": "list_lab_capabilities",
        "description": "List the virtual lab's instruments, assays, and constraints.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _fit_ic50(points):
    """Fit IC50 from (conc_um, response) points using half-max interpolation."""
    if not points:
        return None
    pts = sorted(points)
    top = max(v for _, v in pts)
    if top <= 0:
        return None
    target = top / 2.0
    for (c0, v0), (c1, v1) in zip(pts, pts[1:]):
        if min(v0, v1) <= target <= max(v0, v1):
            frac = 0.0 if v1 == v0 else (target - v0) / (v1 - v0)
            return round(c0 + frac * (c1 - c0), 2)
    return None


class McpSession:
    """Request/response handler, separated from the stdio loop for testability."""

    def __init__(self, gate: Any = None, approved: Any = None, modality: str | None = None) -> None:
        """`gate`: the program's pre-registered SuccessCriteria, or PROEF_MCP_GATE like "ic50_um<=20". With none, a
        client cannot register a hypothesis: a verdict would have no pre-registered rule to be judged by.
        `approved`: candidates a person approved, or PROEF_MCP_APPROVED="A,B". A client cannot run an assay on any
        other candidate. The person, not the client, decides what the lab runs, as in a campaign's plan review."""
        from proef.adapters.lab.simulator import SimulatorLab
        from proef.adapters.store.sqlite import SqliteProvenanceStore
        from proef.adapters.models.openai_compat import OpenAICompatProvider
        from proef.core.hypothesis import HypothesisTracker
        from proef.core.interfaces import system_actor
        from proef.core.registry import Registry
        from proef.core.safety import LabGateway, SafetyEngine

        self.gate = gate if gate is not None else _gate_from_env()
        self.approved = set(approved) if approved is not None else _approved_from_env()
        from proef.settings import get_settings
        self.modality = modality or get_settings().mcp_modality or None
        self.branch = "mcp-session"
        self.store = SqliteProvenanceStore()
        self.actor = system_actor("mcp")
        self.registry = Registry()
        self.registry.register_model(OpenAICompatProvider(), default=True)
        from proef.governance import execution_governance
        self.gateway = LabGateway(SimulatorLab(seed=42), SafetyEngine(),
                                  self.store, self.actor,
                                  governance=execution_governance())
        self.tracker = HypothesisTracker(self.store, self.actor)
        self._hypotheses = self.tracker
        # ONE implementation of the guards (approval, the ladder bound, governance, the program gate): the toolkit's. The MCP tools below
        # are adapters that keep this server's names and response shapes. They call the toolkit's raw executors, because this session
        # writes its own ledger record for every call (a second record per call would double the trail).
        from proef.toolkit import AgentToolkit
        self.toolkit = AgentToolkit(self.gateway, self.store, self.actor, gate=self.gate, approved=self.approved,
                                    branch_id=self.branch, modality=self.modality, autonomy="act")
        self.toolkit._tracker = self.tracker

    # ------------------------------------------------------------ dispatch

    def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        method = request.get("method", "")
        rid = request.get("id")
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "proef", "version": _version()},
                }
            elif method == "notifications/initialized":
                return {}  # notification: no response
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = self._call_tool(request["params"]["name"],
                                         request["params"].get("arguments") or {})
            elif method == "ping":
                result = {}
            else:
                return _error(rid, -32601, f"method not found: {method}")
            return {"jsonrpc": "2.0", "id": rid, "result": result}
        except Exception as exc:  # noqa: BLE001
            return _error(rid, -32000, str(exc))

    # ------------------------------------------------------------ tools

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            out = self._dispatch(name, args)
        except Exception as exc:  # noqa: BLE001 - a failed or probing call leaves a record, as it does in the toolkit
            self._log_call(name, args, json.dumps({"status": "error", "error": f"{type(exc).__name__}: {str(exc)[:120]}"}))
            raise
        self._log_call(name, args, out["content"][0]["text"])
        return out

    def _log_call(self, name: str, args: dict[str, Any], text: str) -> None:
        import hashlib
        from proef.core.contracts import Envelope, EventType
        from proef.core.interfaces import record_for
        h = lambda x: hashlib.sha256(str(x).encode()).hexdigest()[:16]  # noqa: E731
        try:
            status = json.loads(text).get("status")
        except (ValueError, AttributeError):
            status = None
        self.store.append(record_for(
            Envelope(experiment_branch_id=self.branch), EventType.tool_invocation, self.actor,
            decision={"kind": "tool_call", "tool": name, "args_hash": h(json.dumps(args, sort_keys=True)),
                      "result_hash": h(text), "status": status, "refused": status == "refused"}))

    def _dispatch(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        text = {
            "generate_candidates": self._tool_generate,
            "run_assay": self._tool_assay,
            "propose_hypothesis": self._tool_hypothesis,
            "list_lab_capabilities": self._tool_capabilities,
        }[name](args)
        return {"content": [{"type": "text", "text": text}]}

    def _tool_generate(self, args: dict[str, Any]) -> str:
        from proef.core.contracts import Envelope, ToolInvocation

        n = int(args.get("n", 6))
        inv = ToolInvocation(envelope=Envelope(experiment_branch_id=self.branch),
                             tool="c.fm.generate_molecules", args=args)
        out = self.registry.model.generate(inv, f"generate {n} candidates for {args['target']}", n=n)
        return out.output["text"]

    def _sync_toolkit(self) -> None:
        """The session's gate, approved set and modality are what a person set (and what tests and callers change on it); the toolkit reads them."""
        self.toolkit.gate, self.toolkit.approved, self.toolkit.modality = self.gate, set(self.approved), self.modality

    def _tool_assay(self, args: dict[str, Any]) -> str:
        """The toolkit's guarded `submit_assay` does the checking and the submitting; this adds only the presentation this server has always
        returned (per-compound points and a fitted IC50)."""
        compounds = [str(c) for c in args["compounds"]]
        self._sync_toolkit()
        out = self.toolkit._raw_executors()["submit_assay"](compounds=compounds, assay_type=args["assay"],
                                                            concentrations=args.get("concentrations") or None)
        if out.get("status") != "submitted":
            return json.dumps({k: v for k, v in out.items() if k != "tool"})
        run_id = out["run_id"]
        from proef.adapters.lab.simulator import parse_concentration_um
        from proef.core.contracts import Envelope
        result = self.gateway.results(Envelope(experiment_branch_id=self.branch), run_id)
        by: dict[str, list[tuple[float, float]]] = {}
        for m in result.measurements:
            if "control" in [f.value for f in m.flags]:
                continue
            by.setdefault(m.sample_id, []).append(
                (parse_concentration_um((m.well or "").split("-")[-1]), m.value))
        report = {c: {"ic50_um": (_fit_ic50(pts) if pts else None), "points": pts}
                  for c, pts in by.items()}
        return json.dumps({"run_id": run_id, "lab": "simulated (virtual lab)", "results": report}, indent=1)

    def _tool_hypothesis(self, args: dict[str, Any]) -> str:
        """The toolkit's `propose_hypothesis` holds the guard (no gate registered, no hypothesis; the criterion is the program's gate)."""
        self._sync_toolkit()
        out = self.toolkit._raw_executors()["propose_hypothesis"](
            statement=args["statement"], candidate=args["candidate"], assay_type=args["assay_type"], predicted=args["predicted"])
        if "hypothesis_id" not in out:
            return json.dumps({k: v for k, v in out.items() if k != "tool"})
        h = self.toolkit._hyps[out["candidate"]]
        return json.dumps({"hypothesis_id": h.hypothesis_id, "status": h.status, "gate": out["gate"]})

    def _tool_capabilities(self, args: dict[str, Any]) -> str:
        return json.dumps(self.gateway.capabilities(), indent=1)


def _approved_from_env() -> set[str]:
    from proef.settings import get_settings
    return get_settings().mcp_approved_tools()


def _gate_from_env() -> Any:
    import re

    from proef.settings import get_settings
    raw = (get_settings().mcp_gate or "").strip()
    m = re.fullmatch(r"([A-Za-z_][\w]*)\s*(<=|>=|<|>)\s*([0-9.eE+-]+)", raw)
    if not m:
        return None
    from proef.core.hypothesis import SuccessCriteria
    try:
        threshold = float(m.group(3))
    except ValueError:        # "1e", "1.2.3": matches the pattern, is not a number. Unset, which refuses hypotheses clearly
        return None
    return SuccessCriteria(metric=m.group(1), direction="min" if m.group(2) in ("<=", "<") else "max", threshold=threshold)


def _error(rid: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def _version() -> str:
    from proef import __version__

    return __version__


def serve(stdin: Any = None, stdout: Any = None) -> None:  # pragma: no cover
    """Newline-delimited JSON-RPC loop over stdio."""

    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    session = McpSession()
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            response = _error(None, -32700, "parse error")
        else:
            response = session.handle(request)
        if response:
            stdout.write(json.dumps(response) + "\n")
            stdout.flush()


if __name__ == "__main__":  # pragma: no cover
    serve()
