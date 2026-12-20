"""Automatic waypoints for a driven game (2026-12-03; drive.py's own until then):
training's stand-in for the VLM, a training-only concept. The engine picks them
from its whole map (its path grid, rooms the player never saw), so production
(the farm's drive.py) never sets them: there the VLM's waypoints alone guide
the policy. eval.py --iwad plugs one in as drive.DriveConfig.before_action.

On the training env's schedule (EnvConfig): "exit" (2026-12-19, the default; the
eval drill's) a route to the level's exit, first to a key the player lacks that
opens the way, else to the nearest unvisited room (WAYPOINTS ROUTE EXIT: done
when its key is picked up too); "corner" (2026-11-29, the default until then)
a route, the engine's WAYPOINTS ROUTE (RL_RouteTick: the next point on reaching
one, back on course after a fall, done once its room is visited), a new one
when none is active, a second's wait when none was built; "random" a random
point of a neighbouring sector (WAYPOINT RANDOM), waypoint_gap tics after the
last was reached (and every waypoint_every tics, when set).
"""

from __future__ import annotations

import numpy as np

from env.env import EnvConfig


class AutoWaypoints:
    """drive.DriveConfig.before_action: the waypoint command to send with this
    decision's action, or None."""

    def __init__(self, mode: str = "corner", seed: int = 0, cfg: EnvConfig | None = None):
        # if mode not in ("corner", "random"):   (before "exit", 2026-12-19)
        if mode not in ("exit", "corner", "random"):
            raise ValueError(f"waypoint mode {mode!r}: exit, corner or random")
        self.cfg = cfg or EnvConfig()
        # self.route = mode == "corner"   (before 2026-12-19)
        self.route = mode in ("exit", "corner")
        self.exit = mode == "exit"
        self.rng = np.random.default_rng(seed)
        self.tic = -10 ** 9               # no new one before this tic (route) / the last asked or reached (random)
        self.had = False                  # a waypoint was set at the last decision

    def __call__(self, d: dict, res) -> str | None:
        cfg, wp = self.cfg, d.get("waypoint")
        if self.had and wp is None:
            self.tic = res.tics           # reached (or cleared): the next one's wait starts now
        self.had = wp is not None
        if self.route:
            if wp is None and d.get("route") is None and res.tics >= self.tic:
                self.tic = res.tics + cfg.waypoint_gap        # none built: try again in a second
                # return f"WAYPOINTS ROUTE {int(cfg.waypoint_corner_max)}"   (before 2026-12-19)
                return f"WAYPOINTS ROUTE{' EXIT' if self.exit else ''} {int(cfg.waypoint_corner_max)}"
            return None
        if (wp is None or cfg.waypoint_every > 0) and \
                res.tics - self.tic >= (cfg.waypoint_gap if wp is None else cfg.waypoint_every):
            self.tic = res.tics
            return f"WAYPOINT RANDOM {int(self.rng.integers(0, 2 ** 31))} {int(cfg.waypoint_min)}"
        return None
