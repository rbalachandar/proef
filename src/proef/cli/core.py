"""The everyday commands: run a workflow, prove and audit a branch, read and watch instrument data, the demo."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    pass

from proef.cli._common import _load_adapter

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


def cmd_mcp(args: argparse.Namespace) -> int:
    from proef.mcp_server import serve

    serve()
    return 0


def cmd_new_adapter(args: argparse.Namespace) -> int:
    from proef.scaffold import main as scaffold_main

    return scaffold_main([args.kind, args.name, "--dir", args.dir]
                         + (["--cap", args.cap] if args.cap else []))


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
              f"hash={(r.record_hash or '')[:12]}… prev={'genesis' if not r.prev_record_hash else r.prev_record_hash[:12] + '…'} "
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


def cmd_read(args: argparse.Namespace) -> int:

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
        if rejection or run_id is None:
            print(f"[proef] safety rejected: {rejection}")
            return 1
        result = gateway.results(envelope, run_id)
        print(f"[proef] run {run_id}: {result.measurements[0].value} {result.measurements[0].unit}")
    print(f"[proef] provenance: proef prove {branch}")
    return 0


def cmd_sandboxd(args: argparse.Namespace) -> int:
    """In-sandbox tool worker (internal): reads a ToolInvocation request,
    executes inside this process, writes a ToolResult. See sandboxd.py."""
    from proef.sandboxd import main as _dmain
    return _dmain(sys.argv[2:])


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
            exp["ad"] = pol.ad.check(smi) if pol.ad is not None else None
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
