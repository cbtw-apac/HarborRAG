"""Write the existing website status artifact and fail on any unexpected job result."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

from scripts.ci_plan import STATUS_KEYS, expected_results


def main() -> None:
    """Check every upstream job, including the scope decision itself."""
    needs = json.loads(os.environ["JOB_RESULTS"])
    actual = {job: details["result"] for job, details in needs.items()}
    outputs = needs.get("plan", {}).get("outputs") or {}
    scope = outputs.get("scope") or "unknown"
    try:
        expected = expected_results(scope)
    except ValueError:
        # A failed or cancelled plan may produce no outputs. Still publish its status.
        expected = None
    passed = actual == expected
    status = {
        **{key: actual.get(job, "skipped") for job, key in STATUS_KEYS.items()},
        "scope": scope,
        "overall_status": "success" if passed else "failure",
        "run_id": os.environ["GITHUB_RUN_ID"],
        "commit_sha": os.environ["GITHUB_SHA"],
        "branch": os.environ["GITHUB_REF_NAME"],
        "timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    output = Path("test-results")
    output.mkdir(exist_ok=True)
    (output / "status.json").write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
    report = f"Test scope: {scope}\n\n" + "".join(
        f"- {job}: {value}\n" for job, value in actual.items()
    )
    (output / "summary.txt").write_text(report, encoding="utf-8")
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        summary.write(report)
    print(report)
    if expected is None:
        raise SystemExit("Missing or invalid CI scope")
    if not passed:
        raise SystemExit(f"Expected job results: {expected}")


if __name__ == "__main__":
    main()
