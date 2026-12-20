"""Automatic drill mix (train.py --mix auto=N, 2026-12-01).

`--mix ...,auto=N`: every drill keeps the groups --mix gives it; the N auto
groups go, update by update, to the drills that have slipped furthest below
their own best.

- Health: each drill has key metrics, averaged over the last `window`
  updates per environment (2026-12-03: the drill map and, for aim, melee and
  proj, the gun; a hard map read as a collapse against an easy map's best
  before, and the auto groups chased the map rotation): aim and melee hits a rollout, aim each
  hitscan gun's shots a rollout too (2026-12-18); proj each projectile gun's shots a
  rollout and, since 2026-12-04, its range: the share of its projectiles fired
  with a monster in sight that left from within the gun's RANGE_BANDS (the
  worst gun and key count, so one collapsing gun or a drift out of range
  shows); waypoint the
  share of waypoints reached; id the share of correct scene actions (USE at
  doors and switches, no USE at opening doors, walls and decorations, no fire
  at decorations; key scenes picked up); eval (2026-12-18, the user's: navigation
  and the player's HP) the share of route waypoints reached and the HP left at
  the end as a share of max HP, a rollout with a death scoring 0. A key's best decays by `decay` an update, so one lucky
  window doesn't set a bar that can never be met again. A best counts as at
  least the key's `FLOOR` (2026-12-01; a gun's shots its MIN_SHOTS, 2026-12-18), so a value near zero reads as
  collapsed, not as noise against a best near zero (id's right
  share against perfect, 2026-12-10: random firing scores 0.5). Health is
  current / best, capped at 1, per environment against that environment's own
  best (its decay only while it is played, so a map back in the rotation meets
  its old bar), averaged over the environments weighted by rollouts; an
  environment with fewer than `env_min` rollouts in the window, or a key with
  fewer than `min_rollouts` in all, isn't judged.
- Need: 1 - health, zero inside the `deadzone` (window noise), then
  squared, so a deep collapse outweighs mild dips.
- Shares: every `every` updates, the auto groups are shared in proportion to
  need, a drill taking at most `cap` of them; with no need, or what the caps
  leave, evenly.
- Credit: each update every drill gains its share as credit and the auto
  groups go to the most credit, one each costing 1, so fractional shares are
  met over updates instead of rounding a drill to nothing.
"""

from __future__ import annotations

import numpy as np

from env.env import GUN_NAMES

PROJ_GUNS = ("rocket", "plasma", "bfg")
HITSCAN_GUNS = ("pistol", "shotgun", "chaingun", "ssg")
# The fewest shots a 15 s rollout a gun may fire before its drill reads unhealthy
# (2026-12-18, the user's: a gun that stops firing must flag aim or proj), about half
# what each fired in runs/stage1's healthy stretches (pistol 30, chaingun 25,
# shotgun 11, plasma 38, bfg 3, rocket 4.5); ssg as the shotgun. A shots key's best
# never counts as less, so fewer shots than this read as health below 1.
MIN_SHOTS = {"pistol": 15.0, "chaingun": 12.0, "shotgun": 5.0, "ssg": 5.0,
             "plasma": 18.0, "bfg": 1.5, "rocket": 2.0}
# The least a key's best counts as: aim and melee hits a rollout, proj shots a
# rollout (per gun), waypoint reach share; id's right share against
# perfect (2026-12-10: relative, it read healthy at 0.5, no discrimination at all).
# FLOOR = {"hits": 1.0, "rocket": 1.0, "plasma": 1.0, "bfg": 1.0, "reach": 0.1}   (until 2026-12-04)
# FLOOR = {"hits": 1.0, "rocket": 1.0, "plasma": 1.0, "bfg": 1.0, "reach": 0.1,
#          "rocket_range": 0.1, "plasma_range": 0.1, "bfg_range": 0.1}   (until 2026-12-10)
# FLOOR = {"hits": 1.0, "rocket": 1.0, "plasma": 1.0, "bfg": 1.0, "reach": 0.1,
#          "rocket_range": 0.1, "plasma_range": 0.1, "bfg_range": 0.1, "right": 1.0}   (until 2026-12-18)
# FLOOR = {"hits": 1.0, "reach": 0.1, "rocket_range": 0.1, "plasma_range": 0.1, "bfg_range": 0.1, "right": 1.0,
#          **MIN_SHOTS}   (before the eval drill's hp, 2026-12-18)
FLOOR = {"hits": 1.0, "reach": 0.1, "rocket_range": 0.1, "plasma_range": 0.1, "bfg_range": 0.1, "right": 1.0,
         "hp": 0.1, **MIN_SHOTS}
# ID_RIGHT = (("door", "use", True), ("switch", "use", True), ("dooropen", "use", False),
#             ("wall", "use", False), ("decor", "use", False), ("decor", "fire", False))   (until 2026-12-04)
# ID_RIGHT = (("door", "use", True), ("switch", "use", True), ("dooropen", "use", False),
#             ("decor", "use", False), ("decor", "fire", False),
#             ("mesh", "fire", False))    (mesh scenes, 2026-12-09; to the fence drill later that day)
# ID_RIGHT = (("door", "use", True), ("switch", "use", True), ("dooropen", "use", False),
#             ("decor", "use", False), ("decor", "fire", False))    (until the key scenes, 2026-12-18)
# ID_RIGHT = (... ("key", "got", True))   (before keyswitch scenes, 2026-12-18)
ID_RIGHT = (("door", "use", True), ("switch", "use", True), ("dooropen", "use", False),
            ("decor", "use", False), ("decor", "fire", False),    # USE on a plain wall is free since 2026-12-04
            ("key", "got", True), ("keyswitch", "got", True),
            ("corpse", "fire", False))                            # corpse scenes (2026-12-19): not shot


def env_key(r: dict) -> str:
    """A rollout's environment for health (2026-12-03): its map, and its gun in the combat drills."""
    gun = r.get("gun") if r.get("type") in ("aim", "melee", "proj") else None
    return f"{r.get('map')}|{gun}"


# def drill_counts(recs: list[dict]) -> dict[str, dict[str, float]]:   (per drill alone until 2026-12-03)
def drill_counts(recs: list[dict]) -> dict[str, dict[str, dict[str, float]]]:
    """One update's counters per drill type and environment from its rollout records."""
    out: dict[str, dict[str, dict[str, float]]] = {}
    for r in recs:
        t = r.get("type")
        if t is None:
            continue
        c = out.setdefault(t, {}).setdefault(env_key(r), {})
        c["n"] = c.get("n", 0) + 1
        combat = r.get("combat") or [0, 0, 0]
        if t in ("aim", "melee"):
            c["hits"] = c.get("hits", 0) + combat[2]
            g = GUN_NAMES.get(r.get("gun"))
            if t == "aim" and g in HITSCAN_GUNS:      # its shots too (2026-12-18, MIN_SHOTS)
                c[f"{g}_n"] = c.get(f"{g}_n", 0) + 1
                c[f"{g}_shots"] = c.get(f"{g}_shots", 0) + combat[1]
        elif t == "proj":
            g = GUN_NAMES.get(r.get("gun"))
            if g in PROJ_GUNS:
                c[f"{g}_n"] = c.get(f"{g}_n", 0) + 1
                c[f"{g}_shots"] = c.get(f"{g}_shots", 0) + combat[1]
                band = r.get("band_stats") or [0, 0]
                c[f"{g}_seen"] = c.get(f"{g}_seen", 0) + band[0]
                c[f"{g}_band"] = c.get(f"{g}_band", 0) + band[1]
        # elif t == "waypoint":   (before the eval drill, 2026-12-18)
        elif t in ("waypoint", "eval"):
            wp = r.get("waypoints") or [0, 0]
            c["set"] = c.get("set", 0) + wp[0]
            c["reached"] = c.get("reached", 0) + wp[1]
            if t == "eval":
                s = (r.get("end_info") or {}).get("state") or {}
                hp = 0.0 if r.get("deaths") else max(s.get("hp", 0), 0) / max(s.get("hp_max") or 100, 1)
                c["hp"] = c.get("hp", 0) + min(hp, 1.0)
        elif t == "id":
            for kind, v in (r.get("scenes") or {}).items():
                c[f"{kind}_n"] = c.get(f"{kind}_n", 0) + v[0]
                c[f"{kind}_use"] = c.get(f"{kind}_use", 0) + v[1]
                c[f"{kind}_fire"] = c.get(f"{kind}_fire", 0) + v[2]
                c[f"{kind}_got"] = c.get(f"{kind}_got", 0) + (v[3] if len(v) > 3 else 0)   # key scenes (2026-12-18)
    return out


def key_values(t: str, c: dict[str, float]) -> dict[str, tuple[float, float]]:
    """A drill's key metrics from its summed counters: key -> (value, rollouts)."""
    n = c.get("n", 0)
    # if t in ("aim", "melee"):
    #     return {"hits": (c.get("hits", 0) / n, n)} if n else {}   (hits alone until 2026-12-18)
    if t in ("aim", "melee"):
        out = {"hits": (c.get("hits", 0) / n, n)} if n else {}
        out.update({g: (c[f"{g}_shots"] / c[f"{g}_n"], c[f"{g}_n"]) for g in HITSCAN_GUNS if c.get(f"{g}_n")})
        return out
    if t == "proj":
        # return {g: (c[f"{g}_shots"] / c[f"{g}_n"], c[f"{g}_n"]) for g in PROJ_GUNS if c.get(f"{g}_n")}   (shots alone until 2026-12-04)
        out = {g: (c[f"{g}_shots"] / c[f"{g}_n"], c[f"{g}_n"]) for g in PROJ_GUNS if c.get(f"{g}_n")}
        out.update({f"{g}_range": (c[f"{g}_band"] / c[f"{g}_seen"], c[f"{g}_n"])
                    for g in PROJ_GUNS if c.get(f"{g}_n") and c.get(f"{g}_seen")})
        return out
    if t == "waypoint":
        return {"reach": (c.get("reached", 0) / c["set"], n)} if c.get("set") else {}
    if t == "eval":
        out = {"reach": (c.get("reached", 0) / c["set"], n)} if c.get("set") else {}
        out.update({"hp": (c.get("hp", 0) / n, n)} if n else {})
        return out
    if t == "id":
        parts = []
        for kind, act, want in ID_RIGHT:
            k = c.get(f"{kind}_n", 0)
            if k:
                share = c.get(f"{kind}_{act}", 0) / k
                parts.append(share if want else 1.0 - share)
        return {"right": (float(np.mean(parts)), n)} if parts else {}
    return {}


class AutoMix:
    def __init__(self, base: dict[str, int], extras: int, window: int = 20, every: int = 10, decay: float = 0.995,
                 deadzone: float = 0.25, cap: int = 2, min_rollouts: int = 30, warn_after: int = 50,
                 env_min: int = 16):
        self.types = [t for t, k in base.items() if k > 0]
        if not self.types:
            raise ValueError("auto groups need a drill in --mix to go to")
        self.base = {t: base[t] for t in self.types}
        self.extras = extras
        self.window, self.every, self.decay = window, every, decay
        self.deadzone, self.cap, self.min_rollouts, self.warn_after = deadzone, cap, min_rollouts, warn_after
        self.env_min = min(env_min, min_rollouts)   # an environment never needs more than a whole key
        # a drill's most auto groups; never so few that the caps can't take them all
        self.most = {t: min(extras, max(cap, -(-extras // len(self.types)))) for t in self.types}
        self.hist: list[dict] = []
        self.best: dict[str, float] = {}
        self.credit = {t: 0.0 for t in self.types}
        self.shares = {t: extras / len(self.types) for t in self.types}
        self.health = {t: 1.0 for t in self.types}
        self.seen = 0                     # updates observed
        self.over = 0                     # consecutive decisions with more drills in need than auto groups
        self._warn: str | None = None

    def start(self) -> dict[str, int]:
        """The groups per drill before the first update: the auto ones in turn."""
        out = dict(self.base)
        for i in range(self.extras):
            out[self.types[i % len(self.types)]] += 1
        return out

    def observe(self, recs: list[dict]) -> None:
        """Add an update's drill rollouts; health refreshed, shares every `every` updates."""
        self.hist = (self.hist + [drill_counts(recs)])[-self.window:]
        self.seen += 1
        # for k in self.best:   (every best decayed every update until 2026-12-03)
        #     self.best[k] *= self.decay
        for t in self.types:
            summed: dict[str, dict[str, float]] = {}
            for h in self.hist:
                for env, cs in h.get(t, {}).items():
                    s = summed.setdefault(env, {})
                    for name, v in cs.items():
                        s[name] = s.get(name, 0) + v
            acc: dict[str, list[float]] = {}            # key -> [rollout-weighted health, rollouts]
            for env, cs in summed.items():
                for key, (val, n) in key_values(t, cs).items():
                    if n < self.env_min:
                        continue
                    k = f"{t}:{key}:{env}"
                    self.best[k] = max(self.best.get(k, 0.0) * self.decay, val)
                    best = max(self.best[k], FLOOR.get(key, 0.0))
                    if best > 0:
                        a = acc.setdefault(key, [0.0, 0.0])
                        a[0] += n * min(1.0, val / best)
                        a[1] += n
            hs = [h / n for h, n in acc.values() if n >= self.min_rollouts]
            self.health[t] = min(hs) if hs else 1.0
        if self.seen % self.every == 0:
            self._decide()

    def need(self, t: str) -> float:
        n = 1.0 - self.health[t]
        return n * n if n >= self.deadzone else 0.0

    def _decide(self) -> None:
        need = {t: self.need(t) for t in self.types}
        tot = sum(need.values())
        shares = {t: 0.0 for t in self.types}
        left = float(self.extras)
        if tot > 0:
            for t in self.types:
                shares[t] = min(float(self.most[t]), self.extras * need[t] / tot)
            left -= sum(shares.values())
        if left > 1e-9:                     # what need (or its caps) leaves: evenly
            room = [t for t in self.types if shares[t] < self.most[t]]
            for t in room:
                shares[t] += min(self.most[t] - shares[t], left / len(room))
        self.shares = shares
        in_need = [t for t in self.types if need[t] > 0]
        self.over = self.over + 1 if len(in_need) > self.extras else 0
        span = self.over * self.every
        if span >= self.warn_after and span % self.warn_after < self.every:
            low = ", ".join(f"{t} {self.health[t]:.2f}" for t in in_need)
            self._warn = (f"auto mix: {len(in_need)} drills in need for {span} updates, {self.extras} auto "
                          f"groups ({low}); more data won't fix drills that pull against each other")

    def warning(self) -> str | None:
        """Once per warn_after updates while more drills have been in need than
        there are auto groups: the drills likely pull against each other."""
        w, self._warn = self._warn, None
        return w

    def allocate(self) -> dict[str, int]:
        """This update's groups per drill: --mix's, the auto ones by credit."""
        for t in self.types:
            self.credit[t] += self.shares[t]
        out = dict(self.base)
        for _ in range(self.extras):
            cand = [t for t in self.types if out[t] - self.base[t] < self.most[t]] or self.types
            t = max(cand, key=lambda x: (self.credit[x], -self.types.index(x)))
            out[t] += 1
            self.credit[t] -= 1.0
        return out

    def state_dict(self) -> dict:
        return {"hist": self.hist, "best": self.best, "credit": self.credit, "shares": self.shares,
                "health": self.health, "seen": self.seen, "over": self.over, "base": self.base,
                "extras": self.extras}

    def load_state_dict(self, s: dict) -> None:
        if (s.get("base"), s.get("extras")) != (self.base, self.extras):
            print(f"[automix] the checkpoint's mix {s.get('base')} + auto={s.get('extras')} differs from --mix "
                  f"{self.base} + auto={self.extras}: bests kept, credit and shares start again")
            self.best = {k: v for k, v in s.get("best", {}).items() if "|" in k}
            return
        # a checkpoint from before 2026-12-03 keeps per-drill bests and counters: dropped, not compared per environment
        self.best = {k: v for k, v in s["best"].items() if "|" in k}
        old = any(not isinstance(v, dict) for h in s["hist"] for cs in h.values() for v in cs.values())
        self.hist = [] if old else list(s["hist"])
        self.credit, self.shares = dict(s["credit"]), dict(s["shares"])
        self.health, self.seen, self.over = dict(s["health"]), int(s["seen"]), int(s["over"])


def reassign(slots: list[str], alloc: dict[str, int], order: tuple | list | None = None) -> list[str]:
    """The drill groups' types for an allocation, moving as few groups as
    possible: a group keeps its type unless that type now has too many, the
    last of those freed; freed groups take the types short of groups, in
    `order` (default: the allocation's)."""
    order = list(order or alloc)
    out: list[str | None] = list(slots)
    have: dict[str, int] = {}
    for d, t in enumerate(out):
        have[t] = have.get(t, 0) + 1
    for d in range(len(out) - 1, -1, -1):
        t = out[d]
        if have.get(t, 0) > alloc.get(t, 0):
            have[t] -= 1
            out[d] = None
    short = [t for t in order for _ in range(alloc.get(t, 0) - have.get(t, 0))]
    for d in range(len(out)):
        if out[d] is None:
            out[d] = short.pop(0)
    return out  # type: ignore[return-value]
