"""`proef` CLI, boring on purpose (P1).

    proef campaign run workflow.yml    # execute a workflow against configured adapters
    proef demo                # guided first run on the virtual lab
    proef prove <branch_id>   # print the hash-chained provenance for a branch

One module per command group (`core`, `flow`, `governance`, `tools`), each with its commands and its argparse
registration; this file only assembles them.
"""
from __future__ import annotations

import argparse
import sys

from proef.cli.core import _register_core
from proef.cli.flow import _register_flow
from proef.cli.governance import _register_governance
from proef.cli.tools import _register_tools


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
