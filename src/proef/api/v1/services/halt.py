"""The operator halt switch, as the API's typed state."""
from __future__ import annotations

from proef.api.v1 import schemas as S


def halt_state() -> S.HaltState:
    from proef.governance import HaltSwitch
    hs = HaltSwitch()
    halt = hs.engaged()
    reason = (halt.get("reason") if isinstance(halt, dict) else str(halt)) if halt else None
    return S.HaltState(halted=halt is not None, reason=reason, history=hs.history())
