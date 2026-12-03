"""Pause state as the API shows it: this campaign's own pause and the one on its program."""
from __future__ import annotations

from proef.api.v1 import schemas as S
from proef.governance import PauseRegistry


def pause_state(entry: dict | None) -> S.PauseState | None:
    if not entry:
        return None
    scope = str(entry.get("scope", ""))
    return S.PauseState(scope=scope, kind="program" if scope.startswith("program:") else "campaign",
                        reason=entry.get("reason") or "", by=entry.get("by") or "someone", ts=entry.get("ts"))


def pauses_for(problem_id: str | None, slug: str | None) -> tuple[S.PauseState | None, S.PauseState | None]:
    """(this campaign's own pause, the pause on its program) for the detail views."""
    act = PauseRegistry().active()
    own = act.get(f"campaign:{problem_id}") if problem_id else None
    prog = act.get(f"program:{slug}") if slug else None
    return pause_state(own), pause_state(prog)
