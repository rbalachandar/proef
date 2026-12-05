"""Gates before a campaign, the reviewer pass, and the degradation record after it."""
from __future__ import annotations

import json


import logging
from typing import Any

from proef.core.contracts import (
    Envelope, EventType,
)
from proef.core.interfaces import record_for, system_actor

Autonomy = str  # "act" | "gate" | "observe"



from proef.campaign.config import CampaignConfig

_log = logging.getLogger(__name__)


_log = logging.getLogger(__name__)


def _durc_gate(cfg, store, actor) -> None:
    """Refuse (and record) a campaign naming a select agent / regulated toxin."""
    from proef.adapters.bio.tox_alerts import durc_screen
    durc_hits = durc_screen(" ".join([cfg.problem.objective,
                                      cfg.problem.context or ""]))
    if durc_hits:
        store.append(record_for(
            Envelope(experiment_branch_id=f"problem/{cfg.problem.problem_id or 'unnamed'}"),
            EventType.gate_decision, actor,
            decision={"kind": "durc_refusal", "agents": durc_hits,
                      "action": "campaign refused before hypothesis work"}))
        raise ValueError(
            f"DURC: campaign names a select agent / regulated toxin family "
            f"({', '.join(durc_hits)}), refused and recorded; requires "
            f"institutional review before Proef will run it")


def _unique_branch(cfg, store, say) -> None:
    # every run gets its own branch: an explicit problem_id reused from a
    # previous campaign is auto-suffixed rather than merging records
    _base_pid = cfg.problem.problem_id
    _n = 1
    while store.branch_records(f"problem/{cfg.problem.problem_id}"):
        _n += 1
        cfg.problem.problem_id = f"{_base_pid}-{_n}"
    if cfg.problem.problem_id != _base_pid:
        say(f"branch '{_base_pid}' already holds a previous run, this "
            f"campaign recorded separately as '{cfg.problem.problem_id}'")


def _review_pass(cfg, store, problem, say, use_model: bool = True) -> None:
    """Independent audit (and the flags-only LLM advisory layer) before
    results are finalized; recorded as provenance."""
    # reviewer pass: independent audit before results are finalized.
    # Findings are recorded as provenance and surfaced in the workbench;
    # the reviewer demands revision, it never clears a gate
    from proef.reviewer import review_campaign
    review = review_campaign(store.branch_records(
        f"problem/{problem.problem_id or 'unnamed'}"))
    store.append(record_for(
        Envelope(experiment_branch_id=
                 f"problem/{problem.problem_id or 'unnamed'}"),
        EventType.stage_transition, system_actor("reviewer"),
        decision={"kind": "review_report", "review": review["review"],
                  "critical": review["critical"],
                  "warnings": review["warnings"],
                  "verdicts_reviewed": review["verdicts_reviewed"],
                  "findings": review["findings"]}))
    if review["findings"]:
        say(f"reviewer: {review['critical']} critical / "
            f"{review['warnings']} warning finding(s), "
            + "; ".join(f["detail"] for f in
                        review["findings"][:3]))
    else:
        say("reviewer: no findings, analysis consistent")

    # LLM advisory layer: only when a model was part of this campaign.
    # Its output is flags-only (schema-enforced) — advisory by construction
    if cfg.model is not None and use_model:
        from proef.reviewer import review_llm
        llm_review = review_llm(
            store.branch_records(
                f"problem/{problem.problem_id or 'unnamed'}"), cfg.model)
        store.append(record_for(
            Envelope(experiment_branch_id=
                     f"problem/{problem.problem_id or 'unnamed'}"),
            EventType.stage_transition, system_actor("llm-reviewer"),
            decision={"kind": "review_report_llm", **llm_review}))
        if llm_review.get("unavailable"):
            say(f"llm reviewer unavailable: "
                f"{llm_review['unavailable']}")
        elif llm_review["flags"]:
            say(f"llm reviewer ({llm_review['model']}): "
                f"{len(llm_review['flags'])} advisory flag(s)")
        else:
            say(f"llm reviewer ({llm_review['model']}): no advisory "
                "flags")


def _resolve_series(store, problem, actor, flywheel, say) -> None:
    # S-T1.2: series-level claims derive their verdicts from members'
    # CI-aware verdicts — never tested directly, abstention dominates,
    # and resolutions feed the flywheel's family prior.
    from proef.series import resolve_series_claims
    branch = f"problem/{problem.problem_id}"
    _claim_ev = {"confirmed": EventType.hypothesis_validated,
                 "refuted": EventType.hypothesis_invalidated,
                 "inconclusive": EventType.hypothesis_inconclusive}
    for c in resolve_series_claims(store.branch_records(branch)):
        if c["status"] == "open":
            say(f"series claim {c['family_id']}: open, {c['reason']}")
            continue
        store.append(record_for(
            Envelope(experiment_branch_id=branch), _claim_ev[c["status"]],
            actor,
            decision={"hypothesis_id": c["family_id"],
                      "family_id": c["family_id"],
                      "verdict": c["status"],
                      "claim_kind": "series-derived", "derived": True,
                      "family_kind": c["kind"],
                      "retain_fold": c["retain_fold"],
                      "parent_statement": c["parent_statement"],
                      "reason": c["reason"],
                      "derived_from": [list(x) for x in c["derived_from"]]}))
        flywheel.submit(f"series:{c['family_id']}", c["family_id"],
                        "series-claim", c["status"])
        say(f"series claim {c['family_id']}: {c['status'].upper()}, "
            f"{c['reason']}")


def _findings(hyps) -> list[dict]:
    """The measured results narratives can be checked against: candidate, observed value and interval (micromolar for a dose-response assay)."""
    return [{"candidate": h.candidate, "observed_um": h.observed_value,
             "ci_um": tuple(h.observed_ci) if getattr(h, "observed_ci", None) else None}
            for h in hyps if isinstance(getattr(h, "observed_value", None), (int, float))]


def _narrative_flags(text: str, cfg, findings=None, verdicts=None, queued=None, runs_left=None) -> list[dict]:
    """Advisory flags on what a model wrote about results, the gate or the campaign's state. Never changes what runs."""
    from proef import groundedness as g
    out: list[dict] = []
    gate = _gate_um(cfg)
    if findings:
        out += [{"kind": "quoted_number", **x} for x in g.quoted_number_problems(text, findings, gate)]
    out += [{"kind": "gate_misstated", **x} for x in g.gate_misstated(text, gate)]
    if verdicts is not None:
        out += [{"kind": f"state_{x['kind']}", **{k: v for k, v in x.items() if k != "kind"}} for x in g.state_claims(text, verdicts, queued, runs_left)]
    return out


def _blinding_summary(b: dict | None) -> dict | None:
    """What the ledger keeps of a blinded study's rules: their size and a hash, the cutoff and the tools turned off, but NOT the exclusion list, which names the
    held-out items and so would hand them to anyone who reads the record."""
    if not b:
        return None
    import hashlib
    ex = sorted(str(x).lower() for x in (b.get("exclude") or ()))
    return {"exclude_n": len(ex), "exclude_sha256": hashlib.sha256("\n".join(ex).encode()).hexdigest()[:16], "cutoff": b.get("cutoff"),
            "off_tools": sorted(b.get("off_tools") or ())}


def _record_degradation(store, problem, actor, say) -> dict:
    """Say, on the ledger and to the caller, what failed model calls MEANT. The engine treats a failed call as a recoverable fallback (a fixed order instead of
    the model's choice, no follow-up suggestions, no re-plan, an ungrounded proposal), which keeps a campaign alive, but a failure only makes the campaign DEGRADED
    if the call was something the campaign was configured to depend on. A failed critic or reviewer is advisory: the goal and the verdicts are unaffected, so it is
    a note, not an alarm."""
    from proef.model_guard import failure_effect
    recs = store.branch_records(f"problem/{problem.problem_id}")
    env = next(((r.decision or {}).get("environment") or {} for r in recs if r.event_type.value == "problem_defined"), {})
    errs = [r.decision for r in recs if (r.decision or {}).get("kind") == "model_error"]
    if not errs:
        return {"degraded": False, "model_failures": 0, "advisory_failures": 0}
    dep = [e for e in errs if failure_effect(str(e.get("purpose") or e.get("role")), env) == "dependency"]
    adv = [e for e in errs if e not in dep]
    branch = Envelope(experiment_branch_id=f"problem/{problem.problem_id}")

    def by(es: list[dict]) -> dict[str, int]:
        out: dict[str, int] = {}
        for e in es:
            k = str(e.get("purpose") or e.get("role"))
            out[k] = out.get(k, 0) + 1
        return out
    if adv:
        store.append(record_for(branch, EventType.gate_decision, actor, decision={
            "kind": "model_advisory_failures", "count": len(adv), "by_purpose": by(adv), "first_errors": [str(e.get("error"))[:160] for e in adv[:3]],
            "meaning": "a call whose output was only advisory failed; the campaign's goal and verdicts are unaffected"}))
    if dep:
        fallbacks = [r.decision for r in recs if (r.decision or {}).get("kind") == "orchestrator_choice" and r.decision.get("source") == "fixed-fallback"]
        store.append(record_for(branch, EventType.gate_decision, actor, decision={
            "kind": "campaign_degraded", "model_failures": len(dep), "by_role": by(dep), "by_purpose": by(dep), "fallback_choices": len(fallbacks),
            "first_errors": [str(e.get("error"))[:160] for e in dep[:5]],
            "meaning": "a call the campaign depends on failed and the engine carried on with a fallback; this campaign did not run as configured"}))
        say(f"WARNING: this campaign ran DEGRADED: {len(dep)} model call(s) it depends on failed ({', '.join(f'{k}: {v}' for k, v in sorted(by(dep).items()))}); "
            "fallbacks were used, so it did not run as configured")
    elif adv:
        say(f"note: {len(adv)} advisory model call(s) failed ({', '.join(f'{k}: {v}' for k, v in sorted(by(adv).items()))}); the campaign is unaffected")
    return {"degraded": bool(dep), "model_failures": len(errs), "advisory_failures": len(adv)}


def _problem_environment(cfg: CampaignConfig, lab: Any) -> dict:
    """What the ledger records about HOW this campaign was set up: enough for a replay to rebuild it without a model,
    and for the audit to know which rules apply (autonomy, budget, whether a plan review was on)."""
    return {
        "lab": getattr(lab, "name", "unknown"),
        "lab_version": getattr(lab, "version", None),
        "lab_seed": getattr(lab, "seed", None),
        "concentrations": list(cfg.concentrations),
        "autonomy": cfg.autonomy,
        "dose_design": cfg.dose_design,
        "k": cfg.k,
        "rounds": cfg.rounds,
        "model": getattr(cfg.model, "model", None),
        # what a replay needs to rebuild the same campaign without a model
        "hypothesis_source": cfg.hypothesis_source, "followups": cfg.followups, "replan": cfg.replan,
        "max_families": cfg.max_families, "max_variants_per_family": cfg.max_variants_per_family,
        "modality": cfg.modality, "prediction_tools": list(cfg.prediction_tools or []),
        "grounding_tools": list(cfg.grounding_tools or []), "ground_hypotheses": cfg.ground_hypotheses, "ground_compute": list(cfg.ground_compute or []), "grounding_decide": cfg.grounding_decide, "grounding_names": cfg.grounding_names, "blinding": _blinding_summary(cfg.blinding), "loop_compute": list(cfg.loop_compute or []),
        "grounding_public_names": list(cfg.grounding_public_names or []),
        "critic": cfg.critic_model is not None, "plan_review": cfg.plan_approver is not None,
        "orchestrator": cfg.orchestrator if isinstance(cfg.orchestrator, str) else "custom",
        "lab_config": _json_safe(lambda: lab.replay_config()),       # the lab's own knobs, so a replay measures the same way
        "lab_capabilities": _json_safe(lambda: lab.list_capabilities()),
        "labs": _json_safe(lambda: cfg.labs), "lab_requirement": _json_safe(lambda: cfg.lab_requirement),
        "budget": ({"max_total_runs": cfg.budget.max_total_runs, "max_hypotheses_total": cfg.budget.max_hypotheses_total,
                    "max_confirmations": cfg.budget.max_confirmations, "max_model_calls": cfg.budget.max_model_calls}
                   if cfg.budget else None),
    }


def _gate_um(cfg) -> float | None:
    """The program's hard potency limit in micromolar, for checking what a narrative says about the gate."""
    from proef.groundedness import to_um
    for c in cfg.problem.constraints:
        if c.kind == "hard" and c.limit:
            return to_um(float(c.limit), str(c.unit or "uM")) if str(c.unit or "").lower() in ("pm", "nm", "um", "µm", "μm", "mm") else None
    return None


def _json_safe(get):
    """A value for the recorded environment, or None when it is not plain JSON (a live handle must not poison the record)."""
    try:
        v = get()
        json.dumps(v)
        return v
    except Exception:  # noqa: BLE001
        return None
