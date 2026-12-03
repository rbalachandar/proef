"""/api/v1/halt, the operator stop-condition, outside the agent's reach."""
from __future__ import annotations

from fastapi import APIRouter, Request

from proef.api.v1 import schemas as S
from proef.api.v1.deps import who
from proef.api.v1.services.halt import halt_state

router = APIRouter(tags=["governance"])


@router.get("/halt", response_model=S.HaltState)
def get_halt() -> S.HaltState:
    return halt_state()


@router.post("/halt", response_model=S.HaltState)
def set_halt(body: S.HaltIn, request: Request) -> S.HaltState:
    """Engage or clear the halt. Clearing is a deliberate human act and is
    attributed to the authenticated person, like every other decision."""
    from proef.governance import HaltSwitch
    hs = HaltSwitch()
    if body.halted:
        hs.engage(f"{body.reason or 'operator halt (workbench)'} [by {who(request)}]")
    else:
        hs.clear()
    return halt_state()
