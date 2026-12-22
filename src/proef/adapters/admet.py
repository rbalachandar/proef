"""ADMET prediction panel — rule-based + extensible.

Two tiers:
  1. Rule-based filters that work without any external dependency
     (Lipinski RO5, Veber, PAINS alert list as SMARTS-free heuristics)
  2. RDKit-computed descriptors when rdkit is installed (optional dep)

The panel returns structured ADMET predictions that feed into the readiness
review and the TPP evaluation. Model-based predictors (QSAR, ML) implement the
same `ADMETPredictor` protocol and are registered alongside.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ADMETResult:
    smiles: str
    mw_da: float | None = None
    logp: float | None = None
    tpsa: float | None = None
    hbd: int | None = None
    hba: int | None = None
    rotatable_bonds: int | None = None
    lipinski_violations: int = 0
    veber_violations: int = 0
    pains_alerts: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)

    @property
    def passes_lipinski(self) -> bool:
        return self.lipinski_violations <= 1

    @property
    def passes_veber(self) -> bool:
        return (self.rotatable_bonds is not None and self.rotatable_bonds <= 10 and
                self.tpsa is not None and self.tpsa <= 140)

    @property
    def has_pains(self) -> bool:
        return bool(self.pains_alerts)

    def summary(self) -> dict[str, Any]:
        return {
            "smiles": self.smiles,
            "mw_da": self.mw_da,
            "logp": self.logp,
            "tpsa": self.tpsa,
            "hbd": self.hbd, "hba": self.hba,
            "rotatable_bonds": self.rotatable_bonds,
            "lipinski_violations": self.lipinski_violations,
            "lipinski_pass": self.passes_lipinski,
            "veber_pass": self.passes_veber,
            "pains_alerts": self.pains_alerts,
            "flags": self.flags,
        }


class ADMETPredictor(Protocol):
    """Protocol for any ADMET prediction backend."""

    def predict(self, smiles: str) -> ADMETResult: ...


# ------------------------------------------------ rule-based (no RDKit)

# Known PAINS-like substructure patterns (SMARTS-free string heuristics).
_PAINS_PATTERNS: list[tuple[str, str]] = [
    ("rhodanine", r"O=C1SCC(=S)S1"),
    ("cyanoacrylate", r"C=C\(C#N\)C(=O)"),
    ("hydroxyphenylhydrazide", r"Nc1ccc(O)cc1C(=O)"),
    ("catechol_methyl_sulfate", r"OS\(=O\)\(=O\)OC"),
]

_SIMPLE_MW_FACTORS = {
    "C": 12.01, "N": 14.01, "O": 16.00, "S": 32.06,
    "F": 19.00, "Cl": 35.45, "Br": 79.90, "I": 126.90,
    "P": 30.97, "B": 10.81, "H": 1.01,
    "Na": 22.99, "K": 39.10, "Mg": 24.31, "Ca": 40.08,
    "Fe": 55.85, "Zn": 65.38, "Si": 28.09, "Se": 78.97,
}

# Standard lowest-normal valence for SMILES organic-subset atoms.
_ORGANIC_VALENCE = {
    "B": 3, "C": 4, "N": 3, "O": 2, "P": 3, "S": 2,
    "F": 1, "Cl": 1, "Br": 1, "I": 1,
}

_BRACKET_ATOM_RE = re.compile(r"\[(\d*)([A-Z][a-z]?|[cnospb])([^\[\]]*)\]")
_BRACKET_H_RE = re.compile(r"H(\d*)")
_BOND_ORDERS = {"-": 1.0, "=": 2.0, "#": 3.0, "$": 4.0, ":": 1.5, "/": 1.0, "\\": 1.0}


def _estimate_mw(smiles: str) -> float | None:
    """Estimate molecular weight from SMILES atom tokens and valence-based implicit H.

    Returns ``None`` if the SMILES contains an element outside ``_SIMPLE_MW_FACTORS``
    or no recognized atoms.
    """
    atoms: list[tuple[str, bool, bool]] = []  # (symbol, is_aromatic, is_bracket)
    bond_sums: list[float] = []
    explicit_h = 0
    branch_stack: list[int] = []
    open_rings: dict[str, tuple[int, float | None, bool]] = {}
    prev_idx: int | None = None
    pending_bond: float | None = None

    i = 0
    n = len(smiles)
    while i < n:
        ch = smiles[i]
        if ch in _BOND_ORDERS:
            pending_bond = _BOND_ORDERS[ch]
            i += 1
        elif ch == ".":
            prev_idx = None
            pending_bond = None
            i += 1
        elif ch == "(":
            if prev_idx is not None:
                branch_stack.append(prev_idx)
            i += 1
        elif ch == ")":
            if branch_stack:
                prev_idx = branch_stack.pop()
            pending_bond = None
            i += 1
        elif ch == "%" or ch.isdigit():
            if ch == "%":
                ring_id = smiles[i + 1 : i + 3]
                i += 3
            else:
                ring_id = ch
                i += 1
            if prev_idx is not None:
                if ring_id in open_rings:
                    other_idx, open_bo, other_arom = open_rings.pop(ring_id)
                    bo = pending_bond if pending_bond is not None else (
                        open_bo if open_bo is not None else (1.5 if atoms[prev_idx][1] and other_arom else 1.0)
                    )
                    bond_sums[prev_idx] += bo
                    bond_sums[other_idx] += bo
                else:
                    open_rings[ring_id] = (prev_idx, pending_bond, atoms[prev_idx][1])
                pending_bond = None
        elif ch == "[":
            m = _BRACKET_ATOM_RE.match(smiles, i)
            if m is None:
                return None
            raw_el = m.group(2)
            is_arom = raw_el.islower()
            sym = raw_el if raw_el in _SIMPLE_MW_FACTORS else raw_el.upper()
            if sym not in _SIMPLE_MW_FACTORS:
                return None
            if sym != "H":
                hm = _BRACKET_H_RE.search(m.group(3))
                if hm:
                    explicit_h += int(hm.group(1)) if hm.group(1) else 1
            idx = len(atoms)
            atoms.append((sym, is_arom, True))
            bond_sums.append(0.0)
            if prev_idx is not None:
                bo = pending_bond if pending_bond is not None else (1.5 if is_arom and atoms[prev_idx][1] else 1.0)
                bond_sums[prev_idx] += bo
                bond_sums[idx] += bo
            prev_idx = idx
            pending_bond = None
            i = m.end()
        elif smiles[i : i + 2] in ("Cl", "Br"):
            sym = smiles[i : i + 2]
            idx = len(atoms)
            atoms.append((sym, False, False))
            bond_sums.append(0.0)
            if prev_idx is not None:
                bo = pending_bond if pending_bond is not None else 1.0
                bond_sums[prev_idx] += bo
                bond_sums[idx] += bo
            prev_idx = idx
            pending_bond = None
            i += 2
        elif ch in "BCNOSPFIBcnospb":
            is_arom = ch.islower()
            sym = ch.upper()
            idx = len(atoms)
            atoms.append((sym, is_arom, False))
            bond_sums.append(0.0)
            if prev_idx is not None:
                bo = pending_bond if pending_bond is not None else (1.5 if is_arom and atoms[prev_idx][1] else 1.0)
                bond_sums[prev_idx] += bo
                bond_sums[idx] += bo
            prev_idx = idx
            pending_bond = None
            i += 1
        else:
            i += 1

    if not atoms:
        return None

    total = explicit_h * _SIMPLE_MW_FACTORS["H"]
    for (sym, _, is_bracket), bo_sum in zip(atoms, bond_sums):
        total += _SIMPLE_MW_FACTORS[sym]
        if not is_bracket:
            valence = _ORGANIC_VALENCE.get(sym, 0)
            implicit_h = max(0, int(round(valence - bo_sum)))
            total += implicit_h * _SIMPLE_MW_FACTORS["H"]
    return round(total, 1)


class RuleBasedADMET:
    """Rule-based ADMET estimation without external dependencies.

    Uses SMILES string analysis for approximate molecular weight and
    pattern-matching for PAINS alerts. Accurate descriptor calculation
    (LogP, TPSA, HBD/HBA) requires RDKit via `RDKitADMET`.
    """

    name = "rule-based"

    def predict(self, smiles: str) -> ADMETResult:
        result = ADMETResult(smiles=smiles)
        result.mw_da = _estimate_mw(smiles)
        if result.mw_da is None:
            result.flags.append("unknown element in SMILES")
        elif result.mw_da > 500:
            result.lipinski_violations += 1
            result.flags.append("MW > 500")

        # PAINS pattern detection
        for name, pattern in _PAINS_PATTERNS:
            if re.search(pattern, smiles):
                result.pains_alerts.append(name)
        if result.pains_alerts:
            result.flags.append(f"PAINS: {', '.join(result.pains_alerts)}")

        return result


class RDKitADMET:
    """Full descriptor calculation using RDKit (requires rdkit extra)."""

    name = "rdkit"

    def __init__(self, pains_check: bool = True):
        self.pains_check = pains_check
        from rdkit import Chem
        from rdkit.Chem import Descriptors, Lipinski, rdMolDescriptors
        self._Chem = Chem
        self._Descriptors = Descriptors
        self._rdMolDescriptors = rdMolDescriptors
        self._Lipinski = Lipinski

    def predict(self, smiles: str) -> ADMETResult:
        mol = self._Chem.MolFromSmiles(smiles)
        if mol is None:
            result = ADMETResult(smiles=smiles)
            result.flags.append("invalid SMILES")
            return result
        result = ADMETResult(smiles=smiles)
        result.mw_da = round(self._Descriptors.MolWt(mol), 1)
        result.logp = round(self._Descriptors.MolLogP(mol), 2)
        result.tpsa = round(self._rdMolDescriptors.CalcTPSA(mol), 1)
        result.hbd = self._Lipinski.NumHDonors(mol)
        result.hba = self._Lipinski.NumHAcceptors(mol)
        result.rotatable_bonds = self._Lipinski.NumRotatableBonds(mol)

        # Lipinski RO5
        violations = 0
        if result.mw_da is not None and result.mw_da > 500:
            violations += 1
        if result.logp is not None and result.logp > 5:
            violations += 1
        if result.hbd is not None and result.hbd > 5:
            violations += 1
        if result.hba is not None and result.hba > 10:
            violations += 1
        result.lipinski_violations = violations
        if violations > 1:
            result.flags.append(f"Lipinski violations: {violations}")

        # Veber
        if result.rotatable_bonds is not None and result.rotatable_bonds > 10:
            result.flags.append("rotatable bonds > 10")
        if result.tpsa is not None and result.tpsa > 140:
            result.flags.append("TPSA > 140")

        # PAINS via SMARTS
        if self.pains_check:
            pains_smarts = [
                ("rhodanine", "O=C1SCC(=S)S1"),
                ("cyanoacrylate", "C=C(C#N)C(=O)"),
                ("hydroxyphenylhydrazide", "Nc1ccc(O)cc1C(=O)"),
                ("phenolic_sulfate", "OS(=O)(=O)Oc1ccccc1"),
            ]
            for name, smarts in pains_smarts:
                patt = self._Chem.MolFromSmarts(smarts)
                if patt and mol.HasSubstructMatch(patt):
                    result.pains_alerts.append(name)
            if result.pains_alerts:
                result.flags.append(f"PAINS: {', '.join(result.pains_alerts)}")

        return result


def get_admet_predictor(prefer_rdkit: bool = True) -> ADMETPredictor:
    """Factory: return the best available ADMET predictor."""
    if prefer_rdkit:
        try:
            return RDKitADMET()
        except ImportError:
            pass
    return RuleBasedADMET()
