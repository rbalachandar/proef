"""Governed model calls: a campaign's model calls obey the same halt, pause and budget as its lab submissions.

Before this, halt and pause were enforced at the lab gateway only. A halted or paused campaign still called the model for
proposals, the critic and the reviewer, and nothing capped how many calls a campaign could make. Every model call now passes a
guard: a global halt refuses, a campaign or program pause holds until resumed, a budget refuses when exhausted, and each call
and each refusal is a ledger record.
"""
from __future__ import annotations

from proef.settings import get_settings

import hashlib
import time
from dataclasses import replace
from typing import Any

from proef.core.contracts import Envelope, EventType
from proef.core.interfaces import record_for


MAX_RESPONSE_CHARS = 100_000
# who is asking, told by the call's own branch. The advisory reviewer's answer is flags only and enters no decision, so its text is
# NOT sealed (it carries study data, and a replay does not need it): only its prompt hash is, and a replay answers with no flags.
ROLE_BY_BRANCH = {"critic": "critic", "review": "reviewer", "orchestrator": "orchestrator", "followup": "followup"}
UNSEALED_ROLES = frozenset({"reviewer"})
# the generic "model" role covers several jobs; the prompt says which
PURPOSE_MARKERS = (("TOOLS OFFERED IN THIS STEP", "grounding"), ("RESULTS SO FAR (re-plan", "replan"), ("hypothesis lead", "proposal"))


def purpose_of(role: str, prompt: str) -> str:
    """What a model call is FOR: its role when that already says (orchestrator, follow-up, critic, reviewer), else read from the prompt (a proposal, a re-plan, a
    grounding loop)."""
    if role != "model":
        return role
    return next((p for m, p in PURPOSE_MARKERS if m in prompt), "model")


def failure_effect(purpose: str, env: dict) -> str:
    """Whether a FAILED call of this purpose means the campaign did not run as configured ("dependency") or only an advisory output is missing ("advisory").
    A critic or reviewer only advises; the others matter when the campaign was configured to use them (a model orchestrator, follow-ups, a re-plan, grounding).
    A proposal, or anything this cannot classify, is a dependency: the conservative answer."""
    env = env or {}
    if purpose in ("critic", "reviewer"):
        return "advisory"
    if purpose == "orchestrator":
        return "dependency" if env.get("orchestrator") == "model" else "advisory"
    if purpose == "followup":
        return "dependency" if env.get("followups") else "advisory"
    if purpose == "replan":
        return "dependency" if env.get("replan") else "advisory"
    if purpose == "grounding":
        return "dependency" if env.get("grounding_tools") else "advisory"
    return "dependency"
REVIEWER_STUB = '{"flags": []}'


class ModelRefused(RuntimeError):
    """A model call the campaign is not allowed to make right now (halt, pause timeout, or budget)."""


class ModelGuard:
    def __init__(self, store: Any, actor: Any, problem_id: str, governance: dict | None, max_calls: int,
                 say=None, pause_poll: float = 1.0, pause_timeout: float | None = None, on_wait=None):
        self.store, self.actor, self.pid = store, actor, problem_id
        self.gov, self.max_calls = governance or {}, int(max_calls)
        self.say = say or (lambda m: None)
        self.pause_poll, self.pause_timeout = pause_poll, pause_timeout
        self.on_wait = on_wait                # told how long a pause held a call, so the wall clock can leave it out
        self._exhausted_recorded = False
        self._n: int | None = None            # calls made so far: scanned from the ledger ONCE, then counted in memory

    @property
    def env(self) -> Envelope:
        return Envelope(experiment_branch_id=f"problem/{self.pid}")

    def used(self) -> int:
        """Model calls already recorded on this campaign's branch. Fails CLOSED: a store that cannot be read must not report
        zero calls used and let a campaign overspend."""
        if self._n is not None:
            return self._n
        try:
            self._n = sum(1 for r in self.store.branch_records(f"problem/{self.pid}")
                          if (r.decision or {}).get("kind") == "model_call")
        except Exception as exc:  # noqa: BLE001
            raise ModelRefused(f"the model-call budget cannot be read ({type(exc).__name__}): refusing") from exc
        return self._n

    def _refuse(self, role: str, why: str, kind: str) -> None:
        self.store.append(record_for(self.env, EventType.gate_decision, self.actor,
                                     decision={"kind": kind, "role": role, "reason": why}))
        self.say(f"model call refused ({role}): {why}")
        raise ModelRefused(why)

    def check(self, role: str, prompt: str = "") -> tuple[int, str]:
        """Refuse or hold as the halt, pause and budget require, record the call, and return (its number, its prompt hash)."""
        halt_switch = self.gov.get("halt")
        halt = halt_switch.engaged() if halt_switch else None
        if halt:
            self._refuse(role, f"[halt] operator stop-condition engaged: {halt.get('reason', '')}", "halt_refusal")
        pause = self.gov.get("pause")
        if pause is not None:
            prog = get_settings().program
            if prog:
                from proef.program import _slug
                prog = _slug(prog)
            held_at = None
            while True:
                blocking = pause.blocking(self.pid, prog)
                if not blocking:
                    if held_at is not None:
                        if self.on_wait:
                            self.on_wait(time.monotonic() - held_at)
                        # the hold is closed in the ledger, as the lab gateway closes its own
                        self.store.append(record_for(self.env, EventType.gate_decision, self.actor, decision={
                            "kind": "pause_released", "title": f"model call ({role})",
                            "held_seconds": round(time.monotonic() - held_at, 2)}))
                    break
                if self.gov.get("halt") and self.gov["halt"].engaged():
                    self._refuse(role, "[halt] engaged while paused", "halt_refusal")
                if held_at is None:
                    held_at = time.monotonic()
                    self.store.append(record_for(self.env, EventType.gate_decision, self.actor, decision={
                        "kind": "paused_hold", "scope": blocking.get("scope"), "reason": blocking.get("reason"),
                        "paused_by": blocking.get("by"), "title": f"model call ({role})"}))
                if self.pause_timeout is not None and time.monotonic() - held_at >= self.pause_timeout:
                    self._refuse(role, f"[paused] {blocking.get('scope')}: {blocking.get('reason') or 'no reason given'}",
                                 "paused_refusal")
                time.sleep(self.pause_poll)
        n = self.used()
        if n >= self.max_calls:
            if not self._exhausted_recorded:
                self._exhausted_recorded = True
                self.store.append(record_for(self.env, EventType.tool_invocation, self.actor, decision={
                    "kind": "budget_exhausted", "resource": "model_calls", "used": n, "cap": self.max_calls}))
            self._refuse(role, f"model-call budget exhausted ({n}/{self.max_calls})", "budget_refusal")
        self._n = n + 1
        phash = hashlib.sha256(prompt.encode()).hexdigest()[:12]
        self.store.append(record_for(self.env, EventType.tool_invocation, self.actor, decision={
            "kind": "model_call", "role": role, "purpose": purpose_of(role, prompt), "n": n + 1, "prompt_hash": phash}))
        return n + 1, phash

    def record_response(self, n: int, role: str, phash: str, result: Any, model: Any) -> None:
        """Seal what the model answered. Without it a replay cannot re-supply the answer, and a campaign with a re-plan or a
        follow-up could not be reproduced. A response too large to seal is flagged, so a replay says so instead of guessing."""
        out = getattr(result, "output", None)
        text = str(out.get("text", "")) if isinstance(out, dict) else ""
        sealed = role not in UNSEALED_ROLES
        self.store.append(record_for(self.env, EventType.tool_invocation, self.actor, decision={
            "kind": "model_response", "n": n, "role": role, "prompt_hash": phash,
            "response": text[:MAX_RESPONSE_CHARS] if sealed else "", "response_chars": len(text), "sealed": sealed,
            "truncated": sealed and len(text) > MAX_RESPONSE_CHARS, "status": getattr(result, "status", "succeeded"),
            "model": getattr(model, "model", None), "model_version": getattr(result, "model_version", None)}))

    def record_error(self, n: int, role: str, phash: str, exc: Exception, purpose: str | None = None) -> None:
        self.store.append(record_for(self.env, EventType.tool_invocation, self.actor, decision={
            "kind": "model_error", "n": n, "role": role, "purpose": purpose or role, "prompt_hash": phash, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}))


class GovernedModel:
    """Wraps a ModelProvider: same interface, but every call passes the guard first."""

    def __init__(self, inner: Any, role: str, guard: ModelGuard):
        self._inner, self._role, self._guard = inner, role, guard

    def __getattr__(self, name: str) -> Any:      # name, model_version, model...: whatever the provider exposes
        return getattr(self._inner, name)

    def remaining(self) -> int:
        """Model calls the budget still allows (so a caller can keep a reserve for what matters more)."""
        return max(0, self._guard.max_calls - self._guard.used())

    def generate(self, invocation: Any, prompt: str, *a: Any, **kw: Any) -> Any:
        role = ROLE_BY_BRANCH.get(getattr(getattr(invocation, "envelope", None), "experiment_branch_id", None), self._role)
        n, phash = self._guard.check(role, prompt)
        try:
            result = self._inner.generate(invocation, prompt, *a, **kw)
        except Exception as exc:  # noqa: BLE001 - recorded, then the caller decides what a failed call means
            self._guard.record_error(n, role, phash, exc, purpose_of(role, prompt))
            raise
        self._guard.record_response(n, role, phash, result, self._inner)
        return result

    def predict(self, invocation: Any, kind: Any, payload: Any, *a: Any, **kw: Any) -> Any:
        # a campaign's model is asked with generate(). predict() would be a call that is counted but never sealed, so a replay
        # could not reproduce it: refused, rather than a hole
        raise NotImplementedError("a campaign's model is called with generate() only")


def govern_models(cfg: Any, store: Any, actor: Any, governance: dict, say=None, on_wait=None) -> Any:
    """A copy of the campaign config whose model and critic go through one guard. The config passed in is not mutated."""
    if cfg.model is None and cfg.critic_model is None:
        return cfg
    from proef.autoloop import ResourceBudget
    budget = cfg.budget or ResourceBudget()
    guard = ModelGuard(store, actor, cfg.problem.problem_id or "unnamed", governance, budget.max_model_calls, say, on_wait=on_wait)
    return replace(cfg,
                   model=GovernedModel(cfg.model, "model", guard) if cfg.model is not None else None,
                   critic_model=GovernedModel(cfg.critic_model, "critic", guard) if cfg.critic_model is not None else None)


# ---- replay: a model that only plays back what was sealed -------------------------------------------------------------

class ReplayDivergence(RuntimeError):
    """The replay asked something the original did not: a different prompt, or more calls than were recorded."""


class RecordedModel:
    """Plays back the sealed responses of an earlier campaign, in order, and checks every prompt against the recorded hash. It
    never reaches a real model. A replay that deviates raises, AND remembers the deviation, because some callers (the critic, a
    re-plan) deliberately swallow a model failure and a swallowed divergence must still show in the replay's result."""

    def __init__(self, responses: list[dict]):
        self._r = sorted(responses, key=lambda d: d.get("n", 0))
        self._i = 0
        self.divergences: list[dict] = []
        first = self._r[0] if self._r else {}
        self.name, self.model, self.model_version = "recorded", first.get("model"), first.get("model_version")

    def remaining(self) -> int:
        return len(self._r) - self._i

    def _diverge(self, why: str) -> None:
        self.divergences.append({"call": self._i + 1, "why": why})
        raise ReplayDivergence(f"model call {self._i + 1}: {why}")

    def generate(self, invocation: Any, prompt: str, *a: Any, **kw: Any) -> Any:
        from proef.core.contracts import ToolResult
        if self._i >= len(self._r):
            self._diverge("the replay made a model call the original did not")
        rec = self._r[self._i]
        if hashlib.sha256(prompt.encode()).hexdigest()[:12] != rec.get("prompt_hash"):
            self._diverge(f"the prompt differs from the recorded one (role {rec.get('role')})")
        if rec.get("truncated"):
            self._diverge("the recorded response was too large to seal")
        self._i += 1
        if rec.get("error"):
            # the original call FAILED, and its caller took its fallback. The replay fails the same way, so the same path runs
            raise RuntimeError(rec["error"])
        text = rec.get("response", "")
        if rec.get("sealed") is False:
            text = REVIEWER_STUB          # advisory text that was never sealed: the replay says no flags, as it may
        return ToolResult(envelope=invocation.envelope.model_copy(), invocation_id=invocation.invocation_id,
                          status=rec.get("status") or "succeeded", output={"text": text},
                          model_version=rec.get("model_version"))

    def predict(self, *a: Any, **kw: Any) -> Any:
        raise NotImplementedError("a recorded model only replays generate()")
