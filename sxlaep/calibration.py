"""Optional conformal calibration for retention-targeted enzyme screening.

Choose the target FNR before screening. The bundled scores come from 578
EC-annotated Swiss-Prot entries scored with the original sxLaep model.
The marginal bound assumes exchangeable positives and a fixed scoring
pipeline. Individual batches and subgroups can exceed the target.
"""

from __future__ import annotations

import csv
import hashlib
import math
from copy import deepcopy
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Iterable

import numpy as np

from .config import FeatureConfig

ORIGINAL_THRESHOLD = 0.5
MODES = ("original", "fixed", "uncapped", "capped", "retain-all")
_REFERENCE = Path(__file__).with_name("swissprot_2026_04.csv")
_MODEL = Path(__file__).with_name("enzyme_xgb_model.ubj")
_DEFAULT_FEATURES = deepcopy(FeatureConfig())
_MODEL_SHA = "ec3f049126ef74d4e721e0bc844490cab296818c6ae7c16b99fb31ac36486930"
_DATA_SHA = "46f99eb4ff4da0a0f6f31cc090045e7b77017adeac3ad1782163f30683c8a54e"


@dataclass(frozen=True)
class ScreeningRule:
    """A screening rule returned by screening_rule or calibrate_threshold.

    Apply rule.retain(scores) to get a Boolean mask in input order.
    The threshold and operator define the comparison. For calibrated
    screens, calibration_size counts the positives and rank is one-based.
    If the rank is zero, fallback is True and all scores are retained.
    """

    mode: str
    threshold: float
    operator: str
    target_fnr: str | None = None
    calibration_size: int = 0
    rank: int = 0
    fallback: bool = False
    source: str = "none"

    def retain(self, scores):
        """Return a Boolean mask. Only calibrated and retain-all rules include ties."""
        values = np.asarray(scores, dtype=float)
        if not np.isfinite(values).all() or np.any((values < 0) | (values > 1)):
            raise ValueError("Prediction scores must be finite and in [0, 1].")
        return values > self.threshold if self.operator == ">" else values >= self.threshold


def _score(value):
    try:
        x = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Expected a numeric positive-class score.") from exc
    if not math.isfinite(x) or not 0 <= x <= 1:
        raise ValueError("Calibration scores must be finite and in [0, 1].")
    return x


def read_positive_scores(path: str | Path) -> list[float]:
    """Read independent positive scores from a UTF-8 CSV or TSV file.

    Use a single score column for full-precision scores or enzyme_probability
    for XGBoost float32 output. Optional y and split columns must contain
    1 and cal, respectively. Supply one record per known positive, including
    those the classifier predicted as negative.
    """
    path = Path(path)
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t" if path.suffix.lower() == ".tsv" else ",")
        names = reader.fieldnames or []
        columns = [c for c in names if c in ("score", "enzyme_probability")]
        if len(columns) != 1 or len(set(names)) != len(names):
            raise ValueError("Provide one score or enzyme_probability column and unique headers.")
        col = columns[0]
        seen, values = set(), []
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"Malformed calibration row {reader.line_num}.")
            if row.get("y", "1").strip() != "1" or row.get("split", "cal").strip() != "cal":
                raise ValueError("Use only independent calibration positives (y=1, split=cal).")
            key = row.get("id", row.get("sequence_id"))
            if key is not None:
                key = key.strip()
                if not key or key in seen:
                    raise ValueError("Blank or duplicate calibration ID.")
                seen.add(key)
            x = _score(row[col])
            # The original CLI serializes XGBoost float32 scores as short decimals.
            values.append(float(np.float32(x)) if col == "enzyme_probability" else x)
    if not values:
        raise ValueError("The calibration file has no positive scores.")
    return values


@lru_cache(maxsize=1)
def _reference_scores():
    if hashlib.sha256(_REFERENCE.read_bytes().replace(b"\r\n", b"\n")).hexdigest() != _DATA_SHA:
        raise ValueError("The packaged Swiss-Prot scores failed the integrity check.")
    return tuple(read_positive_scores(_REFERENCE))


def calibrate_threshold(
    positive_scores: Iterable[float], target_fnr, *, mode: str = "uncapped"
) -> ScreeningRule:
    """Choose the largest feasible threshold for one prespecified target in [0,1).

    Supply only positive scores from a sample independent of model development
    and evaluation. The marginal bound requires exchangeability with future
    positives under the same frozen pipeline. An empty or too-small sample yields
    the retain-all fallback. No interpolation or search over targets is used.
    """
    if mode not in ("uncapped", "capped"):
        raise ValueError("Calibration mode must be uncapped or capped.")
    try:
        alpha = Decimal(str(target_fnr))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("target_fnr must be a fraction in [0, 1), e.g. 0.01.") from exc
    if not alpha.is_finite() or not 0 <= alpha < 1:
        raise ValueError("target_fnr must be a fraction in [0, 1), e.g. 0.01.")
    if isinstance(positive_scores, (str, bytes)):
        raise ValueError("Pass numeric scores or use read_positive_scores(path).")
    ordered = sorted(_score(s) for s in positive_scores)
    m = len(ordered)
    # Exact decimal ranks avoid e.g. floor(100 * 0.29) == 28 in binary floating point.
    # For extremely small targets, avoid constructing an enormous denominator.
    below_resolution = not alpha or alpha.adjusted() < -len(str(m + 1))
    k = 0 if below_resolution else int((m + 1) * Fraction(alpha))
    cutoff = ordered[k - 1] if k else 0.0
    if mode == "capped":
        cutoff = min(ORIGINAL_THRESHOLD, cutoff)
    return ScreeningRule(mode, cutoff, ">=", str(alpha), m, k, k == 0, "user")


def screening_rule(target_fnr=None, *, threshold=None, mode=None, calibration_scores=None) -> ScreeningRule:
    """Return a ScreeningRule for scores from the same fixed pipeline.

    By default, use the original bundled model cutoff (score > 0.5).
    Set threshold to a value in [0, 1] for a fixed rule (score > threshold).
    This option uses no calibration scores and provides no FNR guarantee.
    A target_fnr such as 0.01 selects uncapped screening unless mode is
    specified. Use capped to limit the threshold to 0.5, or retain-all
    without a target to keep all sequences. Pass calibration_scores for
    other models or reference populations. With precomputed scores the
    caller must check that model and feature settings match.
    """
    if threshold is not None or mode == "fixed":
        if threshold is None:
            raise ValueError("Specify --threshold for fixed screening.")
        if mode not in (None, "fixed") or target_fnr is not None or calibration_scores is not None:
            raise ValueError("--threshold requires fixed mode and cannot be combined with "
                             "--target-fnr or --calibration-scores.")
        try:
            cutoff = _score(threshold)
        except ValueError as exc:
            raise ValueError("threshold must be a finite number in [0, 1].") from exc
        if isinstance(threshold, (bool, np.bool_)):
            raise ValueError("threshold must be a number, not a Boolean.")
        return ScreeningRule("fixed", cutoff, ">")
    if mode is None:
        mode = "original" if target_fnr is None else "uncapped"
    if mode not in MODES:
        raise ValueError(f"Unknown screening mode {mode!r}. Choose from {MODES}.")
    if mode in ("original", "retain-all"):
        if target_fnr is not None or calibration_scores is not None:
            raise ValueError("Target and calibration scores require uncapped or capped mode.")
        if mode == "original":
            return ScreeningRule(mode, ORIGINAL_THRESHOLD, ">")
        return ScreeningRule(mode, 0.0, ">=")
    if target_fnr is None:
        raise ValueError("Specify --target-fnr for uncapped or capped screening.")
    if calibration_scores is None:
        rule = calibrate_threshold(_reference_scores(), target_fnr, mode=mode)
        return replace(rule, source="Swiss-Prot_2026_04")
    return calibrate_threshold(calibration_scores, target_fnr, mode=mode)


@lru_cache(maxsize=1)
def _reference_fingerprint():
    from xgboost import XGBClassifier

    if hashlib.sha256(_MODEL.read_bytes()).hexdigest() != _MODEL_SHA:
        raise ValueError("The bundled model differs from the Swiss-Prot reference model.")
    reference = XGBClassifier()
    reference.load_model(str(_MODEL))
    return hashlib.sha256(reference.get_booster().save_raw()).digest()


def check_reference_pipeline(model, config):
    """Reject other weights or altered feature ordering before using bundled scores."""
    from xgboost import XGBClassifier

    cfg, default = config or FeatureConfig(), _DEFAULT_FEATURES
    if (cfg != default or tuple(cfg.properties) != tuple(default.properties)
            or type(model) is not XGBClassifier
            or hashlib.sha256(model.get_booster().save_raw()).digest() != _reference_fingerprint()):
        raise ValueError("Bundled scores require the original model and default features. "
                         "Supply independent positive calibration scores for your pipeline.")
