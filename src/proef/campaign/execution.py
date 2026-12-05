"""Lab selection, the gateway, protocol design and submission, the clock and limits."""
from __future__ import annotations


import logging
import time
from pathlib import Path
from collections.abc import Sequence
from typing import Any, Callable

from proef.core.contracts import (
    Artifact, ArtifactKind, Envelope, EventType, ProtocolOp, ProtocolStep,
    ProtocolSubmission, ReagentSpec, SampleKind, SampleSpec,
)
from proef.core.hypothesis import (
    ExperimentDesign,
)
from proef.core.interfaces import ProvenanceStore, record_for, system_actor
from proef.core.safety import LabGateway, SafetyEngine

Autonomy = str  # "act" | "gate" | "observe"


from proef.fitting import hill_response  # noqa: E402

from proef.core.contracts.models import coerce_assay_type

_log = logging.getLogger(__name__)


_log = logging.getLogger(__name__)


def _select_lab(cfg, lab, store, actor, approver, say):
    """S-T5: pick the lab from the operator-declared pool (no-op without one).
    Returns (lab, menu, runs_on): the instruments a model may choose from, and the one this campaign runs on."""
    # S-T5: the pool is the operator's fence; this matcher only picks
    # WITHIN it, and the decision — with every refusal reason — is
    # sealed before any lab acts.
    menu: list[dict] = []
    runs_on = getattr(lab, "name", None) or "lab"
    from proef.labselect import build_menu

    def _menu_of(pool_) -> list[dict]:
        # only the agent path reads the menu, and a lab whose capabilities are not ready must not stop a campaign that
        # never needed them
        if cfg.hypothesis_source != "agent":
            return []
        try:
            return build_menu(pool_)
        except Exception as exc:  # noqa: BLE001
            say(f"instrument menu unavailable ({type(exc).__name__}): picks will not be checked")
            return []
    def _warn_dropped() -> None:
        for m in menu:
            if m.get("dropped_names"):
                say(f"instrument '{m['name']}' declared {len(m['dropped_names'])} capability name(s) that are not safe to show a model, "
                    f"so they were left out: {', '.join(m['dropped_names'][:3])}")
    if not cfg.labs:
        menu = _menu_of([(runs_on, lab)]) if lab is not None else []
    if cfg.labs:
        from proef.labselect import LabRequirement, build_pool, select_lab
        pool = build_pool(cfg.labs)
        menu = _menu_of(pool)
        req = LabRequirement.build(cfg.lab_requirement)
        if not req.assay_types and not req.readouts and cfg.hypotheses:
            req = LabRequirement(
                assay_types=frozenset(
                    {h.get("assay_type", "binding")
                     for h in cfg.hypotheses}),
                max_bsl=req.max_bsl, physical=req.physical)
        sel, refusals = select_lab(pool, req)
        sbranch = f"problem/{cfg.problem.problem_id or 'pending'}"
        if sel is None:
            store.append(record_for(
                Envelope(experiment_branch_id=sbranch),
                EventType.gate_decision, actor,
                decision={"kind": "lab_refusal", "pool": [n for n, _ in pool],
                          "refusals": refusals,
                          "action": "campaign refused: no permitted "
                                    "instrument serves the declared need"}))
            raise ValueError(
                "lab selection refused, no instrument in the operator-"
                f"declared pool serves {sorted(req.assay_types)}"
                f"{sorted(req.readouts) and ['+ readouts: ' + str(sorted(req.readouts))]};"
                f" refusals: {refusals}")
        lab = sel.lab
        store.append(record_for(
            Envelope(experiment_branch_id=sbranch),
            EventType.gate_decision, actor,
            decision={"kind": "lab_selected", **sel.rationale}))
        # gate-mode autonomy extends to the instrument itself: when the
        # fence leaves a real CHOICE (2+ eligible), the human confirms
        # the machine's ranking before any lab is built around it
        if cfg.autonomy == "gate" and len(sel.rationale["eligible"]) > 1:
            ok = bool(approver and approver(
                f"LAB [problem/{cfg.problem.problem_id or 'pending'}]: use "
                f"'{sel.name}' for this campaign? eligible: "
                f"{sel.rationale['eligible']}"))
            store.append(record_for(
                Envelope(experiment_branch_id=sbranch),
                EventType.gate_decision, actor,
                decision={"kind": "lab_confirmed" if ok
                          else "lab_confirmation_declined",
                          "chosen": sel.name,
                          "eligible": sel.rationale["eligible"]}))
            if not ok:
                raise ValueError(
                    f"lab choice '{sel.name}' declined by the approver, "
                    f"campaign refused (eligible were "
                    f"{sel.rationale['eligible']})")
        runs_on = sel.name
        say(f"lab: '{sel.name}' selected from a pool of {len(pool)} "
            f"(simulated={sel.rationale['chosen']['simulated']}); "
            f"decision sealed")
    _warn_dropped()
    return lab, menu, runs_on


def _build_gateway(cfg, lab, safety, store, actor, approver, say, gov):
    """The submission gate: human-approved in gate mode, else advisory-reviewed."""
    if cfg.autonomy == "gate":
        if approver is None:
            raise ValueError("autonomy='gate' requires an approver callback")
        branch_hint = f"[problem/{cfg.problem.problem_id or 'pending'}]"
        gateway = _GatedGateway(
            lab, safety, store, actor,
            lambda t: approver(f"{t} {branch_hint}"), say, governance=gov)
    else:
        from proef.advisory import AdvisoryReviewer
        gateway = LabGateway(lab, safety, store, actor,
                             advisory=AdvisoryReviewer(), governance=gov,
                             approver=approver)
    return gateway


def _install_budget_gate(gateway, cfg, store, actor, say) -> None:
    """Route every submission (incl. confirmations) through the run budget."""
    _submit = gateway.submit

    def gateway_submit(protocol):  # budget-enforced submission
        if cfg.budget is not None:
            used = cfg.budget.lab_runs_used(store, cfg.problem.problem_id or "")
            if used >= cfg.budget.max_total_runs:
                say(f"BUDGET EXHAUSTED: {used}/{cfg.budget.max_total_runs} lab "
                    "runs used, submission refused (recorded)")
                store.append(record_for(
                    Envelope(experiment_branch_id=f"problem/{cfg.problem.problem_id}"),
                    EventType.tool_invocation, actor,
                    decision={"kind": "budget_exhausted",
                              "lab_runs": used,
                              "cap": cfg.budget.max_total_runs}))
                return None, f"budget exhausted ({used} runs >= cap)"
        return _submit(protocol)

    gateway.submit = gateway_submit  # confirmations flow through the same gate


def _doses(h, cfg) -> list[str]:
    """The dose ladder for one hypothesis: the model's validated design when it gave one, else the campaign's default."""
    proto = (h.metadata or {}).get("protocol")
    return list(proto["concentrations"]) if proto and proto.get("concentrations") else list(cfg.concentrations)


def _design_protocol(h, cfg, problem, adaptive, screen_conc):
    """Build the lab protocol for one hypothesis and attach its design."""
    protocol = ProtocolSubmission(
        envelope=Envelope(experiment_branch_id=f"problem/{problem.problem_id}"),
        title=f"screen-{h.candidate}" if adaptive else f"test-{h.candidate}",
        assay_type=str(coerce_assay_type(h.assay_type).value),
        steps=[ProtocolStep(seq=1, op=ProtocolOp.dispense,
                            params={"volume_ul": 50})],
        samples=[SampleSpec(
            sample_id=h.candidate, kind=SampleKind.compound,
            concentration=c,
            metadata={"smiles": (h.metadata or {}).get("smiles", ""),
                      "sequence": (h.metadata or {}).get("sequence", ""),
                      "description": f"{h.candidate} construct",
                      "intent": ("covalent" if "covalent" in
                                 (h.mechanism or "").lower() else "")})
                 for c in ([screen_conc] if adaptive
                           else _doses(h, cfg))]
        + [SampleSpec(sample_id=f"ctrl-neg{i}", kind=SampleKind.buffer,
                      concentration="10uM") for i in (1, 2)],
        reagents=[ReagentSpec(name="assay-buffer", amount="5 mL",
                              bsl_level=1)],
        # a follow-up may ask for its own replicate count: a request, honored only by a lab that declares support
        constraints=({"replicates": int(h.metadata["replicates"])} if (h.metadata or {}).get("replicates") else {}),
    )
    h.design = ExperimentDesign(
        assay_type=str(coerce_assay_type(h.assay_type).value), concentrations=list(_doses(h, cfg)),
        replicates=int((h.metadata or {}).get("replicates") or 3), controls=["negative"],
        protocol_id=protocol.protocol_id)
    return protocol


def _make_candidate(h, protocol, cfg, store, say, synth_cache) -> bool:
    """Make: route planning, toxicophore pre-screen, synthesis (+ biologic
    stability QC) BEFORE Test. False = the batch never reaches the lab; the
    refusal is already on the chain."""
    # Make: plan routes, then synthesize & purify before Test — a
    # compound with NO viable route never burns a batch, and a failed
    # batch never reaches the lab (deterministic per candidate)
    synth = synth_cache.get(h.candidate)
    if synth is None:
        from proef.adapters.lab.synthesis import \
            VirtualSynthesizer
        vs = VirtualSynthesizer()
        best_route = None
        smi = (h.metadata or {}).get("smiles")
        mod = str((h.metadata or {}).get("modality", "")).lower()
        # Gate-ordering debt (agent-tier finding, Oct 2026): the
        # toxicophore screen ran only at SUBMISSION — after Make had
        # already synthesized a batch that could never be assayed.
        # Pre-screen the declared structure at Make entry with the
        # same rules (intent respected: a declared covalent warhead
        # still passes); the gateway rule remains the backstop.
        # Refusal semantics unchanged; waste eliminated.
        if smi and mod not in ("biologic", "cell therapy", "mrna"):
            from proef.adapters.bio.tox_alerts import (
                RULES_VERSION, screen_smiles)
            _intent = ("covalent" if "covalent" in
                       (h.mechanism or "").lower() else "")
            _hits = screen_smiles(smi, _intent)["refuse"]
            if _hits:
                say(f"{h.candidate}: REFUSED at Make entry, "
                    f"toxicophore pre-screen (never synthesized)")
                store.append(record_for(
                    protocol.envelope, EventType.gate_decision,
                    system_actor("safety"),
                    decision={
                        "kind": "safety_refusal",
                        "stage": "make_prescreen",
                        "candidate": h.candidate,
                        "samples": [h.candidate],
                        "reason": (
                            f"sample '{h.candidate}' carries "
                            f"{len(_hits)} toxicophore alert(s) "
                            f"[rules {RULES_VERSION}]: "
                            + "; ".join(f"{x['alert']} ({x['note']})"
                                        for x in _hits[:3])
                            + ", screened before synthesis "
                              "(gateway rule remains the backstop)"),
                        "action": "Make skipped; batch never "
                                  "spent"})
                )
                return False
        if (smi and mod not in ("biologic", "cell therapy", "mrna")
                and cfg.synthesis_backend != "none"):
            from proef.adapters.retrosynthesis import \
                get_retrosynthesis_adapter
            router = get_retrosynthesis_adapter(cfg.synthesis_backend)
            plan_routes = getattr(router, "plan_routes", None)
            if plan_routes is None:    # "simulated" gives one route, not the multi-route plan this gate needs
                raise ValueError(
                    f"synthesis_backend {cfg.synthesis_backend!r} cannot plan routes for the Make gate; "
                    "use 'rule-based' or 'none'")
            plans = plan_routes(smi)
            viable = [p for p in plans if p.feasible]
            if not viable:
                say(f"{h.candidate}: NO VIABLE SYNTHESIS ROUTE, "
                    f"blocked at Make (never reaches Test)")
                store.append(record_for(
                    protocol.envelope, EventType.gate_decision,
                    system_actor("synthesis"),
                    decision={
                        "kind": "no_viable_route",
                        "candidate": h.candidate,
                        "reason": "rule-corpus retrosynthesis found "
                                  "no route meeting the yield/"
                                  "lead-time floors",
                        "routes_planned": len(plans),
                        "best_modeled_yield_pct": max(
                            (p.yield_pct for p in plans), default=None),
                        "smiles": smi,
                        "data_origin": plans[0].data_origin,
                        "samples": [h.candidate]}))
                return False
            best_route = max(viable,
                             key=lambda p: p.yield_pct).summary()
        for att in range(1 + max(0, cfg.synthesis_retries)):
            synth = vs.synthesize(
                h.candidate, smi,
                modality=mod,
                attempt=att + 1, route=best_route)
            store.append(record_for(
                protocol.envelope, EventType.synthesis_complete,
                system_actor("synthesis"),
                artifact=Artifact(artifact_id=f"syn-{synth['lot']}",
                                  kind=ArtifactKind.other, uri="",
                                  metadata=dict(synth)),
                decision={"candidate": h.candidate,
                          "yield_pct": synth["yield_pct"],
                          "purity": synth["purity"],
                          "ok": synth["ok"],
                          "lot": synth["lot"],
                          "attempt": att + 1,
                          **({"route": synth["route"],
                              "route_lead_time_days":
                                  synth["route_lead_time_days"],
                              "route_cost_usd":
                                  synth["route_cost_usd"],
                              "data_origin": synth["data_origin"]}
                             if "route" in synth else {})}))
            say(f"{synth.get('action', 'synthesized')} "
                f"{h.candidate}: lot {synth['lot']} "
                f"yield {synth['yield_pct']}% purity "
                f"{synth['purity']}%"
                + (f" (attempt {att + 1})" if att else ""))
            if synth["ok"]:
                break
        synth_cache[h.candidate] = synth
    if not synth["ok"]:
        say(f"batch for {h.candidate} refused into Test: "
            f"{synth['note']}")
        store.append(record_for(
            protocol.envelope, EventType.gate_decision,
            system_actor("synthesis"),
            decision={"kind": "synthesis_failed",
                      "candidate": h.candidate,
                      "lot": synth["lot"],
                      "reason": synth["note"],
                      "samples": [h.candidate]}))
        return False
    # biologic Make has a second QC: stability / aggregation.
    # A batch that would aggregate in the vial never reaches an
    # assay — the refusal is honest, not a missing verdict
    if synth.get("modality", "").lower() in ("biologic",
                                             "cell therapy",
                                             "mrna"):
        from proef.adapters.lab.bioprocess import bioprocess_qc
        qc = bioprocess_qc(h.candidate,
                           (h.metadata or {}).get("sequence", ""),
                           synth["lot"])
        store.append(record_for(
            protocol.envelope, EventType.stage_transition,
            system_actor("bioprocess"),
            decision={"kind": "bioprocess_qc", "candidate":
                      h.candidate, **qc}))
        if not qc["ok"]:
            say(f"batch for {h.candidate} refused into Test: "
                f"{qc['note']}")
            store.append(record_for(
                protocol.envelope, EventType.gate_decision,
                system_actor("bioprocess"),
                decision={"kind": "stability_failed",
                          "candidate": h.candidate,
                          "lot": synth["lot"],
                          "reason": qc["note"],
                          "samples": [h.candidate]}))
            return False
    return True


def _collect_round(monitor, agent, selected, adaptive, cfg, terminal) -> None:
    """Feed this round's instrument outputs to the analysis agent until every
    selected hypothesis is terminal (or the monitor goes quiet)."""
    # analyze this round's outputs
    n_expected = sum(1 for h in selected if h.design and h.design.run_id)
    time.sleep(0.2)
    cap = n_expected * (4 if adaptive else 2) + 1
    for i, ev in enumerate(monitor.events(
            stop_after=cap,
            idle_timeout=max(5.0, cfg.poll_secs * 30))):
        agent.handle(ev)
        if all(h.status in terminal for h in selected) and i + 1 >= n_expected:
            break


class _Clock:
    """The campaign's wall clock: elapsed time MINUS time it spent waiting on a person (a plan or a submission approval) or on a
    pause, because those waits use no compute and are the operator's, not the campaign's."""

    def __init__(self) -> None:
        self.t0, self.waited = time.monotonic(), 0.0

    def add_wait(self, seconds: float) -> None:
        self.waited += max(0.0, seconds)

    def elapsed(self) -> float:
        return time.monotonic() - self.t0 - self.waited

    def timed(self, fn):
        """A callable that reports how long it blocked (an approver waits for a person)."""
        if fn is None:
            return None

        def wrapper(*a, **kw):
            t = time.monotonic()
            try:
                return fn(*a, **kw)
            finally:
                self.add_wait(time.monotonic() - t)
        return wrapper


def _limit_reason(cfg, gov, clock, store, actor, say, round_no, final: bool = False) -> str | None:
    """Checked at every transition. The halt switch and the wall clock end a campaign, and the reason is recorded. Neither is
    reachable by a tool or a model: the switch is a file only a person or the operator API writes, and the clock is the budget's."""
    why = None
    halt = gov["halt"].engaged() if gov.get("halt") else None
    if halt:
        why = ("halt", f"operator stop-condition engaged: {halt.get('reason', '')}")
    else:
        b = cfg.budget
        if b is not None and b.wall_clock_secs is not None and clock.elapsed() >= b.wall_clock_secs:
            why = ("wall_clock", f"the {b.wall_clock_secs:g}s wall-clock budget is spent")
    if not why:
        return None
    if final:
        # every round has already run: there is nothing left to end, so it is not an early stop and nothing is recorded as one
        return "final"
    store.append(record_for(
        Envelope(experiment_branch_id=f"problem/{cfg.problem.problem_id}"), EventType.gate_decision, actor,
        decision={"kind": "campaign_stopped", "why": why[0], "round": round_no, "detail": why[1]}))
    say(f"round {round_no}: campaign stopped ({why[1]})")
    return why[0]


def _export_instrument_file(inbox: Path, run_id: str, candidate: str,
                            concentrations: Sequence[str], lab: Any = None,
                            noise_variant: int = 0, replicates: int | None = None) -> None:
    """Stand-in for the instrument finishing: it drops its export in the
    outbox. Uses the lab's per-compound ground truth when available so the
    fitted IC50 reflects simulated pharmacology, not a fixed pattern."""
    import random

    time.sleep(0.1)
    rng = random.Random(f"{run_id}:{candidate}:v{noise_variant}")
    n_rep = replicates or (getattr(lab, "replicates", 3) if lab is not None else 3)
    lines = ["Well ID,Compound,Conc (uM),RFU", "A1,ctrl,10,100", "A2,ctrl,10,104"]
    # property-gate campaigns: the export reads the lab's property true
    # value (dose-independent, straddles the gate) — NOT the IC50 curve
    gate = getattr(lab, "_property_gate", None) if lab is not None else None
    prop_mode = bool(gate)
    true_prop = lab._property_true_value(run_id, candidate) \
        if prop_mode else None
    true_ic50 = None
    if lab is not None and hasattr(lab, "apparent_ic50_um"):
        true_ic50 = lab.apparent_ic50_um(run_id, candidate)     # includes any method-specific bias of this run's assay
    elif lab is not None and hasattr(lab, "true_ic50_um"):
        true_ic50 = lab.true_ic50_um(run_id, candidate)
    well = 3
    for c in concentrations:
        conc = float(str(c).rstrip("uM"))
        base: float
        if prop_mode:
            base = float(true_prop or 0.0)
        else:
            base = hill_response(conc, true_ic50, 500.0, eps=1e-6) if true_ic50 \
                else 110 + concentrations.index(c) * 90
        for _ in range(n_rep):          # real plates have replicate wells
            noise = rng.gauss(0.0, max(4.0, base * 0.05))
            lines.append(f"A{well},{candidate},{c},{max(0.0, base + noise):.1f}")
            well += 1
    (inbox / f"{run_id}.csv").write_text("\n".join(lines) + "\n")


class _GatedGateway:
    """LabGateway wrapper where every submission needs operator approval first
    (autonomy='gate'). Rejection by the human is final; SafetyEngine still runs."""

    def __init__(self, lab: Any, safety: SafetyEngine, store: ProvenanceStore,
                 actor: Any, approver: Callable[[str], bool], say: Callable[[str], None],
                 governance: Any = None):
        # operator already approved at THIS layer; inner human-column checks
        # are satisfied; never-column and halts still bind below
        self._gw = LabGateway(lab, safety, store, actor,
                              governance=governance,
                              approver=(lambda t: True) if governance else None)
        self._approver = approver
        self._say = say
        self.covered: set[str] = set()   # candidates a person already approved in the plan review
        self.current: str | None = None  # candidate whose protocol is being submitted

    def submit(self, protocol: ProtocolSubmission):
        title = getattr(protocol, "title", str(protocol))
        if self.current in self.covered:
            # one human decision (the plan) covers its own submissions; the safety engine still runs
            self._gw.store.append(record_for(
                protocol.envelope, EventType.gate_decision, self._gw.actor,
                decision={"kind": "covered_by_plan", "title": title, "candidate": self.current,
                          "reason": "within the plan a person approved"}))
        elif not self._approver(title):
            self._say(f"operator declined: '{title}', submission cancelled")
            self._gw.store.append(record_for(
                protocol.envelope, EventType.gate_decision, self._gw.actor,
                decision={"kind": "operator_declined", "title": title,
                          "reason": "declined by operator",
                          "samples": sorted({sp.sample_id
                                             for sp in protocol.samples})}))
            return None, "declined by operator"
        return self._gw.submit(protocol)

    def results(self, *a, **kw):
        return self._gw.results(*a, **kw)

    def capabilities(self, *a, **kw):
        return self._gw.capabilities(*a, **kw)
