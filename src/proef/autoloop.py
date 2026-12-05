"""One-call campaign loop: problem in, verdicts out.

`run_campaign()` assembles the full flow, problem, portfolio, filter,
design/test, lab awareness, verdicts, confirmation, so it can be started
manually by a scientist (one function call / `proef campaign auto`) or kicked off by an
agent (the same function, called programmatically or via MCP).

autonomy levels:
  "act"     , agent runs everything, incl. auto-submitted confirmation assays
  "gate"    , agent runs everything, but every lab submission needs the
               operator's approver callback to return True first
  "observe" , agent only reads, fits and recommends; submits nothing
"""
from __future__ import annotations

from proef.settings import get_settings

import json
import logging
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from proef.core.contracts import (
    Envelope, EventType,
)
from proef.core.hypothesis import (
    HypothesisTracker,
)
from proef.core.interfaces import ProvenanceStore, record_for, system_actor
from proef.core.safety import SafetyEngine
from proef.watch import AutoAnalysisAgent, DeviceMonitor

Autonomy = str  # "act" | "gate" | "observe"



from proef.campaign.config import CampaignConfig as CampaignConfig  # re-exported: the public names stay importable from here
from proef.campaign.config import CampaignReport as CampaignReport
from proef.campaign.config import ResourceBudget as ResourceBudget
from proef.campaign.execution import _Clock, _GatedGateway, _build_gateway, _collect_round, _design_protocol, _doses, _export_instrument_file, _install_budget_gate, _limit_reason, _make_candidate, _select_lab
from proef.campaign.portfolio import _acquisition_select, _assign_criteria, _declare_criteria, _followups, _install_score_for_new, _plan_gate, _policy_select, _propose_and_score, _replan, _round_background, _runs_left
from proef.campaign.review import _durc_gate, _findings, _narrative_flags, _problem_environment, _record_degradation, _resolve_series, _review_pass, _unique_branch

_log = logging.getLogger(__name__)










def announce_branch(eid: str, problem_id: str) -> None:
    """Map a workbench experiment id to the problem branch a campaign is
    about to write, so the API watcher can stream records incrementally
    instead of resolving the branch from logs only after the run ends.
    Best-effort: never breaks a campaign."""
    try:
        if not eid or not problem_id:
            return
        from proef.paths import CAMPAIGN_DIR
        CAMPAIGN_DIR.mkdir(parents=True, exist_ok=True)
        f = CAMPAIGN_DIR / "branch-map.json"
        m = {}
        if f.exists():
            try:
                m = json.loads(f.read_text())
            except (OSError, ValueError):
                _log.warning("branch-map unreadable; rebuilding", exc_info=True)
                m = {}
        if m.get(eid) == problem_id:
            return
        m[eid] = problem_id
        f.write_text(json.dumps(m))
    except (OSError, ValueError):
        _log.warning("could not announce branch %s -> %s", eid, problem_id,
                     exc_info=True)


def announced_branches() -> dict:
    """Read the campaign-id -> problem-branch map (empty if absent)."""
    try:
        from proef.paths import CAMPAIGN_DIR
        f = CAMPAIGN_DIR / "branch-map.json"
        return json.loads(f.read_text()) if f.exists() else {}
    except (OSError, ValueError):
        _log.warning("branch-map unreadable", exc_info=True)
        return {}












































@dataclass
class _Run:
    """The collaborators one campaign run shares between its phases (what used to be closure variables of `run_campaign`)."""
    cfg: Any
    lab: Any
    store: Any
    actor: Any
    tracker: Any
    say: Callable[[str], object]
    gateway: Any
    problem: Any
    gov: dict
    clock: Any
    flywheel: Any
    orch: Any
    crit: Any
    acq_log: Any
    lab_ctx: dict
    score_fn: Any
    inbox: Path
    adaptive: bool
    screen_conc: Any
    synth_cache: dict = field(default_factory=dict)
    followed_up: set = field(default_factory=set)         # candidates a follow-up has already been made for (one each)
    bg_cache: dict = field(default_factory=dict)          # round -> the background read for that round's decision (read once)
    messages: list = field(default_factory=list)

    def export(self, run_id: str, candidate: str, concs: list[str] | None = None, replicates: int | None = None) -> None:
        _export_instrument_file(self.inbox, run_id, candidate, concs or list(self.cfg.concentrations), lab=self.lab,
                                noise_variant=self.cfg.noise_variant, replicates=replicates)




@dataclass
class _Prepared:
    """Everything the round loop needs, built once before the first round."""
    cfg: CampaignConfig
    run: _Run
    agent: Any
    monitor: Any
    portfolio: list
    terminal: set
    messages: list
    flywheel: Any


def _prepare(cfg: CampaignConfig, lab: Any, store: ProvenanceStore, approver: Callable[[str], bool] | None,
             notify: Callable[[str], object] | None, sandbox: Any) -> _Prepared | CampaignReport:
    """Validate the config, wire governance, the lab and the gateway, propose and gate the portfolio, and build the
    run state. Returns the CampaignReport itself when a person declines the plan, before anything is submitted."""
    clock = _Clock()                     # the wall clock a budget's wall_clock_secs is measured against, minus waits on people
    approver = clock.timed(approver)
    cfg = replace(cfg, plan_approver=clock.timed(cfg.plan_approver)) if cfg.plan_approver is not None else cfg
    if cfg.modality:
        from proef.modality import PACKS, get_pack
        if get_pack(cfg.modality) is None:   # never a silent fall-back to small molecule
            raise ValueError(f"unknown modality {cfg.modality!r}. Choose one of: {', '.join(PACKS)}")
    actor = system_actor(cfg.actor_name)
    from proef.flywheel import Flywheel
    flywheel = cfg.flywheel if cfg.flywheel is not None else Flywheel()

    def _on_verdict(h) -> None:
        flywheel.submit(h.candidate, h.family, h.assay_type, h.status,
                        h.observed_value, h.observed_ci,
                        problem_id=(cfg.problem.problem_id or None),
                        threshold=(h.criteria.threshold if h.criteria else None),
                        evidence_run=h.evidence_run_id)

    tracker = HypothesisTracker(store, actor, on_verdict=_on_verdict)

    safety = SafetyEngine()
    from proef.governance import AuthorizationMatrix, HaltSwitch, PauseRegistry
    gov = {"matrix": AuthorizationMatrix(), "halt": HaltSwitch(), "pause": PauseRegistry()}
    say = notify or (lambda m: print(f"[campaign] {m}"))

    # resolve the branch name FIRST: lab selection (below) already writes
    # records onto problem/<id>, which would otherwise make every campaign
    # with a lab pool look like a re-run of itself and get a '-2' suffix
    _unique_branch(cfg, store, say)
    lab, _menu, _runs_on = _select_lab(cfg, lab, store, actor, approver, say)
    lab_ctx = {"menu": _menu, "runs_on": _runs_on,
               "max_bsl": int((cfg.lab_requirement or {}).get("max_bsl", 2))}   # the campaign's own ceiling, as select_lab uses

    gateway = _build_gateway(cfg, lab, safety, store, actor, approver, say, gov)
    getattr(gateway, "_gw", gateway).on_wait = clock.add_wait       # a pause that holds a submission does not use the campaign's time

    # 0. problem + portfolio + filter
    _durc_gate(cfg, store, actor)
    if sandbox is not None:
        from proef.sandbox_session import SandboxedLab
        sandbox.start(f"problem/{cfg.problem.problem_id}")
        lab = SandboxedLab(sandbox, lab=lab)
        say(f"sandbox: lab ops execute inside the experiment sandbox "
            f"({lab.name} @ problem/{cfg.problem.problem_id}), every op "
            f"is a sealed sandbox_exec")
    problem = tracker.define_problem(cfg.problem, environment=_problem_environment(cfg, lab))
    from proef.model_guard import govern_models
    cfg = govern_models(cfg, store, actor, gov, say, on_wait=clock.add_wait)     # model calls obey halt, pause and the call budget, like lab submissions
    from proef.campaign_fsm import FixedOrchestrator, ModelOrchestrator
    orch = (cfg.orchestrator if hasattr(cfg.orchestrator, "choose") else
            ModelOrchestrator(cfg.model) if cfg.orchestrator == "model" and cfg.model is not None else FixedOrchestrator())
    portfolio, score_fn = _propose_and_score(
        cfg, tracker, problem, store, flywheel, say, lab_ctx)
    _crit, _acq_log = _declare_criteria(problem, lab, portfolio, cfg.modality)

    # announce the branch for live streaming: the API watcher maps the
    # campaign id to this problem branch the moment it exists, so the
    # workbench streams records incrementally instead of at the end
    _cid = get_settings().campaign_id
    if _cid:
        announce_branch(_cid, problem.problem_id)

    # 0b. a model-proposed plan is shown to a person BEFORE anything is submitted
    if cfg.plan_approver is not None and cfg.hypothesis_source == "agent":
        portfolio, declined = _plan_gate(cfg, tracker, portfolio, store, actor, say)
        if not declined and cfg.plan_covers_submissions and isinstance(gateway, _GatedGateway):
            gateway.covered = {h.candidate for h in portfolio}
        if declined:
            _d = _record_degradation(store, problem, actor, say)
            return CampaignReport(problem_id=problem.problem_id or "", selected=[], verdicts={}, rounds_run=0, **_d)

    # 1. rounds: select -> design+submit -> analyze; each round feeds the next
    _install_budget_gate(gateway, cfg, store, actor, say)

    # per-experiment outbox: two campaigns on one inbox would collide on
    # run ids (sim-N-001) and the monitor's seen-set would swallow the second
    inbox = Path(cfg.inbox) / problem.problem_id
    inbox.mkdir(parents=True, exist_ok=True)
    adaptive = cfg.dose_design == "adaptive"
    screen_conc = cfg.concentrations[len(cfg.concentrations) // 2] \
        if adaptive else None

    run = _Run(cfg=cfg, lab=lab, store=store, actor=actor, tracker=tracker, say=say, gateway=gateway, problem=problem,
               gov=gov, clock=clock, flywheel=flywheel, orch=orch, crit=_crit, acq_log=_acq_log, lab_ctx=lab_ctx,
               score_fn=score_fn, inbox=inbox, adaptive=adaptive, screen_conc=screen_conc)
    _export = run.export
    messages = run.messages
    agent = AutoAnalysisAgent(notify=(lambda m: (messages.append(m), say(f"[agent] {m}"))),
                              tracker=tracker, gateway=gateway,
                              branch_id=f"problem/{problem.problem_id}",
                              auto_confirm=cfg.autonomy == "act" and not adaptive,
                              export_fn=_export,
                              adaptive=adaptive,
                              dose_ladder=tuple(
                                  float(str(c).rstrip("uM"))
                                  for c in cfg.concentrations) + (80.0,))
    monitor = DeviceMonitor(inbox, poll_secs=cfg.poll_secs)
    # "validated" is PRELIMINARY in fixed mode (confirmation pending), so it
    # must NOT count as terminal or the loop exits before confirmations run.
    terminal = {"confirmed", "refuted", "invalidated", "inconclusive"}
    return _Prepared(cfg=cfg, run=run, agent=agent, monitor=monitor, portfolio=portfolio, terminal=terminal,
                     messages=messages, flywheel=flywheel)


def run_campaign(cfg: CampaignConfig, lab: Any,
                 store: ProvenanceStore,
                 approver: Callable[[str], bool] | None = None,
                 notify: Callable[[str], object] | None = None,
                 sandbox: Any = None) -> CampaignReport:
    """Start-to-finish: problem -> portfolio -> filter -> test -> verdict -> confirm."""
    prep = _prepare(cfg, lab, store, approver, notify, sandbox)
    if isinstance(prep, CampaignReport):
        return prep
    cfg, run, agent, monitor, terminal = prep.cfg, prep.run, prep.agent, prep.monitor, prep.terminal
    messages, flywheel = prep.messages, prep.flywheel
    problem, actor, say = run.problem, run.actor, run.say
    gov, clock, adaptive = run.gov, run.clock, run.adaptive
    remaining = list(prep.portfolio)


    history: list[dict] = []
    tested: list = []
    stopped: str | None = None
    for round_no in range(1, max(1, cfg.rounds) + 1):
        stopped = _limit_reason(cfg, gov, clock, store, actor, say, round_no)
        if stopped:
            break
        if not remaining:
            say(f"round {round_no}: no untested candidates remain, stopping")
            break
        picked = _select_round(run, round_no, remaining)
        if picked is None:
            break
        selected, remaining, _acq_sel = picked
        if cfg.autonomy == "observe":
            say("observe-only: nothing submitted")
            return CampaignReport(problem_id=problem.problem_id,
                                  selected=[h.candidate for h in selected], **_record_degradation(store, problem, actor, say))

        _submit_round(run, selected)

        _collect_round(monitor, agent, selected, adaptive, cfg, terminal)
        verdicts_r = {h.candidate: h.status for h in selected}
        store.append(record_for(
            Envelope(experiment_branch_id=f"problem/{problem.problem_id}"),
            EventType.stage_transition, actor,
            decision={"stage": f"round-{round_no}-complete",
                      "picked": sorted(verdicts_r), "verdicts": verdicts_r}))
        history.append({"round": round_no,
                        "picked": sorted(verdicts_r),
                        "verdicts": verdicts_r})
        tested.extend(selected)
        stopped = _after_round(run, round_no, selected, tested, remaining)
        if stopped:
            break

    verdicts = {h.candidate: h.status for h in tested}
    # a campaign ended by the stop switch or the wall clock spends no more model calls, not even the advisory reviewer's
    _review_pass(cfg, store, problem, say, use_model=stopped not in ("halt", "wall_clock"))

    _resolve_series(store, problem, actor, flywheel, say)

    say(f"CAMPAIGN COMPLETE {problem.problem_id}: "
        + (", ".join(f"{c}={s}" for c, s in verdicts.items()) or "nothing tested"))
    _deg = _record_degradation(store, problem, actor, say)
    return CampaignReport(problem_id=problem.problem_id, stopped=stopped, degraded=_deg["degraded"], model_failures=_deg["model_failures"], advisory_failures=_deg["advisory_failures"],
                          selected=[h.candidate for h in tested],
                          verdicts=verdicts,
                          recommendations=[m for m in messages
                                           if "recommendation" in m],
                          rounds_run=len(history), history=history)


def _select_round(run: _Run, round_no: int, remaining: list):
    """Pick this round's batch, record why (the criteria that replaced each placeholder, the round marker, the acquisition
    arithmetic), and return (selected, still_remaining, acquisition) -- or None when nothing was selected (the empty batch's
    reasons are recorded here first)."""
    cfg, tracker, problem, store, actor, say = run.cfg, run.tracker, run.problem, run.store, run.actor, run.say
    score_fn, _crit, _acq_log = run.score_fn, run.crit, run.acq_log
    k_round = (cfg.k_schedule[min(round_no - 1, len(cfg.k_schedule) - 1)]
               if cfg.k_schedule else cfg.k)
    acq_sel = None
    if cfg.acquisition == "bo-ei":
        selected, acq_sel = _acquisition_select(
            remaining, k_round, _crit, tracker, say, round_no,
            seed=cfg.seed if cfg.seed is not None else round_no,
            metric_log=_acq_log)
    elif cfg.policy is not None and round_no > 1:
        selected = _policy_select(cfg, remaining, tracker, say)
    else:
        selected = tracker.select_portfolio(problem, remaining, score_fn,
                                            k=k_round,
                                            max_per_family=1)
    remaining = [h for h in remaining if h not in selected]
    if not selected:
        # even an empty batch is an honest outcome — record WHY before
        # stopping, so the refusals are on the chain, not just in stdout
        if acq_sel is not None:
            store.append(record_for(
                Envelope(experiment_branch_id=
                         f"problem/{problem.problem_id or 'unnamed'}"),
                EventType.hypotheses_filtered, actor,
                decision=acq_sel.decision_payload()))
        say(f"round {round_no}: nothing selected, stopping")
        return None
    _assign_criteria(selected, _crit, cfg.modality)
    if _crit is not None:
        # the gate that replaced each proposal's criterion is itself a record, so a rebuild from the ledger (a plate
        # submitted later) judges against the gate and not the placeholder the proposal was recorded with
        for h in selected:
            store.append(record_for(
                Envelope(experiment_branch_id=f"problem/{problem.problem_id}"), EventType.gate_decision, actor,
                decision={"kind": "criteria_assigned", "hypothesis_id": h.hypothesis_id, "candidate": h.candidate,
                          "criteria": h.criteria.model_dump(), "source": "gate"}))
    say(f"round {round_no}: testing "
        f"{[h.candidate for h in selected]} "
        f"({len(remaining)} candidates remain)")
    # round boundary in provenance: the DMTA strip groups events
    # per round from these markers
    store.append(record_for(
        Envelope(experiment_branch_id=
                 f"problem/{problem.problem_id or 'unnamed'}"),
        EventType.stage_transition, actor,
        decision={"kind": "round_start", "round": round_no,
                  "candidates": [h.candidate for h in selected]}))
    if acq_sel is not None:
        # "why this plate" rides the chain beside the round marker —
        # picks with their EI arithmetic, refusals with their gate
        store.append(record_for(
            Envelope(experiment_branch_id=
                     f"problem/{problem.problem_id or 'unnamed'}"),
            EventType.hypotheses_filtered, actor,
            decision=acq_sel.decision_payload()))
    return selected, remaining, acq_sel


def _submit_round(run: _Run, selected: list) -> None:
    """Design and submit this round's experiments: one measurement per (candidate, assay), refused ones recorded."""
    cfg, lab, store, actor, tracker, say = run.cfg, run.lab, run.store, run.actor, run.tracker, run.say
    problem, gateway, synth_cache, adaptive, screen_conc = run.problem, run.gateway, run.synth_cache, run.adaptive, run.screen_conc
    _export = run.export
    # design + submit this round. ONE measurement per (candidate, assay): the same compound proposed under two
    # families is measured once and every hypothesis on it is judged from that plate, not run twice with the same
    # sample name and a second plate that nothing reads.
    measured: dict[tuple[str, str], tuple[Any, str, str]] = {}
    for h in selected:
        _lc = (h.metadata or {}).get("lab_check") or {}
        if _lc.get("status") == "cannot_run":
            # the plan said so before approval. A person can still approve the rest, but this one never reaches a lab
            # that declares no such assay: refused and recorded, not run on a wrong instrument
            store.append(record_for(
                Envelope(experiment_branch_id=f"problem/{problem.problem_id}"), EventType.gate_decision, actor,
                decision={"kind": "lab_cannot_serve", "candidate": h.candidate, "assay_type": h.assay_type,
                          "runs_on": _lc.get("runs_on"), "eligible": _lc.get("eligible"),
                          "reasons": _lc.get("reasons")}))
            say(f"{h.candidate}: not submitted. {', '.join(_lc.get('reasons') or [])}")
            continue
        key = (h.candidate, h.assay_type or "binding")
        # what the hypothesis asks to be measured: its designed dose ladder and its tuned variables
        sig = json.dumps({"protocol": (h.metadata or {}).get("protocol"), "variables": (h.metadata or {}).get("variables")},
                         sort_keys=True, default=str)
        if key in measured and measured[key][2] != sig:
            # a variant that tunes the test differently is NOT answered by the first one's run, so it is not judged from
            # it. It stays proposed (recorded), and a later round can test it under its own conditions.
            store.append(record_for(
                Envelope(experiment_branch_id=f"problem/{problem.problem_id}"), EventType.gate_decision, actor,
                decision={"kind": "shared_measurement_declined", "candidate": h.candidate, "hypothesis_id": h.hypothesis_id,
                          "run_id": measured[key][1],
                          "reason": "its designed test differs from the run already made for this compound, so that run "
                                    "cannot answer it"}))
            say(f"{h.candidate}: a different designed test from the one already run, so it waits for its own run")
            continue
        if key in measured:
            first_protocol, first_run, _sig = measured[key]
            tracker.attach_test(h, first_protocol, first_run)
            h.design.run_id = first_run
            store.append(record_for(
                Envelope(experiment_branch_id=f"problem/{problem.problem_id}"),
                EventType.gate_decision, actor,
                decision={"kind": "shared_measurement", "candidate": h.candidate, "run_id": first_run,
                          "hypotheses": [x.hypothesis_id for x in selected
                                         if (x.candidate, x.assay_type or "binding") == key],
                          "reason": "one compound, one measurement: every hypothesis on it is judged from this run"}))
            say(f"{h.candidate} is proposed more than once: sharing run {first_run}, no second lab run")
            continue
        protocol = _design_protocol(h, cfg, problem, adaptive, screen_conc)
        if not _make_candidate(h, protocol, cfg, store, say, synth_cache):
            continue
        if isinstance(gateway, _GatedGateway):
            gateway.current = h.candidate
        run_id, rejection = gateway.submit(protocol)
        if rejection:
            say(f"submission for {h.candidate} rejected: {rejection}")
            continue
        tracker.attach_test(h, protocol, run_id)
        h.design.run_id = run_id
        measured[key] = (protocol, run_id, sig)
        say(f"started lab run {run_id} for {h.candidate} on "
            f"{getattr(lab, 'name', 'instrument')} "
            f"({len(_doses(h, cfg)) if not adaptive else 1} dose"
            f"{'s' if (len(_doses(h, cfg)) if not adaptive else 1) > 1 else ''}"
            f" × {int((h.metadata or {}).get('replicates') or getattr(lab, 'replicates', 3) or 3)} replicates)")
        _export(run_id, h.candidate,
                [screen_conc] if adaptive else _doses(h, cfg),
                replicates=int((h.metadata or {}).get("replicates") or 0) or None)



def _after_round(run: _Run, round_no: int, selected: list, tested: list, remaining: list) -> str | None:
    """What the campaign does with a round's results: the allowed actions are computed from what the operator permits and what
    remains, an orchestrator (fixed or a model) chooses among them, and every choice is recorded. Extends `remaining` in place
    (a follow-up or a re-plan adds hypotheses). Returns why the campaign stopped, or None to carry on."""
    cfg, tracker, problem, store, actor, say = run.cfg, run.tracker, run.problem, run.store, run.actor, run.say
    gov, clock, orch, lab, gateway, flywheel = run.gov, run.clock, run.orch, run.lab, run.gateway, run.flywheel
    _crit, lab_ctx, followed_up, _bg_cache = run.crit, run.lab_ctx, run.followed_up, run.bg_cache
    stopped: str | None = None
    # the decision point: what the campaign does with a round's results. The allowed actions are computed here from what the
    # operator permits and what remains, an orchestrator (fixed or a model) chooses among them, and every choice is recorded
    from proef.campaign_fsm import Action, Choice, State, View, allowed_actions
    done: set[str] = set()
    _bg = lambda: _round_background(cfg, store, problem, tested, round_no, say, _bg_cache)   # noqa: E731
    while True:
        stopped = _limit_reason(cfg, gov, clock, store, actor, say, round_no, final=round_no >= max(1, cfg.rounds))
        if stopped == "final":
            stopped = None            # the last round's work is done: carry on to the review, do not mark it stopped
            break
        if stopped:
            break
        view = View(round_no=round_no, rounds=max(1, cfg.rounds), verdicts={h.candidate: h.status for h in tested},
                    abstained=[h.candidate for h in selected if h.status == "inconclusive"], queued=len(remaining),
                    runs_left=_runs_left(cfg, store, problem), done=set(done),
                    # a model that steers the whole campaign must judge whether to go on with what is known, so it reads the
                    # round's background too; a fixed order has no choice to inform, and reads it only if a follow-up or re-plan runs
                    background=(_bg() if getattr(orch, "model", None) is not None else ""))
        allowed = allowed_actions(State.ROUND_JUDGED, view=view, followups_permitted=cfg.followups,
                                  replan_permitted=cfg.replan, has_model=cfg.model is not None,
                                  agent_source=cfg.hypothesis_source == "agent")
        choice = orch.choose(State.ROUND_JUDGED, allowed, view)
        if choice.action not in allowed:      # whatever an orchestrator returns, it cannot leave the allowed list
            choice = Choice(Action.NEXT_ROUND.value, "the choice was not an allowed action", "fixed-fallback", False,
                            [f"'{choice.action}' is not allowed here ({', '.join(allowed)})"])
        store.append(record_for(
            Envelope(experiment_branch_id=f"problem/{problem.problem_id}"), EventType.gate_decision, actor,
            decision={"kind": "orchestrator_choice", "state": State.ROUND_JUDGED.value, "round": round_no, "allowed": allowed,
                      "chosen": choice.action, "source": choice.source, "valid": choice.valid, "reasons": choice.reasons,
                      "why": choice.why[:300],
                      "flags": _narrative_flags(choice.why, cfg, findings=_findings(tested), verdicts=dict(view.verdicts),
                                                queued=view.queued, runs_left=view.runs_left)}))
        if choice.action == Action.FOLLOW_UP.value:
            done.add(choice.action)
            # a follow-up must not crowd out what is already queued: runs the remaining hypotheses are likely to need come first
            _queued = min(len(remaining), cfg.k * max(0, cfg.rounds - round_no))
            new_f = _followups(cfg, tracker, selected, store, actor, say, lab, _crit, round_no,
                               followed_up, runs_left=max(0, _runs_left(cfg, store, problem) - _queued),
                               last_round=round_no >= max(1, cfg.rounds), tested=tested, background=_bg)
            remaining.extend(new_f)
            _install_score_for_new(new_f, tracker)
            if new_f and cfg.plan_approver is not None and cfg.plan_covers_submissions and isinstance(gateway, _GatedGateway):
                gateway.covered |= {h.candidate for h in new_f}
        elif choice.action == Action.REPLAN.value:
            done.add(choice.action)
            new = _replan(cfg, tracker, problem, store, actor, flywheel, tested, round_no, say, lab_ctx, background=_bg)
            remaining.extend(new)
            _install_score_for_new(new, tracker)
            if cfg.plan_approver is not None and cfg.plan_covers_submissions and isinstance(gateway, _GatedGateway):
                gateway.covered |= {h.candidate for h in new}
        elif choice.action == Action.STOP.value:
            stopped = "orchestrator"
            store.append(record_for(
                Envelope(experiment_branch_id=f"problem/{problem.problem_id}"), EventType.gate_decision, actor,
                decision={"kind": "campaign_stopped", "why": "orchestrator", "round": round_no, "detail": choice.why[:300]}))
            say(f"round {round_no}: the orchestrator ended the campaign ({choice.why[:120] or 'no reason given'})")
            break
        else:
            break
    return stopped

























