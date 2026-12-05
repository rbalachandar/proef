"""Campaign configuration, budget and report types."""
from __future__ import annotations


import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from proef.core.hypothesis import (
    ProblemStatement,
)
from proef.core.interfaces import ProvenanceStore

Autonomy = str  # "act" | "gate" | "observe"



_log = logging.getLogger(__name__)


_log = logging.getLogger(__name__)


@dataclass
class ResourceBudget:
    """Hard caps on what a campaign may consume. Enforced at submission time
    (no new lab runs past the limit) and at generation time (no hypothesis
    explosion). Exhaustion is provenance-recorded, never silent."""
    max_total_runs: int = 50             # lab runs (incl. confirmations)
    max_hypotheses_total: int = 30       # across all rounds
    max_confirmations: int = 10
    max_model_calls: int = 200           # model calls across proposals, re-plans, the critic and the reviewer
    wall_clock_secs: float | None = None

    def lab_runs_used(self, store: ProvenanceStore, problem_id: str) -> int:
        # fail CLOSED: if the store cannot be read the budget must not
        # quietly report "0 runs used" and let a campaign overspend
        recs = store.branch_records(f"problem/{problem_id}")
        return sum(1 for r in recs if r.event_type.value == "lab_run")


@dataclass
class CampaignConfig:
    problem: ProblemStatement
    hypotheses: list[dict[str, Any]] | None = None   # config-defined portfolio...
    hypothesis_source: str = "config"         # ...or "agent": the model decides
    model: Any = None                         # required when hypothesis_source == "agent"
    candidates: list[dict[str, Any]] | None = None   # library shown to the agent
    skill_guidance: str | None = None         # Agent Skills text injected into
                                              # the hypothesis prompt (P: skills)
    max_families: int = 3
    max_variants_per_family: int = 3
    prediction_registry: Any = None        # a replay's stand-in that plays recorded predictions back instead of running tools
    prediction_tools: list[str] | None = None   # prediction tools the operator enables (priors, never evidence)
    grounding_tools: tuple[str, ...] = ()  # knowledge tools (pubmed, chembl, opentargets) a model may use BEFORE it proposes; () = off
    knowledge_services: dict[str, Any] = field(default_factory=dict)   # the adapters behind them, e.g. {'pubmed': PubMedAdapter()}
    grounding_decide: bool = True          # with grounding_tools: also read about a round's open results at the decision point (False: `propose` only)
    loop_compute: tuple[str, ...] = ()     # compute tools a model may call BEFORE it proposes: 'predict' (the enabled prediction tools) and/or 'synthesis'
    ground_compute: tuple[str, ...] = ()   # compute tools the ground step may use on a family's compounds ('predict', 'synthesis'): priors, never evidence
    ground_hypotheses: bool = False        # before plan review, look for evidence for and against each family (needs grounding_tools)
    blinding: dict | None = None           # a blinded study withholds from the knowledge tools: {'exclude': [held-out names, ids, structures], 'cutoff': 'YYYY/MM/DD', 'off_tools': [...]}
    grounding_names: str = "operator"     # which candidate names a query may not contain: 'operator' = those the operator supplied (library, configured hypotheses);
                                           # 'all' = every tested candidate, including names the model chose itself (stricter)
    grounding_public_names: tuple[str, ...] = ()   # candidate names the operator says are public, so a query may contain them; others are blocked
    grounding_replay: dict | None = None   # a replay's sealed knowledge results {(tool, args_hash): result}: played back, no network
    modality: str | None = None            # selects the domain pack (assays, prompt wording); None = small molecule
    orchestrator: Any = "fixed"           # 'fixed' (the configured order), 'model' (a model chooses among the allowed actions) or an object with choose()
    followups: bool = False                # after each round the model suggests what to do with each abstained hypothesis
    replan: bool = False                   # after each round the model proposes the next hypotheses from the results
    critic_model: Any = None               # a second model that critiques the plan before the person reads it (advisory)
    plan_covers_submissions: bool = True   # an approved plan also approves its own lab submissions
    plan_approver: Callable[[dict, str], Any] | None = None   # gate autonomy + model-proposed hypotheses:
                                                              # (plan, problem_id) -> PlanDecision
    score_fn: Callable[[Any], float] | None = None   # portfolio filter scoring
    k: int = 2                                # hypotheses taken to wet-lab
    k_schedule: tuple[int, ...] = ()          # per-round k, e.g. (4, 2, 1):
                                              # screen wide, then narrow.
                                              # falls back to k per round
    budget: ResourceBudget | None = None      # None = uncapped ( discouraged)
    concentrations: tuple[str, ...] = ("0.5uM", "2uM", "10uM", "40uM")
    dose_design: str = "fixed"          # "fixed" | "adaptive" (Bayesian
                                        # sequential dosing, 3 wells)
    noise_variant: int = 0              # measurement-noise offset: varies
                                        # noise, never the ground truth
    rounds: int = 1                     # sequential rounds; each round's
                                        # results feed the next selection
    policy: Any = None                  # assaybench-style ranker (e.g.
                                        # AssayLoopRanker): from round 2 it
                                        # picks the batch, gates still decide
    acquisition: str = ""               # "bo-ei": EI batch selection every
                                        # round, AD-gated (docs/ACQUISITION-
                                        # IMPLEMENTATION-PLAN.md); "" = today's
                                        # score/policy behaviour
    seed: int | None = None             # acquisition determinism seed
    inbox: str | Path = ".data/inbox"
    flywheel: Any = None                # shared Flywheel (default: local db)
    synthesis_retries: int = 1      # extra Make attempts on a refused
    synthesis_backend: str = "rule-based"  # named-reaction route gate:
    #   "rule-based" | "simulated" (planning only) | "none" (skip Make gate)
                                    # batch (process re-optimization);
                                    # each attempt is provenance-recorded
    autonomy: Autonomy = "gate"
    poll_secs: float = 0.5
    actor_name: str = "campaign"

    # S-T5: operator-declared instrument pool + the experiment's needs.
    # labs entries: {simulator:{...}} | {adapter:"pkg:Class",options:{}}
    # | {mcp:{command:[...],profile:"ezo|mettler|ika|{...}"}}
    labs: list[dict[str, Any]] | None = None
    lab_requirement: dict[str, Any] | None = None


@dataclass
class CampaignReport:
    problem_id: str
    selected: list[str]
    verdicts: dict[str, str] = field(default_factory=dict)   # candidate -> status
    recommendations: list[str] = field(default_factory=list)
    rounds_run: int = 1
    history: list[dict] = field(default_factory=list)
    stopped: str | None = None            # why the campaign ended before its rounds did: halt, wall_clock or orchestrator
    degraded: bool = False                # a call the campaign DEPENDS on failed and the engine carried on with a fallback: it did not run as configured
    model_failures: int = 0               # every failed model call, advisory or not
    advisory_failures: int = 0            # failed calls whose output was only advisory (a critic, the reviewer): the campaign is unaffected
