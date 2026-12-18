"""Tests for eval.py: watching a policy play (--iwad: a normal, real-time
game, -rldrive) and the training-style eval. The game tests run headless."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
import torch
import torch.nn as nn

from env.engine import DEFAULT_IWAD
from model import DEFAULT_OBS_FRAMES, DEFAULT_OBS_GRAY, DEFAULT_OBS_OFFSETS, DEFAULT_OBS_SIZE, Policy

HERE = Path(__file__).resolve().parents[1]
PY = sys.executable


@pytest.fixture
def checkpoint(tmp_path) -> Path:
    """A random-weights checkpoint in train.py's format."""
    path = tmp_path / "doom-runner.pt"
    torch.save({"policy": Policy().state_dict(), "iteration": 0, "obs_size": list(DEFAULT_OBS_SIZE), "obs_depth": True, "obs_frames": DEFAULT_OBS_FRAMES,
               "obs_offsets": list(DEFAULT_OBS_OFFSETS), "obs_gray": list(DEFAULT_OBS_GRAY)}, path)
    return path


def play(*args: str, timeout: float = 300) -> subprocess.CompletedProcess:
    """eval.py watching the policy play (--iwad: Freedoom Phase 1)."""
    return subprocess.run([PY, "training/eval.py", "--iwad", str(DEFAULT_IWAD), *args], cwd=HERE,
                          capture_output=True, text=True, timeout=timeout)


def test_wrong_action_count(tmp_path):
    """A checkpoint from another action set is refused before any game starts."""
    policy = Policy()
    policy.policy_head = nn.Linear(512, 12)
    path = tmp_path / "old.pt"
    torch.save({"policy": policy.state_dict(), "obs_size": list(DEFAULT_OBS_SIZE), "obs_depth": True, "obs_frames": DEFAULT_OBS_FRAMES,
               "obs_offsets": list(DEFAULT_OBS_OFFSETS), "obs_gray": list(DEFAULT_OBS_GRAY)}, path)
    p = play("--checkpoint", str(path), "--headless", timeout=120)
    assert p.returncode != 0 and "12 outputs" in p.stderr


@pytest.mark.game
def test_drive_and_quit(checkpoint):
    """The policy drives decision after decision, then --quit-at-end quits."""
    p = play("--checkpoint", str(checkpoint), "--headless", "--max-decisions", "15", "--quit-at-end")
    assert p.returncode == 0, p.stdout[-2000:] + p.stderr[-2000:]
    steps = [l for l in p.stdout.splitlines() if re.match(r"\[watch +\d+\]", l)]
    assert len(steps) == 15 and "stopped after 15 decisions: max decisions" in p.stdout
    # Training's automatic waypoints (training/autowaypoint.py, 2026-12-03): a route was set
    m = re.search(r"waypoints set (\d+), reached \d+", p.stdout)
    assert m and int(m.group(1)) > 0, p.stdout[-2000:]
    # The end-of-drive stats (eval.sh prints them).
    assert "[eval] level FREEDOOM1 1 1: max decisions" in p.stdout, p.stdout[-2000:]
    assert re.search(r"\[eval\]   decisions 15, game time [\d.]+ s", p.stdout)
    assert re.search(r"\[eval\]   sectors gained [+-]\d+.*exit no, died no", p.stdout)
    assert "[eval]   forward " in p.stdout and "[eval]   top actions: PRESS" in p.stdout
    assert "left running" not in p.stdout


@pytest.mark.game
def test_eval_rollouts(checkpoint):
    """eval.py, the training-style eval: every IWAD/map pair plays
    --group-size rollouts with training's rules, --groups pairs at a time,
    and prints one line per pair and an overall one."""
    p = subprocess.run([PY, "training/eval.py", "--checkpoint", str(checkpoint), "--maps", "1 1,1 2", "--group-size", "2",
                        "--groups", "1", "--max-tics", "70", "--device", "cpu", "--headless"],
                       cwd=HERE, capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stdout[-2000:] + p.stderr[-2000:]
    rows = {l.split(" ret ")[0].strip(): l for l in p.stdout.splitlines() if l.startswith("  ")}
    assert set(rows) == {"1 1", "1 2", "all"}, p.stdout
    assert all("(2 rollouts)" in rows[k] for k in ("1 1", "1 2")) and "(4 rollouts)" in rows["all"]
    assert all(int(re.search(r"tics +(\d+)", l).group(1)) <= 70 for l in rows.values()), "the tic limit holds"


def test_threat_log():
    """--threat-every: the hook keeps the threat head's output of the last decision,
    and the log puts it beside the game's truth once a period of game time."""
    sys.path.insert(0, str(HERE / "training"))
    from eval import ThreatLog, threat_line
    policy = Policy()
    lines = []
    calls = []
    log = ThreatLog(policy, 1.0, then=lambda d, res: calls.append(d) or "NEXT", log=lines.append)
    w, h = policy.obs_size
    with torch.no_grad():
        _, _, core = policy(torch.zeros(1, policy.obs_channels, h, w, dtype=torch.uint8), torch.zeros(1, 2))
        want = policy.threat_head(core)[0].numpy()
    assert log.out == pytest.approx(want, abs=1e-6)

    class Res:
        tics = 0
    res = Res()
    d = {"view_foe_dist": 300, "view_foe_rel": -20.0}
    assert log(d, res) == "NEXT" and len(calls) == 1
    log(d, res)
    assert len(lines) == 1, "once a period"
    res.tics = log.tics
    log({"foe_dist": 900, "foe_rel": 350.0}, res)
    assert len(lines) == 2
    assert "in view R20 300" in lines[0] and "none in view, nearest R10 900" in lines[1]
    t = np.array([5.0, 5.0, np.sin(np.radians(30)), np.cos(np.radians(30)), np.log1p(200) / np.log1p(1024)])
    line = threat_line(t, {}, 1024)
    assert "view 0.99 L30 ~200" in line and "no monster in sight" in line
    assert threat_line(t, {"hurt_dist": 40}, 1024).endswith("no monster in sight, damaging floor 40")
