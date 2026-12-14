#!/usr/bin/env python3
"""
Run `poliac analyse` across multiple LLM provider/model pairs against one or more example
workspaces (same Terraform, same metrics, same contract), and save each run's output --
validated recommendations, overall_assessment, this run's rejected-and-logged entries, and
stderr -- as one JSON file per (workspace, provider) pair, so recommendations from different
models on identical input can be compared side by side.

This is a comparison harness, not part of poliac's runtime pipeline -- same spirit as
aggregate_run.py.

Usage:
    python3 scripts/compare_llms.py examples/libvirt/2cpu-4gb examples/aws \
        --models gemini:gemini-3.6-flash anthropic:claude-sonnet-5 \
                 openai:gpt-5.5 deepseek:deepseek-v4-flash \
        --contract specification-cost-cutting.md --out llm-comparison

Requires the relevant *_API_KEY env vars to already be set (e.g. `set -a; source .env; set +a`).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path


def _rejected_path(workspace: Path) -> Path:
    return workspace / ".poliac" / "rejected.jsonl"


def _count_lines(path: Path) -> int:
    if not path.is_file():
        return 0
    with path.open() as f:
        return sum(1 for _ in f)


def run_one(workspace: Path, tf_file: str, contract: str, provider: str, model: str) -> dict:
    rejected_path = _rejected_path(workspace)
    before = _count_lines(rejected_path)

    start = time.monotonic()
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "poliac",
            "analyse",
            tf_file,
            "--contract",
            contract,
            "--llm-provider",
            provider,
            "--llm-model",
            model,
        ],
        cwd=workspace,
        capture_output=True,
        text=True,
    )
    elapsed = round(time.monotonic() - start, 1)

    new_rejections = []
    if rejected_path.is_file():
        with rejected_path.open() as f:
            lines = f.readlines()
        for line in lines[before:]:
            new_rejections.append(json.loads(line))

    result: dict = {
        "workspace": workspace.name,
        "tf_file": tf_file,
        "contract": contract,
        "provider": provider,
        "model": model,
        "elapsed_s": elapsed,
        "exit_code": proc.returncode,
        "stderr": proc.stderr.strip(),
        "rejected": new_rejections,
    }
    if proc.returncode == 0:
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError:
            result["parse_error"] = "stdout was not valid JSON"
            result["stdout_raw"] = proc.stdout
        else:
            result["recommendations"] = parsed["recommendations"]
            result["overall_assessment"] = parsed["overall_assessment"]
    else:
        result["stdout_raw"] = proc.stdout

    return result


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("workspaces", nargs="+", type=Path, help="example workspace dirs, each containing main.tf")
    ap.add_argument("--models", nargs="+", required=True, help="provider:model pairs, e.g. gemini:gemini-3.6-flash")
    ap.add_argument("--tf-file", default="main.tf")
    ap.add_argument("--contract", default="contract.md")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    pairs = []
    for spec in args.models:
        provider, _, model = spec.partition(":")
        if not provider or not model:
            sys.exit(f"invalid --models entry (want provider:model): {spec!r}")
        pairs.append((provider, model))

    for workspace in args.workspaces:
        out_dir = args.out / workspace.name
        out_dir.mkdir(parents=True, exist_ok=True)
        for provider, model in pairs:
            print(f"== {workspace.name} :: {provider}/{model} ==", file=sys.stderr)
            result = run_one(workspace, args.tf_file, args.contract, provider, model)
            out_path = out_dir / f"{provider}.json"
            out_path.write_text(json.dumps(result, indent=2))
            status = "ok" if result["exit_code"] == 0 else f"FAILED ({result['exit_code']})"
            print(f"   -> {out_path}  [{status}, {result['elapsed_s']}s]", file=sys.stderr)


if __name__ == "__main__":
    main()
