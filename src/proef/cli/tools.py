"""Tools around the engine: the eval suite, reproduce from a ledger, skills, templates, sweeps."""
from __future__ import annotations

import argparse
import json
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    pass


def cmd_eval(args: argparse.Namespace) -> int:
    import time as _t

    from proef.evals import tasks as _tasks  # noqa: F401  (importing it REGISTERS the suite: without it TASKS is empty)
    from proef.evals.harness import PASS_THRESHOLD, TASKS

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
        except Exception as exc:  # noqa: BLE001 (one failing eval task is scored zero, the suite goes on)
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


def cmd_templates(args: argparse.Namespace) -> int:
    from proef.templates import list_templates, load_template

    if args.name:
        doc = load_template(args.name)
        print(json.dumps(doc, indent=2) if False else json.dumps(doc, indent=2))
        return 0
    for t in list_templates():
        print(f"{t['name']:26} {t['description']}")
    return 0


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
