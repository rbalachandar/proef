"""/api/v1/inbox, everything pending a human decision, in one queue.

Two kinds of item: APPROVALS (a lab submission paused at the gate) and REVIEWS
(a candidate whose interval straddles the gate and that nobody has decided on
yet). Approvals are decided here; reviews are decided on the hypothesis.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from proef.api.v1 import schemas as S
from proef.api.v1.services.campaigns import PROBLEM_ID, campaign_for_problem, plan_of, program_index
from proef.api.v1.deps import who
from proef.api.v1.services.programs import collect

router = APIRouter(prefix="/inbox", tags=["inbox"])


def _approval_items() -> list[S.InboxItem]:
    from proef.approvals import ApprovalInbox
    from proef.paths import APPROVALS_FILE
    out = []
    for k, v in ApprovalInbox(str(APPROVALS_FILE)).state().items():
        m = PROBLEM_ID.search(v.get("title", ""))
        camp = campaign_for_problem(m.group(1)) if m else None
        out.append(S.InboxItem(
            id=k, kind="approval", title=v["title"], detail=v.get("detail", ""),
            ts=v.get("ts"), status=v.get("status", "pending"),
            decided_by=v.get("decided_by"), plan=plan_of(v.get("payload")),
            campaign_id=camp[0] if camp else None,
            campaign_title=camp[1] if camp else None))
    return out


_VERB = {"follow_up": "followed up", "accept": "accepted as inconclusive",
         "drop": "dropped"}


def _review_items() -> list[S.InboxItem]:
    out = []
    for dg, hyps in collect():
        for h in hyps:
            if h.state != "abstained":
                continue
            v = h.verdict
            rng = f" [{v.ci[0]:.3g} – {v.ci[1]:.3g}]" if v and v.ci else ""
            base: dict[str, Any] = dict(id=f"rev:{dg.id}:{h.id}", kind="review",
                        campaign_id=dg.id, campaign_title=dg.title,
                        hypothesis_id=h.id, candidate=h.head)
            if h.review is None:
                out.append(S.InboxItem(
                    **base, title=f"{h.head} abstained", ts=dg.updated_at, suggestion=h.suggestion,
                    detail=(f"{v.unit_label or 'value'} {v.observed:.3g}{rng}: "
                            "the interval straddles the gate. Follow up, accept "
                            "the abstention, or drop it." if v and v.observed
                            is not None else "No claim either way.")))
            else:
                r = h.review
                out.append(S.InboxItem(
                    **base, status="reviewed", ts=r.ts, decided_by=r.by,
                    decision=r.decision,
                    follow_up_campaign_id=r.follow_up_campaign_id,
                    title=f"{h.head}: {_VERB[r.decision]}",
                    detail=(f"“{r.note}”" if r.note else "")))
    return out


@router.get("", response_model=list[S.InboxItem])
def list_inbox(status: str = Query("pending", pattern="^(pending|all)$"),
               program: str | None = Query(None, description="only this program's campaigns")
               ) -> list[S.InboxItem]:
    """A decision belongs to a CAMPAIGN (its lab submission or its abstained
    candidate); a program sees the decisions of all its campaigns."""
    items = _approval_items() + _review_items()
    progs = program_index()
    for i in items:
        i.program = progs.get(i.campaign_id) if i.campaign_id else None
    if program:
        items = [i for i in items if i.program and i.program.slug == program]
    if status == "pending":
        items = [i for i in items if i.status == "pending"]
    return sorted(items, key=lambda i: -(i.ts or 0))


@router.post("/{item_id}/decision", response_model=S.InboxItem)
def decide(item_id: str, body: S.DecisionIn, request: Request) -> S.InboxItem:
    """Approve or decline a paused lab submission. The decider is the
    authenticated person, never a field in the body."""
    from proef.approvals import ApprovalInbox
    from proef.paths import APPROVALS_FILE
    inbox = ApprovalInbox(str(APPROVALS_FILE))
    if item_id not in inbox.state():
        raise HTTPException(404, S.Problem(
            type="approval-not-found", title="Approval not found",
            detail=item_id).model_dump())
    user = who(request)
    inbox.decide(item_id, body.approve, by=user,
                 data={"exclude": body.exclude, "note": body.note} if (body.exclude or body.note) else None)
    _seal(item_id, inbox.state()[item_id]["title"], body, user)
    return next(i for i in _approval_items() if i.id == item_id)


def _seal(item_id: str, title: str, body: S.DecisionIn, user: str) -> None:
    """A human approval is a governance event: seal it in the campaign's
    hash-chained branch under the approver's name (the approvals log alone is
    not tamper-evident)."""
    m = PROBLEM_ID.search(title)
    if not m:
        return
    from proef.adapters.store.sqlite import get_store
    from proef.core.contracts import Actor, ActorKind, Envelope, EventType
    from proef.core.interfaces import record_for
    from proef.views import ids as _ids
    get_store(str(_ids.PROVENANCE_DB)).append(record_for(
        Envelope(experiment_branch_id=f"problem/{m.group(1)}"),
        EventType.gate_decision, Actor(kind=ActorKind.human, id=user),
        decision={"kind": "human_approval", "approval_id": item_id,
                  "title": PROBLEM_ID.sub("", title).strip(), "approve": body.approve,
                  "note": body.note[:500], **({"removed": body.exclude} if body.exclude else {})}))
