"""The program read-model and the budget rules: a program's gate and limits, its campaigns' digests (cached), how many
lab runs are left, and the engine config for a launch. Shared by the routers; none of this is HTTP.
"""
from __future__ import annotations

import threading
import time

from fastapi import HTTPException

from proef import program as program_cfg
from proef.api.v1 import schemas as S
from proef.api.v1.services.campaigns import (campaign_status, funnel_of, hypothesis_summary, load_campaign, reviews_of,
                                             suggestions_of, testable, workbench_store)
from proef.api.v1.services.status import ACTIVE
from proef.views.ids import row_status

CLAIMED = ("confirmed", "validated")

def gate_of(doc: dict) -> S.Gate:
    direction = program_cfg.gate_direction(doc)
    value = doc.get("gate_value")
    if value is None:
        try:
            value = program_cfg.gate_threshold_um(doc)
        except Exception:  # noqa: BLE001 (a program without a numeric gate has none to show)
            value = None
    metric = program_cfg.gate_metric(doc)
    unit = program_cfg.gate_unit(doc)
    from proef.derivation import criteria_label, metric_label
    label = metric_label(metric)
    if value is not None:
        label = criteria_label(metric, direction, value)
    if unit and "(" not in label:
        label += f" {unit}"
    return S.Gate(metric=metric, direction=direction,
                  threshold=float(value) if value is not None else None,
                  unit=unit, label=label)


def limits_of(doc: dict) -> S.Limits:
    """A program's caps; programs created before limits existed get the defaults."""
    try:
        return S.Limits(**(doc.get("limits") or {}))
    except Exception:  # noqa: BLE001 - a malformed stored value must not hide the program
        return S.Limits()


_DIGEST_TTL = 30.0           # seconds: a safety net for what the change token does not see (a program renamed, a spec edited)
_DIGEST_MAX = 2000
_digests: dict[str, tuple[tuple, float, S.CampaignDigest, list]] = {}
_digests_lock = threading.Lock()


def campaign_digest(eid: str):
    """(CampaignDigest, [hypotheses]) for one campaign, no chain verify.

    Building one reads and parses the campaign's whole ledger branch, and the workbench asks for every campaign's
    several times a minute per open tab. So it is cached against `change_token` (registry row, live status, ledger
    branch version): while none of those moved, the answer is the same one. Callers get their own copy, because
    they attach to it (`dg.best`)."""
    from proef.views.experiment import change_token
    token = change_token(eid, workbench_store())
    now = time.time()
    if token is not None:
        with _digests_lock:
            hit = _digests.get(eid)
        if hit and hit[0] == token and now - hit[1] < _DIGEST_TTL:
            return hit[2].model_copy(deep=True), [h.model_copy(deep=True) for h in hit[3]]
    ws, row, detail, branch, recs = load_campaign(eid)
    reviews = reviews_of(recs)
    suggestions = suggestions_of(recs)
    hyps = [hypothesis_summary(c, None, reviews, suggestions) for c in testable(detail.get("cards"))]
    status = campaign_status(detail.get("status") or row_status(row), recs)
    runs = sum(1 for r in recs if r.event_type.value == "lab_run" and (r.decision or {}).get("run_id"))
    dg = S.CampaignDigest(
        id=eid, title=detail.get("objective") or row.get("question") or eid,
        status=status, updated_at=row.get("updated_at"),
        funnel=funnel_of(hyps), runs_used=runs)
    if token is not None:
        with _digests_lock:
            if len(_digests) >= _DIGEST_MAX:
                _digests.pop(next(iter(_digests)))         # the oldest entry
            _digests[eid] = (token, now, dg, hyps)
    return dg.model_copy(deep=True), [h.model_copy(deep=True) for h in hyps]


def runs_committed(slug: str, lim: S.Limits) -> int:
    """Lab runs the program's campaigns have used or still hold in reserve. A campaign in progress reserves its
    whole budget (read from the config it was launched with; the program cap if that is gone), so parallel
    campaigns cannot together promise more than `max_lab_runs`. A finished one counts only what it used."""
    import json
    from proef.paths import CAMPAIGN_DIR
    total = 0
    for link in program_cfg.links_for(slug):
        if link["role"] != "leaf" or link["eid"].startswith("hand-"):
            continue                      # a hand run never submits to a lab
        try:
            dg, _ = campaign_digest(link["eid"])
        except HTTPException:
            continue
        if dg.status not in ACTIVE:
            total += dg.runs_used
            continue
        try:
            held = int(json.loads((CAMPAIGN_DIR / f"{link['eid']}.json").read_text())["budget"]["max_total_runs"])
        except Exception:  # noqa: BLE001 - no readable config: assume it may use the whole cap
            held = lim.max_lab_runs
        total += max(dg.runs_used, held)
    return total


def runs_left(slug: str, lim: S.Limits) -> int:
    return max(0, lim.max_lab_runs - runs_committed(slug, lim))


def best_of(hyps, direction: str, cid: str, title: str) -> S.BestResult | None:
    claimed = [h for h in hyps if h.state in CLAIMED
               and h.verdict and h.verdict.observed is not None]
    pool = claimed or [h for h in hyps if h.verdict
                       and h.verdict.observed is not None]
    if not pool:
        return None
    pick = (min if direction == "min" else max)(
        pool, key=lambda h: h.verdict.observed)
    return S.BestResult(campaign_id=cid, campaign_title=title,
                        candidate=pick.head, state=pick.state,
                        observed=pick.verdict.observed, ci=pick.verdict.ci)


def collect():
    """[(CampaignDigest, [HypothesisSummary])] for every live campaign."""
    out = []
    for row in workbench_store().ongoing() + workbench_store().finished(500):
        if (row.get("payload") or {}).get("archived"):
            continue
        try:
            out.append(campaign_digest(row["id"]))
        except HTTPException:
            continue
    return out


def campaign_doc(p: dict, body: S.CampaignCreate, *, runs: int | None = None, hypotheses: int | None = None,
                 model_calls: int | None = None) -> dict:
    """The engine config for one campaign: the program's gate and caps, narrowed by what the request asks for.
    `runs`/`hypotheses`/`model_calls` carry a research tree leaf's own slice of the program's budget."""
    lim = limits_of(p.get("program") or {})
    doc = {**(p.get("program") or {}), "autonomy": body.autonomy,
           # a campaign may ask for less than the program allows, never more
           "k": min(body.k or lim.breadth, lim.breadth),
           "rounds": min(body.rounds or min(2, lim.max_rounds), lim.max_rounds),
           "replan": bool(body.replan and not [c for c in body.candidates if c.strip()]),
           "followups": bool(body.followups and not [c for c in body.candidates if c.strip()]),
           "orchestrator": body.orchestrator if not [c for c in body.candidates if c.strip()] else "fixed",
           "max_families": lim.max_families, "max_variants_per_family": lim.max_variants_per_family,
           "budget": {"max_total_runs": min(runs or lim.max_lab_runs, lim.max_lab_runs),
                      "max_hypotheses_total": min(hypotheses or lim.max_hypotheses, lim.max_hypotheses),
                      "max_model_calls": min(model_calls or lim.max_model_calls, lim.max_model_calls),
                      **({"wall_clock_secs": float(lim.max_wall_minutes * 60)} if lim.max_wall_minutes else {})},
           "candidates": ",".join(c.strip() for c in body.candidates if c.strip())}
    if body.objective:
        doc["objective"] = body.objective
    if body.sub_problem is not None:
        sp = body.sub_problem
        doc["objective"] = sp.objective
        if sp.metric and sp.gate is not None:
            doc.update(custom=True, metric=sp.metric, direction=sp.direction, gate_value=sp.gate, unit=sp.unit or "")
    return doc
