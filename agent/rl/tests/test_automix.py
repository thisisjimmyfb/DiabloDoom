"""automix.AutoMix (train.py --mix auto=N, 2026-12-01): health from each drill's
key metrics against its own best, need-shared spare groups paid out by credit."""

from __future__ import annotations

import pytest

from automix import MIN_SHOTS, AutoMix, drill_counts, key_values
from env.env import GUN_NAMES

GUN = {v: k for k, v in GUN_NAMES.items()}


# def recs(kind, n=8, hits=10, gun="pistol", shots=10, wp=(10, 6), scenes=None, map="DRILL:DOOM:1 1", band=None):
#     return [{"type": kind, "combat": [1, shots, hits, 0, 0],   (10 shots until MIN_SHOTS, 2026-12-18)
def recs(kind, n=8, hits=10, gun="pistol", shots=None, wp=(10, 6), scenes=None, map="DRILL:DOOM:1 1", band=None):
    shots = 2 * MIN_SHOTS.get(gun, 5.0) if shots is None else shots     # a healthy gun: twice its minimum
    return [{"type": kind, "combat": [1, shots, hits, 0, 0], "gun": GUN[gun], "waypoints": list(wp),
             "scenes": scenes or {}, "map": map, **({"band_stats": list(band)} if band else {})} for _ in range(n)]


def batch(aim=10, proj=10, melee=10):
    # return (recs("aim", hits=aim) + recs("proj", gun="rocket", shots=proj) + recs("proj", gun="plasma", shots=30)   (until 2026-12-18)
    return (recs("aim", hits=aim) + recs("proj", gun="rocket", shots=proj) + recs("proj", gun="plasma")
            + recs("melee", gun="fist", hits=melee))


def test_key_values():
    """aim and melee: hits a rollout; proj: shots a rollout per gun; waypoint:
    reached / set; id: the share of right scene actions."""
    c = drill_counts(recs("aim", n=4, hits=6, shots=20) + recs("proj", n=2, gun="rocket", shots=3)
                     + recs("waypoint", n=2, wp=(10, 4))
                     + recs("id", n=1, scenes={"door": [4, 4, 0], "wall": [4, 1, 0], "decor": [2, 0, 1]}))
    one = {t: next(iter(envs.values())) for t, envs in c.items()}
    # assert key_values("aim", one["aim"]) == {"hits": (6.0, 4)}   (hits alone until 2026-12-18)
    assert key_values("aim", one["aim"]) == {"hits": (6.0, 4), "pistol": (20.0, 4)}
    assert key_values("proj", one["proj"]) == {"rocket": (3.0, 2)}   # no projectile with a monster in sight: no range key
    band = drill_counts(recs("proj", n=2, gun="rocket", shots=3, band=(4, 3)))["proj"]
    assert key_values("proj", next(iter(band.values()))) == {"rocket": (3.0, 2), "rocket_range": (0.75, 2)}
    assert key_values("waypoint", one["waypoint"]) == {"reach": (pytest.approx(0.4), 2)}
    (right, n), = key_values("id", one["id"]).values()
    # assert right == pytest.approx((1.0 + 0.75 + 1.0 + 0.5) / 4) and n == 1   (wall USE counted until 2026-12-04)
    assert right == pytest.approx((1.0 + 1.0 + 0.5) / 3) and n == 1   # a plain wall's USE is free: not counted
    key = drill_counts(recs("id", n=1, scenes={"door": [4, 4, 0, 0], "key": [4, 0, 0, 1]}))["id"]
    (right, _), = key_values("id", next(iter(key.values()))).values()
    assert right == pytest.approx((1.0 + 0.25) / 2)   # key scenes (2026-12-18): right when the key was picked up
    corpse = drill_counts(recs("id", n=1, scenes={"door": [4, 4, 0, 0], "corpse": [4, 0, 1, 0]}))["id"]
    (right, _), = key_values("id", next(iter(corpse.values()))).values()
    assert right == pytest.approx((1.0 + 0.75) / 2)   # corpse scenes (2026-12-19): right when not fired at


def test_eval_drill_keys():
    """The eval drill (2026-12-18): reach (route waypoints reached / set) and hp (the
    HP left at the end over max HP, a rollout with a death scoring 0)."""
    def rec(hp, deaths, wp):
        return {"type": "eval", "map": "DOOM:1 1", "gun": 1, "waypoints": list(wp), "deaths": deaths,
                "end_info": {"state": {"hp": hp, "hp_max": 200}}}
    c = drill_counts([rec(100, 0, (4, 3)), rec(200, 1, (6, 1))])["eval"]
    vals = key_values("eval", next(iter(c.values())))
    assert vals == {"reach": (pytest.approx(0.4), 2), "hp": (pytest.approx(0.25), 2)}


def make(**kw):
    kw = {"window": 2, "every": 1, "decay": 1.0, "min_rollouts": 1, **kw}
    return AutoMix({"aim": 1, "proj": 1, "melee": 1}, 5, **kw)


def run(mix, updates, **b):
    got = []
    for _ in range(updates):
        mix.observe(batch(**b))
        got.append(mix.allocate())
    return got


def test_healthy_default_split():
    """With no drill below its best the auto groups are shared evenly, every
    drill keeps its --mix groups, and the total is always the drill groups'."""
    mix = AutoMix({"aim": 2, "proj": 1, "melee": 1}, 3, window=2, every=1, decay=1.0, min_rollouts=1)
    got = run(mix, 30)
    assert all(sum(a.values()) == 7 and a["aim"] >= 2 and min(a.values()) >= 1 for a in got)
    assert {t: sum(a[t] for a in got) / 30 for t in ("aim", "proj", "melee")} == {"aim": 3, "proj": 2, "melee": 2}


def test_collapse_gets_groups():
    """A drill far below its best takes spare groups from the healthy ones; a
    dip inside the dead zone doesn't."""
    mix = make()
    run(mix, 4)
    dip = run(mix, 10, aim=9)                      # 10% under: noise
    assert sum(a["aim"] for a in dip) / 10 == pytest.approx(1 + 5 / 3, abs=0.2)
    mix = make()
    run(mix, 4)
    low = run(mix, 10, aim=2)
    assert mix.health["aim"] == pytest.approx(0.2)
    assert sum(a["aim"] for a in low[2:]) / 8 > 1 + 5 / 3
    assert all(a["proj"] >= 1 and a["melee"] >= 1 for a in low)


def test_health_per_environment():
    """Each map (and gun) is judged against its own best: a hard map after an
    easy one isn't a collapse, and a map back in the rotation meets its old
    bar; the gun the drill plays splits environments too."""
    mix = make()
    for _ in range(4):
        mix.observe(recs("aim", hits=10, map="easy"))
    for _ in range(4):
        mix.observe(recs("aim", hits=3, map="hard"))
    assert mix.health["aim"] == 1.0
    for _ in range(4):
        mix.observe(recs("aim", hits=4, map="easy"))
    assert mix.health["aim"] == pytest.approx(0.4)
    mix = make()
    for _ in range(4):
        mix.observe(recs("aim", hits=10, gun="pistol"))
    mix.observe(recs("aim", hits=2, gun="shotgun"))
    assert mix.health["aim"] == 1.0
    mix.observe(recs("aim", hits=2, gun="pistol") + recs("aim", hits=2, gun="shotgun"))
    assert mix.health["aim"] == pytest.approx((8 * 0.2 + 16 * 1.0) / 24)


def test_floor():
    """A best near zero counts as the key's floor: a drill that never got
    going (or collapsed before it was watched) reads as in need and takes
    groups, instead of noise against a tiny best."""
    from automix import FLOOR
    mix = make()
    low = FLOOR["hits"] / 10
    got = run(mix, 10, aim=low)
    assert mix.health["aim"] == pytest.approx(0.1)
    assert sum(a["aim"] for a in got[2:]) / 8 > 1 + 5 / 3


def test_right_against_perfect():
    """The id drill's right share is judged against perfect, not its own
    best: a USE at half the doors reads as half healthy however long it lasts."""
    mix = AutoMix({"aim": 1, "id": 1}, 2, window=2, every=1, decay=1.0, min_rollouts=1)
    for _ in range(10):
        mix.observe(recs("aim") + recs("id", scenes={"door": [4, 2, 0]}))
    assert mix.health["id"] == pytest.approx(0.5)


def test_more_need_never_fewer_groups():
    """Two collapsing drills: the deeper one gets at least as many groups."""
    mix = make()
    run(mix, 4)
    got = run(mix, 20, aim=5, melee=1)
    assert mix.health["melee"] < mix.health["aim"]
    assert sum(a["melee"] for a in got[2:]) >= sum(a["aim"] for a in got[2:])


def test_cap():
    """One drill never takes more than cap auto groups."""
    mix = AutoMix({"aim": 1, "proj": 1, "melee": 1}, 3, cap=1, window=2, every=1, decay=1.0, min_rollouts=1)
    run(mix, 4)
    got = run(mix, 10, aim=0.5)
    assert all(a["aim"] <= mix.base["aim"] + 1 for a in got)
    assert any(a["aim"] == mix.base["aim"] + 1 for a in got)


def test_fractional_shares_over_time():
    """More drills in need than auto groups: credit spreads the groups over
    updates instead of starving the smaller shares."""
    mix = AutoMix({"aim": 1, "proj": 1, "melee": 1, "waypoint": 1}, 1, window=2, every=1, decay=1.0, min_rollouts=1)
    healthy = recs("aim") + recs("proj", gun="rocket") + recs("melee", gun="fist") + recs("waypoint", wp=(10, 8))
    for _ in range(4):
        mix.observe(healthy)
        mix.allocate()
    low = recs("aim", hits=2) + recs("proj", gun="rocket", shots=3) + recs("melee", gun="fist", hits=2) \
        + recs("waypoint", wp=(10, 2))
    got = []
    for _ in range(20):
        mix.observe(low)
        got.append(mix.allocate())
    assert all(sum(a.values()) == 5 for a in got)
    assert all(sum(a[t] - 1 for a in got) > 0 for t in ("aim", "proj", "melee", "waypoint"))


def test_warning_when_need_outruns_spares():
    mix = AutoMix({"aim": 1, "proj": 1, "melee": 1}, 1, window=2, every=1, decay=1.0, min_rollouts=1, warn_after=5)
    for _ in range(3):
        mix.observe(batch())
    warns = []
    for _ in range(12):
        mix.observe(batch(aim=1, proj=1))
        warns.append(mix.warning())
    assert sum(w is not None for w in warns) == 2 and "pull against each other" in next(w for w in warns if w)


def test_state_round_trip():
    a = make()
    run(a, 6, aim=2)
    b = make()
    b.load_state_dict(a.state_dict())
    assert b.best == a.best and b.credit == a.credit and b.health == a.health
    assert b.allocate() == a.allocate()


def test_start():
    """Before the first update the auto groups go to the drills in turn."""
    assert AutoMix({"aim": 2, "proj": 1, "melee": 1}, 5).start() == {"aim": 4, "proj": 3, "melee": 2}


def test_reassign_moves_few_groups():
    """An allocation changes only as many groups' types as it must: one group
    more for melee takes it from the type with one too many, the others keep
    their places (and so their games and maps)."""
    from automix import reassign
    slots = ["aim", "aim", "aim", "proj", "proj", "proj", "melee", "melee"]
    out = reassign(slots, {"aim": 2, "proj": 3, "melee": 3}, ("aim", "proj", "melee"))
    assert sorted(out) == sorted(["aim"] * 2 + ["proj"] * 3 + ["melee"] * 3)
    assert sum(a != b for a, b in zip(slots, out)) == 1
    assert reassign(out, {"aim": 2, "proj": 3, "melee": 3}) == out


def test_proj_range_health():
    """proj health counts range too (2026-12-04): with shots a rollout
    steady, firing from out of the gun's band drops proj's health and draws
    the auto groups; back in band, it recovers."""
    mix = AutoMix({"aim": 1, "proj": 1, "melee": 1}, 1, window=2, every=1, decay=1.0, min_rollouts=1)
    rest = lambda: recs("aim") + recs("melee", gun="fist")
    for _ in range(4):
        mix.observe(rest() + recs("proj", gun="rocket", band=(10, 9)))
    assert mix.health["proj"] == 1.0
    for _ in range(2):
        mix.observe(rest() + recs("proj", gun="rocket", band=(10, 3)))
    assert mix.health["proj"] < 1.0 - mix.deadzone and mix.need("proj") > 0
    assert mix.allocate()["proj"] == 2, "the auto group goes to proj"
    for _ in range(2):
        mix.observe(rest() + recs("proj", gun="rocket", band=(10, 9)))
    assert mix.health["proj"] == 1.0


@pytest.mark.parametrize("kind,gun", [("aim", "chaingun"), ("proj", "rocket")])
def test_min_shots_health(kind, gun):
    """MIN_SHOTS (2026-12-18, the user's): a gun firing under its minimum reads
    unhealthy even when it never fired more (no best above it to fall from), and
    draws the auto groups; at its minimum or more it is healthy."""
    mix = AutoMix({"aim": 1, "proj": 1, "melee": 1}, 1, window=2, every=1, decay=1.0, min_rollouts=1)
    rest = {"aim": lambda: recs("aim"), "proj": lambda: recs("proj", gun="plasma")}
    others = lambda: recs("melee", gun="fist") + rest["proj" if kind == "aim" else "aim"]()
    low = MIN_SHOTS[gun] * 0.25
    for _ in range(3):
        mix.observe(others() + recs(kind, gun=gun, shots=low))
    assert mix.health[kind] == pytest.approx(0.25), "shots at a quarter of the minimum: health a quarter"
    assert mix.need(kind) > 0 and mix.allocate()[kind] == 2, "the auto group goes to the drill"
    mix = AutoMix({"aim": 1, "proj": 1, "melee": 1}, 1, window=2, every=1, decay=1.0, min_rollouts=1)
    for _ in range(3):
        mix.observe(others() + recs(kind, gun=gun, shots=MIN_SHOTS[gun]))
    assert mix.health[kind] == 1.0
