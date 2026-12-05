"""/api/v1/campaigns, the campaign cockpit's data.

Everything here is a pure adaptation of the existing read-models in
`proef.views` into the typed v1 contract (see schemas.py); no engine logic
lives in this file.
"""
from __future__ import annotations


from fastapi import APIRouter, HTTPException, Query, Request

from proef import views
from proef.api.v1 import schemas as S
from proef.api.v1.deps import who
from proef.api.v1.services.campaigns import (
    _actor,
    _cand,
    _chain,
    _gate,
    _reviewer,
    _role,
    _ts,
    _why_rounds,
    activity_items,
    campaign_status,
    funnel_of,
    hypothesis_summary,
    load_campaign,
    pending_approvals,
    problem_id_for,
    program_index,
    reviews_of,
    suggestions_of,
    summarize,
    testable,
    workbench_store)
from proef.api.v1.services.status import ACTIVE
from proef.views import ids as _ids
from proef.views.experiment import _branch_records
from proef.views.ids import row_status

router = APIRouter(prefix="/campaigns", tags=["campaigns"])



# ------------------------------------------------------------------ routes
@router.get("", response_model=list[S.CampaignSummary])
def list_campaigns(program: str | None = Query(None),
                   status: str | None = Query(None),
                   include_archived: bool = False) -> list[S.CampaignSummary]:
    ws = workbench_store()
    rows = ws.ongoing() + ws.finished(500)
    progs = program_index()
    from proef.governance import PauseRegistry
    held = PauseRegistry().active()
    out = []
    for e in rows:
        payload = e.get("payload") or {}
        if payload.get("archived") and not include_archived:
            continue
        ag = payload.get("agent") or {}
        pref = progs.get(e["id"])
        st = row_status(e)
        if st in ("executing", "running", "interrupted") and ag.get("problem_id"):
            st = campaign_status(st, _branch_records(f"problem/{ag['problem_id']}",
                                             _ids.PROVENANCE_DB))
        if program and (not pref or pref.slug != program):
            continue
        if status and st != status:
            continue
        out.append(S.CampaignSummary(
            id=e["id"], title=e.get("question") or e["id"], status=st,
            autonomy=ag.get("autonomy"), program=pref,
            updated_at=e.get("updated_at"),
            problem_id=ag.get("problem_id"),
            paused=st in ACTIVE and (f"campaign:{ag.get('problem_id')}" in held
                                           or bool(pref and f"program:{pref.slug}" in held))))
    out.sort(key=lambda c: -(c.updated_at or 0))
    return out


def plan_review_of(recs) -> S.PlanReview | None:
    """The first (initial) plan decision on the chain, if a person reviewed a model's plan."""
    for r in recs:
        d = r.decision or {}
        if d.get("kind") == "plan_decision" and d.get("stage", "initial") == "initial":
            return S.PlanReview(approved=bool(d.get("approved")), by=str(d.get("decided_by") or "someone"),
                                proposed=int(d.get("n_proposed") or 0), kept=int(d.get("n_kept") or 0),
                                removed=len(d.get("removed") or []), note=d.get("note") or None,
                                ts=r.ts.timestamp() if getattr(r, "ts", None) else None)
    return None


def llm_use(recs) -> S.LlmUse | None:
    """Which models took part, from what was RECORDED (never from current config)."""
    models, proposed, reviewed = [], 0, False
    for r in recs:
        d = r.decision or {}
        pb = d.get("predicted_by") if r.event_type.value == "hypothesis_proposed" else None
        if isinstance(pb, dict) and pb.get("source") == "llm":
            proposed += 1
            models.append(str(pb.get("model") or "unknown model"))
        if d.get("kind") == "review_report_llm" and not d.get("unavailable"):
            reviewed = True
            models.append(str(d.get("model") or "unknown model").split("/")[-1])
    return S.LlmUse(models=sorted(set(models)), proposed_hypotheses=proposed, reviewed=reviewed) \
        if models else None


@router.get("/{eid}", response_model=S.CampaignDetail)
def get_campaign(eid: str) -> S.CampaignDetail:
    ws, row, detail, branch, recs = load_campaign(eid)
    cards = testable(detail.get("cards"))
    gate = _gate(recs, cards, detail)
    rounds = _why_rounds(recs, detail.get("rounds") or [])
    tested_cands = {c for r in rounds for c in r.candidates}
    reviews = reviews_of(recs)
    suggestions = suggestions_of(recs)
    hyps = [hypothesis_summary(c, gate.label, reviews, suggestions) for c in cards]
    runs = sum(1 for r in recs if r.event_type.value == "lab_run"
               and (r.decision or {}).get("run_id"))
    progs = program_index()
    pid = problem_id_for(eid, detail)
    from proef.api.v1.services.pauses import pauses_for
    own_pause, program_pause = pauses_for(pid, prog.slug if (prog := progs.get(eid)) else None)
    return S.CampaignDetail(
        pause=own_pause, paused_by_program=program_pause,
        paused=bool(own_pause or program_pause) and campaign_status(detail.get("status") or row_status(row), recs) in ACTIVE,
        llm=llm_use(recs),
        plan_review=plan_review_of(recs),
        awaiting_approvals=pending_approvals(pid),
        id=eid, title=row.get("question") or eid,
        status=campaign_status(detail.get("status") or row_status(row), recs),
        autonomy=(detail.get("agent") or {}).get("autonomy"),
        program=progs.get(eid), updated_at=row.get("updated_at"),
        problem_id=pid,
        objective=detail.get("objective"), branch=branch,
        gate=gate,
        budget=S.Budget(runs_used=runs,
                        runs_max=(detail.get("spec") or {}).get("run_budget")),
        funnel=funnel_of(hyps), rounds=rounds,
        hypotheses=hyps,
        eliminated=[S.Refusal(candidate=str(x.get("candidate")),
                              reason=x.get("reason") or "not selected")
                    for x in detail.get("eliminated") or []
                    if str(x.get("candidate")) not in tested_cands],
        reviewer=_reviewer(recs), chain=_chain(branch, recs))


@router.get("/{eid}/hypotheses/{hid}", response_model=S.HypothesisDetail)
def get_hypothesis(eid: str, hid: str) -> S.HypothesisDetail:
    _, _, detail, branch, recs = load_campaign(eid)
    card = next((c for c in detail.get("cards") or [] if c["key"] == hid), None)
    if card is None:
        raise HTTPException(404, S.Problem(
            type="hypothesis-not-found", title="Hypothesis not found",
            detail=hid).model_dump())
    base = hypothesis_summary(card, _gate(recs, detail.get("cards") or [], detail).label,
                       reviews_of(recs), suggestions_of(recs))
    cand = card.get("candidate")
    mine = [r for r in recs
            if (r.decision or {}).get("hypothesis_id") == hid
            or (r.artifact and r.artifact.artifact_id == hid)
            or (cand and _cand(r) == cand)]
    from proef.derivation import describe
    deriv, runs = None, []
    for r in mine:
        d = r.decision or {}
        if d.get("derivation"):
            deriv = describe(d["derivation"])
        for k in ("evidence_run_id", "run_id"):
            if d.get(k) and d[k] not in runs:
                runs.append(d[k])
    events = []
    for r in mine:
        kind, text, c = summarize(r)
        events.append(S.ActivityItem(ts=_ts(r), kind=kind, text=text,
                                     candidate=c, actor=_actor(r)[0]))
    return S.HypothesisDetail(
        **base.model_dump(), rationale=card.get("rationale"),
        predicted=card.get("predicted"), predicted_by=card.get("predicted_by"),
        mechanism=card.get("mechanism"),
        refutation_condition=card.get("refutation_condition"),
        citation=card.get("citation"),
        citation_status=card.get("citation_status"),
        evidence=card.get("evidence"), derivation=deriv, evidence_runs=runs,
        events=events)


@router.get("/{eid}/hypotheses/{hid}/curves", response_model=S.CurveSet)
def get_curves(eid: str, hid: str) -> S.CurveSet:
    """The recorded dose–response data behind a verdict: every plate point,
    the fit with its interval, and the plate's QC: so a scientist can LOOK at
    the evidence, not only read the number."""

    from proef.fitting import hill_fit, hill_response
    from proef.labread import read_plate
    from proef.paths import DATA_DIR
    _, _, detail, branch, recs = load_campaign(eid)
    card = next((c for c in detail.get("cards") or [] if c["key"] == hid), None)
    if card is None:
        raise HTTPException(404, S.Problem(
            type="hypothesis-not-found", title="Hypothesis not found",
            detail=hid).model_dump())
    cand = card.get("candidate")
    items = views.narrative_data(recs, [], str(DATA_DIR)).get(
        "evidence", {}).get("curves", [])
    mine = sorted((i for i in items if i.get("candidate") == cand),
                  key=lambda i: i["run_id"])
    out = S.CurveSet(candidate=cand)
    for n, it in enumerate(mine):
        try:
            res = read_plate(it["path"])
        except Exception as exc:  # noqa: BLE001 (an unreadable evidence file is reported on the curve set)  # unreadable evidence file: say so
            out.note = f"could not read {it['run_id']}: {str(exc)[:80]}"
            continue
        pts = [(float(r["conc_um"]), float(r["value"]))
               for r in (m if isinstance(m, dict) else m.model_dump()
                         for m in res.records)
               if r.get("sample") == cand and not r.get("control")
               and isinstance(r.get("conc_um"), (int, float))
               and isinstance(r.get("value"), (int, float))]
        if not pts:
            continue
        comp = (res.analysis.get("compounds") or {}).get(cand) or {}
        fit = None
        if comp:
            line: list[S.CurvePoint] = []
            hf = hill_fit(pts, None)
            if comp.get("ic50_um") and hf:
                lo, hi = min(c for c, _ in pts) / 1.6, max(c for c, _ in pts) * 1.6
                for i in range(60):
                    c = lo * (hi / lo) ** (i / 59)
                    line.append(S.CurvePoint(
                        conc_um=c, value=hill_response(c, comp["ic50_um"],
                                                       hf["top"])))
            ci = comp.get("ic50_ci")
            fit = S.CurveFit(
                ic50_um=comp.get("ic50_um"),
                ci=list(ci) if ci else None, top=hf["top"] if hf else None,
                method=comp.get("fit_method"), model=comp.get("fit_model"),
                right_censored=bool(comp.get("right_censored")),
                left_censored=bool(comp.get("left_censored")), line=line)
        out.curves.append(S.Curve(
            run_id=it["run_id"],
            label="Primary screen" if n == 0 else f"Confirmation {n}",
            points=[S.CurvePoint(conc_um=c, value=v) for c, v in sorted(pts)],
            fit=fit, z_prime=res.z_prime,
            z_kind=(res.analysis or {}).get("z_prime_kind"),
            unit=getattr(res, "response_unit", None)))
    if not out.curves and not out.note:
        out.note = "no recorded plate file found for this candidate"
    return out


@router.get("/{eid}/activity", response_model=list[S.ActivityItem])
def get_activity(eid: str, limit: int = Query(50, ge=1, le=500)
                 ) -> list[S.ActivityItem]:
    _, _, _, _, recs = load_campaign(eid)
    return activity_items(recs, limit)


def _served_detail(decision: dict | None) -> dict | None:
    """A record's decision as the workbench serves it. The ledger keeps a model's answer so a run can be replayed, but the answer
    can be large and can carry study data, so the workbench serves its size, not its text. Whoever needs it reads the ledger."""
    if decision and decision.get("kind") == "model_response":
        n = decision.get("response_chars", len(decision.get("response") or ""))
        return {**decision, "response": f"<{n} characters, sealed in the ledger>"}
    return decision


@router.get("/{eid}/provenance", response_model=S.ProvenanceView)
def get_provenance(eid: str, limit: int = Query(500, ge=1, le=5000),
                   actor: str | None = Query(None, description="only this agent / person")
                   ) -> S.ProvenanceView:
    _, _, _, branch, recs = load_campaign(eid)
    items = []
    for r in recs:
        aid, kind, model = _actor(r)
        if actor and aid != actor:
            continue
        _, text, _ = summarize(r)
        detail = _served_detail(r.decision)
        items.append(S.ProvenanceRecord(
            ts=_ts(r), event=r.event_type.value, summary=text, actor=aid,
            actor_kind=kind, model_version=model, detail=detail))
    return S.ProvenanceView(chain=_chain(branch, recs), records=items[-limit:])


@router.get("/{eid}/agents", response_model=list[S.AgentSummary])
def get_agents(eid: str) -> list[S.AgentSummary]:
    """Who acted in this campaign, each agent/service/person with what it did."""
    _, _, _, _, recs = load_campaign(eid)
    by: dict[str, dict] = {}
    for r in recs:
        aid, kind, model = _actor(r)
        e = by.setdefault(aid, {"kind": kind, "model": model, "n": 0,
                                "ts": None, "text": ""})
        e["n"] += 1
        e["model"] = e["model"] or model
        _, text, _ = summarize(r)
        e["ts"], e["text"] = _ts(r), text
    out = [S.AgentSummary(id=k, kind=v["kind"], role=_role(k, v["kind"]),
                          model_version=v["model"], events=v["n"],
                          last_ts=v["ts"], last_text=v["text"])
           for k, v in by.items()]
    return sorted(out, key=lambda a: -a.events)


@router.post("/{eid}/hypotheses/{hid}/review", response_model=S.Review)
def review_hypothesis(eid: str, hid: str, body: S.ReviewIn,
                      request: Request) -> S.Review:
    """Record the scientist's decision on a hypothesis. Append-only and sealed
    in the same hash chain as everything the agents did."""
    from proef.adapters.store.sqlite import get_store
    from proef.core.contracts import Actor, ActorKind, Envelope, EventType
    from proef.core.interfaces import record_for
    _, _, detail, branch, recs = load_campaign(eid)
    card = next((c for c in detail.get("cards") or [] if c["key"] == hid), None)
    if card is None or not branch:
        raise HTTPException(404, S.Problem(
            type="hypothesis-not-found", title="Hypothesis not found",
            detail=hid).model_dump())
    user = who(request)
    rec = record_for(
        Envelope(experiment_branch_id=branch), EventType.gate_decision,
        Actor(kind=ActorKind.human, id=user),
        decision={"kind": "human_review", "hypothesis_id": hid,
                  "candidate": card.get("candidate"),
                  "decision": body.decision, "note": body.note[:500],
                  "follow_up_campaign_id": body.follow_up_campaign_id})
    get_store(str(_ids.PROVENANCE_DB)).append(rec)
    return S.Review(decision=body.decision, note=body.note[:500], by=user,
                    ts=_ts(rec),
                    follow_up_campaign_id=body.follow_up_campaign_id)


@router.post("/{eid}/archive", response_model=S.CampaignSummary)
def archive_campaign(eid: str) -> S.CampaignSummary:
    ws = workbench_store()
    if not ws.get(eid):
        raise HTTPException(404, S.Problem(
            type="campaign-not-found", title="Campaign not found",
            detail=eid).model_dump())
    ws.set_archived(eid, True)
    row = ws.get(eid) or {}
    return S.CampaignSummary(id=eid, title=row.get("question") or eid,
                             status=row_status(row))
