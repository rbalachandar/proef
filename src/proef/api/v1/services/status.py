"""What a campaign's status string means, in one place (it used to be defined three times, slightly differently)."""
from __future__ import annotations

ACTIVE = ("running", "executing")          # a process is working on it
AWAITING_DATA = ("awaiting_results",)      # a hand-run plate is waiting for its results
PENDING = ACTIVE + AWAITING_DATA           # not finished: something is still to happen
