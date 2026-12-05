"""Running a campaign: `campaign auto`, `campaign select` and `watch`."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from proef.paths import APPROVALS_FILE

if TYPE_CHECKING:
    from proef.autoloop import CampaignConfig

from proef.cli._common import _load_adapter

def cmd_auto(args: argparse.Namespace) -> int:
    import json  # noqa: F401  (used below for report serialization)
    from proef.autoloop import run_campaign
    from proef.adapters.lab.simulator import SimulatorLab
    from proef.adapters.store.sqlite import SqliteProvenanceStore

    cfg_doc = _campaign_doc_from_args(args)
    if cfg_doc is None:
        print("proef campaign auto: pass a config file or --template NAME", file=sys.stderr)
        return 2
    if args.autonomy:
        cfg_doc["autonomy"] = args.autonomy
    if cfg_doc.get("hypothesis_source") == "agent" and not cfg_doc.get("model"):
        try:
            from proef.adapters.models.from_env import model_from_env
            cfg_doc["_model"] = model_from_env()
            from proef.adapters.models.from_env import model_status
            if model_status("critic")["configured"]:
                cfg_doc["_critic"] = model_from_env("critic")      # the critic is the main model unless PROEF_LLM_CRITIC_* says otherwise
        except Exception as exc:  # noqa: BLE001 (CLI boundary: the reason is printed)
            print(f"agent hypothesis source needs a model: {exc}",
                  file=sys.stderr)
            return 2
    if getattr(args, "dose_design", None):
        cfg_doc["dose_design"] = args.dose_design
    if getattr(args, "acquisition", None):
        cfg_doc["acquisition"] = args.acquisition
    if getattr(args, "seed", None) is not None:
        cfg_doc["seed"] = args.seed
    if getattr(args, "dry_run", False):
        cfg_doc["acquisition"] = cfg_doc.get("acquisition") or "bo-ei"
        cfg_doc["autonomy"] = "observe"   # selects + explains, submits nothing
    cfg = _campaign_from_doc(cfg_doc)
    approver = None
    if cfg.autonomy == "gate":
        from proef.approvals import web_approver
        approver = web_approver(inbox=args.inbox or str(APPROVALS_FILE),
                                notify=lambda m: print(f"[campaign] {m}"))
        if cfg.hypothesis_source == "agent":      # a model's plan is reviewed before anything is submitted
            from proef.plan import web_plan_approver
            cfg.plan_approver = web_plan_approver(args.inbox or str(APPROVALS_FILE),
                                                  notify=lambda m: print(f"[campaign] {m}"))
    if cfg_doc.get("lab") and "adapter" in (cfg_doc.get("lab") or {}):
        lab = _load_adapter(cfg_doc["lab"]["adapter"],
                            cfg_doc["lab"].get("options", {}))
    else:
        lab = SimulatorLab(seed=cfg_doc.get("seed", 42))

    import time as _time
    def _ts_notify(msg: str) -> None:
        print(f"[{_time.strftime('%H:%M:%S')}] {msg}", flush=True)
    store = SqliteProvenanceStore(args.db)
    sbx_cfg = cfg_doc.get("sandbox") or {}
    session = None
    if sbx_cfg.get("mode", "off") != "off":
        from proef.sandbox_session import SandboxSession
        from proef.core.interfaces import system_actor as _sa
        branch = f"problem/{cfg.problem.problem_id or 'auto'}"
        session = SandboxSession(
            mode=sbx_cfg["mode"], sandbox=sbx_cfg.get("type", "local"),
            branch_id=branch, store=store, actor=_sa("sandbox-lifecycle"),
            image=sbx_cfg.get("image"))
        _ts_notify(f"sandbox: {sbx_cfg['mode']} ({sbx_cfg.get('type', 'local')}) "
                   f"branch={branch}, lifecycle provenance-sealed; lab ops "
                   f"route in-sandbox inside run_campaign; registry()/tool "
                   f"calls route when routed through this session")
    try:
        report = run_campaign(cfg, lab, store,
                              approver=approver, notify=_ts_notify,
                              sandbox=session)
    finally:
        if session:
            session.destroy()
    print(json.dumps({"problem": report.problem_id, "selected": report.selected,
                      "verdicts": report.verdicts}, indent=1))
    return 0


def cmd_select(args) -> int:
    """Preview the EI batch WITHOUT submitting anything: the same observe
    path a real campaign runs through, so 'what would run' is the real
    policy answer, every pick with its acquisition arithmetic, every
    refusal with the named gate. `--acquisition bo-ei` (default) is the
    policy under review."""
    from proef.adapters.lab.simulator import SimulatorLab
    from proef.adapters.store.sqlite import SqliteProvenanceStore
    from proef.autoloop import run_campaign

    cfg_doc = _campaign_doc_from_args(args)
    if cfg_doc is None:
        print("proef campaign select: pass a config file or --template NAME",
              file=sys.stderr)
        return 2
    cfg_doc["acquisition"] = args.acquisition or "bo-ei"
    cfg_doc["autonomy"] = "observe"           # selects + explains, submits zero
    if getattr(args, "seed", None) is not None:
        cfg_doc["seed"] = args.seed
    cfg = _campaign_from_doc(cfg_doc)
    store = SqliteProvenanceStore()           # in-memory: preview leaves no state
    # silence the campaign's own narration: select is a clean preview, the
    # policy's picks/refusals are printed below from the sealed record
    run_campaign(cfg, SimulatorLab(seed=args.seed if args.seed is not None else 42),
                 store, notify=lambda *a: None)
    branch = f"problem/{cfg.problem.problem_id or 'auto'}"
    sel = next(((r.decision or {}) for r in store.branch_records(branch)
                if (r.decision or {}).get("kind") == "acquisition_selection"),
               None)
    if not sel:
        print("select: no acquisition_selection produced (empty portfolio or "
              "the policy is off?)", file=sys.stderr)
        return 1
    print(f"acquisition[{sel['policy']} v{sel.get('policy_version')}] "
          f"· k={sel.get('k')} · target={sel.get('target')} "
          f"{sel.get('direction','')} · seed={sel.get('seed')}")
    print("\nPicks (this is the batch that WOULD run):")
    for p in sel.get("picks") or []:
        print(f"  + {p['candidate']:10s} EI={p['acquisition']:<9} {p['reason']}")
    refusals = sel.get("refusals") or []
    if refusals:
        print(f"\nRefused ({len(refusals)}), why they did NOT make the plate:")
        for x in refusals:
            print(f"  - {x['candidate']:10s} {x['reason']}")
    if sel.get("note"):
        print(f"\n  note: {sel['note']}")
    print("\n(nothing was submitted; a real campaign applies the safety, "
          "budget and approval gates on top of this batch)")
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    from proef.watch import watch

    watch(inbox=args.inbox, poll_secs=args.poll)
    return 0


def _campaign_from_doc(cfg_doc: dict) -> CampaignConfig:
    from proef.autoloop import CampaignConfig, ResourceBudget
    from proef.core.hypothesis import Constraint, ProblemStatement

    problem = ProblemStatement(
        objective=cfg_doc["problem"]["objective"],
        context=cfg_doc["problem"].get("context", ""),
        constraints=[Constraint(**c) for c in cfg_doc["problem"].get("constraints", [])],
        success_metric=cfg_doc["problem"].get("success_metric"))
    k_cfg = cfg_doc.get("k", 2)
    k_schedule = tuple(k_cfg) if isinstance(k_cfg, (list, tuple)) else ()
    return CampaignConfig(
        problem=problem, hypotheses=cfg_doc.get("hypotheses") or None,
        hypothesis_source=cfg_doc.get("hypothesis_source", "config"),
        model=cfg_doc.get("_model"), critic_model=cfg_doc.get("_critic"),
        k=(k_cfg[0] if isinstance(k_cfg, (list, tuple)) else k_cfg),
        k_schedule=k_schedule,
        labs=cfg_doc.get('labs') or (None if cfg_doc.get('lab')
               else [{'instrument': 'proef-virtual-lab'}]),
        lab_requirement=cfg_doc.get('lab_requirement'),
        autonomy=cfg_doc.get("autonomy", "act"),
        rounds=cfg_doc.get("rounds", 1),
        inbox=cfg_doc.get("inbox", ".data/inbox"),
        concentrations=tuple(cfg_doc.get("concentrations",
                                         ["0.5uM", "2uM", "10uM", "40uM"])),
        budget=(ResourceBudget(**cfg_doc["budget"]) if cfg_doc.get("budget") else None),
        replan=bool(cfg_doc.get("replan", False)),
        followups=bool(cfg_doc.get("followups", False)),
        orchestrator=("model" if cfg_doc.get("orchestrator") == "model" else "fixed"),
        modality=(cfg_doc.get("modality") or None),
        prediction_tools=(list(cfg_doc["prediction_tools"]) if cfg_doc.get("prediction_tools") else None),
        max_families=cfg_doc.get("max_families", 3),
        max_variants_per_family=cfg_doc.get("max_variants_per_family", 3),
        dose_design=cfg_doc.get("dose_design", "fixed"),
        acquisition=cfg_doc.get("acquisition", ""),
        seed=cfg_doc.get("seed"))


def _campaign_doc_from_args(args) -> dict | None:
    """Load a campaign config from --template or a config path (shared by
    `proef campaign auto` and `proef campaign select` so the two never drift on how a campaign is
    specified). Returns None if neither source was given."""
    if getattr(args, "template", None):
        from proef.templates import build_campaign, fill, load_template
        fields = dict(f.split("=", 1) for f in (args.field or []))
        return build_campaign(fill(load_template(args.template), fields,
                                    prompt_missing=not getattr(args, "yes",
                                                                False)))
    if getattr(args, "config", None):
        raw = Path(args.config).read_text()
        try:
            import yaml
            return yaml.safe_load(raw)
        except ImportError:
            return json.loads(raw)
    return None


def _register_flow(sub, csub) -> None:
    """watch, campaign auto/select."""
    watch_p = sub.add_parser("watch", help="watch an instrument outbox; agent notices results automatically")
    watch_p.add_argument("inbox")
    watch_p.add_argument("--poll", type=float, default=1.0)
    watch_p.set_defaults(func=cmd_watch)

    auto = csub.add_parser("auto", help="start the whole campaign flow (config or --template)")
    auto.add_argument("--dose-design", choices=("fixed", "adaptive"),
                      help="adaptive = Bayesian sequential dosing (3 wells/compound)")
    auto.add_argument("config", nargs="?", default=None)
    auto.add_argument("--template", default=None, help="preset template name (see: proef templates)")
    auto.add_argument("--field", action="append", metavar="KEY=VALUE",
                      help="template field, e.g. --field compounds=C1,C2")
    auto.add_argument("--autonomy", choices=["observe", "gate", "act"], default=None)
    auto.add_argument("--acquisition", choices=("bo-ei",), default=None,
                      help="batch policy: bo-ei = expected-improvement over "
                           "declared posteriors, AD-gated (default: score/policy)")
    auto.add_argument("--seed", type=int, default=None,
                      help="acquisition determinism seed")
    auto.add_argument("--dry-run", action="store_true",
                      help="preview the batch (EI values + every refusal), "
                           "submit nothing (forces bo-ei + observe)")
    auto.add_argument("--yes", action="store_true",
                      help="never prompt for template fields; fail instead")
    auto.add_argument("--db", default="proef.db",
                      help="provenance DB (shown in the workbench)")
    auto.add_argument("--inbox", default=None,
                      help="approval inbox file for gate mode (default <data dir>/approvals.jsonl)")
    auto.set_defaults(func=cmd_auto)

    sel = csub.add_parser(
        "select",
        help="preview the EI batch (picks + every refusal) without "
             "submitting anything, the what-would-run probe for "
             "acquisition policies")
    sel.add_argument("config", nargs="?", default=None)
    sel.add_argument("--template", default=None, help="preset template name")
    sel.add_argument("--field", action="append", metavar="KEY=VALUE",
                     help="template field, e.g. --field compounds=C1,C2")
    sel.add_argument("--acquisition", choices=("bo-ei",), default="bo-ei",
                     help="policy to preview (default: bo-ei)")
    sel.add_argument("--seed", type=int, default=None,
                     help="acquisition determinism seed")
    sel.add_argument("--yes", action="store_true",
                     help="never prompt for template fields; fail instead")
    sel.set_defaults(func=cmd_select)
