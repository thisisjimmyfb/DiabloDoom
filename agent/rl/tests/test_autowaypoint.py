"""training/autowaypoint.py (2026-12-03, drive.py's own before): training's
automatic waypoints for a driven game, as drive.DriveConfig.before_action."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from autowaypoint import AutoWaypoints
from env.env import EnvConfig


def test_route_mode():
    """corner: WAYPOINTS ROUTE when no waypoint or route is set; none while one
    runs; a second's wait after one that built nothing; at once after one ends."""
    cfg = EnvConfig()
    aw = AutoWaypoints("corner", cfg=cfg)
    res = SimpleNamespace(tics=0)
    assert aw({}, res).startswith("WAYPOINTS ROUTE")
    res.tics = 1
    assert aw({}, res) is None, "none built: wait"
    res.tics = cfg.waypoint_gap
    assert aw({}, res).startswith("WAYPOINTS ROUTE")
    res.tics += 1
    assert aw({"waypoint": [1, 2], "route": [0, 3]}, res) is None, "one running"
    res.tics += 1
    assert aw({}, res).startswith("WAYPOINTS ROUTE"), "it ended: the next at once"


def test_exit_mode():
    """exit (2026-12-19, eval's default): WAYPOINTS ROUTE EXIT, on corner's schedule."""
    cfg = EnvConfig()
    aw = AutoWaypoints("exit", cfg=cfg)
    res = SimpleNamespace(tics=0)
    assert aw({}, res).startswith("WAYPOINTS ROUTE EXIT ")
    res.tics = 1
    assert aw({}, res) is None, "none built: wait"
    assert not AutoWaypoints("corner", cfg=cfg)({}, res).startswith("WAYPOINTS ROUTE EXIT")


def test_random_mode():
    """random: WAYPOINT RANDOM waypoint_gap tics after the last was reached."""
    cfg = EnvConfig()
    aw = AutoWaypoints("random", seed=1, cfg=cfg)
    res = SimpleNamespace(tics=10 ** 6)
    assert aw({}, res).startswith("WAYPOINT RANDOM")
    res.tics += 1
    assert aw({"waypoint": [1, 2]}, res) is None
    res.tics += 1
    assert aw({}, res) is None, "just reached: the gap first"
    res.tics += cfg.waypoint_gap
    assert aw({}, res).startswith("WAYPOINT RANDOM")


def test_mode_checked():
    with pytest.raises(ValueError):
        AutoWaypoints("view")
