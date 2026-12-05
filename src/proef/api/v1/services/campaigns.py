"""The campaign read-model: turning a campaign's registry row and ledger branch into the typed v1 views.

Shared by the routers; none of this is HTTP. (It was the first 470 lines of the campaigns router.)
"""
from __future__ import annotations

import re

from fastapi import HTTPException

from proef import views
from proef.api.v1 import schemas as S
from proef.views import ids as _ids
from proef.views.experiment import _branch_records
from proef.wizard_store import WizardStore


_STATE = {"inconclusive": "abstained", "invalidated": "refuted"}
_JUDGED = {"confirmed", "validated", "abstained", "refuted"}
_TESTED = _JUDGED | {"in_lab"}


def _norm(x: str | None) -> str | None:
    return _STATE.get(x, x) if x else x


# ------------------------------------------------------------------ helpers
def workbench_store() -> WizardStore:
    return WizardStore()


def program_index() -> dict[str, S.ProgramRef]:
    """eid -> the program that links it."""
    from proef import program as program_cfg
    out: dict[str, S.ProgramRef] = {}
    for p in program_cfg.list_programs():
        for link in program_cfg.links_for(p["slug"]):
            out.setdefault(link["eid"],
                           S.ProgramRef(slug=p["slug"], name=p["name"]))
    return out


def _cand(rec) -> str | None:
    d = rec.decision or {}
    if d.get("candidate"):
        return str(d["candidate"])
    if rec.artifact:
        c = (rec.artifact.metadata or {}).get("candidate")
        return str(c) if c else None
    return None


def summarize(rec) -> tuple[str, str, str | None]:
    """(kind, human text, candidate) for one provenance record."""
    et = rec.event_type.value
    d = rec.decision or {}
    cand = _cand(rec)
    if et == "problem_defined":
        return "problem", f"Problem defined: {d.get('objective', '')}", None
    if et == "hypothesis_proposed":
        label = cand or str(d.get("statement", ""))[:60]
        return "proposed", f"Proposed {label}", cand
    if et == "hypotheses_filtered":
        if d.get("kind") == "plan_review":
            return ("review", f"Plan review: {len(d.get('decisions') or [])} hypothes"
                    f"{'is' if len(d.get('decisions') or []) == 1 else 'es'} removed before testing", None)
        if d.get("kind") == "acquisition_selection":
            return ("batch", f"Batch chosen by {d.get('policy')}: "
                    f"{len(d.get('picks') or [])} picked, "
                    f"{len(d.get('refusals') or [])} refused", None)
        decs = d.get("decisions") or []
        return ("batch", f"Portfolio filtered: "
                f"{sum(1 for x in decs if x.get('selected'))} of "
                f"{len(decs)} selected", None)
    if et == "lab_run":
        return ("run", f"Run {d.get('run_id', '?')} submitted"
                + (f": {d['title']}" if d.get("title") else ""), cand)
    if et == "synthesis_complete":
        return ("make", f"Synthesised {d.get('candidate', '?')}: yield "
                f"{d.get('yield_pct', '?')}%, purity {d.get('purity', '?')}%",
                cand)
    if et in ("hypothesis_validated", "hypothesis_invalidated",
              "hypothesis_inconclusive"):
        word = {"hypothesis_validated": "VALIDATED",
                "hypothesis_invalidated": "REFUTED",
                "hypothesis_inconclusive": "ABSTAINED"}[et]
        obs = d.get("observed")
        if d.get("family_id") and not cand:
            # a family's claim, derived from its variants' verdicts
            return ("verdict", f"Family “{d['family_id']}”: {word} ({d.get('reason') or 'derived from its variants'})", None)
        return ("verdict", f"{cand or '?'}: {word}"
                + (f": observed {obs}" if obs is not None else ""), cand)
    if et == "gate_decision" and d.get("kind") == "orchestrator_choice":
        who_ = {"model": "the model", "fixed": "the configured order", "fixed-fallback": "the configured order (the model's choice was not usable)"}.get(d.get("source"), "the orchestrator")
        return ("gate", f"After round {d.get('round')}: {who_} chose {str(d.get('chosen', '?')).replace('_', ' ')}"
                + (f": {d['why']}" if d.get("why") else ""), None)
    if et == "gate_decision" and d.get("kind") == "campaign_stopped":
        why_ = {"halt": "the operator's stop switch", "wall_clock": "the wall-clock budget", "orchestrator": "the orchestrator"}.get(d.get("why"), str(d.get("why")))
        return ("gate", f"Campaign ended early by {why_}" + (f": {d['detail']}" if d.get("detail") else ""), None)
    if et == "tool_invocation" and d.get("kind") == "tool_call":
        outcome = "refused" if d.get("refused") else (d.get("status") or "done")
        return ("tool", f"{rec.actor.id} called {d.get('tool', '?')}: {outcome}", None)
    if et == "gate_decision" and d.get("kind") == "tool_refused":
        return ("gate", f"Tool refused ({d.get('tool', '?')}): {d.get('reason', '')}", None)
    if et == "gate_decision" and d.get("kind") == "human_approval":
        verb = "approved" if d.get("approve") else "declined"
        return ("review", f"{rec.actor.id} {verb} the lab submission “{d.get('title', '')}”", cand)
    if et == "gate_decision" and d.get("kind") == "human_review":
        verb = {"follow_up": "follow up", "accept": "accept as inconclusive",
                "drop": "drop"}.get(d.get("decision"), d.get("decision"))
        return ("review", f"{rec.actor.id} decided to {verb} {cand or '?'}"
                + (f": “{d['note']}”" if d.get("note") else ""), cand)
    if et == "gate_decision" and d.get("kind") == "plan_decision":
        who_ = d.get("decided_by", "someone")
        if not d.get("approved"):
            return ("review", f"{who_} {'emptied' if d.get('reason') == 'every hypothesis was removed' else 'declined'} "
                    "the research plan: nothing was submitted to the lab"
                    + (f" (“{d['note']}”)" if d.get("note") else ""), None)
        rm = len(d.get("removed") or [])
        return ("review", f"{who_} approved the research plan: {d.get('n_kept')} of {d.get('n_proposed')} "
                f"hypotheses go ahead" + (f" ({rm} removed)" if rm else ""), None)
    if et == "gate_decision" and d.get("kind") == "hand_run":
        return ("run", f"{rec.actor.id} registered a hand-run campaign for "
                f"{', '.join(d.get('candidates') or [])} against {d.get('gate', 'the gate')}", None)
    if et == "gate_decision" and d.get("kind") == "results_submitted":
        return ("run", f"{rec.actor.id} submitted a plate ({d.get('original_name', '?')}): judging "
                f"{', '.join(d.get('candidates') or []) or 'nothing'}", None)
    if et == "gate_decision" and d.get("kind") == "analysis_attached":
        return ("review", f"{rec.actor.id} attached analysis {d.get('analysis_id', '?')} as evidence"
                + (f" for {d['candidate']}" if d.get("candidate") else ""), d.get("candidate"))
    if et == "gate_decision":
        kind = d.get("kind", "gate")
        reason = d.get("reason") or d.get("action") or ""
        return ("gate", f"{kind.replace('_', ' ').capitalize()}"
                + (f": {reason}" if reason else ""), cand)
    if et == "stage_transition":
        stage = str(d.get("stage", d.get("kind", "")))
        if d.get("kind") == "round_start":
            return ("round", f"Round {d.get('round')} started: "
                    f"{', '.join(d.get('candidates') or [])}", None)
        if stage.endswith("-complete") and stage.startswith("round-"):
            return "round", f"Round {stage.split('-')[1]} complete", None
        if d.get("kind") == "review_report":
            n = len(d.get("findings") or [])
            return ("review", "Reviewer: no findings" if not n
                    else f"Reviewer: {n} finding(s)", None)
    return "event", et.replace("_", " ").capitalize(), cand


def _ts(rec) -> float | None:
    return getattr(getattr(rec, "envelope", None), "created_at", None)


ROLE = {
    "campaign": "Campaign orchestrator: proposes, selects, tests and judges",
    "synthesis": "Make: synthesis and batch QC",
    "bioprocess": "Make: bioprocess stability QC",
    "reviewer": "Independent reviewer: audits every verdict",
    "llm-reviewer": "Advisory LLM reviewer: can only add flags",
    "safety": "Safety gate: refuses unsafe submissions",
    "planner": "Planner: decomposes the objective into sub-problems",
    "program": "Program registry",
}


def _actor(rec) -> tuple[str, str, str | None]:
    a = rec.actor
    return a.id, a.kind.value, a.model_version


def _role(aid: str, kind: str) -> str:
    if kind == "human":
        return "Scientist: human decisions"
    return ROLE.get(aid, aid)


_QUIET = {"proposed", "event"}      # kept in provenance, hidden in the feed


def activity_items(recs, limit: int = 50) -> list[S.ActivityItem]:
    out = []
    for r in recs:
        kind, text, cand = summarize(r)
        if kind in _QUIET:
            continue
        out.append(S.ActivityItem(ts=_ts(r), kind=kind, text=text,
                                  candidate=cand, actor=_actor(r)[0], event=r.event_type.value,
                                  hash=(r.record_hash or "")[:7] or None))
    return list(reversed(out))[:limit]


def _id2cand(recs) -> dict[str, str]:
    m: dict[str, str] = {}
    for r in recs:
        if r.event_type.value == "hypothesis_proposed":
            c = _cand(r)
            hid = (r.decision or {}).get("hypothesis_id")
            for k in (hid, r.artifact.artifact_id if r.artifact else None):
                if k and c:
                    m[k] = c
    return m


def _why_rounds(recs, detail_rounds) -> list[S.Round]:
    id2c = _id2cand(recs)
    # one record per round's selection. A plan REMOVAL also writes a 'filtered' record (kind plan_review); counting it
    # would shift every round's explanation by one
    portfolio = [r.decision for r in recs
                 if r.event_type.value == "hypotheses_filtered"
                 and (r.decision or {}).get("decisions") is not None
                 and (r.decision or {}).get("kind") != "plan_review"]
    out = []
    for rd in detail_rounds:
        n = rd["round"]
        sel, why = rd.get("selection"), None
        if sel:
            why = S.Why(
                policy=sel.get("policy"),
                policy_version=(str(sel["policy_version"])
                                if sel.get("policy_version") is not None else None),
                k=sel.get("k"),
                target=sel.get("target"), direction=sel.get("direction"),
                note=sel.get("note", ""),
                picks=[S.Pick(candidate=p["candidate"],
                              reason=p.get("reason", ""),
                              score=p.get("acquisition"), mean=p.get("mean"),
                              sd=p.get("sd")) for p in sel.get("picks", [])],
                refusals=[S.Refusal(candidate=x["candidate"],
                                    reason=x.get("reason", ""))
                          for x in sel.get("refusals", [])])
        elif 0 <= n - 1 < len(portfolio):
            decs = portfolio[n - 1].get("decisions", [])

            def name(d):
                return id2c.get(d.get("hypothesis_id"),
                                d.get("hypothesis_id", "?"))
            why = S.Why(
                policy="portfolio score", k=sum(1 for d in decs
                                                if d.get("selected")),
                picks=[S.Pick(candidate=name(d), reason=d.get("reason", ""),
                              score=d.get("score"))
                       for d in decs if d.get("selected")],
                refusals=[S.Refusal(candidate=name(d),
                                    reason=d.get("reason") or "not selected")
                          for d in decs if not d.get("selected")])
        out.append(S.Round(n=n, candidates=rd["candidates"],
                           verdicts={k: _norm(v) or v
                                     for k, v in rd.get("verdicts", {}).items()},
                           why=why))
    return out


def reviews_of(recs) -> dict[str, S.Review]:
    """Latest human decision per hypothesis id (and candidate)."""
    out: dict[str, S.Review] = {}
    for r in recs:
        d = r.decision or {}
        if d.get("kind") != "human_review" or not d.get("decision"):
            continue
        rv = S.Review(decision=d["decision"], note=d.get("note", ""),
                      by=r.actor.id, ts=_ts(r),
                      follow_up_campaign_id=d.get("follow_up_campaign_id"))
        for k in (d.get("hypothesis_id"), d.get("candidate")):
            if k:
                out[str(k)] = rv
    return out


def suggestions_of(recs) -> dict[str, S.Suggestion]:
    """The model's suggestion per hypothesis, and whether a follow-up was made from it. The FIRST real proposal wins: a later
    duplicate (status duplicate_proposal) must not replace a valid suggestion, and a proposal whose action was not one of
    the three is not shown at all, rather than as an accept."""
    ran = {(r.decision or {}).get("followup_of") for r in recs
           if r.event_type.value == "hypothesis_proposed" and (r.decision or {}).get("followup_of")}
    out: dict[str, S.Suggestion] = {}
    for r in recs:
        d = r.decision or {}
        hid = str(d.get("hypothesis_id") or "")
        if d.get("kind") != "followup_proposal" or not hid or hid in out:
            continue
        v, pr = d.get("validation") or {}, d.get("params") or {}
        if d.get("action") not in ("follow_up", "accept", "drop") or v.get("status") in ("duplicate_proposal", "unknown_hypothesis"):
            continue
        out[hid] = S.Suggestion(
            action=d["action"], ok=bool(v.get("ok")), status=str(v.get("status", "")), reasons=list(v.get("reasons") or []),
            replicates=pr.get("replicates"), replicates_requested=pr.get("replicates_requested"),
            concentrations=pr.get("concentrations"), why=str(d.get("rationale") or "")[:300], ran=hid in ran)
    return out


def hypothesis_summary(card, gate_label: str | None = None,
                reviews: dict | None = None, suggestions: dict | None = None) -> S.HypothesisSummary:
    v = card.get("verdict")
    verdict = None
    if v and v.get("status"):
        status = _norm(str(v["status"]).lower())
        if status in ("confirmed", "validated", "abstained", "refuted"):
            ci = v.get("ci")
            verdict = S.Verdict(
                status=status, observed=v.get("observed"),
                ci=list(ci) if ci else None, unit_label=v.get("unit_label"),
                margin=v.get("margin") or None,
                extrapolation=bool(v.get("extrapolation")))
    return S.HypothesisSummary(
        id=card["key"], candidate=card.get("candidate"), family=card.get("family"),
        head=card.get("head") or card["key"],
        statement=card.get("statement") or "",
        state=_norm(card["state"]) or card["state"],  # ty: ignore[invalid-argument-type]  # pydantic checks the value
        stage=card.get("stage") or "",
        round=card.get("round"), verdict=verdict,
        gate_label=gate_label or card.get("gate_label"),
        selected=bool(card.get("selected")),
        review=(reviews or {}).get(card["key"])
        or (reviews or {}).get(str(card.get("candidate"))),
        suggestion=(suggestions or {}).get(card["key"]))


def funnel_of(hyps: list[S.HypothesisSummary]) -> S.Funnel:
    st = [h.state for h in hyps]
    tested = sum(s in _TESTED for s in st)
    return S.Funnel(
        proposed=len(st),
        selected=tested + sum(s in ("selected", "refused") for s in st),
        tested=tested, judged=sum(s in _JUDGED for s in st),
        claimed=sum(s in ("confirmed", "validated") for s in st),
        refuted=sum(s == "refuted" for s in st),
        abstained=sum(s == "abstained" for s in st))


def _gate(recs, cards, detail) -> S.Gate:
    """The campaign's gate, from what the VERDICTS were judged against (the
    recorded decision), then the problem's hard constraint, then the program.
    Per-card proposal-time thresholds are not authoritative (a hypothesis
    can be proposed against a prediction, then judged against the gate)."""
    from proef.derivation import criteria_label
    for r in reversed(recs):
        d = r.decision or {}
        if d.get("threshold") is not None and d.get("metric") \
                and d.get("verdict"):
            direction = d.get("direction") or "min"
            return S.Gate(
                metric=d["metric"], direction=direction,
                threshold=float(d["threshold"]),
                label=criteria_label(d["metric"], direction,
                                     d["threshold"]))
    for c in detail.get("constraints") or []:
        if c.get("limit") is not None:
            direction = "max" if ">=" in (c.get("description") or "") else "min"
            label = criteria_label(c.get("name"), direction, c["limit"])
            if c.get("unit") and "(" not in label:
                label += f" {c['unit']}"
            return S.Gate(metric=c.get("name"), direction=direction,
                          threshold=float(c["limit"]), unit=c.get("unit"),
                          label=label)
    g = ((detail.get("program") or {}).get("gate")) or {}
    if g.get("value") is not None:
        return S.Gate(metric=g.get("metric"), direction=g.get("direction"),
                      threshold=g["value"], unit=g.get("unit"),
                      label=f"{g.get('metric')} {g.get('symbol', '')} "
                            f"{g['value']}")
    for c in cards:
        if c.get("threshold") is not None:
            return S.Gate(threshold=float(c["threshold"]),
                          label=c.get("gate_label"))
    return S.Gate()


def _reviewer(recs) -> S.Reviewer | None:
    last = None
    for r in recs:
        d = r.decision or {}
        if d.get("kind") == "review_report":
            last = d
    if last is None:
        return None
    return S.Reviewer(
        critical=last.get("critical", 0), warnings=last.get("warnings", 0),
        findings=[S.ReviewFinding(severity=f.get("severity", "?"),
                                  kind=f.get("kind", "?"),
                                  candidate=f.get("candidate"),
                                  detail=f.get("detail", ""))
                  for f in last.get("findings") or []])


def _chain(branch: str | None, recs) -> S.ChainStatus:
    if not branch:
        return S.ChainStatus(verified=True, records=0)
    from proef.adapters.store.sqlite import get_store
    problems = get_store(str(_ids.PROVENANCE_DB)).verify_chain(branch)
    return S.ChainStatus(verified=not problems, records=len(recs),
                         problems=problems[:10])




def campaign_status(raw: str, recs) -> str:
    """The registry status lags (a launched campaign stays 'executing' for
    ever when no log marker exists); the ledger knows: the autonomous loop
    writes its reviewer report last, so its presence means the campaign is
    complete."""
    if any((r.decision or {}).get("kind") == "hand_run" for r in recs):
        # nothing is running: the person runs the plate, so the campaign is
        # either waiting for their data or done
        judged = {r.artifact.artifact_id for r in recs if r.artifact and r.event_type.value in (
            "hypothesis_validated", "hypothesis_invalidated", "hypothesis_inconclusive")}
        proposed = {r.artifact.artifact_id for r in recs
                    if r.artifact and r.event_type.value == "hypothesis_proposed"}
        return "awaiting_results" if proposed - judged else "completed"
    if any((r.decision or {}).get("kind") == "plan_decision" and not (r.decision or {}).get("approved")
           for r in recs):
        return "declined"          # the person declined (or emptied) the plan: nothing was submitted
    if raw in ("executing", "running", "interrupted", "verdict recorded") \
            and any((r.decision or {}).get("kind") == "review_report"
                    for r in recs):
        return "completed"
    return raw


PROBLEM_ID = re.compile(r"\[problem/([^\]]+)\]")


def campaign_for_problem(pid: str) -> tuple[str, str] | None:
    """(campaign id, title) whose agent runs the problem branch `pid`."""
    ws = workbench_store()
    try:                      # a running campaign announces its branch itself
        from proef.autoloop import announced_branches
        announced = {v: k for k, v in announced_branches().items()}
    except Exception:  # noqa: BLE001 (best effort: the branch map is optional)
        announced = {}
    for e in ws.ongoing() + ws.finished(500):
        ag = (e.get("payload") or {}).get("agent") or {}
        if ag.get("problem_id") == pid or announced.get(pid) == e["id"]:
            return e["id"], e.get("question") or e["id"]
    return None


def problem_id_for(eid: str, detail: dict) -> str | None:
    """The campaign's problem branch id. A RUNNING campaign has not been linked in the registry yet, but it
    announces its branch the moment it exists: use that, so what it is waiting for shows up on its own page."""
    pid = (detail.get("agent") or {}).get("problem_id")
    if pid:
        return pid
    try:
        from proef.autoloop import announced_branches
        return announced_branches().get(eid)
    except Exception:  # noqa: BLE001 - best effort, as everywhere the branch map is read
        return None


def testable(cards: list) -> list:
    """Cards a person can test. A family's parent claim has no candidate of its own: it is the idea the
    variants test, shown in the plan, and must not be counted as a hypothesis awaiting an experiment."""
    return [c for c in cards or [] if c.get("candidate")]


def plan_of(payload) -> S.Plan | None:
    """The plan carried by an approval request, if it has one (tolerant of malformed payloads)."""
    if not isinstance(payload, dict) or "families" not in payload:
        return None
    try:
        return S.Plan(**payload)
    except Exception:  # noqa: BLE001 - a bad payload must not hide the approval itself
        return None


def pending_approvals(problem_id: str | None) -> list[S.ApprovalRef]:
    """Lab submissions of THIS campaign waiting for a human (gate autonomy)."""
    if not problem_id:
        return []
    from proef.approvals import ApprovalInbox
    from proef.paths import APPROVALS_FILE
    out = []
    for k, v in ApprovalInbox(str(APPROVALS_FILE)).state().items():
        m = PROBLEM_ID.search(v.get("title", ""))
        if v.get("status") == "pending" and m and m.group(1) == problem_id:
            out.append(S.ApprovalRef(id=k, title=v["title"], detail=v.get("detail", ""),
                                     ts=v.get("ts"), plan=plan_of(v.get("payload"))))
    return out


def load_campaign(eid: str):
    ws = workbench_store()
    row = ws.get(eid)
    if not row:
        raise HTTPException(404, S.Problem(
            type="campaign-not-found", title="Campaign not found",
            detail=eid).model_dump())
    detail = views.experiment_detail(eid, ws) or {}
    branch = detail.get("branch")
    recs = _branch_records(branch, _ids.PROVENANCE_DB)
    return ws, row, detail, branch, recs
