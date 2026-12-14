#!/usr/bin/env python3
"""
Validate a model's raw JSON output (whether from a real API call or pasted in by hand from a
chat UI) against poliac's real validator (V1-V8) -- the exact same checks `poliac analyse` runs,
against the actual parsed Terraform and actual CSV cells in a given example workspace.

Useful for the manual workflow: paste a model's raw JSON response into a file, then run this
against it instead of re-typing an inline check every time.

Usage:
    python3 scripts/validate_output.py examples/aws llm-comparison/aws/openai.json
    python3 scripts/validate_output.py examples/libvirt/2cpu-4gb llm-comparison/libvirt/claude.json \
        --tf-file main.tf --metrics-csv analysis.csv
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from poliac.llm.schema import AdvisorResult
from poliac.metrics.table import MetricsError, load_metrics
from poliac.providers.registry import load_providers_for_resources
from poliac.terraform.parser import TerraformParseError, parse_files
from poliac.validate import validate


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("workspace", type=Path, help="workspace dir containing the .tf file + metrics CSV")
    ap.add_argument("output_json", type=Path, help="the model's raw JSON output to validate")
    ap.add_argument("--tf-file", default="main.tf")
    ap.add_argument("--metrics-csv", default="analysis.csv")
    ap.add_argument("--max-rows", type=int, default=300)
    ap.add_argument("--max-bytes", type=int, default=100_000)
    args = ap.parse_args()

    raw = json.loads(args.output_json.read_text())
    try:
        result = AdvisorResult.model_validate(raw)
    except Exception as e:
        print("schema check: FAIL -- does not match AdvisorResult\n")
        print(e)
        sys.exit(1)
    print("schema check: PASS -- parses cleanly as AdvisorResult\n")

    try:
        resources = parse_files([args.workspace / args.tf_file])
    except TerraformParseError as e:
        sys.exit(f"error: {e}")

    try:
        metrics = load_metrics(
            args.workspace / args.metrics_csv, max_rows=args.max_rows, max_bytes=args.max_bytes
        )
    except MetricsError as e:
        sys.exit(f"error: {e}")

    provider_vocab, missing = load_providers_for_resources(resources)
    if missing:
        print(f"note: no provider vocabulary for {missing} -- V6 skipped for those resources\n")

    outcome = validate(result.recommendations, resources, metrics, provider_vocab)
    print(f"validated against {args.workspace / args.tf_file} + {args.workspace / args.metrics_csv}:")
    print(f"  {len(outcome.valid)} valid, {len(outcome.rejected)} rejected\n")

    for vr in outcome.valid:
        r = vr.recommendation
        print(
            f"  VALID  {r.resource_address}.{r.attribute}: {r.current_value} -> "
            f"{r.recommended_value}  ({r.action}, {r.confidence} confidence, "
            f"applicable={vr.applicable})"
        )
        for c in r.citations:
            actual = metrics.cell(c.row, c.column)
            print(f"           citation (row={c.row}, col={c.column!r}): claimed={c.value!r}  actual={actual!r}")

    for rej in outcome.rejected:
        r = rej.recommendation
        print(f"  REJECTED [{rej.check}] {r.resource_address}.{r.attribute}: {rej.reason}")

    print(f"\noverall_assessment: {result.overall_assessment}")


if __name__ == "__main__":
    main()
