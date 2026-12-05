"""Governance and planning: the halt switch, SOPs, anchoring the ledger, problem trees, fixtures."""
from __future__ import annotations

import argparse
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    pass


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
        except Exception as exc:  # noqa: BLE001 (CLI boundary: the reason is printed)  # the report is still printed; say plainly that the program link was not recorded
            print(f"warning: could not attach this run to program {_doc['program']!r}: {exc}", file=sys.stderr)
    print(_json.dumps({"problem": rep["problem_id"],
                       "verdict": rep["verdict"],
                       "best": rep["best"]}, indent=1))
    return 0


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
