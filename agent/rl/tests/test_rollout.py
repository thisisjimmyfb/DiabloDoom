"""Tests for rollout.py's group starts (no game). Its rollouts, rollout log
and held-out eval run inside train.py's end-to-end tests (test_train.py)."""

from __future__ import annotations

import numpy as np

from env import ACTIONS, KEYS
from rollout import eval_delta_lines, sample_group_options
from model import DEFAULT_OBS_FRAMES, WARMUP_ACTIONS


def test_group_starts_shared():
    """All G members of a group share slot, seed and warm-up; groups differ."""
    G, groups = 4, 6
    opts = sample_group_options(np.random.default_rng(3), groups, G, [3, 4, 5], warmup_max=40)
    assert len(opts) == G * groups
    for g in range(groups):
        members = opts[g * G:(g + 1) * G]
        assert all(m == members[0] for m in members) and members[0]["group"] == g
        assert members[0]["slot"] in (3, 4, 5) and 0 <= members[0]["seed"] < 256
        assert len({id(m) for m in members}) == G, "each env gets its own options dict"
    assert len({(o["seed"], tuple(o["warmup"])) for o in opts[::G]}) > 1


def test_warmup_moves_only():
    """Warm-up actions never fire."""
    assert not any(ACTIONS[a].endswith("CTRL") for a in WARMUP_ACTIONS)
    # assert len(WARMUP_ACTIONS) == len(ACTIONS) - 1 - 27   (a count; the USE combos, 2026-11-29, changed it)
    opts = sample_group_options(np.random.default_rng(0), 20, 1, [], warmup_max=40)
    assert all(a in WARMUP_ACTIONS for o in opts for a in o["warmup"])


def test_no_slots_no_warmup():
    opts = sample_group_options(np.random.default_rng(0), 2, 2, [], 0)
    assert all("slot" not in o and o["warmup"] == [] for o in opts)


def test_eval_delta():
    """The start-to-end change per IWAD and map, then overall."""
    first = {"iteration": 3900, "eval_sectors": 2.0, "eval_exit_rate": 0.0, "eval_return": -20.0,
             "eval_per_map": {"FREEDOOM1:1 5": 3.0, "DOOM:1 5": 1.0},
             "eval_per_map_exit": {"FREEDOOM1:1 5": 0.0, "DOOM:1 5": 0.0},
             "eval_per_map_return": {"FREEDOOM1:1 5": -15.0, "DOOM:1 5": -25.0}}
    last = {"iteration": 4000, "eval_sectors": 3.5, "eval_exit_rate": 0.25, "eval_return": 30.0,
            "eval_per_map": {"FREEDOOM1:1 5": 6.5, "DOOM:1 5": 0.5},
            "eval_per_map_exit": {"FREEDOOM1:1 5": 0.5, "DOOM:1 5": 0.0},
            "eval_per_map_return": {"FREEDOOM1:1 5": 85.0, "DOOM:1 5": -25.0}}
    lines = eval_delta_lines(first, last)
    assert lines[0] == "[eval delta] iteration 3900 -> 4000"
    assert "FREEDOOM1:1 5" in lines[1] and "3.00 ->  6.50 (+3.50)" in lines[1] and "(+0.50)" in lines[1]
    assert "DOOM:1 5" in lines[2] and "(-0.50)" in lines[2]
    assert "-15.00 ->   85.00 (+100.00)" in lines[1] and "(+0.00)" in lines[2].split("return")[1]
    assert lines[3].lstrip().startswith("all") and "(+1.50)" in lines[3] and "(+0.25)" in lines[3]
    assert "(+50.00)" in lines[3]
    # An eval row from before per-map exit rates and returns were logged.
    del first["eval_per_map_exit"], first["eval_per_map_return"]
    assert "exit 0.00 -> 0.50" in eval_delta_lines(first, last)[1]


def test_reward_back():
    """info["reward_back"] (2026-11-22): a one-off reward for an earlier step
    (a projectile's result, for the step that pulled the trigger) is added to
    that step's rew, rew_immediate and step_terms and to the term totals; the
    rollout still ends where the env says. Fake vector env, no game."""
    import torch
    from model import DEFAULT_OBS_SIZE, Policy
    from rollout import run_rollouts
    w, h = DEFAULT_OBS_SIZE

    class Vec:
        n = 0

        def reset(self, idx, options):
            self.n = 0
            return np.zeros((1, 2 * DEFAULT_OBS_FRAMES, h, w), dtype=np.uint8), [{"state": {"hp": 100}}]

        def step(self, active, actions):
            self.n += 1
            done = self.n == 4
            info = {"state": {"hp": 100}, "tics": 1, "terms": {}, "reward_now": 0.0, "rollout_tics": self.n,
                    "reward_back": [[2, "proj", 6.0]] if self.n == 3 else []}
            return (np.zeros((1, 2 * DEFAULT_OBS_FRAMES, h, w), dtype=np.uint8), np.array([1.0]), np.array([False]),
                    np.array([done]), [info])

    (r,) = run_rollouts(Vec(), Policy(), torch.device("cpu"), [{}])
    assert r["len"] == 4 and r["rew"] == [7.0, 1.0, 1.0, 1.0], r["rew"]
    assert r["rew_immediate"] == [6.0, 0.0, 0.0, 0.0] and r["step_terms"][0] == {"proj": 6.0}
    assert r["terms"] == {"proj": 6.0} and r["ret"] == 10.0
    assert len(r["logits"]) == r["len"] and len(r["logits"][0]) == len(KEYS)   # the exact KLs' (2026-12-19)


def test_keys_to_actions():
    """The per-key head (2026-11-28): opposite keys cancel, USE goes with the PRESS keys in one batch line (2026-11-29) and
    still fires, turns and uses as the env scores it, and the keys survive packing for the batch;
    at temperature 0 a key is on when its chance is over half."""
    import torch
    from env import KEYS
    from model import keys_to_actions, pack_keys, unpack_keys
    from rollout import pick_keys

    def act(*on):
        return ACTIONS[int(keys_to_actions(torch.tensor([[float(k in on) for k in KEYS]]))[0])]
    assert act() == "PRESS" and act("W") == "PRESS W" and act("W", "S") == "PRESS"
    assert act("S", "A", "R", "CTRL") == "PRESS SAR CTRL" and act("A", "D", "L") == "PRESS L"
    # assert act("W", "USE", "CTRL") == "USE" and act("USE", "CONSULT") == "CONSULT"   (USE alone, before 2026-11-29)
    # assert act("USE") == "USE" and act("USE", "CONSULT") == "CONSULT"   (CONSULT removed 2026-11-30)
    assert act("USE") == "USE"
    assert act("W", "L", "USE", "CTRL") == "PRESS WL CTRL;USE" and act("W", "S", "USE") == "USE"
    from env.env import FIRES, ORBITS, TURNS, USES
    i = ACTIONS.index
    assert i("PRESS WL CTRL;USE") in FIRES & TURNS & USES and i("PRESS AR;USE") in ORBITS - FIRES
    assert i("PRESS S;USE") in USES - TURNS and i("PRESS WL CTRL") not in USES
    k = torch.bernoulli(torch.full((64, len(KEYS)), 0.5))
    assert torch.equal(unpack_keys(pack_keys(k)), k)
    assert pick_keys(torch.tensor([[2.0, -2.0] * 4 + [0.5]]), 0).tolist() == [[1.0, 0.0] * 4 + [1.0]]


def test_heldout_eval_seeds(monkeypatch):
    """Held-out eval (2026-12-03): each env its own fixed seed, the same every
    eval -- seed 0 for all gave every rollout the same gun (GIVEGUN's seed)."""
    import torch
    import rollout
    got = []

    def fake(vec, policy, device, opts):
        got.append([o["seed"] for o in opts])
        return [{"sectors_gained": 0, "waypoints": [0, 0], "death": 0, "combat": [0, 0, 0, 0, 0], "exit": 0,
                 "ret": 0.0} for _ in opts]
    monkeypatch.setattr(rollout, "run_rollouts", fake)
    labels = ["A 1 1", "A 1 1", "B 1 2", "B 1 2"]
    for _ in range(2):
        rollout.heldout_eval(None, labels, None, torch.device("cpu"), "mixed")
    assert got[0] == got[1], "the same seeds every eval: comparable over time"
    assert len(set(got[0])) == len(labels), "a seed each"
