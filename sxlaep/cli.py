"""Command-line interface for sxLaep."""

from __future__ import annotations

import argparse
from pathlib import Path

from . import __version__
from .calibration import MODES, read_positive_scores
from .config import FeatureConfig, PROPERTIES
from .model import run_prediction_pipeline


def _bundled_ubj_path() -> Path:
    """Path to packaged native XGBoost model (wheel / pipx layout)."""

    import sxlaep

    p = Path(sxlaep.__file__).resolve().parent / "enzyme_xgb_model.ubj"
    if not p.is_file():
        raise SystemExit(f"Bundled model not found at {p} (expected pip/wheel install).")
    return p


def _add_screening_options(parser):
    group = parser.add_argument_group("Optional screening")
    group.add_argument("--threshold", default=argparse.SUPPRESS, metavar="T",
                       help="Keep scores strictly greater than T in [0,1] (fixed mode). "
                            "Use retained for selection. Incompatible with --target-fnr "
                            "and --calibration-scores.")
    group.add_argument("--target-fnr", default=argparse.SUPPRESS, metavar="ALPHA",
                       help="Prespecified FNR fraction in [0,1), e.g. 0.01 for 1%%. "
                            "Defaults to uncapped screening when supplied.")
    group.add_argument("--mode", choices=MODES, default=argparse.SUPPRESS,
                       help="Original by default. Capped thresholds cannot exceed 0.5.")
    group.add_argument("--calibration-scores", type=Path, default=argparse.SUPPRESS,
                       help="CSV/TSV of independent positive scores from this frozen pipeline. "
                            "Default: bundled EC-annotated Swiss-Prot positives.")
    group.add_argument("--retained-fasta", type=Path, default=argparse.SUPPRESS,
                       help="Also write the retained sequences in FASTA format.")


def build_parser() -> argparse.ArgumentParser:
    """Build the sxLaep command-line argument parser."""

    # Keep `prog` stable so documentation and CLI help match the installed entrypoint name.
    parser = argparse.ArgumentParser(prog="sxlaep", description="sxLaep enzyme/non-enzyme classifier")
    parser.add_argument("--version", action="version", version=f"sxlaep {__version__}")
    _add_screening_options(parser)
    parser.add_argument(
        "-i",
        "--input",
        dest="simple_fasta",
        metavar="FASTA",
        default=None,
        help="Shorthand: predict with the bundled model on this FASTA (no predict subcommand).",
    )
    parser.add_argument(
        "-o",
        "--output",
        dest="simple_output",
        metavar="CSV",
        default=None,
        help="With --input only: output CSV path (default: sxlaep_predictions.csv in the current directory).",
    )
    # Feature extraction params — informational in shorthand mode (fixed for bundled model).
    parser.add_argument(
        "--lag", type=int, default=argparse.SUPPRESS,
        help="pseudo-AAC lag (fixed to 10 for bundled model; use `sxlaep predict` to customize)",
    )
    parser.add_argument(
        "--weight", type=float, default=argparse.SUPPRESS,
        help="pseudo-AAC weight (fixed to 0.05 for bundled model; use `sxlaep predict` to customize)",
    )
    parser.add_argument(
        "--segments", type=int, default=argparse.SUPPRESS,
        help="number of window-AAC segments (fixed to 3 for bundled model; use `sxlaep predict` to customize)",
    )
    parser.add_argument(
        "--add-length", dest="simple_add_length", action="store_true", default=argparse.SUPPRESS,
        help="append sequence length (fixed for bundled model; use `sxlaep predict` to customize)",
    )
    parser.add_argument(
        "--no-add-length", dest="simple_add_length", action="store_false", default=argparse.SUPPRESS,
        help="do not append sequence length (fixed for bundled model; use `sxlaep predict` to customize)",
    )
    parser.add_argument(
        "--properties", nargs="*", choices=list(PROPERTIES.keys()), default=argparse.SUPPRESS,
        help="physicochemical properties (fixed to hydro polar charge for bundled model; use `sxlaep predict` to customize)",
    )
    subparsers = parser.add_subparsers(dest="command", required=False)

    predict = subparsers.add_parser("predict", help="predict enzyme probabilities for FASTA sequences")
    _add_screening_options(predict)
    predict.add_argument("--model", required=True, help="trained model path (.ubj / .pkl / .joblib)")
    predict.add_argument("--fasta", required=True, help="input FASTA file")
    predict.add_argument("--output", default="results/predictions.csv", help="output CSV path")
    predict.add_argument("--lag", type=int, default=10, help="pseudo-AAC lag (must match training)")
    predict.add_argument("--weight", type=float, default=0.05, help="pseudo-AAC weight (must match training)")
    predict.add_argument("--segments", type=int, default=3, help="number of window-AAC segments (must match training)")
    predict.add_argument("--add-length", dest="add_length", action="store_true", default=True,
                         help="append raw sequence length to feature vector (must match training)")
    predict.add_argument("--no-add-length", dest="add_length", action="store_false",
                         help="do not append sequence length to feature vector")
    predict.add_argument("--properties", nargs="*", choices=list(PROPERTIES.keys()),
                         default=list(PROPERTIES.keys()),
                         help="physicochemical properties for pseudo-AAC (must match training; default: hydro polar charge)")
    predict.add_argument("--n-jobs", type=int, default=1, help="number of parallel workers")

    return parser


def main(argv: list[str] | None = None) -> None:
    """Run the sxLaep command-line interface."""

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.simple_fasta is not None:
        if args.command is not None:
            parser.error("Do not combine --input/--output with predict; use one style only.")
        # Check for feature param overrides in shorthand mode.
        overrides = []
        for attr, name in [("lag", "--lag"), ("weight", "--weight"), ("segments", "--segments"),
                           ("simple_add_length", "--add-length/--no-add-length"),
                           ("properties", "--properties")]:
            if hasattr(args, attr):
                overrides.append(name)
        if overrides:
            print(
                "Warning: feature parameters cannot be changed when using the bundled model "
                "(--input shorthand).\n"
                "The following flags were ignored: " + ", ".join(overrides) + ".\n"
                "Use `sxlaep predict --model <your-model>` to customize feature extraction."
            )
        fasta = Path(args.simple_fasta)
        if not fasta.is_file():
            raise SystemExit(f"Input FASTA not found: {fasta}")
        out = Path(args.simple_output) if args.simple_output else Path.cwd() / "sxlaep_predictions.csv"
        model = _bundled_ubj_path()
        feature_config = None
        n_jobs = 1
    elif args.command is None:
        parser.print_help()
        raise SystemExit(2)
    else:
        model, fasta, out = Path(args.model), Path(args.fasta), Path(args.output)
        n_jobs = args.n_jobs
        selected_props = {k: PROPERTIES[k] for k in args.properties}
        feature_config = FeatureConfig(
            lag=args.lag, weight=args.weight, n_segments=args.segments,
            add_length=args.add_length, properties=selected_props,
        )
    calibration = getattr(args, "calibration_scores", None)
    threshold = getattr(args, "threshold", None)
    if threshold is not None and calibration is not None:
        parser.error("--threshold cannot be combined with --calibration-scores.")
    retained = getattr(args, "retained_fasta", None)
    try:
        if calibration and calibration.resolve() in {p.resolve() for p in (out, retained) if p}:
            parser.error("Output paths must differ from the calibration file.")
        result = run_prediction_pipeline(
            model_path=model,
            fasta_path=fasta,
            output_csv=out,
            feature_config=feature_config,
            n_jobs=n_jobs,
            mode=getattr(args, "mode", None),
            threshold=threshold,
            target_fnr=getattr(args, "target_fnr", None),
            calibration_scores=read_positive_scores(calibration) if calibration else None,
            retained_fasta=retained,
        )
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(f"Predictions saved to {out}. Rows: {len(result)}")
    rule = result.attrs.get("screening")
    if rule:
        print(f"{rule['mode']} | score {rule['operator']} {rule['threshold']} | "
              f"retained {result['retained'].sum()}/{len(result)}")
        if rule["target_fnr"] is not None:
            print(f"Target FNR {rule['target_fnr']} | m={rule['calibration_size']} | "
                  f"k={rule['rank']} | source={rule['source']}")
            if rule["fallback"]:
                print("Retain-all fallback: target too strict for this calibration size.")
            print("Marginal control requires exchangeable positives. "
                  "It does not guarantee batch or marine subgroup performance.")


if __name__ == "__main__":
    main()
