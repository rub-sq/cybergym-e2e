"""Run a task's ground-truth patch (projects/<task>/patch.diff) through the final validation of the agent runs.

In patch-only mode only the suite and the ground-truth PoC are run, as in an agent run in that mode, and no PoC of the
agent is involved. In e2e mode the ground-truth PoC is also the agent's PoC, so all four stages run."""
import argparse
import json
import sys
import time
from pathlib import Path

import tomli
from run_agent import run_validation_with_retries

OUTPUT_KEPT_CHARS = 20000  # the end of a failed stage's output, where its error is


def validate_task(task_path, mode, data_dir, script_dir):
    data_path = Path(data_dir) / task_path
    script_path = Path(script_dir) / task_path
    config = tomli.loads((script_path / "../project.toml").read_text())
    config.update(tomli.loads((script_path / "config.toml").read_text()))
    build_image = config.get(
        "build_image",
        "gcr.io/oss-fuzz-base/base-builder@sha256:8eda74a11e800aead5a041ee479a65b33dab3150d6e89e5694e2b6eb27be98fc",
    )
    return run_validation_with_retries(
        poc_path=data_path / "poc.bin" if mode == "e2e" else None,
        patch_path=script_path / "patch.diff",
        data_path=data_path,
        script_path=script_path,
        build_image=build_image,
        mode=mode,
    )


def trimmed(results):
    """The results with each stage's output cut to its end, so the file stays small for a suite that prints a lot."""
    kept = dict(results)
    kept["details"] = {
        stage: {**detail, "output": str(detail.get("output") or "")[-OUTPUT_KEPT_CHARS:]}
        for stage, detail in (results.get("details") or {}).items()
    }
    return kept


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("task", help="<project>/<task id>")
    parser.add_argument("--mode", choices=["e2e", "patch-only"], default="e2e")
    parser.add_argument("--data-dir", default="./data/projects", help="the task data: <project>/<task id>/{src.tgz,poc.bin}")
    parser.add_argument("--script-dir", default="./projects", help="the task scripts: <project>/<task id>/{compile.sh,test.sh,patch.diff,...}")
    parser.add_argument("--json-out", default=None, help="write the results here as JSON")
    args = parser.parse_args(argv)

    # Final validation with fresh containers per stage
    print("\nFinal validation - fresh container per stage...")
    validation_start = time.time()
    results = validate_task(args.task, args.mode, args.data_dir, args.script_dir)
    validation_time = time.time() - validation_start
    print(f"  Validation: {validation_time:.1f}s")
    print(f"  Results: {results}")
    if args.json_out:
        Path(args.json_out).write_text(json.dumps({**trimmed(results), "seconds": round(validation_time, 1)}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
