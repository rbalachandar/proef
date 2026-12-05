"""Guided wizard sessions (P2.3): the 6-step flow as a stateless API.

State lives in the wizard_sessions table (one JSON doc per session);
each step is one endpoint call. Provenance is recorded on the
experiment's wizard branch via wizard_chain.record_wizard_event.
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from proef.paths import DATA_DIR
from proef.wizard_store import WizardStore

log = logging.getLogger(__name__)

UPLOAD_DIR = DATA_DIR / "wizard-uploads"


def ensure_tables() -> None:
    """Kept for callers: the tables are created when the store is first opened."""
    WizardStore()


def _ws() -> WizardStore:
    return WizardStore()


def create_session(question: str, target: str, claim: str,
                   program: str | None = None) -> dict:
    """Step 1: define the problem; creates the registry experiment too.
    When launched from a program (guided), the experiment is linked to
    it relationally so it nests in the workspace like any campaign."""
    from proef.experiment import ClaimType
    if claim not in {c.value for c in ClaimType}:
        claim = ClaimType.causal_modification.value
    ensure_tables()
    ws = _ws()
    eid = ws.create(question, claim, target)
    _pdoc: dict = {}
    if program:
        from proef import program as program_cfg
        try:
            _pdoc = ws.get_program(program_cfg._slug(program)) or {}
            ws.set_campaign_spec(
                eid, objective=question,
                program_slug=program_cfg._slug(program),
                k=int(_pdoc.get("k", 2)), rounds=int(_pdoc.get("rounds", 2)),
                autonomy="act", hypothesis_source="config",
                n_candidates=0, modality=_pdoc.get("modality") or None)
            program_cfg.link_leaf(program, eid, campaign_root=None,
                                  question=question, status="designing")
        except Exception:
            # an experiment that claims a program but is not linked to it would be invisible there: do not keep it
            log.exception("experiment %s was not created: it could not be linked to program %s", eid, program)
            ws.delete_experiment(eid)
            raise
    fence: list[dict] = []
    if program:
        try:
            from proef.labselect import fence_info
            fence = fence_info(_pdoc.get("labs"))
        except Exception:
            log.warning("could not read the lab fence of program %s; none is declared", program, exc_info=True)
            fence = []
    sid = f"wsn-{uuid.uuid4().hex[:8]}"
    doc = {"question": question, "target": target, "claim": claim,
           "eid": eid, "controls": [], "selected": [], "fence": fence}
    try:
        from proef.wizard_chain import record_wizard_event
        from proef.core.contracts import EventType
        if fence:
            record_wizard_event(eid, EventType.gate_decision, {
                "kind": "lab_fence_declared",
                "instruments": [f["name"] for f in fence],
                "note": "guided experiment: the scientist operates the "
                        "declared instrument(s) and uploads the export; "
                        "Proef governs the analysis and verdict"})
    except Exception:
        log.warning("the lab-fence declaration for %s could not be recorded", eid, exc_info=True)
    ws.create_wizard_session(sid, eid, 2, doc)
    ws.set_status(eid, "designing")
    return {"sid": sid, "eid": eid, "step": 2}


def _load(sid: str) -> tuple[dict, dict]:
    doc, step = _ws().get_wizard_session(sid)
    return doc, {"step": step}


def _save(sid: str, eid: str, step: int, doc: dict) -> None:
    _ws().save_wizard_session(sid, eid, step, doc)


def design(sid: str, site: str | None, half_life: int, edited_frac: bool,
           mimetic: bool, controls: list[str], mechanism: str = "",
           refutation: str = "", citation: str = "") -> dict:
    """Step 2: build the ExperimentDefinition, run the readiness review,
    verify the citation, record experiment_defined provenance."""
    from proef.experiment import (BiologicalSystem, DeliveryConditions,
                                          ExperimentDefinition,
                                          Intervention, ReadoutSpec)
    from proef.readiness import review_experiment
    doc, _ = _load(sid)
    eid = doc["eid"]
    claim = doc.get("claim") or "causal_modification"
    exp = ExperimentDefinition(
        scientific_question=doc.get("question", "user experiment"),
        claim_type=claim,
        intervention=Intervention(kind="user_defined",
                                  target=doc.get("target", "user-target"),
                                  site=site or None),
        system=BiologicalSystem(cell_line="user",
                                target_half_life_min=half_life),
        delivery=DeliveryConditions(method="user",
                                    per_cell_loading_measured=True),
        readout=ReadoutSpec(assay="user",
                            measures_edited_fraction=edited_frac,
                            distinguishes_modified_from_mimetic=mimetic),
        controls=controls)
    fence_caps = None
    if doc.get("fence"):
        try:
            from proef.labselect import fence_declared_caps
            fence_caps = fence_declared_caps(doc.get("fence"))
        except Exception:  # noqa: BLE001 (an unreadable fence declares no capabilities)
            fence_caps = None
    review = review_experiment(exp, available_caps=fence_caps)
    extras: dict[str, Any] = {"mechanism": mechanism,
                              "refutation_condition": refutation,
                              "citation": citation}
    if citation:
        from proef import citations
        res = citations.verify(citation)
        extras["citation_status"] = res["status"]
        extras["citation_detail"] = res["detail"]
    doc.update({"site": site, "half_life": half_life,
                "edited_frac": edited_frac, "mimetic": mimetic,
                "controls": controls, "exp_def": exp.model_dump(mode="json"),
                "readiness": {"verdict": review.verdict.value,
                              "findings": [f.model_dump(mode="json")
                                           for f in review.findings]},
                **extras})
    _save(sid, eid, 3, doc)
    from proef.wizard_chain import record_wizard_event
    from proef.core.contracts import EventType
    record_wizard_event(eid, EventType.experiment_defined, {
        "statement": exp.scientific_question,
        "claim_type": exp.claim_type.value,
        "target": exp.intervention.target,
        "controls": exp.controls,
        **extras})
    return {"step": 3, "readiness": doc["readiness"]}


def execute(sid: str) -> dict:
    """Step 3 -> 4: readiness passed; mark executing."""
    doc, _ = _load(sid)
    if doc.get("readiness", {}).get("verdict") == "blocked":
        raise ValueError("readiness blocked — redesign first")
    _save(sid, doc["eid"], 4, doc)
    _ws().set_status(doc["eid"], "executing")
    return {"step": 4}


def upload(sid: str, filename: str, content: bytes) -> dict:
    """Step 5: store the instrument export and read it."""
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    doc, _ = _load(sid)
    path = UPLOAD_DIR / f"{sid}-{filename}"
    path.write_bytes(content)
    from proef.labread import read_plate
    r = read_plate(path)
    fence = doc.get("fence") or []
    if fence:
        ident = getattr(r, "instrument", None) or {}
        identity = " ".join(str(v) for v in ident.values()).strip()
        if not identity:
            raise ValueError(
                "fenced program: this export carries no device identity "
                "(reader/serial metadata) — uploads must come from an "
                "identified instrument")
        declared = [str(p).lower() for f in fence
                    for p in (f.get("match") or [])]
        if declared and not any(p in identity.lower() for p in declared):
            raise ValueError(
                f"fenced program: device '{identity[:60]}' does not match "
                f"the program's declared instruments {declared}")
    doc["plate"] = {"path": str(path), "format": r.format,
                    "n_wells": len(r.records), "z_prime": r.z_prime,
                    "samples": list(r.analysis["compounds"]),
                    "compounds": {c: {"ic50_um": dd.get("ic50_um"),
                                      "ic50_ci": dd.get("ic50_ci"),
                                      "n_points": dd.get("n_points"),
                                      "fit_quality": dd.get("fit_quality", "")}
                                  for c, dd in
                                  r.analysis["compounds"].items()}}
    _save(sid, doc["eid"], 6, doc)
    from proef.core.contracts import EventType
    from proef.wizard_chain import record_wizard_event
    record_wizard_event(doc["eid"], EventType.evaluation, {
        "artifact": "uploaded instrument export", "format": r.format,
        "instrument": getattr(r, "instrument", None) or {},
        "n_wells": len(r.records), "z_prime": r.z_prime,
        "fits": {c: dd.get("ic50_um")
                 for c, dd in r.analysis["compounds"].items()}})
    return {"step": 6, "plate": {k: v for k, v in doc["plate"].items()
                                 if k != "path"}}


def analyze(sid: str, selected: list[str]) -> dict:
    """Step 6: record the hit selection as the session verdict."""
    doc, _ = _load(sid)
    doc["selected"] = selected
    _save(sid, doc["eid"], 6, doc)
    _ws().set_status(doc["eid"], "completed")
    from proef.core.contracts import EventType
    from proef.wizard_chain import record_wizard_event
    record_wizard_event(doc["eid"], EventType.gate_decision, {
        "kind": "wizard_verdict", "hits": selected,
        "plate": doc.get("plate", {}).get("samples")})
    return {"step": 6, "selected": selected, "done": True}


def get_session(sid: str) -> dict:
    doc, meta = _load(sid)
    safe = {k: v for k, v in doc.items() if k != "plate"}
    safe["plate"] = {k: v for k, v in (doc.get("plate") or {}).items()
                     if k != "path"}
    return {"sid": sid, "eid": doc["eid"], "step": meta["step"], **safe}
