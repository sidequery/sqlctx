import subprocess
import sys

import pytest

from scripts.docker_smoke_test import SmokeTestError, _require_clean_eof


@pytest.mark.parametrize(
    "after_eof, error", [("pass", None), ("sys.exit(42)", "status 42"), ("time.sleep(30)", "did not shut down")]
)
def test_combined_server_smoke_requires_clean_eof(after_eof, error):
    with subprocess.Popen(
        [sys.executable, "-c", f"import sys, time; sys.stdin.read(); {after_eof}"],
        stdin=subprocess.PIPE,
    ) as process:
        try:
            if error:
                with pytest.raises(SmokeTestError, match=error):
                    _require_clean_eof(process, timeout=0.5 if "sleep" in after_eof else 5)
            else:
                _require_clean_eof(process, timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
