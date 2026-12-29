"""Tests for model.py, the pieces train.py, rollout.py and learn.py share
(SPEC.md §7.1, §7.4): IWAD/group allocation and map rotation, progress
saves, tic budgets, checkpoint I/O and checkpoint upgrades. No game
instances."""

from __future__ import annotations

from pathlib import Path

import pytest

import numpy as np
import torch

from model import (FRONTIER_SLOT, SAVE_SLOT, Frontier, Policy, allocate_groups, capture_dirs, capture_group_dirs,
                   CKPT_NAME, load_latest_checkpoint, restore_rng, rng_state, save_checkpoint)

MAPS = ["1 1", "1 2", "1 3", "1 4"]
REPO = Path(__file__).resolve().parents[3]
TWO_IWADS = ["/w/FREEDOOM1.WAD", "/w/DOOM.WAD"]


def test_allocate_groups_every_pair(capsys):
    """SPEC.md §7.1: I*M groups cover every IWAD/map pair once, no warning."""
    pairs = allocate_groups(TWO_IWADS, MAPS, 8)
    assert sorted(pairs) == sorted((w, m) for w in TWO_IWADS for m in MAPS)
    assert capsys.readouterr().out == ""


def test_allocate_groups_order():
    """Map by map, every IWAD on each map: E1M1 on both IWADs first, so
    the first group of each IWAD plays the first map."""
    pairs = allocate_groups(TWO_IWADS, MAPS, 8)
    assert pairs == [(w, m) for m in MAPS for w in TWO_IWADS]


def test_allocate_groups_split_and_warning(capsys):
    """Fewer groups: the first maps on every IWAD, the gaps are named."""
    pairs = allocate_groups(TWO_IWADS, MAPS, 4)
    warn = capsys.readouterr().out
    assert pairs == [(w, m) for m in MAPS[:2] for w in TWO_IWADS]
    assert "warning" in warn
    missing = {(w, m) for w in TWO_IWADS for m in MAPS} - set(pairs)
    assert all(f"{Path(w).stem}:{m}" in warn for w, m in missing)


def test_allocate_groups_multiples_and_default():
    """2*I*M groups give every pair twice; one default IWAD cycles the maps."""
    pairs = allocate_groups(TWO_IWADS, MAPS, 16)
    assert all(pairs.count((w, m)) == 2 for w in TWO_IWADS for m in MAPS)
    assert [m for _, m in allocate_groups([None], MAPS, 6)] == MAPS + MAPS[:2]


def test_checkpoints(tmp_path):
    """SPEC.md §7.4: one checkpoint file, replaced at every save;
    interrupted writes cleared; an unreadable checkpoint stops the run
    instead of starting it fresh."""
    run = tmp_path / "run"
    run.mkdir()
    for it in range(5):
        save_checkpoint(run / CKPT_NAME, {"iteration": it})
    assert sorted(p.name for p in run.iterdir()) == [CKPT_NAME]
    (run / f"{CKPT_NAME}.tmp").write_bytes(b"half")           # interrupted write
    assert load_latest_checkpoint(run)["iteration"] == 4
    assert not list(run.glob("*.tmp"))
    empty = tmp_path / "empty"
    empty.mkdir()
    assert load_latest_checkpoint(empty) is None

    (run / CKPT_NAME).write_bytes(b"truncated")
    with pytest.raises(SystemExit):
        load_latest_checkpoint(run)


def test_rng_roundtrip():
    """Every RNG, the start-state sampler included, resumes exactly."""
    sampler = np.random.default_rng(9)
    state = rng_state(sampler)
    a = (np.random.rand(), torch.rand(1).item(), sampler.integers(1 << 30))
    sampler2 = np.random.default_rng(0)
    restore_rng(state, sampler2)
    assert (np.random.rand(), torch.rand(1).item(), sampler2.integers(1 << 30)) == a


class _FakeVec:
    """GroupVecEnv stand-in for Frontier: save_state returns a fake
    savegame naming the env; install_state is recorded per env."""

    def __init__(self, n):
        self.store = [{} for _ in range(n)]   # per env: slot -> (data, visited)
        self.saved_to = []

    @property
    def slots(self):                          # what each env loads its start from (slot 4)
        return [s.get(FRONTIER_SLOT, (None, None))[0] for s in self.store]

    @property
    def vis(self):
        return [s.get(FRONTIER_SLOT, (None, None))[1] for s in self.store]

    def call(self, idx, name, args=()):
        out = []
        for i in idx:
            if name == "save_state":
                self.saved_to.append(args[0])
                out.append(f"save-of-env{i}".encode())
            elif name == "visited":
                out.append(f"v{i}")
            elif name == "install_state":
                self.store[i][args[0]] = (args[1], args[2] if len(args) > 2 else None)
                out.append(None)
            elif name == "swap_slots":
                a, b = args
                s = self.store[i]
                s[a], s[b] = s.get(b, (None, None)), s.get(a, (None, None))
                out.append(None)
        return out


def _end(ret, mode="EXPLORE", death=False, exit=False, gained=1, key=False, hp=100, hunted=False, trapped=False):
    return {"ret": ret, "death": death, "exit": exit, "sectors_gained": gained, "key": key,
            "end_info": {"mode": mode, "state": {"hp": hp, "hp_max": 100, "hunted": hunted, "hurt_floor": trapped,
                                                 "hurt_trapped": trapped}}}


def test_frontier_start_slot():
    """The eval drill's frontier (2026-12-18): starts kept in and loaded from its own
    slot (EVAL_FRONTIER_SLOT), never slot 4 (the map start the other drills load);
    envs given as None (another drill's groups) neither save nor start from it; a
    group come to a map with a frontier (assign) gets it installed."""
    from model import EVAL_FRONTIER_SLOT
    vec = _FakeVec(4)
    f = Frontier(True, [(None, "1 1")] * 2 + [None] * 2, start_slot=EVAL_FRONTIER_SLOT)
    saved = f.update(vec, [_end(1), _end(3), _end(9), _end(9)])
    assert saved == {"default_1_1": 3}
    assert [s.get(EVAL_FRONTIER_SLOT, (None,))[0] for s in vec.store] == [b"save-of-env1"] * 2 + [None] * 2
    assert all(FRONTIER_SLOT not in s for s in vec.store), "slot 4 stays the map start"
    opts = f.options([{"seed": 0} for _ in range(4)], 2)
    assert [o.get("slot") for o in opts] == [EVAL_FRONTIER_SLOT] * 2 + [None] * 2
    f.assign(vec, [(None, "1 1")] * 4, [2, 3])            # the second group turns eval drill on that map
    assert [s.get(EVAL_FRONTIER_SLOT, (None,))[0] for s in vec.store] == [b"save-of-env1"] * 4


def test_frontier(tmp_path):
    """Frontier starts: each map's best live, exploring, non-exit rollout
    is saved and copied to that map's instances (never to disk: a new run
    starts every map over); groups start from it; an exit clears the map's
    frontier."""
    pairs = [(None, "1 1")] * 2 + [(None, "1 2")] * 2      # 2 groups of G=2
    vec = _FakeVec(4)
    f = Frontier(True, pairs)
    opts = f.options([{"seed": 0} for _ in range(4)], 2)
    assert not any("slot" in o for o in opts), "no frontier yet: map starts"

    # E1M1: env 0 scores higher but died, env 1 is saved. E1M2: env 3
    # scores higher but ended in combat, env 2 is saved.
    saved = f.update(vec, [_end(9, death=True), _end(3), _end(1), _end(7, mode="PLANNING")])
    assert saved == {"default_1_1": 3, "default_1_2": 1}
    assert vec.slots == [b"save-of-env1"] * 2 + [b"save-of-env2"] * 2
    assert vec.vis == ["v1"] * 2 + ["v2"] * 2, "the visited list goes with the save"
    assert set(vec.saved_to) == {SAVE_SLOT}, "progress is saved to slot 5, never over the start in 4"
    assert vec.store[0][SAVE_SLOT] == (None, None), "after the swap slot 5 holds the old start"
    assert not list(tmp_path.iterdir()), "nothing written to disk"

    opts = f.options([{"seed": 0} for _ in range(4)], 2)
    assert all(o["slot"] == FRONTIER_SLOT and o["frontier"] for o in opts)

    # An exit on E1M1 clears its frontier (memory, instances).
    saved = f.update(vec, [_end(50, exit=True), _end(2), _end(1), _end(2)])
    assert saved["default_1_1"] is None
    assert vec.slots[:2] == [None, None] and vec.slots[2:] == [b"save-of-env3"] * 2
    opts = f.options([{"seed": 0} for _ in range(4)], 2)
    assert "slot" not in opts[0] and opts[2]["slot"] == FRONTIER_SLOT

    # Off (no saves, map starts only).
    off = Frontier(False, pairs)
    assert off.update(vec, [_end(1)] * 4) == {}
    assert not any("slot" in o for o in off.options([{} for _ in range(4)], 2))


def test_frontier_progress(tmp_path):
    """Only a rollout with progress (a new sector) replaces a frontier; a
    batch without keeps it, and `patience` such batches in a row clear it
    (a dead end: back to the map start)."""
    pairs = [(None, "1 1")] * 2
    vec = _FakeVec(2)
    f = Frontier(True, pairs, patience=2)
    assert f.update(vec, [_end(9, gained=0), _end(3, gained=0)]) == {}, "no progress: nothing saved"
    assert f.update(vec, [_end(1, gained=0), _end(2, gained=1)]) == {"default_1_1": 2}
    assert f.last == {"default_1_1": {"result": "saved", "env": 1}}
    assert vec.slots == [b"save-of-env1"] * 2
    assert f.update(vec, [_end(5, gained=0)] * 2) == {}, "first stale batch keeps it"
    assert vec.slots == [b"save-of-env1"] * 2
    assert f.last == {"default_1_1": {"result": "kept", "stale": 1}}
    assert f.update(vec, [_end(5, gained=0)] * 2) == {"default_1_1": None}, "second clears it"
    assert f.last == {"default_1_1": {"result": "stale", "stale": 2}}
    assert vec.slots == [None, None]


def test_frontier_key(tmp_path):
    """A rollout that got a key is progress even without a new sector: it
    competes on score with the sector rollouts, and the best one is saved."""
    pairs = [(None, "1 1")] * 3
    vec = _FakeVec(3)
    f = Frontier(True, pairs)
    assert f.update(vec, [_end(30, gained=0, key=True), _end(5, gained=1), _end(40, gained=0)]) \
        == {"default_1_1": 30}, "the key rollout outscores the sector one; no progress, no save"
    assert vec.slots == [b"save-of-env0"] * 3
    assert f.update(vec, [_end(10, gained=0, key=True), _end(12, gained=1), _end(0, gained=0)]) \
        == {"default_1_1": 12}, "a sector rollout with a higher score wins"
    assert f.update(vec, [_end(50, gained=0, key=True, death=True)] + [_end(0, gained=0)] * 2) == {}, \
        "a key and then a death is no start"


def test_frontier_safe(tmp_path):
    """No progress save below 80% of max HP, with a monster in the
    sector after the player, or trapped on a damaging floor (2026-11-25)."""
    pairs = [(None, "1 1")] * 3
    vec = _FakeVec(3)
    f = Frontier(True, pairs)
    assert f.update(vec, [_end(9, hp=79), _end(8, hunted=True), _end(1, hp=80)]) == {"default_1_1": 1}
    assert f.update(vec, [_end(9, hp=79), _end(8, hunted=True), _end(1, gained=0)]) == {}
    assert f.update(vec, [_end(9, trapped=True), _end(8, hunted=True), _end(2)]) == {"default_1_1": 2}


def test_tic_budget():
    """A map's rollout limit grows x1.5 after a batch where nobody got a
    new sector, up to the cap; progress (or a cleared frontier) resets it;
    the limit reaches the envs only when it changes."""
    from model import TicBudget
    pairs = [(None, "1 1")] * 2 + [(None, "1 2")] * 2
    b = TicBudget(pairs, 525, 2100)

    class Vec:
        calls = []
        def call(self, idx, name, args):
            self.calls.append((list(idx), name, args))
    vec = Vec()
    b.apply(vec)
    assert vec.calls == [([0, 1, 2, 3], "set_max_tics", (525,))]
    stuck, through = _end(0, gained=0), _end(0, gained=1)
    assert b.update([stuck, stuck, stuck, through]) == {"default_1_1": 788}
    assert b.growing() == {"default_1_1", "default_1_2"}
    vec.calls.clear(); b.apply(vec)
    assert vec.calls == [([0, 1], "set_max_tics", (788,))], "only the changed map"
    for want in (1182, 1773, 2100, 2100):
        b.update([stuck] * 4)
        assert b.tics["default_1_1"] == want
    assert b.growing() == frozenset(), "both maps at the cap"
    assert b.update([_end(0, gained=0, key=True), stuck, stuck, stuck])["default_1_1"] == 525, "a key resets"
    for _ in range(4):
        b.update([stuck] * 4)
    assert b.update([_end(0, gained=0, exit=True), stuck, stuck, stuck])["default_1_1"] == 525, "an exit resets"
    b.update([stuck] * 4)
    assert b.update([stuck] * 4, cleared={"default_1_1"})["default_1_1"] == 525, "a cleared frontier resets"
    assert TicBudget(pairs, 525, 0).update([stuck] * 4) == {}, "cap <= base: off"


def test_frontier_patience_waits_for_budget(tmp_path):
    """A batch without progress on a map whose tic budget is still growing
    doesn't count towards the frontier's patience."""
    pairs = [(None, "1 1")] * 2
    vec = _FakeVec(2)
    f = Frontier(True, pairs, patience=1)
    f.update(vec, [_end(1, gained=1), _end(0, gained=0)])
    assert f.update(vec, [_end(0, gained=0)] * 2, hold={"default_1_1"}) == {}, "budget growing: kept"
    assert f.update(vec, [_end(0, gained=0)] * 2) == {"default_1_1": None}, "at the cap: cleared"


def test_map_rotation():
    """More pairs than groups: the groups move on to the next block of
    pairs every `every` batches and wrap around; enough groups (or every
    0): one fixed allocation."""
    from model import MapRotation
    r = MapRotation(TWO_IWADS, MAPS, 4, every=2)
    pairs = [(w, m) for m in MAPS for w in TWO_IWADS]
    assert r.at(0) == pairs[:4] and r.at(1) is None
    assert r.at(2) == pairs[4:] and r.at(3) is None
    assert r.at(4) == pairs[:4], "a full cycle wraps around"
    resumed = MapRotation(TWO_IWADS, MAPS, 4, every=2)
    assert resumed.at(7) == pairs[4:], "a resumed run starts on its own rotation (3)"
    fixed = MapRotation(TWO_IWADS, MAPS, 8, every=2)
    assert fixed.every == 0 and fixed.at(0) == pairs and fixed.at(50) is None
    off = MapRotation(TWO_IWADS, MAPS, 4, every=0)
    assert off.at(0) == pairs[:4] and off.at(10) is None, "every 0: the first pairs, for good"


def test_map_rotation_shuffled():
    """A seeded rotation deals the pairs in a shuffled order: every pair
    still gets its turn in a cycle, the same seed gives the same order,
    and another seed (another session) a different one."""
    from model import MapRotation
    pairs = [(w, m) for m in MAPS for w in TWO_IWADS]

    def cycle(seed):
        r = MapRotation(TWO_IWADS, MAPS, 4, every=1, rng=np.random.default_rng(seed))
        return r.at(0) + r.at(1)

    assert sorted(cycle(1)) == sorted(pairs), "a cycle covers every pair once"
    assert cycle(1) == cycle(1)
    assert len({tuple(cycle(s)) for s in range(5)}) > 1, "sessions get different orders"


def test_pick_eval_maps(monkeypatch):
    """--eval-maps random: --eval-count maps the training maps and (stage
    1) the boss exits leave over, in map order, seeded; a list passes
    through; '' and an empty pool turn evals off."""
    import model
    monkeypatch.setattr(model, "wad_maps", lambda w: [f"1 {i}" for i in range(1, 10)])
    rng = lambda s=0: np.random.default_rng(s)
    picks = [model.pick_eval_maps("random", 2, "1 1,1 2,1 3,1 4", TWO_IWADS, 1, rng(s)) for s in range(20)]
    for p in picks:
        assert len(p) == 2 and set(p) <= {"1 5", "1 6", "1 7", "1 9"}, p
        assert p == sorted(p)
    assert len({tuple(p) for p in picks}) > 1, "different seeds, different maps"
    assert model.pick_eval_maps("random", 2, "1 1", TWO_IWADS, 1, rng(3)) == \
        model.pick_eval_maps("random", 2, "1 1", TWO_IWADS, 1, rng(3))
    assert "1 8" in {m for s in range(30)
                     for m in model.pick_eval_maps("random", 3, "1 1", TWO_IWADS, 2, rng(s))}, "stage 2: bosses"
    all_eval = model.pick_eval_maps("random", 2, "all", TWO_IWADS, 1, rng())
    assert len(all_eval) == 2 and "1 1" not in model.resolve_maps("all", TWO_IWADS, 1, all_eval[:1] + ["1 1"])
    assert model.pick_eval_maps("1 5, 1 6", 2, "all", TWO_IWADS, 1, rng()) == ["1 5", "1 6"]
    assert model.pick_eval_maps("", 2, "all", TWO_IWADS, 1, rng()) == []
    assert model.pick_eval_maps("random", 2, ",".join(f"1 {i}" for i in range(1, 10)),
                                TWO_IWADS, 1, rng()) == [], "nothing left to hold out"


def test_move_groups():
    """Moved envs restart on their new map (set_map), get that map's
    frontier (kept in memory while it waited for its turn), and the tic
    budget keeps each map's limit while it waits."""
    from model import TicBudget, move_groups

    class Vec:
        def __init__(self):
            self.calls = []
        def call(self, idx, name, args=()):
            self.calls.append((list(idx), name, args))
            return [None] * len(idx)
    a, b = [(None, "1 1")] * 2, [(None, "1 2")] * 2
    f = Frontier(True, a)
    f.data["default_1_2"], f.visited["default_1_2"] = b"e1m2-progress", "ff"   # from its last turn
    budget = TicBudget(a, 525, 2100)
    budget.tics["default_1_1"] = 1182
    vec = Vec()
    assert move_groups(vec, f, budget, a, b) == [0, 1]
    assert ([0, 1], "set_map", (None, "1 2")) in vec.calls
    assert ([0, 1], "install_state", (FRONTIER_SLOT, b"e1m2-progress", "ff")) in vec.calls
    assert f.labels == ["default_1_2"] * 2 and budget.tics == {"default_1_1": 1182, "default_1_2": 525}
    assert budget.growing() == {"default_1_2"}
    vec.calls.clear()
    assert move_groups(vec, f, budget, b, b) == [] and vec.calls == [], "no change: nothing moves"


def test_resolve_maps_all():
    """--maps all: the maps every IWAD has, minus the held-out maps and, in
    stage 1, the boss-exit maps."""
    from model import resolve_maps
    wads = [str(REPO / "wad/FreedoomPhase1/FREEDOOM1.WAD"), str(REPO / "wad/UltimateDoom/DOOM.WAD")]
    if not all(Path(w).exists() for w in wads):
        pytest.skip("IWADs not present")
    maps = resolve_maps("all", wads, 1, ["1 5", "1 6"])
    assert len(maps) == 36 - 2 - 5 and maps[0] == "1 1" and maps[-1] == "4 9"
    assert not {"1 5", "1 6", "1 8", "2 8", "3 8", "4 6", "4 8"} & set(maps)
    assert "1 8" in resolve_maps("all", wads, 2, []), "stage 2 has the bosses"
    assert resolve_maps("1 1, 1 2", wads, 1, []) == ["1 1", "1 2"]


def test_capture_dirs():
    """--capture-envs n records the first n envs of each IWAD (groups take
    the IWADs in rotation, so env 0..7 are all the first IWAD); both are
    on the first map, into <IWAD>_<map>/; set_map moves an env's folder
    with it."""
    groups = allocate_groups(TWO_IWADS, MAPS, 4)
    pairs = [groups[i // 8] for i in range(32)]
    dirs = capture_dirs(pairs, 1, Path("/r"))
    m = "E" + MAPS[0].replace(" ", "M")
    assert {i: d for i, d in enumerate(dirs) if d} == {0: f"/r/FREEDOOM1_{m}", 8: f"/r/DOOM_{m}"}
    assert pairs[0][1] == pairs[8][1] == MAPS[0]
    assert sum(d is not None for d in capture_dirs(pairs, 2, Path("/r"))) == 4
    assert capture_dirs(pairs, 0, Path("/r")) == [None] * 32
    assert capture_dirs([(None, "1 1")] * 2, 1, Path("/r")) == ["/r/default_E1M1", None]
    from env import DiabloDoomEnv, EnvConfig, EngineConfig
    e = DiabloDoomEnv(EnvConfig(engine=EngineConfig(warp="1 1", capture_dir="/r/DOOM_E1M1")))
    assert e.set_map("/w/FREEDOOM1.WAD", "4 3") and e.cfg.engine.capture_dir == "/r/FREEDOOM1_E4M3"



def test_capture_group_dirs():
    """--capture-types records the first n envs of the first group of each
    listed type into root/<type>/<IWAD>_<map>/; a type not in the mix stops."""
    G = 4
    types = ["aim", "proj", "waypoint", "waypoint", "id"]
    pairs = [("/w/DOOM.WAD", f"1 {g + 1}") for g in range(len(types)) for _ in range(G)]
    dirs = capture_group_dirs(pairs, types, G, ["waypoint", "id"], 2, Path("/r"))
    on = [i for i, d in enumerate(dirs) if d is not None]
    assert on == [2 * G, 2 * G + 1, 4 * G, 4 * G + 1]
    assert dirs[2 * G] == "/r/waypoint/DOOM_E1M3" and dirs[4 * G] == "/r/id/DOOM_E1M5"
    with pytest.raises(SystemExit):
        capture_group_dirs(pairs, types, G, ["melee"], 1, Path("/r"))

def test_default_groups_leave_two_cores():
    """The default group count is one per IWAD/map pair, at most the
    logical cores minus 2 (at least 1)."""
    from model import available_cores, default_groups, max_default_groups
    assert default_groups(TWO_IWADS, MAPS, cores=16) == 8, "8 pairs fit under 14"
    assert default_groups(TWO_IWADS, ["1 1"] * 29, cores=16) == 14, "58 pairs: 16 - 2"
    assert default_groups(TWO_IWADS, MAPS, cores=8) == 6
    assert default_groups(TWO_IWADS, MAPS, cores=2) == 1, "never below 1"
    assert max_default_groups() == max(1, available_cores() - 2)


def test_obs_size(tmp_path):
    """--obs-size: the policy is built for any WxH frame (DEFAULT_OBS_SIZE
    when none is given); a fresh run takes the size asked for (else
    DEFAULT_OBS_SIZE), and a resumed run keeps its own (asking for another
    stops)."""
    import argparse
    import types
    from learn import setup_learner
    from env import ACTIONS
    from model import DEFAULT_OBS_SIZE, parse_obs_size

    assert parse_obs_size("160x100") == (160, 100) and parse_obs_size("96") == (96, 60) and parse_obs_size("320") == (320, 200)
    for bad in ("x", "20x20", "400x200", "1x2x3", "50"):
        with pytest.raises(argparse.ArgumentTypeError):
            parse_obs_size(bad)
    for size in ((84, 84), (160, 100), (320, 200)):
        p = Policy(obs_size=size)
        logits, value, _ = p(torch.zeros(2, p.obs_channels, size[1], size[0], dtype=torch.uint8), torch.zeros(2, 2))
        assert logits.shape == (2, len(ACTIONS)) and value.shape == (2,)
    assert Policy().obs_size == DEFAULT_OBS_SIZE
    # Depth (2026-11-22): [gray, depth] a frame; a checkpoint without
    # obs_depth saw grayscale only. The stack (2026-12-04): a checkpoint
    # without obs_frames had 4.
    from model import checkpoint_obs_depth, checkpoint_obs_frames
    gray = Policy(depth=False, frames=4)   # as a run from before both: 4 grayscale frames
    assert gray(torch.zeros(1, gray.obs_frames, 80, 128, dtype=torch.uint8), torch.zeros(1, 2))[0].shape == (1, len(ACTIONS))
    assert not checkpoint_obs_depth({}) and checkpoint_obs_depth({"obs_depth": True})
    assert checkpoint_obs_frames({}) == 4 and checkpoint_obs_frames({"obs_frames": 3}) == 3
    # four = Policy(frames=4)   (4 not the default stack, until 2026-12-12)
    from env.obs import stack_offsets
    four = Policy(offsets=stack_offsets(4))   # as one from before: the last 4 decisions, every frame's gray
    assert four(torch.zeros(1, 8, 80, 128, dtype=torch.uint8), torch.zeros(1, 2))[0].shape == (1, len(ACTIONS))

    def args(size=None):
        return types.SimpleNamespace(lr=1e-4, seed=1, ref=None, init=None, obs_size=size)
    run = tmp_path / "run"
    run.mkdir()
    a = args((160, 100))
    policy, opt, *_ = setup_learner(a, run, torch.device("cpu"))
    assert a.obs_size == (160, 100) and policy.obs_size == (160, 100)
    save_checkpoint(run / CKPT_NAME, {"policy": policy.state_dict(), "optimizer": opt.state_dict(),
                                      "iteration": 0, "total_steps": 0, "total_tics": 0,
                                      "rng": rng_state(), "run_id": "x", "ref": None,
                                      "obs_size": [160, 100], "obs_depth": True, "obs_map": a.obs_map,
                                      "obs_frames": a.obs_frames, "obs_offsets": list(a.obs_offsets),
                                      "obs_gray": list(a.obs_gray)})
    a = args()
    policy, *_ = setup_learner(a, run, torch.device("cpu"))
    assert a.obs_size == (160, 100) and policy.obs_size == (160, 100), "a resumed run keeps its size"
    assert a.obs_depth and policy.obs_depth
    # A checkpoint from before 2026-11-22 (no obs_depth): grayscale only, kept.
    old = tmp_path / "old"
    old.mkdir()
    save_checkpoint(old / CKPT_NAME, {"policy": gray.state_dict(),
                                      "optimizer": torch.optim.Adam(gray.parameters()).state_dict(),
                                      "iteration": 0, "total_steps": 0, "total_tics": 0,
                                      "rng": rng_state(), "run_id": "y", "ref": None, "obs_size": [128, 80]})
    a = args()
    policy, *_ = setup_learner(a, old, torch.device("cpu"))
    assert not a.obs_depth and not policy.obs_depth, "an old run stays grayscale"
    assert a.obs_frames == 4 and policy.obs_frames == 4, "and keeps its 4 frames (no obs_frames)"
    assert not a.obs_map and not policy.obs_map, "and without the map"
    with pytest.raises(SystemExit, match="trained at 160x100"):
        setup_learner(args((84, 84)), run, torch.device("cpu"))
    a = args()
    (tmp_path / "fresh").mkdir()
    setup_learner(a, tmp_path / "fresh", torch.device("cpu"))
    assert a.obs_size == DEFAULT_OBS_SIZE
    from model import DEFAULT_OBS_MAP
    assert a.obs_map == DEFAULT_OBS_MAP


def test_policy_map():
    """The map (2026-12-03): the observation's last channel goes to its own
    encoder, added before the trunk's last ReLU; its last layer starts at
    zero, so weights from a policy without the map act the same whatever the
    map shows, and only the map encoder starts fresh. A checkpoint without
    obs_map has no map."""
    from model import N_PRIV, checkpoint_obs_map, load_policy_weights
    torch.manual_seed(0)
    plain, mapped = Policy(), Policy(map=True, map_norm=False)   # the encoder alone (its norm: test_map_norm)
    assert not plain.obs_map and mapped.obs_map
    fresh = load_policy_weights(mapped, plain.state_dict())
    assert fresh and all(k.startswith("map_enc.") for k in fresh)
    w, h = plain.obs_size
    obs = torch.randint(0, 256, (3, plain.obs_channels, h, w), dtype=torch.uint8)
    m = torch.randint(0, 256, (3, 1, h, w), dtype=torch.uint8)
    priv = torch.rand(3, N_PRIV)
    a, b = plain(obs, priv), mapped(torch.cat([obs, m], 1), priv)
    assert torch.allclose(a[0], b[0]) and torch.allclose(a[1], b[1]), "the map has no effect at the start"
    with torch.no_grad():
        mapped.map_enc[-1].weight.normal_()
    assert not torch.allclose(mapped(torch.cat([obs, m], 1), priv)[0],
                              mapped(torch.cat([obs, 255 - m], 1), priv)[0]), "trained, the map matters"
    assert not checkpoint_obs_map({}) and checkpoint_obs_map({"obs_map": True})


def test_parse_mix():
    """--mix: groups per rollout type, every type present (0 when left
    out); an unknown type or a bad count stops."""
    from model import parse_mix
    from env.env import TYPES
    # (the full dicts, before the id drill joined TYPES, 2026-11-30: every type, from TYPES)
    # assert parse_mix("aim=2,waypoint=2,maze=2,mixed=2") == ...   (the maze type removed 2026-12-18)
    assert parse_mix("aim=2,waypoint=2,mixed=2") == dict(dict.fromkeys(TYPES + ("auto",), 0), aim=2, waypoint=2, mixed=2)
    with pytest.raises(SystemExit):
        parse_mix("maze=2")
    assert parse_mix("waypoint=8") == dict(dict.fromkeys(TYPES + ("auto",), 0), waypoint=8)
    assert parse_mix("melee=4,aim=4")["aim"] == 4
    assert parse_mix("proj=8")["proj"] == 8
    assert parse_mix("aim=1,proj=1,auto=3")["auto"] == 3
    for bad in ("aim=x", "drill=2", "aim=0", "combat=2"):     # combat: the drill removed 2026-11-24
        with pytest.raises(SystemExit):
            parse_mix(bad)


def test_waypoint_pairs():
    """The waypoint drill's maps (2026-12-16): WAYPOINT_MAPS of the IWADs in use,
    minus the session's held-out eval maps; no boss map among them."""
    from model import BOSS_MAPS, WAYPOINT_MAPS, waypoint_pairs
    skip = WAYPOINT_MAPS["DOOM"][0]
    pairs = waypoint_pairs(["/w/DOOM.WAD", "/w/FREEDOOM1.WAD"], skip=[skip])
    assert ("/w/DOOM.WAD", skip) not in pairs
    assert len(pairs) == len(WAYPOINT_MAPS["DOOM"]) - 1 + len(WAYPOINT_MAPS["FREEDOOM1"]) - (skip in WAYPOINT_MAPS["FREEDOOM1"])
    assert not any(m in BOSS_MAPS for maps in WAYPOINT_MAPS.values() for m in maps)
    assert waypoint_pairs([None]) == []


def test_proj_pairs():
    """The proj drill's maps (2026-11-23): PROJ_MAPS of the IWADs in use,
    minus the session's held-out eval maps."""
    from model import PROJ_MAPS, proj_pairs
    pairs = proj_pairs(["/w/DOOM.WAD", "/w/FREEDOOM1.WAD"], skip=["1 2"])
    assert ("/w/DOOM.WAD", "1 2") not in pairs
    assert len(pairs) == len(PROJ_MAPS["DOOM"]) - 1 + len(PROJ_MAPS["FREEDOOM1"])
    assert proj_pairs([None]) == []


def test_balance_iwads():
    """balance_iwads (2026-12-18): IWADs interleaved, the one with fewer maps cycling, so
    every IWAD has the same count; every map kept, each IWAD's in its order."""
    from collections import Counter

    from model import balance_iwads
    pairs = [("F", "1 4"), ("D", "1 2"), ("F", "1 9"), ("F", "2 2")]
    out = balance_iwads(pairs)
    assert Counter(w for w, _ in out) == {"F": 3, "D": 3}
    assert set(out) == set(pairs) and [p for p in out if p[0] == "F"] == [p for p in pairs if p[0] == "F"]
    assert all(out[i][0] != out[i + 1][0] for i in range(len(out) - 1))
    assert balance_iwads([]) == [] and balance_iwads(pairs[:1]) == pairs[:1]


def test_masked_actions(monkeypatch):
    """model.MASKED_ACTIONS (2026-11-30): a masked action's logit is pinned at
    MASK_LOGIT whatever the head says, so it is never sampled, adds nothing
    to log-probabilities or entropy, and gets no gradient. (None masked since
    CONSULT left; USE stands in.)"""
    import torch
    import model
    monkeypatch.setattr(model, "MASKED_ACTIONS", ("USE",))
    from model import MASK_LOGIT, MASKED_ACTIONS, N_ACTIONS, N_PRIV, Policy, action_entropy, action_logp
    from rollout import pick_actions
    from env import ACTIONS
    policy = Policy()
    with torch.no_grad():
        for k in MASKED_ACTIONS:
            policy.policy_head.bias[ACTIONS.index(k)] = 50.0      # the head wants it
    w, h = policy.obs_size
    obs = torch.zeros((4, policy.obs_channels, h, w), dtype=torch.uint8)
    logits = policy(obs, torch.zeros((4, N_PRIV)))[0]
    idx = [ACTIONS.index(k) for k in MASKED_ACTIONS]
    assert torch.all(logits[:, idx] == MASK_LOGIT)
    assert not pick_actions(logits.repeat(256, 1))[:, idx].any()
    keys = torch.zeros((4, N_ACTIONS))
    free = [i for i in range(N_ACTIONS) if i not in idx]
    lp_all, lp_free = action_logp(logits, keys), torch.distributions.Bernoulli(logits=logits[:, free]).log_prob(keys[:, free]).sum(-1)
    assert torch.allclose(lp_all, lp_free, atol=1e-6)
    assert torch.allclose(action_entropy(logits), torch.distributions.Bernoulli(logits=logits[:, free]).entropy().sum(-1), atol=1e-5)
    action_logp(logits, keys).sum().backward()
    assert torch.all(policy.policy_head.bias.grad[idx] == 0)


def test_miss_scale():
    """--miss-ramp (2026-11-30): aim_off and proj_miss's scale starts at
    --miss-start, rises in a straight line, is 1 from the ramp's end on (a
    resumed run past it), and 1 throughout with the ramp off."""
    import argparse
    from model import add_env_args, miss_scale
    p = argparse.ArgumentParser()
    add_env_args(p)
    a = p.parse_args([])
    r, k0 = a.miss_ramp, a.miss_start
    assert miss_scale(0, r, k0) == k0
    assert miss_scale(r // 2, r, k0) == pytest.approx((k0 + 1) / 2, abs=1e-2)
    assert miss_scale(r, r, k0) == miss_scale(10 * r, r, k0) == 1.0
    assert miss_scale(0, 0, k0) == 1.0


def test_training_replays_draw_waypoint():
    """Training's games (make_env) launch with -replaywaypoint (2026-12-03): the
    skull in their replay videos; the farm's driver builds its own EngineConfig without it."""
    from model import make_env
    e = make_env(None, "1 1", 1, 3, 100, None, [])
    try:
        assert "-replaywaypoint" in e.cfg.engine.extra_args
    finally:
        e.close()


def test_frame_stack_offsets():
    """A FrameStack with offsets stacks the frames that many decisions back,
    oldest first; reset fills the history with the first frame; without
    offsets, the last n decisions as before."""
    import argparse
    from env.obs import FrameStack
    st = FrameStack(4, 2, 3, offsets=(64, 16, 4, 0))
    frame = lambda v: np.full((2, 2, 3), v, dtype=np.uint8)
    assert (st.reset(frame(7))[::2, 0, 0] == 7).all()
    for v in range(1, 101):
        out = st.push(frame(v))
    assert out.shape == (8, 2, 3) and list(out[::2, 0, 0]) == [100 - 64, 100 - 16, 100 - 4, 100]
    plain = FrameStack(3, 2, 3)
    plain.reset(frame(0))
    for v in (1, 2, 3):
        out = plain.push(frame(v))
    assert list(out[::2, 0, 0]) == [1, 2, 3]
    with pytest.raises(argparse.ArgumentTypeError):
        from model import parse_obs_offsets
        parse_obs_offsets("0,4")


def test_convert_stack_weights():
    """A policy on the last 3 decisions converted to spaced offsets acts the
    same on a still scene (every stacked frame alike)."""
    from model import DEFAULT_OBS_SIZE, checkpoint_obs_offsets, convert_stack_weights
    old = Policy(frames=3)
    assert old.obs_offsets == (2, 1, 0) and checkpoint_obs_offsets({"obs_frames": 3}) == (2, 1, 0)
    new = Policy(offsets=(64, 16, 4, 0))
    new.load_state_dict(convert_stack_weights(old.state_dict(), old.obs_offsets, new.obs_offsets, True))
    w, h = DEFAULT_OBS_SIZE
    frame = torch.randint(0, 256, (1, 2, h, w), dtype=torch.uint8)
    mp = torch.randint(0, 256, (1, 1, h, w), dtype=torch.uint8)
    priv = torch.zeros(1, 2)
    a = old(torch.cat([frame] * 3 + [mp], 1) if old.obs_map else torch.cat([frame] * 3, 1), priv)[0]
    b = new(torch.cat([frame] * 4 + [mp], 1) if new.obs_map else torch.cat([frame] * 4, 1), priv)[0]
    assert torch.allclose(a, b, atol=1e-5)


def test_impala_gru(monkeypatch):
    """The IMPALA trunk at IMPALA_CHANNELS gives the 512 features over a
    impala_out x impala_out grid; the GRU's one step (acting) is its sequence
    (training, in fp32 here) a step at a time, from the same states; a checkpoint without the
    IMPALA trunk and the GRU is told apart."""
    import model
    monkeypatch.setattr(model, "SEQ_BF16", False)
    from model import (CORE, DEFAULT_OBS_SIZE, FIRST_CONV, IMPALA_CHANNELS, N_PRIV, checkpoint_impala,
                       impala_out)
    w, h = DEFAULT_OBS_SIZE
    torch.manual_seed(0)
    p = Policy()
    obs = torch.randint(0, 256, (2, 5, p.obs_channels, h, w), dtype=torch.uint8)
    priv = torch.rand(2, 5, N_PRIV)
    assert p.features(obs[:, 0]).shape == (2, 512)
    assert [s.conv.out_channels for s in p.trunk[:len(IMPALA_CHANNELS)]] == list(IMPALA_CHANNELS)
    assert p.trunk[-2].in_features == IMPALA_CHANNELS[-1] * impala_out(w) * impala_out(h)
    h0 = torch.randn(2, CORE) * 0.5
    # logits, value, gun = p.forward_seq(obs, priv, h0, aux=True)   (before the threat head, 2026-12-16)
    logits, value, gun, _ = p.forward_seq(obs, priv, h0, aux=True)
    assert logits.shape[:2] == value.shape == gun.shape[:2] == (2, 5)
    state = h0
    for t in range(5):
        lt, vt, state = p(obs[:, t], priv[:, t], state)
        assert torch.allclose(lt, logits[:, t], atol=1e-5) and torch.allclose(vt, value[:, t], atol=1e-4)
    assert not torch.allclose(p(obs[:, 0], priv[:, 0], h0)[0], p(obs[:, 0], priv[:, 0])[0]), "the state matters"
    sd = p.state_dict()
    assert checkpoint_impala({"policy": sd})
    assert not checkpoint_impala({"policy": {k: v for k, v in sd.items() if not k.startswith("core.")}})
    assert not checkpoint_impala({"policy": {("trunk.0.weight" if k == FIRST_CONV else k): v for k, v in sd.items()}})


def test_seq_bf16():
    """forward_seq in bf16 (the update): the convs run in bf16, the features
    leave them in fp32, and the logits stay close to fp32's, with gradients
    reaching the first conv; acting (forward) stays fp32."""
    from model import CORE, N_PRIV, FIRST_CONV
    torch.manual_seed(0)
    p = Policy()
    w, h = p.obs_size
    obs = torch.randint(0, 256, (2, 4, p.obs_channels, h, w), dtype=torch.uint8)
    priv, h0 = torch.rand(2, 4, N_PRIV), torch.zeros(2, CORE)
    f32 = p.features(obs.flatten(0, 1))
    f16 = p.features(obs.flatten(0, 1), bf16=True)
    assert f16.dtype == torch.float32 and not torch.equal(f16, f32), "the convs ran in bf16"
    assert torch.allclose(f16, f32, atol=0.05)
    logits, value = p.forward_seq(obs, priv, h0)
    assert logits.dtype == value.dtype == torch.float32
    (logits.sum() + value.sum()).backward()
    g = dict(p.named_parameters())[FIRST_CONV].grad
    assert g is not None and g.dtype == torch.float32 and g.abs().sum() > 0
    assert p(obs[:, 0], priv[:, 0])[0].dtype == torch.float32


def test_act_bf16():
    """Acting in bf16 (ACT_BF16, 2026-12-15): forward(bf16=True) runs the convs in
    bf16, its logits fp32 and close to fp32's; drive.act asks for it on a GPU only."""
    import inspect
    import drive
    from model import ACT_BF16, CORE, N_PRIV
    torch.manual_seed(0)
    p = Policy(map=True)
    w, h = p.obs_size
    obs = torch.randint(0, 256, (3, p.obs_channels, h, w), dtype=torch.uint8)
    priv, h0 = torch.rand(3, N_PRIV), torch.zeros(3, CORE)
    with torch.no_grad():
        a, _, ha = p(obs, priv, h0)
        b, _, hb = p(obs, priv, h0, bf16=True)
    assert b.dtype == hb.dtype == torch.float32 and not torch.equal(a, b), "the convs ran in bf16"
    assert torch.allclose(a, b, atol=0.05) and torch.allclose(ha, hb, atol=0.05)
    src = inspect.getsource(drive.act)
    assert ACT_BF16 and 'device.type == "cuda"' in src


def test_map_fine():
    """The fine map encoder (2026-12-15): 3x3 convs at stride 2. A checkpoint with
    the coarse one loads into it with the whole encoder fresh (its output zero, so
    the policy acts as the old one with its map's contribution taken out) and its
    Adam moments fresh; checkpoint_map_fine tells them apart, so play and export
    build a checkpoint's own."""
    from model import (CORE, MAP_PREFIX, N_PRIV, checkpoint_map_fine, load_optimizer_state, load_policy_weights,
                       make_optimizer)
    torch.manual_seed(0)
    old = Policy(map=True, map_fine=False, map_norm=False)
    with torch.no_grad():
        for q in old.map_enc.parameters():
            q.normal_(0, 0.1)                       # a trained coarse encoder: its output not zero
    ck = {"policy": old.state_dict(), "optimizer": make_optimizer(old, 1e-4).state_dict()}
    assert not checkpoint_map_fine(ck)
    new = Policy(map=True, map_fine=True, map_norm=False)    # the encoder alone (the norm: test_map_norm)
    assert tuple(new.map_enc[0].kernel_size) == (3, 3) and new.map_enc[0].stride == (2, 2)
    fresh = load_policy_weights(new, ck["policy"])
    assert sorted(fresh) == sorted(k for k in ck["policy"] if k.startswith(MAP_PREFIX))
    assert checkpoint_map_fine({"policy": new.state_dict()})
    w, h = new.obs_size
    obs = torch.randint(0, 256, (2, new.obs_channels, h, w), dtype=torch.uint8)
    priv, h0 = torch.rand(2, N_PRIV), torch.rand(2, CORE)
    with torch.no_grad():
        got = new(obs, priv, h0)[0]
        old.map_enc[-1].weight.zero_()
        old.map_enc[-1].bias.zero_()
        want = old(obs, priv, h0)[0]
    assert torch.allclose(got, want, atol=1e-5), "the fine encoder starts with no effect"
    opt = make_optimizer(new, 1e-4)
    load_optimizer_state(opt, ck["optimizer"])
    same = Policy(map=True, map_fine=checkpoint_map_fine(ck), map_norm=False)
    assert load_policy_weights(same, ck["policy"]) == [], "its own encoder, all of it loaded"


def test_threat_head():
    """The threat head (2026-12-16): forward_seq(aux=True) gives it per step; a
    checkpoint without it resumes with it fresh and its Adam group added at the
    main lr; the policy acts the same (it is training only)."""
    from model import (CORE, N_PRIV, N_THREAT, THREAT_PREFIX, get_threat_label, load_optimizer_state,
                       load_policy_weights, make_optimizer)
    torch.manual_seed(0)
    p = Policy()
    w, h = p.obs_size
    obs = torch.randint(0, 256, (2, 3, p.obs_channels, h, w), dtype=torch.uint8)
    out = p.forward_seq(obs, torch.rand(2, 3, N_PRIV), torch.zeros(2, CORE), aux=True)
    assert out[3].shape == (2, 3, N_THREAT)
    old_sd = {k: v for k, v in p.state_dict().items() if not k.startswith(THREAT_PREFIX)}
    old_opt = make_optimizer(p, 2e-4).state_dict()
    old_opt["param_groups"] = old_opt["param_groups"][:-1]      # as saved before the head
    new = Policy()
    assert sorted(load_policy_weights(new, old_sd)) == sorted(k for k in new.state_dict() if k.startswith(THREAT_PREFIX))
    opt = make_optimizer(new, 1e-4)
    load_optimizer_state(opt, old_opt)
    assert len(opt.param_groups) == len(make_optimizer(p, 1e-4).param_groups)
    assert opt.param_groups[-1]["lr"] == 2e-4 and {id(q) for q in opt.param_groups[-1]["params"]} == {id(q) for q in new.threat_head.parameters()}
    x = obs[:, 0]
    with torch.no_grad():
        assert torch.allclose(new(x, torch.rand(2, N_PRIV))[0], p(x, torch.rand(2, N_PRIV))[0])
    assert get_threat_label({}) [0] == -1.0 and get_threat_label({"threat": [1, 1, 0.5, 0.8, 0.3]}) == [1.0, 1.0, 0.5, 0.8, 0.3]


def test_map_norm():
    """The map branch's own LayerNorm (2026-12-15). A checkpoint without it resumes
    with it fresh: the gains are set once from the first batch's map output
    (map_norm_calib), so the policy acts close to the old one, then never again;
    Adam gets the norm's group at MAP_NORM_LR_MULT x the saved lr, also when the
    checkpoint saved another multiplier. A checkpoint
    tells whether it has one (play and export build its own). A new run's norm
    gets finite gradients (its encoder's last layer not all zero)."""
    from model import (CORE, MAP_NORM_LR_MULT, MAP_NORM_PREFIX, N_PRIV, checkpoint_map_norm, load_optimizer_state,
                       load_policy_weights, make_optimizer)
    torch.manual_seed(0)
    old = Policy(map=True, map_norm=False)
    with torch.no_grad():
        old.map_enc[-1].weight.normal_(0, 0.02)          # a trained encoder: its output not zero
    ck = {"policy": old.state_dict(), "optimizer": make_optimizer(old, 3e-4).state_dict()}
    assert not checkpoint_map_norm(ck) and old.map_norm is None
    new = Policy(map=True, map_norm=True)
    fresh = load_policy_weights(new, ck["policy"])
    assert sorted(fresh) == sorted(k for k in new.state_dict() if k.startswith(MAP_NORM_PREFIX))
    new.map_norm_calib = True
    w, h = new.obs_size
    obs = torch.randint(0, 256, (16, new.obs_channels, h, w), dtype=torch.uint8)
    priv, h0 = torch.rand(16, N_PRIV), torch.zeros(16, CORE)
    with torch.no_grad():
        want = torch.sigmoid(old(obs, priv, h0)[0])
        got = torch.sigmoid(new(obs, priv, h0)[0])
        gain = new.map_norm.weight.clone()
        y = new.map_enc(obs[:, -1:].float() / 255.0)
    assert not new.map_norm_calib and new.map_norm_calibrated
    assert torch.allclose(gain, torch.full_like(gain, float(y.std(dim=1, unbiased=False).mean())))
    assert (got - want).abs().mean() < 0.05, "about as before"
    with torch.no_grad():
        new(obs[:4], priv[:4], h0[:4])
    assert torch.equal(new.map_norm.weight, gain), "once"
    opt = make_optimizer(new, 1e-4)
    load_optimizer_state(opt, ck["optimizer"])
    # assert len(opt.param_groups) == 3 and ...   (before the threat head's group, 2026-12-16)
    assert len(opt.param_groups) == 4 and opt.param_groups[0]["lr"] == 3e-4
    assert opt.param_groups[2]["lr"] == pytest.approx(3e-4 * MAP_NORM_LR_MULT)
    saved = opt.state_dict()
    saved["param_groups"][2].update(lr_mult=MAP_NORM_LR_MULT * 5, lr=3e-4 * MAP_NORM_LR_MULT * 5)   # saved under another multiplier
    again = make_optimizer(new, 1e-4)
    load_optimizer_state(again, saved)
    assert again.param_groups[2]["lr_mult"] == MAP_NORM_LR_MULT, "the code's multiplier, not the checkpoint's"
    assert again.param_groups[2]["lr"] == pytest.approx(3e-4 * MAP_NORM_LR_MULT)
    assert checkpoint_map_norm({"policy": new.state_dict()})
    first = Policy(map=True, map_norm=True)
    first(obs[:2], priv[:2], h0[:2])[0].sum().backward()
    g = first.map_enc[-1].weight.grad
    assert g is not None and torch.isfinite(g).all() and 0 < g.abs().max() < 100


def test_feat_norm():
    """The feature norm (2026-12-13): scaling the trunk's last layer leaves the
    features as they were with it, and grows them without it; a checkpoint's
    weights tell whether it has one; a policy with it loads weights from one
    without it, the norm fresh."""
    from model import DEFAULT_FEAT_NORM, checkpoint_feat_norm, load_policy_weights
    w, h = Policy().obs_size
    obs = torch.randint(0, 256, (4, Policy().obs_channels, h, w), dtype=torch.uint8)
    for norm in (True, False):
        torch.manual_seed(0)
        p = Policy(feat_norm=norm)
        with torch.no_grad():
            before = p.features(obs)
            p.trunk[-2].weight.mul_(5.0)
            p.trunk[-2].bias.mul_(5.0)
            after = p.features(obs)
        if norm:
            assert torch.allclose(before, after, atol=1e-4)
        else:
            assert after.norm() > 4 * before.norm()
    assert checkpoint_feat_norm({"policy": Policy(feat_norm=True).state_dict()})
    assert not checkpoint_feat_norm({"policy": Policy(feat_norm=False).state_dict()})
    assert Policy().feat_norm is not None if DEFAULT_FEAT_NORM else Policy().feat_norm is None
    fresh = load_policy_weights(Policy(feat_norm=True), Policy(feat_norm=False).state_dict())
    assert fresh and all(k.startswith("feat_norm.") for k in fresh)


def test_stack_gray():
    """FrameStack's gray (2026-12-11): depth for every stacked frame, gray only
    for gray's offsets, per frame [gray, depth] oldest first; the policy's
    channels match (stack_channels)."""
    from env.obs import FrameStack, stack_channels
    st = FrameStack(3, 2, 2, (4, 1, 0), gray=(0,))
    st.reset(np.zeros((2, 2, 2), np.uint8))
    for v in range(5):
        st.push(np.stack([np.full((2, 2), 10 + v, np.uint8), np.full((2, 2), 100 + v, np.uint8)]))
    got = st.get()[:, 0, 0].tolist()
    assert got == [100, 103, 14, 104], "depth 4 and 1 back, then the current gray and depth"
    assert stack_channels((4, 1, 0), True, (0,)) == [(4, "depth"), (1, "depth"), (0, "gray"), (0, "depth")]
    assert FrameStack(2, 2, 2, (1, 0)).gray == (1, 0), "None: every frame's"
    with pytest.raises(ValueError):
        FrameStack(2, 2, 2, (1, 0), gray=(1,))
    assert Policy(offsets=(4, 1, 0), gray=(0,)).trunk[0].conv.weight.shape[1] == 4


def test_convert_stack_weights_gray():
    """Every frame's gray at (64, 16, 4, 0) to depth for (64, 16, 4, 1, 0) and
    gray for the current only: the depth of 64, 16 and 4 keeps its weights,
    1's starts at zero, the old gray history is summed onto the current gray
    -- a still scene acts as before."""
    from model import DEFAULT_OBS_SIZE, convert_stack_weights
    from env.obs import stack_channels
    old = Policy(offsets=(64, 16, 4, 0), gray=(64, 16, 4, 0))
    new = Policy(offsets=(64, 16, 4, 1, 0), gray=(0,))
    new.load_state_dict(convert_stack_weights(old.state_dict(), old.obs_offsets, new.obs_offsets, True,
                                              old.obs_gray, new.obs_gray))
    src = stack_channels(old.obs_offsets, True, old.obs_gray)
    dst = stack_channels(new.obs_offsets, True, new.obs_gray)
    wo, wn = old.trunk[0].conv.weight.detach(), new.trunk[0].conv.weight.detach()
    for o in (64, 16, 4):
        assert torch.equal(wn[:, dst.index((o, "depth"))], wo[:, src.index((o, "depth"))])
    assert not wn[:, dst.index((1, "depth"))].any()
    w, h = DEFAULT_OBS_SIZE
    frame = torch.randint(0, 256, (1, 2, h, w), dtype=torch.uint8)
    mp = torch.randint(0, 256, (1, 1, h, w), dtype=torch.uint8)
    priv = torch.zeros(1, 2)
    a = old(torch.cat([frame] * 4 + [mp], 1) if old.obs_map else torch.cat([frame] * 4, 1), priv)[0]
    still = torch.cat([frame[:, 1:]] * 4 + [frame], 1)        # depth 64, 16, 4, 1, then the current gray and depth
    b = new(torch.cat([still, mp], 1) if new.obs_map else still, priv)[0]
    assert torch.allclose(a, b, atol=1e-4)


def test_action_kl_exact():
    """action_kl (2026-12-19): KL(old || new) between per-key distributions, exactly -- the sum
    over every key combination of p_old (log p_old - log p_new) -- zero for the same logits,
    finite at extreme ones."""
    import itertools

    from model import N_ACTIONS, action_kl, action_logp
    g = torch.Generator().manual_seed(0)
    old, new = torch.randn(5, N_ACTIONS, generator=g) * 2, torch.randn(5, N_ACTIONS, generator=g) * 2
    combos = torch.tensor(list(itertools.product((0.0, 1.0), repeat=N_ACTIONS)))
    lo = torch.stack([action_logp(old[i].expand(len(combos), -1), combos) for i in range(5)])
    ln = torch.stack([action_logp(new[i].expand(len(combos), -1), combos) for i in range(5)])
    brute = (lo.exp() * (lo - ln)).sum(-1)
    assert torch.allclose(action_kl(old, new), brute, atol=1e-5)
    assert torch.allclose(action_kl(old, old), torch.zeros(5), atol=1e-7)
    big = torch.full((1, N_ACTIONS), 40.0)
    assert torch.isfinite(action_kl(big, -big)).all() and torch.isfinite(action_kl(-big, big)).all()
