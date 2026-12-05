"""Proposing, scoring, selecting and re-planning the candidate portfolio."""
from __future__ import annotations


import logging

from proef.core.contracts import (
    Envelope, EventType,
)
from proef.core.hypothesis import (
    SuccessCriteria,
)
from proef.core.interfaces import record_for

Autonomy = str  # "act" | "gate" | "observe"



from proef.campaign.config import ResourceBudget
from proef.campaign.review import _findings, _gate_um, _narrative_flags

_log = logging.getLogger(__name__)


_log = logging.getLogger(__name__)


def _propose_and_score(cfg, tracker, problem, store, flywheel, say, lab_ctx=None):
    """Hypothesis portfolio + the scoring function ranking it each round."""
    family_scores: dict[str, float] = {}
    if cfg.hypothesis_source == "agent":
        from proef.hypothesis_agent import propose_families_with_agent
        budget = cfg.budget or ResourceBudget()
        used = budget.lab_runs_used(store, cfg.problem.problem_id or "")
        remaining_runs = max(0, budget.max_total_runs - used)
        grounding_text = None
        if cfg.grounding_tools or cfg.loop_compute:
            from proef.grounding import gather, library_secrets
            g = gather(cfg.model, cfg.problem, store, cfg.knowledge_services, cfg.grounding_tools,
                       protected=library_secrets(cfg.candidates, cfg.grounding_public_names) | {cfg.problem.problem_id or ""},
                       replay=cfg.grounding_replay,
                       compute=cfg.loop_compute, registry=cfg.prediction_registry, predictors=cfg.prediction_tools, modality=cfg.modality,
                       blinding=cfg.blinding)
            grounding_text = g.text or None
            say(f"grounding: {len(g.calls)} knowledge call(s), {len(g.used)} answered" + (f" (stopped: {g.stopped})" if g.stopped else ""))
        portfolio, family_scores = propose_families_with_agent(
            tracker, cfg.problem, cfg.model, candidates=cfg.candidates, grounding=grounding_text,
            modality=cfg.modality,
            max_families=cfg.max_families,
            max_variants_per_family=cfg.max_variants_per_family,
            max_total_hypotheses=max(0, budget.max_hypotheses_total
                                     - len(tracker.hypotheses)),
            existing_keys={(h.candidate, h.statement) for h in tracker.hypotheses.values()},
            skill_guidance=cfg.skill_guidance,
            flywheel=flywheel,
            notify=say, instruments=lab_ctx, predictors=cfg.prediction_tools,
            registry=cfg.prediction_registry)
        say(f"resource budget: {remaining_runs}/{budget.max_total_runs} lab runs remaining")
        say(f"agent proposed {len(portfolio)} variant hypotheses")
        _base = cfg.score_fn or (
            lambda h: family_scores.get(h.family or "", 0.5))
        score_fn = lambda h: _base(h) + flywheel.prior_bonus(h.family)
    else:
        portfolio = tracker.propose_portfolio(problem, cfg.hypotheses or [])
        # surrogate prior: rank config hypotheses by their own predicted
        # value under the gate direction (lower predicted is better under a
        # min-gate). Activates only when predictions differ — uniform
        # predictions keep the old constant, so explanatory-bonus and
        # flywheel tie-breaks are untouched.
        _pvs = {getattr(h, "predicted_value", None) for h in portfolio}
        _pvs.discard(None)
        if cfg.score_fn is not None:
            base_fn = cfg.score_fn
        elif len(_pvs) > 1:
            _con0 = next((c for c in problem.constraints if c.kind == "hard"
                          and c.limit is not None), None)
            _max_dir = ">=" in ((_con0.description if _con0 else None) or "")
            def base_fn(h, _md=_max_dir):
                pv = getattr(h, "predicted_value", None)
                if pv is None:
                    return 0.5
                pv = max(0.0, float(pv))
                return (pv / (1.0 + pv)) if _md else (1.0 / (1.0 + pv))
        else:
            base_fn = lambda h: 0.5
        score_fn = lambda h: base_fn(h) + flywheel.prior_bonus(h.family)
    return portfolio, score_fn


def _declare_criteria(problem, lab, portfolio, modality=None):
    """The pre-registered gate (SuccessCriteria) + the acquisition log-axis flag."""
    # metric-aware criteria: the problem's primary hard constraint is the
    # pre-registered gate — thread it into every hypothesis so verdicts
    # read the program's metric/direction, never a hardcoded IC50
    _con = next((c for c in problem.constraints if c.kind == "hard"
                 and c.limit is not None), None)
    _crit = None
    if _con is not None:
        from proef.core.hypothesis import SuccessCriteria
        _crit = SuccessCriteria(
            metric=_con.name,
            direction="max" if ">=" in (_con.description or "") else "min",
            threshold=float(_con.limit))
        if _crit.metric not in ("ic50_um", "value") and lab is not None \
                and hasattr(lab, "set_property_gate"):
            # the lab switches to dose-independent property readout ONLY
            # when the campaign really measures properties. A constraint
            # NAMED "potency" over dose-response assays is still an IC50
            # campaign — the per-round criteria below override it to
            # ic50_um; forcing property mode here would export flat
            # plates that Hill-fits then decode as fake nano-molar hits
            # (Oct-2026 review: eval drift caught exactly this)
            from proef.modality import metric_for_assay
            _dose_campaign = any(metric_for_assay(h.assay_type or "binding", modality)
                                 for h in portfolio)
            if not _dose_campaign:
                lab.set_property_gate(_crit.metric, _crit.direction,
                                      _crit.threshold)

    # acquisition axis: in a dose-response campaign the declared µM values
    # live on the LOG scale (predicted_sd is a fold uncertainty, not µM) —
    # the constraint NAME ("potency") tells you nothing about the scale,
    # the assay type does. Property campaigns rank linearly.
    from proef.modality import metric_for_assay as _mfa
    _acq_log = (any(_mfa(h.assay_type or "binding", modality) for h in portfolio)
                or (_crit is not None and _crit.metric == "ic50_um"))
    return _crit, _acq_log


def criteria_for_assay(assay_type: str, crit, modality: str | None = None):
    """The pre-registered criterion a hypothesis on this assay is judged by: the program's gate, in the assay's own metric.
    One place, so a hypothesis created any way (agent, plan, toolkit, MCP) is judged by the same rule. Which assays are
    dose-response fits is domain data in the modality pack, not a list in this code."""
    from proef.modality import metric_for_assay
    if metric_for_assay(assay_type, modality):
        # IC50-style assay: the Hill fit produces ic50_um and lower-is-better, whatever the constraint is named
        return SuccessCriteria(metric="ic50_um", direction="min", threshold=float(crit.threshold))
    return crit.model_copy()


def _assign_criteria(selected, _crit, modality: str | None = None) -> None:
    """Thread the pre-registered gate into each hypothesis of the round."""
    if _crit is not None:
        for h in selected:
            h.criteria = criteria_for_assay(h.assay_type, _crit, modality)
            h.metadata = {**(h.metadata or {}), "criteria_source": "gate"}




def _plan_gate(cfg, tracker, portfolio, store, actor, say, label=None, tested=None):
    """Pause for the person's decision on the proposed plan. Returns (portfolio to run, declined?).
    Every outcome is recorded: approval, removals (with a reason) and decline."""
    from proef.plan import build_plan
    pid = cfg.problem.problem_id or "unnamed"
    grounded, retrieved = None, None
    if cfg.ground_hypotheses and cfg.grounding_tools and cfg.model is not None:
        from proef.grounding import ground_families
        grounded = ground_families(cfg, portfolio, tracker, store, actor, say, label)
        # everything this run's tools returned (propose and ground steps), for the citation trace
        retrieved = [(r.decision or {}).get("result") for r in store.branch_records(f"problem/{pid}")
                     if (r.decision or {}).get("kind") == "tool_result"]
    lib_rows = [c for c in (cfg.candidates or []) if isinstance(c, dict)]
    lib_names = [str(c.get(k)) for c in lib_rows for k in ("sample_id", "id", "name", "candidate") if c.get(k)][: len(lib_rows) * 4]
    lib_struct = {str(c.get("sample_id") or c.get("id") or c.get("name")): c["smiles"] for c in lib_rows if c.get("smiles")}
    try:
        negs = cfg.flywheel.negative_summary(limit=50) if cfg.flywheel is not None else []
    except Exception:  # noqa: BLE001 - an unreadable memory must not stop plan review
        negs = []
    plan = build_plan(portfolio, getattr(tracker, "family_info", {}), getattr(tracker, "family_scores", {}), tested=tested,
                      grounding=grounded, retrieved=retrieved, library=lib_names, structures=lib_struct, negatives=negs,
                      findings=_findings(tested or []), gate_um=_gate_um(cfg))
    if label:
        plan["label"] = label
    critic = cfg.critic_model
    if critic is not None:
        from proef.critic import critique_plan
        gate_txt = "; ".join(c.description for c in cfg.problem.constraints if c.kind == "hard") or ""
        notes = critique_plan(critic, plan, cfg.problem.objective, gate_txt)
        who_ = f"{getattr(critic, 'name', 'critic')}/{getattr(critic, 'model_version', '?')}"
        plan["critique"] = {"model": who_, "notes": notes}
        store.append(record_for(Envelope(experiment_branch_id=f"problem/{pid}"), EventType.gate_decision, actor, decision={
            "kind": "plan_critique", "model": who_, "notes": notes, "advisory": True,
            "stage": label or "initial"}))
        say(f"critic ({who_}): {len(notes)} note(s) on the plan")
    decision = cfg.plan_approver(plan, pid)
    env = Envelope(experiment_branch_id=f"problem/{pid}")
    removed = [h for h in portfolio if h.hypothesis_id in decision.excluded]
    kept = [h for h in portfolio if h.hypothesis_id not in decision.excluded]
    approved = bool(decision.approved and kept)
    store.append(record_for(env, EventType.gate_decision, actor, decision={
        "kind": "plan_decision", "approved": approved, "decided_by": decision.by, "note": decision.note,
        "n_proposed": len(portfolio), "n_kept": len(kept) if approved else 0,
        "removed": [h.hypothesis_id for h in removed], "stage": label or "initial",
        "reason": None if approved else ("every hypothesis was removed" if decision.approved else "the plan was declined")}))
    if removed and decision.approved:
        from proef.core.hypothesis import PortfolioDecision
        store.append(record_for(env, EventType.hypotheses_filtered, actor, decision={
            "problem_id": pid, "kind": "plan_review", "decisions": [PortfolioDecision(
                hypothesis_id=h.hypothesis_id, selected=False, score=0.0,
                reason=f"removed from the plan by {decision.by}").model_dump() for h in removed]}))
    if not approved:
        say(f"plan {'declined' if not decision.approved else 'emptied'} by {decision.by}: nothing was submitted to the lab")
        return [], True
    say(f"plan approved by {decision.by}: {len(kept)} of {len(portfolio)} hypotheses go ahead"
        + (f" ({len(removed)} removed)" if removed else ""))
    return kept, False




def _runs_left(cfg, store, problem) -> int:
    budget = cfg.budget or ResourceBudget()
    return max(0, budget.max_total_runs - budget.lab_runs_used(store, problem.problem_id or ""))


def _round_background(cfg, store, problem, tested, round_no, say, cache: dict) -> str:
    """Outside information for this round's decision (`decide` grounding): read ONCE per round, whoever asks first (a model
    orchestrator, the follow-up or the re-plan), and cached. Empty when grounding is off, when there is nothing open, or when the
    model-call budget has only the reserve left. The round's measured values and its private candidate names never go in a query."""
    if not cfg.grounding_tools or cfg.model is None or not cfg.grounding_decide:
        return ""
    if round_no in cache:
        return cache[round_no]
    cache[round_no] = ""
    open_ = [h for h in tested if h.status in ("inconclusive", "refuted", "invalidated")]
    if not open_:
        return ""
    from proef.campaign_fsm import ModelOrchestrator
    left = getattr(cfg.model, "remaining", None)
    if callable(left) and left() <= ModelOrchestrator.RESERVE + 6:
        say(f"round {round_no}: background reading skipped, the remaining model calls are kept for the decision itself")
        return ""
    from proef.grounding import gather, library_secrets, value_strings
    public = {n.lower() for n in cfg.grounding_public_names}
    from proef.grounding import operator_names
    named = {str(h.candidate) for h in tested if str(h.candidate).lower() not in public}
    if cfg.grounding_names != "all":       # a name the model chose from its own knowledge is not the operator's private data
        mine = {n.lower() for n in operator_names(cfg)}
        named = {n for n in named if n.lower() in mine}
    protected = (named
                 | library_secrets(cfg.candidates, cfg.grounding_public_names)
                 | {cfg.problem.problem_id or ""} | value_strings([h.observed_value for h in tested]))
    results = "\n".join(f"- {h.candidate}: {h.status}" + (f", observed {h.observed_value:g}" if h.observed_value is not None else "")
                        + f", {h.statement}" for h in tested)
    g = gather(cfg.model, problem, store, cfg.knowledge_services, cfg.grounding_tools, protected=protected,
               replay=cfg.grounding_replay, state="decide", round_no=round_no, results=results, blinding=cfg.blinding)
    say(f"round {round_no} grounding: {len(g.calls)} knowledge call(s), {len(g.used)} answered" + (f" (stopped: {g.stopped})" if g.stopped else ""))
    cache[round_no] = g.text
    return g.text


def _followups(cfg, tracker, round_hyps, store, actor, say, lab, crit, round_no, followed_up, runs_left, last_round, tested, background=None):
    """The model SUGGESTS what to do with each abstained hypothesis; code validates and records every suggestion. Only a
    validated follow-up can run: under `act` directly, under `gate` after a person approves it in plan review, never under
    `observe`. Accept and drop are a person's recorded decision and are never executed here. Returns the new hypotheses."""
    from proef.followup import propose_followups, validate_followup
    abstained = {h.hypothesis_id: h for h in round_hyps if h.status == "inconclusive"}
    if not abstained:
        return []
    gate_txt = "; ".join(c.description for c in cfg.problem.constraints if c.kind == "hard")
    try:
        raw = propose_followups(cfg.model, list(abstained.values()), gate_txt, background=background() if background else None)
    except Exception as exc:  # noqa: BLE001 - a refused or failed suggestion must not stop the campaign
        say(f"follow-up suggestions unavailable ({type(exc).__name__}): the abstentions wait for a person")
        return []
    _budget = cfg.budget or ResourceBudget()
    ctx = {"abstained": abstained, "gate": crit, "runs_left": runs_left, "followed_up": followed_up, "seen": set(),
           "hyp_room": max(0, _budget.max_hypotheses_total - len(tracker.hypotheses)),
           "supports_replicates": bool(getattr(lab, "supports_replicates", False))}
    env = Envelope(experiment_branch_id=f"problem/{cfg.problem.problem_id}")
    proposals = [validate_followup(r, ctx) for r in raw]
    for p in proposals:
        store.append(record_for(env, EventType.gate_decision, actor, decision={
            **p, "kind": "followup_proposal", "proposal_kind": p["kind"], "round": round_no,
            "flags": _narrative_flags(p.get("rationale", ""), cfg, findings=_findings(abstained.values()))}))
    ok = [p for p in proposals if p["validation"]["ok"]]
    say(f"model suggested {len(proposals)} follow-up action(s) on {len(abstained)} abstained hypothes"
        f"{'is' if len(abstained) == 1 else 'es'}: {len(ok)} valid")
    runnable = [p for p in ok if p["executes"]]
    if cfg.autonomy == "observe" or last_round or not runnable:
        return []        # observe runs nothing, and a last-round follow-up has no round left to run in: suggestions only
    new = []
    for p in runnable:
        h = abstained[p["hypothesis_id"]]
        pr = p["params"]
        # what the follow-up CHANGES, in the words a person approves: only what the lab will actually do
        changes = ([f"{pr['replicates']} replicates"] if pr.get("replicates") else []) + (["a designed dose ladder"] if pr.get("concentrations") else [])
        # the parent's structure and prior travel with it (smiles, sequence, modality, prediction, posterior): without them the
        # gateway's structure checks and an acquisition policy see a blank candidate. Only what must change is left out.
        inherited = {k: v for k, v in (h.metadata or {}).items()
                     if k not in ("protocol", "replicates", "followup_of", "criteria_source", "variables")}
        fu = tracker.propose(
            statement=f"{h.candidate}: follow-up with {' and '.join(changes)} (after round {round_no})",
            candidate=h.candidate, assay_type=h.assay_type, predicted=h.predicted, predicted_value=h.predicted_value,
            criteria=h.criteria.model_copy(), rationale=p["rationale"], mechanism=h.mechanism,
            refutation_condition=h.refutation_condition, round_no=round_no + 1, branch_id=h.branch_id,
            **{**inherited, "family": h.family or "", "followup_of": h.hypothesis_id},
            **({"replicates": pr["replicates"]} if pr.get("replicates") else {}),
            **({"protocol": {"concentrations": pr["concentrations"], "why": pr.get("why", "")}} if pr.get("concentrations") else {}))
        fu.problem_id, fu.family = h.problem_id, h.family
        new.append(fu)
    if cfg.autonomy == "gate" and cfg.plan_approver is not None:
        new, declined = _plan_gate(cfg, tracker, new, store, actor, say, label=f"follow-ups after round {round_no}", tested=tested)
        if declined:
            return []
    # the candidate's one follow-up is spent only by a follow-up that survived the person's review
    followed_up.update(h.candidate for h in new)
    return new


def _install_score_for_new(new, tracker) -> None:
    """New hypotheses are ranked by the family confidence the model gave them."""
    scores = getattr(tracker, "family_scores", {}) or {}
    for h in new:
        scores.setdefault(h.family or "", 0.5)


def _replan(cfg, tracker, problem, store, actor, flywheel, tested, round_no, say, lab_ctx=None, background=None):
    """After a round, the model proposes what to try next FROM the results; a person approves it
    (the same plan gate) before anything is added. Returns the approved new hypotheses."""
    from proef.hypothesis_agent import propose_families_with_agent
    budget = cfg.budget or ResourceBudget()
    room = budget.max_hypotheses_total - len(tracker.hypotheses)
    if room <= 0:
        say("re-plan skipped: the hypothesis limit is reached")
        return []
    findings = "\n".join(
        f"- {h.candidate}: {h.status}"
        + (f", observed {h.observed_value:g}" if h.observed_value is not None else "")
        + f", {h.statement}" for h in tested)
    before = set(tracker.hypotheses)
    try:
        new, _ = propose_families_with_agent(
            tracker, cfg.problem, cfg.model, candidates=cfg.candidates,
            max_families=cfg.max_families, max_variants_per_family=cfg.max_variants_per_family,
            max_total_hypotheses=room,
            existing_keys={(h.candidate, h.statement) for h in tracker.hypotheses.values()},
            skill_guidance=cfg.skill_guidance, flywheel=flywheel, notify=say, findings=findings,
            modality=cfg.modality, instruments=lab_ctx, predictors=cfg.prediction_tools,
            registry=cfg.prediction_registry,
            grounding=(background() if background else None) or None)
    except Exception as exc:  # noqa: BLE001 - a failed re-plan must not abort the campaign
        say(f"re-plan failed ({type(exc).__name__}): continuing with the existing plan")
        return []
    new = [h for h in new if h.hypothesis_id not in before]
    if not new:
        say("re-plan: the model had nothing new to add")
        return []
    say(f"re-plan after round {round_no}: the model proposes {len(new)} more hypotheses")
    if cfg.plan_approver is not None:
        new, declined = _plan_gate(cfg, tracker, new, store, actor, say, label=f"after round {round_no}", tested=tested)
        if declined:
            return []
    return new


def _acquisition_select(remaining, k, crit, tracker, say, round_no, seed=0,
                        metric_log=False):
    """BO-EI batch pick over the round's candidates. Posteriors are DECLARED
    by whoever produced the hypotheses (predicted_value + optional
    predicted_sd + AD stamp in metadata), never fabricated here. Every
    refusal (no posterior, AD gate, diversity, budget) is returned for the
    provenance record, so 'why this plate' is answerable months later.

    metric_log: True in dose-response campaigns, µM values live on the log
    scale and predicted_sd is a FOLD uncertainty, not an absolute µM
    spread. The constraint NAME never determines this; the assay type does.

    Returns (selected Hypotheses, Selection)."""
    from proef.acquisition import Posterior, select_batch
    by_cand = {h.candidate: h for h in remaining}
    posteriors, no_post = [], []
    for h in remaining:
        if h.predicted_value is None:
            no_post.append(h.candidate)
            continue
        meta = h.metadata or {}
        posteriors.append(Posterior(
            candidate=h.candidate, mean=float(h.predicted_value),
            sd=meta.get("predicted_sd"), family=h.family,
            in_domain=not meta.get("extrapolation", False),
            ad_note=str(meta.get("ad_note", "")),
            source=str(meta.get("predicted_source", "declared"))))
    direction = crit.direction if crit is not None else "min"
    target = float(crit.threshold) if crit is not None else None
    # reference point = best CONFIRMED hit (never a QC-failed/inconclusive
    # number: 'improve on best' means the best result we actually trust)
    obs = [h.observed_value for h in tracker.hypotheses.values()
           if h.observed_value is not None
           and h.status in ("validated", "confirmed")]
    best = (min(obs) if direction == "min" else max(obs)) if obs else None
    sel = select_batch(posteriors, k=k, target=target, best_observed=best,
                       direction=direction, metric_log=metric_log,
                       seed=seed, round_no=round_no, max_per_family=1)
    for c in no_post:
        sel.refusals.append(_refusal_obj(
            c, "no declared posterior (predicted_value missing), "
               "acquisition needs a mean, never invents one"))
    selected = [by_cand[p.candidate] for p in sel.picks if p.candidate in by_cand]
    say(f"acquisition[{sel.policy}]: picked "
        f"{[h.candidate for h in selected]} · refused {len(sel.refusals)} "
        f"(AD-veto {sum(1 for r in sel.refusals if 'extrapolation' in r.reason)})")
    return selected, sel


def _refusal_obj(candidate, reason):
    from proef.acquisition import Refusal
    return Refusal(candidate=candidate, reason=reason)


def _policy_select(cfg, remaining, tracker, say):
    """Round r>1 batch choice by an assaybench-style policy. The policy ranks
    candidates from prior observations; Proef keeps every veto: diversity
    cap here, safety + budget + approval at the gate."""
    obs = [{"candidate": h.candidate,
            "hit": h.status in ("validated", "confirmed"),
            "relevance_score": (-(h.observed_value or 0.0))
            if h.observed_value is not None else 0.0}
           for h in tracker.hypotheses.values()
           if h.status not in ("proposed", "designed")]
    cands = [h.candidate for h in remaining]
    if hasattr(cfg.policy, "pick_batch"):
        picks = list(cfg.policy.pick_batch(cands, obs, cfg.k))
    elif hasattr(cfg.policy, "rank"):
        picks = [c for c, _ in cfg.policy.rank(cands, obs)[:cfg.k]]
    else:
        say("policy has neither pick_batch nor rank, falling back to scores")
        return tracker.select_portfolio(cfg.problem, remaining,
                                        cfg.score_fn or (lambda h: 0.5),
                                        k=cfg.k, max_per_family=1)
    by_cand = {h.candidate: h for h in remaining}
    out, fam = [], set()
    for c in picks:
        h = by_cand.get(c)
        if h is None or (h.family or "") in fam and h.family:
            continue
        if h.family:
            fam.add(h.family)
        out.append(h)
    say(f"policy picked {[h.candidate for h in out]} from "
        f"{len(obs)} observations")
    return out
