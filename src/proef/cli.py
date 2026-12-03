"""`proef` CLI, boring on purpose (P1).

    proef campaign run workflow.yml    # execute a workflow against configured adapters
    proef demo                # guided first run on the virtual lab
    proef prove <branch_id>   # print the hash-chained provenance for a branch
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from proef.autoloop import CampaignConfig

from proef.paths import APPROVALS_FILE

import argparse
import json
import sys
from pathlib import Path


def _load_workflow(path: str) -> dict:
    import yaml  # optional extra; kept out of core deps

    with open(path) as f:
        return yaml.safe_load(f)


def _build_default_registry(cfg: dict):
    from proef.adapters.lab.simulator import SimulatorLab
    from proef.adapters.store.sqlite import SqliteProvenanceStore
    from proef.adapters.models.openai_compat import OpenAICompatProvider
    from proef.core.registry import Registry

    registry = Registry()
    model_cfg = cfg.get("model", {})
    provider = OpenAICompatProvider(
        model=model_cfg.get("name", "stub-1"),
        base_url=model_cfg.get("base_url"),
    )
    registry.register_model(provider, default=True)
    lab_cfg = cfg.get("lab", {})
    lab = (
        SimulatorLab(seed=lab_cfg.get("seed", 7))
        if lab_cfg.get("adapter", "simulator") == "simulator"
        else _load_adapter(lab_cfg["adapter"], lab_cfg.get("options", {}))
    )
    store = SqliteProvenanceStore(cfg.get("store", {}).get("path", "proef.db"))
    return registry, lab, store


def _load_adapter(path: str, options: dict):
    from proef.core.registry import import_string

    cls = import_string(path)
    return cls(**options)


def cmd_run(args: argparse.Namespace) -> int:
    cfg = _load_workflow(args.workflow)
    registry, lab, store = _build_default_registry(cfg)
    from proef.core.contracts import Actor, Envelope, ToolInvocation
    from proef.core.safety import LabGateway, SafetyEngine
    from proef.core.workflow import HypothesisTournament, TournamentConfig

    actor = Actor(kind="service", id="proef-cli")
    branch = cfg.get("branch", "run-1")
    envelope = Envelope(experiment_branch_id=branch)
    safety = SafetyEngine()  # operator rules may be extended via cfg["safety"]
    from proef.governance import execution_governance
    # same physics as a campaign: halt + authorization matrix bind here too
    gateway = LabGateway(lab, safety, store, actor,
                         governance=execution_governance())

    tcfg = cfg.get("tournament", {})
    tournament = HypothesisTournament(
        registry.model,
        TournamentConfig(
            population=tcfg.get("population", 8),
            survivors=tcfg.get("survivors", 3),
            waves=tcfg.get("waves", 2),
        ),
    )
    inv = ToolInvocation(envelope=envelope, tool="c.fm.generate_molecules", args={})
    target = cfg.get("target", "target-1")
    gen = registry.model.generate(inv, f"generate candidates for {target}", n=tcfg.get("population", 8))
    candidates = json.loads(gen.output["text"])
    ranked = tournament.run(
        branch,
        seed_context={"target": target},
        generate_fn=lambda ctx: candidates,
        score_fn=lambda p: int(p.get("smiles", "").count("C")) * 0.1,
    )
    print(f"[proef] survivors: {[c['smiles'] for c in ranked]}")

    if cfg.get("assay", {}).get("enabled", True):
        from proef.core.contracts import (
            ProtocolOp,
            ProtocolStep,
            ProtocolSubmission,
            ReagentSpec,
            SampleKind,
            SampleSpec,
        )
        top = ranked[0]["smiles"]
        protocol = ProtocolSubmission(
            envelope=envelope,
            title=f"assay {top}",
            assay_type=cfg["assay"].get("type", "binding"),
            steps=[ProtocolStep(seq=1, op=ProtocolOp.dispense, params={"volume_ul": 50})],
            samples=[SampleSpec(sample_id=top, kind=SampleKind.compound)],
            reagents=[ReagentSpec(name="buffer-A", amount="10 mL", bsl_level=1)],
        )
        run_id, rejection = gateway.submit(protocol)
        if rejection:
            print(f"[proef] safety rejected: {rejection}")
            return 1
        result = gateway.results(envelope, run_id)
        print(f"[proef] run {run_id}: {result.measurements[0].value} {result.measurements[0].unit}")
    print(f"[proef] provenance: proef prove {branch}")
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    from proef.adapters.store.sqlite import SqliteProvenanceStore
    from proef.audit import audit_campaign

    store = SqliteProvenanceStore(args.db)
    records = store.branch_records(args.branch)
    if not records:
        print(f"no records for branch '{args.branch}' in {args.db}")
        return 1
    violations = audit_campaign(records, store=store, branch=args.branch)
    if not violations:
        print(f"audit clean: {len(records)} records, 0 violations")
        return 0
    print(f"{len(violations)} violation(s) in {len(records)} records:")
    for v in violations:
        print(f"  - {v}")
    return 2


def cmd_prove(args: argparse.Namespace) -> int:
    from proef.adapters.store.sqlite import SqliteProvenanceStore

    store = SqliteProvenanceStore(args.db)
    records = store.branch_records(args.branch)
    if not records:
        print(f"no records for branch '{args.branch}' in {args.db}")
        return 1
    # hashes are RECOMPUTED from every payload, not copied from the chain
    problems = store.verify_chain(args.branch)
    bad = {p["record_id"]: p for p in problems}
    prev_ok = True
    prev_hash = None
    for r in records:
        ok = (r.prev_record_hash == prev_hash) and r.record_id not in bad
        prev_ok &= ok
        prev_hash = r.record_hash
        print(f"{r.envelope.created_at:>14.0f}  {r.event_type.value:<18} "
              f"hash={r.record_hash[:12]}… prev={'genesis' if not r.prev_record_hash else r.prev_record_hash[:12] + '…'} "
              f"[{'ok' if ok else 'BROKEN'}]")
    for p in problems:
        print(f"TAMPERED {p['record_id']} ({p['event']}): {p['problem']}"
              + (f", {p['detail']}" if p.get("detail") else ""))
    print(f"chain intact: {prev_ok and not problems} "
          f"({len(records)} records, hashes recomputed from payload)")
    if not prev_ok or problems:
        print("  note: a consistent rewrite of payload+column+links is only "
              "caught by an EXTERNAL anchor, run `proef anchor --verify`")
        return 1
    if args.html:
        from proef.report import write_report

        path = write_report(records, args.html)
        print(f"report: {path}")
    if getattr(args, "eln", None):
        from proef.eln import export_eln

        p = export_eln(records, args.eln,
                       args.eln + ".json" if getattr(args, "eln_json", True)
                       else None)
        print(f"ELN export: {p} (+ .json sidecar)")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from proef.mcp_server import serve

    serve()
    return 0


def cmd_new_adapter(args: argparse.Namespace) -> int:
    from proef.scaffold import main as scaffold_main

    return scaffold_main([args.kind, args.name, "--dir", args.dir]
                         + (["--cap", args.cap] if args.cap else []))


def cmd_skills(args: argparse.Namespace) -> int:
    from proef.skills import discover_skills, install_skills, recommend_for_role

    if args.command == "list":
        found = discover_skills()
        if not found:
            print("no skills discovered")
            return 0
        for name, info in sorted(found.items()):
            desc = (info["description"] or "-")[:80]
            print(f"{name:28} v{info['version'] or '-':<6} [{info['source']}] {desc}")
        return 0
    if args.command == "role":
        recs = recommend_for_role(args.role, auto_install=args.install)
        print(f"role '{args.role}': {len(recs)} skill(s) available")
        for r in recs:
            print(f"  {r['path']}  v{r['version'] or '-'}")
        return 0
    if args.command == "install":
        installed = install_skills(args.names, args.dest)
        for pth in installed:
            print(f"installed: {pth}")
        return 0
    return 2


def cmd_read(args: argparse.Namespace) -> int:
    from pathlib import Path

    from proef.labread import read_plate

    result = read_plate(args.path, max_response=args.max_response,
                        layout=args.layout, cycles=args.cycles,
                        normalize=args.normalize)
    print(result)
    if args.csv:
        print(f"csv: {result.to_csv(args.csv)}")
    if args.html:
        Path(args.html).write_text(
            "<!DOCTYPE html><meta charset='utf-8'><title>Proef read</title>"
            f"<h1>{result.source}</h1><pre>{result}</pre>")
        print(f"report: {args.html}")
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    import json as _json

    from proef.demo import EXPECTED, run_demo

    print("Proef demo, a scripted campaign on the REAL machinery. "
          "All numbers SIMULATED; the discipline is production.")
    rep = run_demo(db_path=args.db, html_path=args.html, echo=not args.quiet)
    print()
    for line in rep["narration"]:
        print("  * " + line)
    ok = rep["verdicts"] == EXPECTED
    print(f"\nverdicts: {rep['verdicts']} "
          f"({'the two moments landed' if ok else 'UNEXPECTED, demo drift?'})")
    print(f"provenance: {rep['records']} hash-chained records on "
          f"'{rep['branch']}' in {rep['db']} · chain verified: "
          f"{'OK' if rep['chain_ok'] else 'PROBLEMS'}")
    if args.html:
        print(f"diary: {args.html}")
    print("next: proef read <your-plate.csv>, the same verdict machinery runs "
          "on YOUR data (try tests/data/instruments/ exports)")
    if args.json:
        print(_json.dumps({k: v for k, v in rep.items() if k != "lines"},
                          indent=1, default=str))
    return 0 if ok and rep["chain_ok"] else 1


def cmd_why(args: argparse.Namespace) -> int:
    """Attribution panel: fit a policy on a labeled CSV (smiles,value cols),
    then per prediction: top driving n-grams / importance-weighted bits,
    the stated caveats, and the applicability-domain stamp."""
    import csv as _csv
    import json as _json
    from pathlib import Path as _P

    from proef import interpret

    rows = list(_csv.DictReader(_P(args.data).open(newline="",
                                                   encoding="utf-8-sig")))
    if not rows:
        print("empty training csv", file=sys.stderr)
        return 2
    lower = {c.lower().strip(): c for c in rows[0] if c}
    sc = next((lower[k] for k in ("smiles", "cml", "structure") if k in lower),
              None)
    vc = next((lower[k] for k in ("value", "y", "label", "activity",
                                  "pchembl", "ic50_um") if k in lower), None)
    if not sc or not vc:
        print(f"need smiles+value columns, have: {sorted(lower)}",
              file=sys.stderr)
        return 2
    data = []
    for r in rows:
        try:
            data.append((r[sc], float(r[vc])))
        except (TypeError, ValueError, KeyError):
            continue
    if args.policy == "char-ridge":
        from proef.benchmark import CharRidgePolicy
        pol = CharRidgePolicy()
    else:
        from proef.adapters.models.sklearn_policy import \
            MorganFingerprintRF
        pol = MorganFingerprintRF(seed=0)
    pol.fit(data)
    out = []
    for smi in args.smiles:
        exp = interpret.explain_prediction(pol, smi)
        try:
            exp["ad"] = pol.ad.check(smi)
        except AttributeError:
            pass
        out.append(exp)
        if args.json:
            continue
        print(f"\n{smi}")
        print(f"  {exp['policy']}: prediction={exp.get('prediction')} "
              f"[{exp['method']}]")
        ad = exp.get("ad")
        if ad:
            print("  applicability domain: " + (
                f"in-domain (nn Tanimoto {ad['nn_tanimoto']})"
                if not ad["extrapolation"] else
                f"EXTRAPOLATION (nn {ad['nn_tanimoto']} < {ad['ad_floor']}, "
                f"{ad['ad_basis']} basis), claim-grade use vetoed"))
        for key, sign in (("top_positive", "+"), ("top_negative", "−")):
            for g, w in exp.get(key, []):
                print(f"    {sign} {g}: {w:+.3f}")
        for b, w in exp.get("top_bits", []):
            print(f"    · bit {b}: importance {w:.4f} "
                  f"(active={exp.get('n_active_bits')} bits)")
        if exp.get("caveat"):
            print(f"  caveat: {exp['caveat']}")
    if args.json:
        print(_json.dumps(out, indent=1))
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    from proef.flywheel import Flywheel
    from proef.ingest import ingest_eln

    fw = Flywheel(args.flywheel_db)
    store = None
    if not args.no_chain:
        from proef.adapters.store.sqlite import SqliteProvenanceStore
        store = SqliteProvenanceStore(args.db)
    rep = ingest_eln(args.path, flywheel=fw, store=store,
                     problem_id=args.problem_id, dry_run=args.dry_run)
    print(f"ingest: {rep['rows']} rows read · {rep['ingested']} outcomes "
          f"imported · {len(rep['skipped'])} note(s)/skip(s) · "
          f"sha256 {rep['sha256'][:12]}")
    if rep["checksum_match"] is False:
        print("  !! EDITED AFTER EXPORT, .sha256 seal mismatch; values "
              "imported UNSEALED, verify against the ELN system of record")
    elif rep["checksum_match"] is True:
        print("  seal verified (.sha256 sidecar matches the CSV)")
    for sk in rep["skipped"]:
        print(f"  row {sk['row']}: {sk['reason']}")
    if rep["provenance_written"]:
        print(f"  provenance: {rep['provenance_written']} records on branch "
              f"external/{args.path.split('/')[-1].removesuffix('.csv')}")
    if args.dry_run:
        print("  (dry-run: nothing written)")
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
        except Exception as exc:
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


def cmd_sandboxd(args: argparse.Namespace) -> int:
    """In-sandbox tool worker (internal): reads a ToolInvocation request,
    executes inside this process, writes a ToolResult. See sandboxd.py."""
    from proef.sandboxd import main as _dmain
    return _dmain(sys.argv[2:])


def cmd_eval(args: argparse.Namespace) -> int:
    import time as _t
    from proef.evals.harness import TASKS, PASS_THRESHOLD

    suites = None
    if getattr(args, "all", False) or args.task:
        suites = None
    elif getattr(args, "suite", None):
        suites = {s.strip() for s in args.suite.split(",")}
    else:
        suites = {"epistemics"}
    results = []
    for task in TASKS:
        if args.task and args.task != task.task_id:
            continue
        if suites and task.suite not in suites:
            continue
        t0 = _t.time()
        try:
            r = task.run()
        except Exception as exc:
            from proef.evals.harness import TaskResult
            r = TaskResult(task.task_id, task.description, 0.0, False,
                           notes=f"ERROR: {exc}")
        r.metrics["duration_s"] = round(_t.time() - t0, 1)
        results.append(r)
        skipped = r.notes.startswith("SKIPPED")
        mark = "⏭ " if skipped else ("✅" if r.passed else "❌")
        print(f"{mark} {r.task_id:24s} "
              f"{', ' if skipped else f'score={r.score:.3f}'}  "
              f"({r.metrics.get('duration_s')}s)  {r.notes}")

    if not results:
        print("no tasks matched", file=sys.stderr)
        return 2
    scored = [r for r in results if not r.notes.startswith("SKIPPED")]
    overall = sum(r.score for r in scored) / len(scored) if scored else 0.0
    all_pass = all(r.passed for r in scored)
    print(f"\n{'PASS' if all_pass else 'FAIL'}, {len(results)} tasks, "
          f"mean score {overall:.3f} (pass bar {PASS_THRESHOLD})")

    if args.task or (getattr(args, "suite", None) and not args.all):
        # debug run (single task or custom suite): never clobber the
        # committed epistemics artifacts — report and exit
        return 0 if all_pass else 1
    import json as _json
    from pathlib import Path as _P
    out = _P("evals/leaderboard.md")
    out.parent.mkdir(exist_ok=True)
    by_suite: dict[str, list] = {}
    _suite_of = {t.task_id: t.suite for t in TASKS}
    for r in results:   # keyed by RESULT id, never positional zip —
        # a mismatched task id must land in "other", not vanish silently
        by_suite.setdefault(_suite_of.get(r.task_id, "other"), []).append(r)
    sections = ""
    for suite, rs in by_suite.items():
        rows = "\n".join(
            f"| {r.task_id} | {r.score:.3f} | "
            f"{'⏭' if r.notes.startswith('SKIPPED') else ('✅' if r.passed else '❌')} | "
            f"{r.metrics.get('duration_s', ', ')}s | {r.notes} |" for r in rs)
        sections += (f"\n### {suite}, mean "
                     f"{sum(x.score for x in rs) / len(rs):.3f}\n\n"
                     f"| task | score | pass | time | notes |\n"
                     f"|---|---|---|---|---|\n{rows}\n")
    out.write_text(
        f"# Proef eval leaderboard\n\n"
        f"Run {_t.strftime('%Y-%m-%d %H:%M')} · mean **{overall:.3f}** · "
        f"{'all pass' if all_pass else 'FAILING'}\n{sections}")
    _P("evals/results.json").write_text(_json.dumps(
        [{"task": r.task_id, "score": r.score, "passed": r.passed,
          "metrics": r.metrics, "notes": r.notes} for r in results], indent=1))
    return 0 if all_pass else 1


def cmd_anchor(args: argparse.Namespace) -> int:
    from proef.anchor import anchor as make_anchor, verify

    if args.verify:
        res = verify(args.db, args.root)
        ok = res["match"]
        print(f"current root: {res['current_root'][:16]}…  "
              f"anchored: {(res['anchored_root'] or ', ')[:16]}…  "
              f"records: {res['records']}  -> {'MATCH' if ok else 'MISMATCH'}")
        if res.get("content_tampered"):
            print("  ⚠ CONTENT TAMPERED: stored hashes do not match what the "
                  "payloads actually contain")
            for p in (res.get("problems") or [])[:5]:
                print(f"     {p['record_id']} [{p['branch']}]: {p['problem']}")
        return 0 if ok and not res.get("content_tampered") else 1
    entry = make_anchor(args.db, publish_cmd=args.publish_cmd)
    print(f"anchored {entry['records']} records -> root "
          f"{entry['merkle_root'][:16]}…")
    if "published" in entry:
        print("published" if entry["published"]
              else f"publish FAILED: {entry.get('publish_error', '')}")
    return 0


def cmd_fixtures(args: argparse.Namespace) -> int:
    from proef import fixtures
    study = args.study
    if args.command == "verify":
        ok, problems = fixtures.verify(study)
        for p in problems:
            print(p)
        print(f"{study}: {'all fixtures intact' if ok else 'DRIFT DETECTED'}")
        return 0 if ok else 1
    if args.command == "materialize":
        n = fixtures.materialize(study)
        print(f"restored {n} cache file(s)")
        return 0
    print("freeze is dev-only; use proef.fixtures.freeze(study, sources)",
          file=sys.stderr)
    return 2


def cmd_sweep(args: argparse.Namespace) -> int:
    from proef.adapters.lab.simulator import SimulatorLab
    from proef.adapters.store.sqlite import SqliteProvenanceStore
    from proef.core.hypothesis import ProblemStatement
    from proef.sweep import run_sweep
    cands = [c.strip() for c in args.candidates.split(",") if c.strip()]
    from pathlib import Path as _P
    _dbp = _P(args.db)
    _dbp.parent.mkdir(parents=True, exist_ok=True)
    problem = ProblemStatement(objective=args.objective)
    res = run_sweep(problem, cands, lambda: SimulatorLab(seed=args.seed),
                    SqliteProvenanceStore(args.db), fan=args.fan,
                    k_per_shard=args.k, threshold=args.gate,
                    unit=args.unit, metric=args.metric, seed=args.seed,
                    rounds=args.rounds, notify=print)
    import json as _json
    print(_json.dumps({"best": res["best"], "tally": res["tally"]}, indent=1))
    return 0


def cmd_taste(args: argparse.Namespace) -> int:
    from proef.taste import render_taste, taste_report
    print(render_taste(taste_report(args.db)))
    return 0


def cmd_reproduce(args: argparse.Namespace) -> int:
    from proef.reproduce import reproduce
    res = reproduce(args.branch, db_path=args.db)
    status = res["status"]
    icon = {"match": "✅", "differs": "⚠️", "not-reproducible": "⏭",
            "error": "❌"}.get(status, "•")
    print(f"{icon} {status}", end="")
    if status in ("match", "differs"):
        print(f", {res['matched']}/{res['recorded_verdicts']} verdicts "
              f"identical on the REPLAYED execution path")
        print(f"   {res.get('note', '')}")
        for d in res["diffs"]:
            print(f"   Δ {d['candidate']}: recorded={d['recorded']} "
                  f"replayed={d['replayed']}")
        print(f"   env: {res['environment'].get('lab')} "
              f"seed={res['environment'].get('lab_seed')} "
              f"conc={res['environment'].get('concentrations')}")
    else:
        print(f", {res.get('reason', '')}")
    return 0 if status == "match" else 1


def cmd_plan(args: argparse.Namespace) -> int:
    from proef.problem_tree import (ProblemTree, TreeLimits,
                                       decompose_with_agent, run_tree)

    limits = TreeLimits(max_children=args.max_children,
                        max_depth=args.max_depth, max_nodes=args.max_nodes)
    rounds = max(1, args.rounds)
    model = None
    if args.model == "anthropic":
        from proef.adapters.models.anthropic_provider import \
            AnthropicProvider
        model = AnthropicProvider()
        tree = decompose_with_agent(model, args.objective,
                                    context=args.context or "",
                                    limits=limits, say=print)
    else:
        tree = ProblemTree.create(args.objective, limits=limits,
                                  metric=None, gate=None, modality=args.modality)
    tree.run_budget = args.run_budget
    print(tree.render())
    print("run allocation:", tree.allocation())
    if not args.run:
        print("(dry plan, add --run to execute the leaves)")
        return 0
    from proef.adapters.lab.simulator import SimulatorLab
    from proef.adapters.store.sqlite import SqliteProvenanceStore
    cands = [{"sample_id": x.strip()} for x in args.candidates.split(",")
             if x.strip()]
    if not cands and model is None:
        print("--run needs --candidates (or --model, for agent-proposed "
              "hypotheses)")
        return 2
    import json as _j
    _labs = _j.loads(args.labs_json) if getattr(args, "labs_json", None)         else None
    summary = run_tree(tree, lambda: SimulatorLab(seed=args.seed),
                       SqliteProvenanceStore(args.db), candidates=cands,
                       model=model, autonomy=args.autonomy,
                       rounds=rounds, notify=print, labs=_labs)
    print("root status:", summary[tree.root.id])
    return 0


def cmd_materials_run(args: argparse.Namespace) -> int:
    from proef.materials import run_materials_sweep
    from proef.adapters.store.sqlite import SqliteProvenanceStore
    import json as _json
    forms = [float(x) for x in args.formulations.split(",") if x.strip()]
    rep = run_materials_sweep(
        args.objective, forms, gate=args.gate, unit=args.unit,
        metric=args.metric, param=args.param, direction=args.direction,
        store=SqliteProvenanceStore(args.db),
        notify=print)
    from proef import program as _prog
    _doc = _prog.load()
    if _doc.get("program"):
        try:
            _prog.attach_experiment(_doc["program"],
                                    f"materials-{rep['problem_id']}",
                                    rep["problem_id"], args.objective,
                                    status="verdict_recorded" if
                                    rep["verdict"] == "validated" else
                                    "failed")
        except Exception as exc:     # the report is still printed; say plainly that the program link was not recorded
            print(f"warning: could not attach this run to program {_doc['program']!r}: {exc}", file=sys.stderr)
    print(_json.dumps({"problem": rep["problem_id"],
                       "verdict": rep["verdict"],
                       "best": rep["best"]}, indent=1))
    return 0


def cmd_modalities(args: argparse.Namespace) -> int:
    from proef.modality import PACKS
    for name, pack in PACKS.items():
        print(f"{name}")
        print(f"  make:  {pack.production_action}")
        print(f"  test:  {', '.join(pack.test_assays)}")
        print(f"  gate:  {', '.join(pack.safety_rule_names)}")
        if pack.notes:
            print(f"  note:  {pack.notes}")
    return 0


def cmd_halt(args: argparse.Namespace) -> int:
    from proef.governance import HaltSwitch
    hs = HaltSwitch(path=args.path)
    if args.clear:
        print("halt cleared" if hs.clear() else "no halt was engaged")
        return 0
    if args.engage:
        entry = hs.engage(args.reason)
        print(f"HALT ENGAGED ({entry['id']}): {entry['reason']}")
        print("all submissions refused until `proef halt --clear` by an operator")
        return 0
    state = hs.engaged()
    print(f"HALTED: {state}" if state else "not halted")
    return 1 if state else 0


def cmd_sop(args: argparse.Namespace) -> int:
    from proef.governance import SopRegistry
    reg = SopRegistry()
    if args.command == "list":
        pend = reg.pending()
        for p in pend:
            print(f"pending {p['id']}: {p['objective'][:50]} "
                  f"(assay {p['assay']})")
        if not pend:
            print("no SOPs awaiting sign-off")
        return 0
    if args.command == "approve":
        ok = reg.approve(args.sop_id, by=args.by)
        print(f"approved {args.sop_id}, recurring runs of this procedure "
              "are now authorized" if ok else f"unknown SOP {args.sop_id}")
        return 0 if ok else 1
    return 2


def cmd_templates(args: argparse.Namespace) -> int:
    from proef.templates import list_templates, load_template

    if args.name:
        doc = load_template(args.name)
        print(json.dumps(doc, indent=2) if False else json.dumps(doc, indent=2))
        return 0
    for t in list_templates():
        print(f"{t['name']:26} {t['description']}")
    return 0


def cmd_connect(args: argparse.Namespace) -> int:
    from proef.connect import format_scan, probe_robot, scan_share

    if args.command == "scan":
        print(format_scan(scan_share(args.path)))
        return 0
    if args.command == "describe":
        from proef.core.device_card import save_operator_tags, to_agent_text, \
            builtin_card, load_card
        print(f"Interview: what should an agent know to operate "
              f"'{args.device}' safely? Enter notes one per line; "
              f"empty line finishes.")
        notes = []
        prompts = [
            "What does it measure / adjust?",
            "Any physical quirks not in the manual?",
            "Safety limits an agent must respect?",
            "Anything else (free notes)?",
        ]
        for p in prompts:
            line = input(f"  {p} > ").strip()
            if line:
                notes.append(line)
        base = builtin_card(args.device, args.device, {}) if args.builtin else None
        card = save_operator_tags(args.device, notes, base=base)
        card = load_card(args.device, base=card) or card
        print("\nReference file:\n")
        print(to_agent_text(card))
        return 0
    if args.command == "card":
        from proef.core.device_card import load_card, to_agent_text, \
            builtin_card
        base = builtin_card(args.device, args.device, {}) if args.builtin else None
        card = load_card(args.device, base=base)
        if not card:
            print(f"no card for '{args.device}', run "
                  f"`proef connect describe {args.device}` first")
            return 1
        print(to_agent_text(card))
        return 0
    if args.command == "robot":
        info = probe_robot(args.ip)
        if info.get("reachable"):
            print(f"robot found: {info['name']} (API {info['api_version']})")
            print(f"  setup: {info['usage']}")
        else:
            print(f"no robot at {info['base_url']}: {info.get('error')}")
        return 0 if info.get("reachable") else 1
    return 2


def cmd_diary(args: argparse.Namespace) -> int:
    from proef.adapters.store.sqlite import SqliteProvenanceStore
    from proef.diary import write_diary

    store = SqliteProvenanceStore(args.db)
    records = store.branch_records(args.branch)
    if not records:
        print(f"no records for branch '{args.branch}' in {args.db}")
        return 1
    path = write_diary(records, args.branch, args.html)
    print(f"diary: {path}")
    return 0


def _register_core(sub):
    """Campaign group + the read/ingest/connect family. Returns the
    `proef campaign` subparsers so later groups can attach to it."""
    camp = sub.add_parser(
        "campaign", help="start or inspect a campaign (auto, plan, sweep, "
                         "run, materials, select, reproduce)")
    csub = camp.add_subparsers(dest="campaign_cmd", required=True)

    run = csub.add_parser("run", help="run a workflow YAML")
    run.add_argument("workflow")
    run.set_defaults(func=cmd_run)


    prove = sub.add_parser("prove", help="print provenance chain for a branch")
    prove.add_argument("branch")
    prove.add_argument("--db", default="proef.db")
    prove.add_argument("--html", metavar="PATH",
                       help="also write a self-contained HTML report")
    prove.add_argument("--eln", help="export branch as ELN CSV (+ .json sidecar)")
    prove.set_defaults(func=cmd_prove)

    aud = sub.add_parser("audit", help="check a campaign branch against the checkpoint rules")
    aud.add_argument("branch")
    aud.add_argument("--db", default="proef.db")
    aud.set_defaults(func=cmd_audit)

    sbxd = sub.add_parser("sandboxd",
                          help=argparse.SUPPRESS)  # internal worker
    sbxd.set_defaults(func=cmd_sandboxd)

    demo = sub.add_parser("demo",
                          help="guided first run: watch the system ABSTAIN on "
                               "a borderline result and REFUTE its own fake "
                               "hit (simulated numbers, real machinery)")
    demo.add_argument("--db", default=None,
                      help="where to write the demo chain (default "
                           ".data/demo.db, overwritten)")
    demo.add_argument("--html", default=None,
                      help="also render the campaign diary as HTML")
    demo.add_argument("--quiet", action="store_true",
                      help="suppress the live campaign log")
    demo.add_argument("--json", action="store_true")
    demo.set_defaults(func=cmd_demo)

    why = sub.add_parser(
        "why", help="attribution panel: per-prediction drivers (n-grams / "
                    "importance-weighted bits) with caveats + applicability "
                    "domain, from a labeled CSV")
    why.add_argument("policy", choices=["char-ridge", "morgan-rf"])
    why.add_argument("data", help="training CSV with smiles + value columns")
    why.add_argument("smiles", nargs="+")
    why.add_argument("--json", action="store_true")
    why.set_defaults(func=cmd_why)

    ing = sub.add_parser("ingest",
                         help="import institutional memory: an ELN CSV "
                              "(inverse of prove --eln) into the flywheel "
                              "and provenance chain")
    ing.add_argument("path")
    ing.add_argument("--problem-id", default=None)
    ing.add_argument("--db", default="proef.db", help="provenance store")
    ing.add_argument("--flywheel-db", default=".data/flywheel.db")
    ing.add_argument("--no-chain", action="store_true",
                     help="feed only the flywheel, write no provenance")
    ing.add_argument("--dry-run", action="store_true")
    ing.set_defaults(func=cmd_ingest)

    mcp = sub.add_parser("mcp", help="serve Proef tools over MCP (stdio)")
    mcp.set_defaults(func=cmd_mcp)

    new_adapter = sub.add_parser("new-adapter", help="scaffold a tested adapter")
    new_adapter.add_argument("kind", choices=["lab", "tool"])
    new_adapter.add_argument("name")
    new_adapter.add_argument("--dir", default="adapters-contrib")
    new_adapter.add_argument("--cap", default=None)
    new_adapter.set_defaults(func=cmd_new_adapter)

    read = sub.add_parser("read", help="auto-read an instrument/lab result file")
    read.add_argument("path")
    read.add_argument("--max-response", type=float, default=None,
                      help="known maximal assay response (enables IC50 vs fixed max)")
    read.add_argument("--layout", default=None,
                      help="plate-layout CSV (well -> sample/conc) to join onto "
                           "grid/kinetic exports that carry no compound identity")
    read.add_argument("--cycles", default="last", choices=["last", "first", "mean"],
                      help="kinetic reduction per well (default: last = endpoint)")
    read.add_argument("--normalize", default=None, choices=["pct_inhibition"],
                      help="rescale non-control wells to %% inhibition against the "
                           "plate's own blank + full-inhibition controls")
    read.add_argument("--html", default=None, help="write an HTML summary")
    read.add_argument("--csv", default=None, help="export standardized records to CSV")
    read.set_defaults(func=cmd_read)

    conn = sub.add_parser("connect", help="find your instruments: scan a share or probe a robot")
    conns = conn.add_subparsers(dest="command", required=True)
    cscan = conns.add_parser("scan", help="detect instruments writing files into a folder")
    cscan.add_argument("path")
    crob = conns.add_parser("robot", help="probe an Opentrons robot (IP or URL)")
    crob.add_argument("ip")
    cdesc = conns.add_parser("describe",
                             help="interview the operator; produce an agent reference file for a device")
    cdesc.add_argument("device")
    cdesc.add_argument("--builtin", action="store_true",
                       help="seed with the built-in capability card")
    ccard = conns.add_parser("card", help="print the agent reference file for a device")
    ccard.add_argument("device")
    ccard.add_argument("--builtin", action="store_true")
    conn.set_defaults(func=cmd_connect)

    diary = sub.add_parser("diary", help="render provenance as a lab-notebook narrative")
    diary.add_argument("branch")
    diary.add_argument("--db", default="proef.db")
    diary.add_argument("--html", default="diary.html")
    diary.set_defaults(func=cmd_diary)
    return csub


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


def _register_governance(sub, csub) -> None:
    """fixtures, anchor, halt, sop, campaign plan/materials."""
    fx = sub.add_parser("fixtures", help="case-study data fixtures: verify / materialize")
    fxsub = fx.add_subparsers(dest="command", required=True)
    for name in ("verify", "materialize"):
        sp = fxsub.add_parser(name)
        sp.add_argument("study")
    fx.set_defaults(func=cmd_fixtures)
    anc = sub.add_parser("anchor", help="Merkle-root the provenance store; "
                         "publish the root for external tamper-evidence")
    anc.add_argument("--db", default="proef.db")
    anc.add_argument("--verify", action="store_true",
                     help="recompute and compare against the latest anchor")
    anc.add_argument("--root", help="explicit root to verify against")
    anc.add_argument("--publish-cmd",
                     help="command (split like a shell line, run WITHOUT a shell, "
                          "no pipes/&&) receiving the anchor JSON on stdin, "
                          "e.g. 'gh gist create -'. Wrap pipelines in a "
                          "script. An anchor that is never published to "
                          "somewhere you do not control gives no protection "
                          "against someone who can edit the DB file.")
    anc.set_defaults(func=cmd_anchor)
    ht = sub.add_parser("halt", help="operator stop-condition outside the "
                        "agent's reach: engage/status/clear")
    ht.add_argument("--engage", action="store_true")
    ht.add_argument("--clear", action="store_true")
    ht.add_argument("--reason", default="operator halt")
    ht.add_argument("--path", default=None,
                    help="halt file path (default .data/HALT)")
    ht.set_defaults(func=cmd_halt)
    so = sub.add_parser("sop", help="sign off agent-proposed recurring "
                        "procedures (SOPs) before they run unattended")
    sosub = so.add_subparsers(dest="command", required=True)
    sosub.add_parser("list")
    ap = sosub.add_parser("approve")
    ap.add_argument("sop_id")
    ap.add_argument("--by", default="operator")
    so.set_defaults(func=cmd_sop)
    pl = csub.add_parser("plan", help="decompose a compound objective into a "
                        "guarded problem tree (dry plan, or --run the leaves)")
    pl.add_argument("--objective", required=True)
    pl.add_argument("--context", default="")
    pl.add_argument("--model", choices=("anthropic", "none"), default="none",
                    help="anthropic = LLM-assisted decomposition (env-configured)")
    pl.add_argument("--max-children", type=int, default=4)
    pl.add_argument("--max-depth", type=int, default=2)
    pl.add_argument("--max-nodes", type=int, default=12)
    pl.add_argument("--labs-json", default=None,
                    help='operator-declared instrument pool (S-T5): JSON '
                         'array of {"instrument": "<catalog-id>"} entries')
    matp = csub.add_parser("materials",
                          help="run a materials formulation sweep against "
                               "the program gate (material modality)")
    matp.add_argument("--objective", required=True)
    matp.add_argument("--formulations", required=True,
                      help="comma-separated parameter values, e.g. 2,4,6,8,10")
    matp.add_argument("--gate", type=float, required=True)
    matp.add_argument("--unit", default="MPa")
    matp.add_argument("--metric", default="tensile_strength_mpa")
    matp.add_argument("--param", default="crosslinker_pct")
    matp.add_argument("--direction", choices=["min", "max"], default="max")
    matp.add_argument("--db", default="proef.db")
    matp.set_defaults(func=cmd_materials_run)
    pl.add_argument("--modality", default="",
                    help="optional: small molecule, biologic, cell therapy, "
                         "mRNA, agrochemical, material, words the Make "
                         "step and selects the pack")
    pl.add_argument("--rounds", type=int, default=0,
                    help="DMTA rounds per leaf (0 = auto: hypotheses / k)")
    pl.add_argument("--run-budget", type=int, default=20,
                    help="total lab runs the whole tree may spend")
    pl.add_argument("--run", action="store_true")
    pl.add_argument("--candidates", default="", help="comma list for leaf hypotheses")
    pl.add_argument("--seed", type=int, default=7)
    pl.add_argument("--db", default="proef.db")
    pl.add_argument("--autonomy", choices=("act", "gate", "observe"), default="act")
    pl.set_defaults(func=cmd_plan)


def _register_tools(sub, csub) -> None:
    """modalities, campaign reproduce, eval, templates, skills, campaign
    sweep, taste."""
    modp = sub.add_parser("modalities",
                          help="registered DMTA modality packs, how "
                               "Design/Make/Test/Analyze specialize")
    modp.set_defaults(func=cmd_modalities)
    rep = csub.add_parser("reproduce",
                         help="replay a recorded experiment; diff verdicts")
    rep.add_argument("branch")
    rep.add_argument("--db", default="proef.db")
    rep.set_defaults(func=cmd_reproduce)
    ev = sub.add_parser("eval", help="run the eval suite (tasks, scores, leaderboard)")
    ev.add_argument("--task", help="run a single task by id")
    ev.add_argument("--suite", help="comma list: epistemics,models,reproductions "
                                    "(default: epistemics)")
    ev.add_argument("--all", action="store_true", help="every suite")
    ev.set_defaults(func=cmd_eval)
    templates = sub.add_parser("templates", help="list campaign templates")
    templates.add_argument("name", nargs="?", default=None)
    templates.set_defaults(func=cmd_templates)

    sk = sub.add_parser("skills", help="discover/install scientific agent skills")
    sksub = sk.add_subparsers(dest="command", required=True)
    sksub.add_parser("list", help="list discovered skills")
    role = sksub.add_parser("role", help="skills recommended for an agent role")
    role.add_argument("role", choices=["design-agent", "target-agent",
                                       "assay-planning-agent", "analysis-agent",
                                       "trial-agent"])
    role.add_argument("--install", action="store_true",
                      help="auto-install missing recommended skills")
    inst = sksub.add_parser("install", help="install skills from scientific-agent-skills")
    inst.add_argument("names", nargs="+")
    inst.add_argument("--dest", default=".agents/skills")
    sk.set_defaults(func=cmd_skills)

    sw = csub.add_parser("sweep", help="fan one problem across candidate "
                        "shards (parallel campaign harness) and roll up")
    sw.add_argument("--objective", required=True)
    sw.add_argument("--candidates", required=True,
                    help="comma-separated candidate ids")
    sw.add_argument("--gate", type=float, default=20.0)
    sw.add_argument("--metric", default="potency")
    sw.add_argument("--unit", default="uM")
    sw.add_argument("--fan", type=int, default=3, help="number of shards")
    sw.add_argument("--k", type=int, default=2, help="hypotheses per shard round")
    sw.add_argument("--rounds", type=int, default=1)
    sw.add_argument("--seed", type=int, default=0)
    sw.add_argument("--db", default="proef.db")
    sw.set_defaults(func=cmd_sweep)

    ta = sub.add_parser("taste", help="what distinguishes accepted "
                        "hypotheses? accept-rate deltas + advisory "
                        "prompt amendments (tighten-only)")
    ta.add_argument("--db", default="proef.db")
    ta.set_defaults(func=cmd_taste)


def main(argv: list[str] | None = None) -> int:
    from proef.paths import migrate_legacy_workspace
    migrate_legacy_workspace()
    parser = argparse.ArgumentParser(prog="proef", description="Proef CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)
    csub = _register_core(sub)
    _register_flow(sub, csub)
    _register_governance(sub, csub)
    _register_tools(sub, csub)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:  # noqa: BLE001
        print(f"proef: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
