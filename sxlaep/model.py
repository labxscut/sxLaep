"""Model loading and prediction utilities."""

from __future__ import annotations

import warnings
from dataclasses import asdict
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import pandas as pd

from .config import FeatureConfig
from .calibration import check_reference_pipeline, screening_rule
from .fasta import read_fasta_records, write_fasta_records
from .features import extract_feature_matrix

_NATIVE_MODEL_SUFFIXES = frozenset({".json", ".ubj", ".txt"})


def load_model(model_path: str | Path) -> Any:
    """Load an XGBoost classifier from native JSON/UBJSON or legacy joblib pickle."""

    import joblib
    import xgboost as xgb

    path = Path(model_path)
    if path.suffix.lower() in _NATIVE_MODEL_SUFFIXES:
        clf = xgb.XGBClassifier()
        clf.load_model(str(path))
        return clf
    native = path.with_suffix(".ubj")
    if native.is_file():
        clf = xgb.XGBClassifier()
        clf.load_model(str(native))
        return clf
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=UserWarning, module="pickle")
        return joblib.load(path)


def predict_sequences(
    model: Any,
    sequences: Sequence[str],
    config: FeatureConfig | None = None,
    n_jobs: int = 1,
    *,
    threshold=None,
    target_fnr=None,
    mode=None,
    calibration_scores=None,
) -> pd.DataFrame:
    """Predict enzyme labels and scores for a list of protein sequences.

    The default DataFrame contains pred_label and enzyme_probability.
    Set threshold for a fixed cutoff. Only scores strictly above it are retained.
    Set target_fnr to a fraction such as 0.01 for a 1% target. Use mode
    'uncapped' for the calibrated threshold or 'capped' to keep all original
    positives. Pass calibration_scores as an iterable of independent positive
    scores for a custom model. In optional modes use retained for downstream
    selection. The screening rule is available in result.attrs["screening"].
    """

    rule = screening_rule(target_fnr, threshold=threshold, mode=mode,
                          calibration_scores=calibration_scores)
    if rule.target_fnr is not None and calibration_scores is None:
        check_reference_pipeline(model, config)
    if rule.mode in ("fixed", "uncapped", "capped") and not callable(getattr(model, "predict_proba", None)):
        raise ValueError("Fixed and calibrated screening require predict_proba scores.")
    feature_matrix = extract_feature_matrix(sequences, config=config, n_jobs=n_jobs)
    labels = model.predict(feature_matrix)
    if hasattr(model, "predict_proba"):
        probabilities = model.predict_proba(feature_matrix)[:, 1]
    else:
        probabilities = np.asarray(labels, dtype=float)
    result = pd.DataFrame({"pred_label": labels.astype(int), "enzyme_probability": probabilities})
    if rule.mode != "original":
        # Serialize threshold and probability at the same precision for exact ties.
        result["enzyme_probability"] = np.asarray(probabilities, dtype=float)
        keep = rule.retain(probabilities)
        if rule.mode == "capped" and np.any((labels == 1) & ~keep):
            raise ValueError("Capped mode requires original positive calls to use score > 0.5.")
        result["retained"] = keep.astype(int)
        result["screen_mode"] = rule.mode
        result["target_fnr"] = rule.target_fnr
        result["threshold"] = rule.threshold
        result["comparison"] = rule.operator
        result["calibration_size"] = rule.calibration_size
        result["calibration_rank"] = rule.rank
        result["retain_all_fallback"] = rule.fallback
        result["calibration_source"] = rule.source
        result.attrs["screening"] = asdict(rule)
    return result


def predict_fasta(
    model_path: str | Path,
    fasta_path: str | Path,
    output_csv: str | Path,
    config: FeatureConfig | None = None,
    n_jobs: int = 1,
    *,
    threshold=None,
    target_fnr=None,
    mode=None,
    calibration_scores=None,
    retained_fasta: str | Path | None = None,
) -> pd.DataFrame:
    """Predict all FASTA records and write the complete DataFrame to CSV.

    The screening arguments follow predict_sequences. Set retained_fasta
    to write selected records in input order with their original headers.
    The original screen uses pred_label and optional screens use retained.
    """

    inputs = {Path(fasta_path).resolve(), Path(model_path).resolve(), Path(model_path).with_suffix(".ubj").resolve()}
    outputs = [Path(output_csv).resolve()]
    if retained_fasta is not None:
        outputs.append(Path(retained_fasta).resolve())
    if inputs.intersection(outputs) or len(set(outputs)) != len(outputs):
        raise ValueError("Input, model and output paths must be distinct.")
    model = load_model(model_path)
    records = read_fasta_records(fasta_path)
    if not records:
        raise ValueError("No FASTA records found.")
    result = predict_sequences(
        model, [r.sequence for r in records], config=config, n_jobs=n_jobs,
        threshold=threshold, target_fnr=target_fnr, mode=mode, calibration_scores=calibration_scores,
    )
    result.insert(0, "description", [r.description for r in records])
    result.insert(0, "sequence_id", [r.identifier for r in records])
    output_csv = Path(output_csv)
    output_csv.parent.mkdir(parents=True, exist_ok=True)
    result.to_csv(output_csv, index=False)
    if retained_fasta is not None:
        retained_fasta = Path(retained_fasta)
        retained_fasta.parent.mkdir(parents=True, exist_ok=True)
        mask = result["retained"] if "retained" in result else result["pred_label"]
        write_fasta_records((r for r, keep in zip(records, mask) if keep), retained_fasta)
    return result


def run_prediction_pipeline(
    model_path: str | Path,
    fasta_path: str | Path,
    output_csv: str | Path = "results/predictions.csv",
    feature_config: FeatureConfig | None = None,
    n_jobs: int = 1,
    *,
    threshold=None,
    target_fnr=None,
    mode=None,
    calibration_scores=None,
    retained_fasta: str | Path | None = None,
):
    """Run the FASTA prediction workflow and return the result of predict_fasta.

    Use feature_config for the model's feature settings. Optional arguments
    threshold, target_fnr, mode, calibration_scores and retained_fasta are passed through.
    """

    return predict_fasta(
        model_path=model_path,
        fasta_path=fasta_path,
        output_csv=output_csv,
        config=feature_config,
        n_jobs=n_jobs,
        threshold=threshold, target_fnr=target_fnr,
        mode=mode,
        calibration_scores=calibration_scores,
        retained_fasta=retained_fasta,
    )
