import json
import shutil
import subprocess
from pathlib import Path

import pytest


def test_slow_network_does_not_block_local_controls_or_dialogs():
    from dola_pool.identity.login.providers import default_registry
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required")
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [node, str(root / "tests/ui_responsiveness_harness.cjs"), str(root / "web/index.html"),
         json.dumps(default_registry().catalog())],
        capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert result.returncode == 0, result.stderr
