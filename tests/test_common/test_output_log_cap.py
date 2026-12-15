"""Plain output logs in ``logs/`` are capped; everyone else's files are not.

Run in a real child process, because what matters is the descriptor launchd
hands over: the process keeps writing to it after the file is emptied.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX descriptors")

CHILD = """
import logging, sys
from fleet_manager.common import logging_config as lc
lc.OUTPUT_LOG_MAX_BYTES = 1000
lc.setup_logging(data_dir=sys.argv[1], log_name=sys.argv[2])
if sys.argv[3] == "rollover":
    print("x" * 99 + "\\n" * 1, end="", flush=True)
    for _ in range(20):
        print("y" * 99, flush=True)
    logging.getLogger().handlers[-1].doRollover()
print("after", flush=True)
"""


def _run(tmp_path, out, *, name="herd", when="startup", mode="ab"):
    with open(out, mode) as f:
        subprocess.run(
            [sys.executable, "-c", CHILD, str(tmp_path), name, when], stdout=f, check=True
        )


@pytest.fixture
def logs(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    return d


OLD = b"".join(b"%098d\n" % i for i in range(50))  # 4,950 bytes


def test_oversized_log_keeps_its_newest_lines_and_stays_writable(tmp_path, logs):
    out = logs / "launchd-herd.out"
    out.write_bytes(OLD)
    _run(tmp_path, out)
    assert out.read_bytes() == b"after\n"
    kept = (logs / "launchd-herd.out.1").read_bytes()
    assert 0 < len(kept) <= 1000
    assert OLD.endswith(kept) and len(kept) % 99 == 0  # whole lines


def test_daily_rollover_caps_too(tmp_path, logs):
    out = logs / "launchd-herd.out"
    _run(tmp_path, out, when="rollover")
    assert out.read_bytes() == b"after\n"
    assert (logs / "launchd-herd.out.1").exists()


def test_small_log_is_left_alone(tmp_path, logs):
    out = logs / "launchd-herd.out"
    out.write_bytes(b"short\n")
    _run(tmp_path, out)
    assert out.read_bytes() == b"short\nafter\n"
    assert not (logs / "launchd-herd.out.1").exists()


def test_output_redirected_elsewhere_is_not_touched(tmp_path, logs):
    out = tmp_path / "mine.log"
    out.write_bytes(OLD)
    _run(tmp_path, out)
    assert out.read_bytes() == OLD + b"after\n"


def test_a_writer_that_does_not_append_is_not_truncated(tmp_path, logs):
    # It would carry on at its old offset and leave a hole of zeros.
    out = logs / "launchd-herd.out"
    _run(tmp_path, out, when="rollover", mode="wb")
    assert out.stat().st_size > 1000 and b"\0" not in out.read_bytes()


@pytest.mark.parametrize(("name", "capped"), [("herd-node", True), ("herd", False)])
def test_only_the_node_caps_the_mlx_logs(tmp_path, logs, name, capped):
    mlx = logs / "mlx-server-11441.log"
    mlx.write_bytes(OLD)
    _run(tmp_path, os.devnull, name=name)
    assert mlx.stat().st_size == (0 if capped else len(OLD))
