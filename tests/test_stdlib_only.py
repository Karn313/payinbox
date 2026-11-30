"""`import payinbox` must not load any third-party package."""

import os
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
FORBIDDEN = ["fastapi", "starlette", "pydantic", "httpx", "redis", "pymongo"]


def test_import_loads_no_third_party_modules():
    code = f"import sys, payinbox; print([m for m in {FORBIDDEN} if m in sys.modules])"
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "PYTHONPATH": str(SRC)},
        capture_output=True,
        check=False,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"
