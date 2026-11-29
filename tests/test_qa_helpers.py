"""Offline Windows PowerShell display of recorded backend answers."""
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(not shutil.which("powershell.exe"), reason="requires Windows PowerShell")
@pytest.mark.parametrize("name,labels", [
    ("MS-01", ["words: fan, off, rpm", "ranked: no", "Rows"]),
    ("OS-01", ["Buckets"]),
    ("TH-F-down", ["EXECUTION FAILED", "endpoint_unreachable"]),
    ("PR-01", ["Series"]),
    ("OS-15", ["Result 1 of 2", "Result 2 of 2"]),
])
def test_offline_qa_display(name, labels):
    root = Path(__file__).resolve().parents[1]
    script = f". ./scripts/qa_helpers.ps1; Ask-Agent -FromFile ./tests/fixtures/live/{name}.json"
    run = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                         cwd=root, capture_output=True, timeout=30)
    assert run.returncode == 0, run.stderr
    for label in labels:
        assert label.encode() in run.stdout
