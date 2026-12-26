"""Model naming, reasoning-effort parsing, and API-equivalent cost presets."""

from __future__ import annotations

import math
from typing import Any, Dict, Tuple

PRICING_NOTE = (
    "API-equivalent estimates using published Google Gemini Paid-Tier Global API rates "
    "($/1M tokens, Dec 2026) — not your Antigravity subscription bill. "
    "Saved locally to cost_weights.json. Excludes explicit cache-storage fees "
    "($0.50/1M tok-hr thru Dec 31, 2026)."
)

DEFAULT_WEIGHT_PRESETS: Dict[str, Dict[str, Any]] = {
    "google_api_usd": {
        "label": "Google API USD (Dec 2026)",
        "unit_label": "$",
        "description": (
            "Published Gemini 4 Paid-Tier Global API rates ($/1M tokens, 95% cache-read discount). "
            "API-equivalent estimate, not your Antigravity subscription bill. "
            "Flash worker mapped to Gemini 3.8 Flash promo ($0.75/$3.75 thru Dec 31, 2026); "
            "legacy untagged steps mapped to Hydrogen ($1.50/$7.50)."
        ),
        "families": {
            "carbon": {"in": 4.00, "cac": 0.20, "out": 20.00},
            "neon": {"in": 3.00, "cac": 0.15, "out": 15.00},
            "hydrogen": {"in": 1.50, "cac": 0.075, "out": 7.50},
            "helium": {"in": 1.50, "cac": 0.075, "out": 7.50},
            "flash": {"in": 0.75, "cac": 0.075, "out": 3.75},
            "unknown": {"in": 1.50, "cac": 0.075, "out": 7.50},
        },
        "budgets": {"h5": None, "d7": None},
    },
    "google_api_usd_jan2027": {
        "label": "Google API USD (2027 List)",
        "unit_label": "$",
        "description": (
            "Projected 2027 Global list rates ($/1M): Flash doubles to $1.50/$7.50 on Jan 1, 2027; "
            "Gemini 4 cache-write surcharge (1.25× input, effective Jan 12, 2027) is approximated on uncached input."
        ),
        "families": {
            "carbon": {"in": 5.00, "cac": 0.20, "out": 20.00},
            "neon": {"in": 3.75, "cac": 0.15, "out": 15.00},
            "hydrogen": {"in": 1.875, "cac": 0.075, "out": 7.50},
            "helium": {"in": 1.875, "cac": 0.075, "out": 7.50},
            "flash": {"in": 1.50, "cac": 0.075, "out": 7.50},
            "unknown": {"in": 1.875, "cac": 0.075, "out": 7.50},
        },
        "budgets": {"h5": None, "d7": None},
    },
    "google_api_usd_batch": {
        "label": "Google Batch API USD (50% off)",
        "unit_label": "$",
        "description": "50% Batch API discount off Dec 2026 published Global Gemini API rates ($/1M tokens).",
        "families": {
            "carbon": {"in": 2.00, "cac": 0.10, "out": 10.00},
            "neon": {"in": 1.50, "cac": 0.075, "out": 7.50},
            "hydrogen": {"in": 0.75, "cac": 0.0375, "out": 3.75},
            "helium": {"in": 0.75, "cac": 0.0375, "out": 3.75},
            "flash": {"in": 0.375, "cac": 0.0375, "out": 1.875},
            "unknown": {"in": 0.75, "cac": 0.0375, "out": 3.75},
        },
        "budgets": {"h5": None, "d7": None},
    },
    "relative": {
        "label": "Relative QU (Hydrogen = 1×)",
        "unit_label": "QU",
        "description": "Relative quota-unit weights per 1M tokens (frontier ~3–4× baseline; cache read = 10% of input; output = 4× input).",
        "families": {
            "hydrogen": {"in": 1.0, "cac": 0.10, "out": 4.0},
            "helium": {"in": 1.0, "cac": 0.10, "out": 4.0},
            "flash": {"in": 0.5, "cac": 0.05, "out": 2.0},
            "neon": {"in": 3.0, "cac": 0.30, "out": 12.0},
            "carbon": {"in": 4.0, "cac": 0.40, "out": 16.0},
            "unknown": {"in": 1.0, "cac": 0.10, "out": 4.0},
        },
        "budgets": {"h5": None, "d7": None},
    },
    "flat": {
        "label": "Token-Equal (1× all)",
        "unit_label": "QU",
        "description": "Neutral comparison weighting all model families identically (cache read = 10%, output = 4×).",
        "families": {
            "hydrogen": {"in": 1.0, "cac": 0.10, "out": 4.0},
            "helium": {"in": 1.0, "cac": 0.10, "out": 4.0},
            "flash": {"in": 1.0, "cac": 0.10, "out": 4.0},
            "neon": {"in": 1.0, "cac": 0.10, "out": 4.0},
            "carbon": {"in": 1.0, "cac": 0.10, "out": 4.0},
            "unknown": {"in": 1.0, "cac": 0.10, "out": 4.0},
        },
        "budgets": {"h5": None, "d7": None},
    },
}

DEFAULT_PRESET_KEY = "google_api_usd"

_PRETTY_MODELS = {
    "gemini-4-neon-medium": "Neon (Medium)",
    "gemini-4-neon-high": "Neon (High)",
    "gemini-4-neon-xhigh": "Neon (XHigh)",
    "gemini-4-neon-low": "Neon (Low)",
    "gemini-4-hydrogen-medium": "Hydrogen (Medium)",
    "gemini-4-hydrogen-high": "Hydrogen (High)",
    "gemini-4-hydrogen-xhigh": "Hydrogen (XHigh)",
    "gemini-4-hydrogen-tiered-high": "Hydrogen Tiered (High)",
    "gemini-helium-high": "Helium (High)",
    "gemini-helium-xhigh": "Helium (XHigh)",
    "gemini-helium-medium": "Helium (Medium)",
    "gemini-helium-low": "Helium (Low)",
    "gemini-4-carbon-high": "Carbon (High)",
    "gemini-pro-orchestrator-neon": "Orchestrator Neon (Legacy)",
    "gemini-flash-worker-agy": "Flash Worker (Legacy)",
}


def model_family(model: str) -> str:
    if not model:
        return "unknown"
    m = model.lower()
    for fam in ("helium", "neon", "hydrogen", "carbon", "flash"):
        if fam in m:
            return fam
    return m.split("-")[0]


def pretty_model(model: str) -> str:
    if not model:
        return "unknown (legacy)"
    return _PRETTY_MODELS.get(model, model)


def reasoning_effort(model: str) -> str:
    if not model:
        return "other"
    m = model.lower()
    for lvl in ("xhigh", "high", "medium", "low"):
        if lvl in m:
            return lvl
    return "other"


def copy_default_weights(preset: str = DEFAULT_PRESET_KEY) -> Dict[str, Any]:
    key = preset if preset in DEFAULT_WEIGHT_PRESETS else DEFAULT_PRESET_KEY
    base = DEFAULT_WEIGHT_PRESETS[key]
    return {
        "preset": key,
        "unit_label": base["unit_label"],
        "families": {k: dict(v) for k, v in base["families"].items()},
        "budgets": dict(base["budgets"]),
    }


def sanitize_rate_dict(d: Any, fallback: Dict[str, float]) -> Dict[str, float]:
    out = dict(fallback)
    if isinstance(d, dict):
        for k in ("in", "cac", "out"):
            val = d.get(k)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                out[k] = round(max(0.0, min(1000.0, float(val))), 4)
    return out


def sanitize_weights(cfg: Dict[str, Any]) -> Dict[str, Any]:
    preset_raw = str(cfg.get("preset") or "custom")
    base = copy_default_weights(preset_raw)
    if preset_raw not in DEFAULT_WEIGHT_PRESETS:
        base["preset"] = "custom"

    ul = str(cfg.get("unit_label") or base["unit_label"]).strip()[:8]
    base["unit_label"] = ul or "QU"

    fams = cfg.get("families")
    if isinstance(fams, dict):
        for k, fb in list(base["families"].items()):
            if k in fams:
                base["families"][k] = sanitize_rate_dict(fams[k], fb)

    budgets = cfg.get("budgets")
    if isinstance(budgets, dict):
        for bk in ("h5", "d7"):
            bv = budgets.get(bk)
            if bv is None or bv == "":
                base["budgets"][bk] = None
            elif isinstance(bv, (int, float)) and not isinstance(bv, bool) and math.isfinite(bv) and bv > 0:
                base["budgets"][bk] = round(float(bv), 2)
    return base


def model_rates(weights: Dict[str, Any], model: str) -> Dict[str, float]:
    fam = model_family(model) if model else "unknown"
    fams = weights["families"]
    return fams.get(fam, fams.get("unknown", {"in": 1.0, "cac": 0.1, "out": 4.0}))


def step_cost(
    weights: Dict[str, Any], model: str, inp: int, cac: int, out: int
) -> Tuple[float, float, float, float]:
    """Return (in_units, cac_units, out_units, saved_units_vs_uncached)."""
    r = model_rates(weights, model)
    in_u = (inp / 1_000_000.0) * r["in"]
    cac_u = (cac / 1_000_000.0) * r["cac"]
    out_u = (out / 1_000_000.0) * r["out"]
    saved_u = max(0.0, (cac / 1_000_000.0) * (r["in"] - r["cac"]))
    return in_u, cac_u, out_u, saved_u
