"""The frozen TDC ADMET tier: integrity first, then the ladder."""
import hashlib
import json
from pathlib import Path

import pytest

FROZEN = Path("src/proef/adapters/data/frozen/admet")


@pytest.mark.usefixtures("repo_cwd")
def test_manifest_checksums_hold():
    man = json.loads((FROZEN / "MANIFEST.json").read_text())
    assert len(man["entries"]) == 6
    for e in man["entries"]:
        b = (FROZEN / e["path"]).read_bytes()
        assert hashlib.sha256(b).hexdigest() == e["sha256"], e["path"]
        assert len(b) == e["bytes"]
    assert "10.5281/zenodo.10372419" in man["provenance"]
    assert set(man["citations"]) == {"caco2_wang", "hia_hou", "bbb_martins"}


def _git_attr(attr: str, paths: list[str]) -> dict[str, str]:
    """What git itself says an attribute is for each path (`git check-attr`), or skip when git cannot say."""
    import subprocess
    try:
        out = subprocess.run(["git", "check-attr", attr, "--", *paths], capture_output=True, text=True,
                             check=True).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"git check-attr unavailable: {exc}")
    return {path: value for path, _, value in (line.rpartition(": " + attr + ": ") for line in out.splitlines())}


@pytest.mark.usefixtures("repo_cwd")
def test_frozen_files_keep_their_bytes_on_every_platform():
    """`core.autocrlf=true` (Windows) must not rewrite the checksummed frozen files, or their SHA-256 would not hold.
    `.gitattributes` turns off text conversion for them; this fails if that rule is ever removed or narrowed."""
    man = json.loads((FROZEN / "MANIFEST.json").read_text())
    paths = [(FROZEN / e["path"]).as_posix() for e in man["entries"]]
    states = _git_attr("text", paths)
    for path in paths:
        assert states.get(path) == "unset", f"{path} may be EOL-converted on checkout: text={states.get(path)}"


@pytest.mark.usefixtures("repo_cwd")
def test_shell_scripts_are_checked_out_with_lf():
    """A CRLF shell script fails under bash, so `.gitattributes` pins `*.sh` to LF."""
    import subprocess
    try:
        scripts = subprocess.run(["git", "ls-files", "--", "*.sh"], capture_output=True, text=True,
                                 check=True).stdout.split()
    except (OSError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"git ls-files unavailable: {exc}")
    assert scripts, "expected at least one tracked shell script"
    eols = _git_attr("eol", scripts)
    for path in scripts:
        assert eols.get(path) == "lf", f"{path} is not pinned to LF: eol={eols.get(path)}"


def test_loaders_yield_splits_and_types():
    from proef.adapters.data.admet import ADMETSplitDataset
    tr = list(ADMETSplitDataset("caco2_wang").train())
    te = list(ADMETSplitDataset("caco2_wang").test())
    assert (len(tr), len(te)) == (728, 182)         # TDC 80/20 scaffold folds
    assert ADMETSplitDataset("hia_hou").task == "classification"
    ys = [y for _, y in te]
    assert min(ys) < 0  # log-permeability regression scale
    binary = {y for _, y in ADMETSplitDataset("bbb_martins").test()}
    assert binary <= {0.0, 1.0}
    assert len(list(ADMETSplitDataset("hia_hou").test())) == 117


def test_ladder_clears_bars_on_canonical_folds():
    from proef.evals.harness import run_split_pinned_task
    r = run_split_pinned_task("bbb_martins", min_score=0.65)
    assert r.passed and r.metrics["splits"] == "TDC canonical scaffold (20% test)"
    assert r.metrics["best_policy"] == "char3gram-ridge"
