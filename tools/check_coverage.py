"""Fail unless every module of the integration is covered above the threshold (fail_under in pyproject.toml).

Reads the .coverage file that `pytest --cov` leaves behind; tools/check.sh runs both. Coverage's own fail_under looks at
the total only, where a new module without tests hardly shows.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import coverage


def main() -> int:
    data = coverage.Coverage()
    data.load()
    threshold = float(data.get_option("report:fail_under"))
    with tempfile.TemporaryDirectory() as directory:
        report = Path(directory) / "coverage.json"
        data.json_report(outfile=str(report))
        files = json.loads(report.read_text(encoding="utf-8"))["files"]
    covered = {path: file["summary"]["percent_covered"] for path, file in files.items()}
    low = {path: percent for path, percent in covered.items() if percent <= threshold}
    for path, percent in sorted(low.items()):
        print(f"{path}: {percent:.2f}% covered, not above {threshold:g}%")
    if not low:
        print(f"all {len(covered)} modules are covered above {threshold:g}%")
    return 1 if low else 0


if __name__ == "__main__":
    sys.exit(main())
