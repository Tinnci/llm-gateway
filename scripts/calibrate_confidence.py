#!/usr/bin/env python3
"""Calibrate llm-gateway QA confidence thresholds against synthetic + real traces."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from custom_components.llm_gateway.calibration import (
    build_synthetic_trace_records,
    run_calibration,
)


def _load_payload(trace_arg: str | None) -> object:
    if not trace_arg:
        return None
    raw = (
        sys.stdin.read()
        if trace_arg == "-"
        else Path(trace_arg).read_text(encoding="utf-8")
    )
    return json.loads(raw)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--traces",
        help="Optional path to .storage llm_gateway traces JSON, or '-' for stdin.",
    )
    parser.add_argument(
        "--export-synthetic-traces",
        help="Optional path to write synthetic trace records JSON.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    args = parser.parse_args()

    if args.export_synthetic_traces:
        records = build_synthetic_trace_records()
        out_path = Path(args.export_synthetic_traces)
        out_path.write_text(
            json.dumps({"data": {"records": records}}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    payload = _load_payload(args.traces)
    report = run_calibration(real_traces_payload=payload)
    if args.json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
        return 0

    print(
        f"Samples: {report.sample_count} "
        f"(synthetic={report.synthetic_count}, real_only={report.real_trace_count})"
    )
    platt_a, platt_b = report.platt_params
    print(
        f"Recommended threshold: {report.recommended_threshold:.2f} | "
        f"Current ({report.current_point.threshold:.2f}): "
        f"acc={report.current_point.accuracy:.3f}"
    )
    print(
        f"AURC={report.aurc:.4f} | "
        f"Conformal(alpha=0.05)={report.conformal_threshold:.2f} | "
        f"5-fold CV ECE={report.cv_ece:.4f}, Brier={report.cv_brier:.4f} | "
        f"Platt=(a={platt_a:.3f}, b={platt_b:.3f})"
    )
    print(
        "Thresh | LocCov | LocPrec | EscRec | FalseLoc | "
        "FalseEsc | Acc   | Cost   | Brier  | ECE"
    )
    print("-" * 88)
    for pt in report.sweep:
        mark = "*" if pt.threshold == report.recommended_threshold else " "
        print(
            f"{mark}{pt.threshold:4.2f}  | {pt.local_coverage:6.3f} | "
            f"{pt.local_precision:7.3f} | {pt.escalation_recall:6.3f} | "
            f"{pt.false_local_count:8d} | {pt.false_escalation_count:8d} | "
            f"{pt.accuracy:5.3f} | {pt.asymmetric_cost:6.3f} | "
            f"{pt.brier_score:6.4f} | {pt.ece:6.4f}"
        )
    print("\nPer-stratum:")
    for stratum, stats in report.per_stratum.items():
        print(
            f"  {stratum}: {stats['correct']}/{stats['total']} "
            f"correct (local_pred={stats['local_pred']})"
        )
    print(
        f"\nAnswer-confidence suite: "
        f"{report.answer_confidence_passed}/{report.answer_confidence_total}"
    )
    if report.misclassified:
        print("\nMisclassified:")
        for item in report.misclassified:
            print(" ", json.dumps(item, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
