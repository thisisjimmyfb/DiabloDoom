"""Environment tests (SPEC.md §5.3, §9 Phase 1, §10). Tests marked `game` launch the game."""

from __future__ import annotations

import collections
import dataclasses
import json
import time

import gymnasium as gym
import numpy as np
import pytest

from env import N_ACTIONS, DiabloDoomEnv, action, Engine, EngineConfig, EnvConfig, RewardConfig
from env.env import GUN_NAMES, MELEE_GUNS, RANGE_BANDS

RANDOM_STEPS = 10000      # random agent: decisions across resets
DETERM_STEPS = 1500       # determinism: decisions per run
VECTOR_K = 8              # throughput: instances
VECTOR_STEPS = 1000       # throughput: steps per instance
# MOVES = [i for i, a in enumerate(ACTIONS) if a != "CONSULT"]   (every action but CONSULT, until 2026-11-30)
# MOVES = list(range(len(ACTIONS)))   (the old table's indices, until 2026-12-28)
MOVES = list(range(2 ** N_ACTIONS))      # every decision


from env.obs import MAP_WP_INDEX, MAP_WP_SIZE, Preprocessor, stack_channels  # noqa: E402


def make_env(**kw) -> DiabloDoomEnv:
    return DiabloDoomEnv(EnvConfig(**kw))


@pytest.fixture
def env():
    e = make_env()
    yield e
    e.close()


@pytest.mark.game
def test_check_env():
    """Gymnasium's own API checks on one instance."""
    from gymnasium.utils.env_checker import check_env
    e = make_env()
    try:
        check_env(e, skip_render_check=True)
    finally:
        e.close()


@pytest.mark.game
def test_random_agent(env):
    """A random agent for RANDOM_STEPS decisions with resets never wedges."""
    rng = np.random.default_rng(0)
    env.reset(seed=0)
    episodes, modes = 0, {}
    t0 = time.time()
    for _ in range(RANDOM_STEPS):
        obs, r, term, trunc, info = env.step(int(rng.integers(2 ** N_ACTIONS)))
        assert obs.shape == env.observation_space.shape and obs.dtype == np.uint8
        modes[info["mode"]] = modes.get(info["mode"], 0) + 1
        if term or trunc:
            episodes += 1
            env.reset()
    dt = time.time() - t0
    print(f"random: {RANDOM_STEPS} decisions, {episodes} episodes, {RANDOM_STEPS / dt:.0f} steps/s; modes {modes}")
    assert episodes > 0


@pytest.mark.game
def test_determinism():
    """Same slot, seed and actions twice -> identical states and observations."""
    def run():
        e = make_env()
        try:
            rng = np.random.default_rng(123)
            e.reset(options={"seed": 42})
            # Start the measured run from a reset (LOAD + SEED), as training does.
            e.reset(options={"seed": 42})
            state, frames = None, []
            for _ in range(DETERM_STEPS):
                obs, r, term, trunc, info = e.step(int(rng.choice(MOVES)))
                state = info["state"]
                frames.append(int(obs.astype(np.int64).sum()))
                if term or trunc:
                    break
            return json.dumps(state, sort_keys=True), frames
        finally:
            e.close()
    a, fa = run()
    b, fb = run()
    assert a == b, f"final states differ:\n{a}\n{b}"
    assert fa == fb, "observations differ"


@pytest.mark.game
def test_vector_throughput():
    """VECTOR_K instances in AsyncVectorEnv step without error; prints steps/s."""
    envs = gym.vector.AsyncVectorEnv(
        [lambda: make_env() for _ in range(VECTOR_K)])
    try:
        envs.reset(seed=0)
        rng = np.random.default_rng(0)
        t0 = time.time()
        for _ in range(VECTOR_STEPS):
            envs.step(rng.integers(2 ** N_ACTIONS, size=VECTOR_K))
        dt = time.time() - t0
        print(f"vector: {VECTOR_K} instances, {VECTOR_STEPS * VECTOR_K / dt:.0f} steps/s")
    finally:
        envs.close()


@pytest.mark.game
def test_explore_strafe():
    """Holding A (PRESS A, 10 tics) moves sideways without turning."""
    e = make_env()
    try:
        e.reset(options={"seed": 0})
        s0 = e.state
        for _ in range(10):
            _, _, _, _, info = e.step(action("STRAFE_LEFT"))
        s1 = info["state"]
    finally:
        e.close()
    moved = ((s1["x"] - s0["x"]) ** 2 + (s1["y"] - s0["y"]) ** 2) ** 0.5
    assert s1["angle"] == s0["angle"], "a strafe never turns"
    assert moved > 32, f"moved only {moved:.0f} units"


def test_mechanism_once():
    """The mechanism reward's bookkeeping: once per mechanism per rollout.
    A door used from its other side is the same sector; a repeatable
    switch is the same line; a switch that also opens a new door is new."""
    e = make_env()                        # never started: no game needed
    e._used = set()

    def use(sectors=(), lines=()):
        return e._new_mechanisms([{"event": "use", "sectors": list(sectors), "lines": list(lines)}])
    assert use(sectors=[10]) is True      # open a door
    assert use(sectors=[10]) is False     # reopen it, or use it from the other side
    assert use(lines=[7]) is True         # a light switch (nothing moves)
    assert use(lines=[7]) is False        # the same switch again
    assert use(sectors=[10], lines=[8]) is True   # another switch, even for a known door
    assert use(sectors=[3, 10], lines=[8]) is True   # ...that now also starts a new lift
    assert e._new_mechanisms([{"event": "exit"}]) is False
    assert e._new_mechanisms([]) is False


def test_set_map():
    """set_map moves an instance to another map: installed saves (the old
    map's progress) are dropped and the warp changes; the same map is a
    no-op. Never started: no game needed."""
    e = make_env(engine=EngineConfig(warp="1 1"))
    e.install_state(4, b"old-map-progress", "ff")
    assert e.set_map(None, "1 1") is False and e._installed
    assert e.set_map(None, "1 2") is True
    assert e.cfg.engine.warp == "1 2" and not e._installed and not e._installed_visited


def test_keys_once():
    """The key reward's bookkeeping: once per colour per rollout, keys
    held at the start never pay, and a state without the field (between
    levels) changes nothing."""
    e = make_env()                        # never started: no game needed
    e._keys = 0
    assert e._new_keys({"keys": 0}) == 0
    assert e._new_keys({"keys": 1}) == 1  # blue
    assert e._new_keys({"keys": 1}) == 0  # still blue
    assert e._new_keys({}) == 0           # no level: nothing changes
    assert e._new_keys({"keys": 7}) == 2  # yellow and red at once
    assert e._new_keys({"keys": 7}) == 0
    e._keys = 4                           # red held at reset
    assert e._new_keys({"keys": 4}) == 0 and e._new_keys({"keys": 5}) == 1


def test_hits_and_death():
    """A hit (a tic with a hurt event, any amount, even none taken off the
    HP; a blast's pellets once) costs hit_unavoidable for a hitscan hit and
    hit_avoidable for any other kind, healing pays nothing, and a death
    ends the rollout with the death penalty. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=-0.05, hit_avoidable=-0.2, death=-100.0,
                        loot=0, health=0, fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0)
    e = make_env(rewards=only, max_tics=100000)
    hurt = lambda tic, kind: {"event": "hurt", "amount": 10, "monster": True, "kind": kind, "gametic": tic}
    states = iter([({"mode": "EXPLORE", "hp": 90, "tics": 10}, [hurt(1, "hitscan")] * 3),   # one blast
                   ({"mode": "EXPLORE", "hp": 100, "tics": 10}, []),                       # healed: nothing
                   ({"mode": "EXPLORE", "hp": 100, "tics": 10},
                    [hurt(2, "proj"), hurt(3, "melee")]),                                   # two hits, armour took them
                   ({"mode": "EXPLORE", "hp": -3, "dead": True, "tics": 10}, [hurt(4, "world")])])
    e.engine.command = lambda line: next(states)
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed = 0, None, 0, None, 0
    e._stack.reset(e._frame())
    rewards, ends = [], []
    for _ in range(4):
        _, r, term, trunc, _ = e.step(0)
        rewards.append(round(r, 6))
        ends.append(term)
    assert rewards == [-0.05, 0.0, -0.4, -100.2], rewards
    assert ends == [False, False, False, True]


@pytest.mark.game
def test_fast_tics():
    """E1M1: running (PRESS W) passes 4 units/tic within a few tics and
    then every tic counts (fast_tics, -rlfast added by the env), each
    paying `fast`; running into a wall has none."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0,
                        loot=0, health=0, fast=0.005, fast_speed=4, fast_path=False, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0)
    e = make_env(engine=EngineConfig(warp="1 1", extra_args=["--eval"]), rewards=only, max_tics=100000)
    try:
        assert e.cfg.engine.extra_args[-2:] == ["-rlfast", "4"]
        e.reset(options={"seed": 1})
        w = action("FORWARD")
        fast = []
        for _ in range(12):
            _, r, _, _, info = e.step(w)
            fast.append(info["state"]["fast_tics"])
            assert info["tics"] == 1 and r == pytest.approx(0.005 * fast[-1])
        assert fast[:2] == [0, 0] and fast[-6:] == [1] * 6, fast
        for _ in range(200):                # on until a wall stops the player
            _, r, _, _, info = e.step(w)
        assert info["state"]["fast_tics"] == 0 and r == 0.0, "pushing into a wall is not moving"
    finally:
        e.close()


@pytest.mark.game
def test_press():
    """E1M1, a decision every tic: PRESS W runs (accelerating, facing
    unchanged), PRESS L turns about 7 degrees a tic in place, PRESS WL
    does both at once, PRESS alone lets the player coast to a stop. The
    removed commands (WALK, TURNL; 2026-12-03) do nothing. (GOTO is back,
    2026-12-26: test_goto.)"""
    e = make_env(engine=EngineConfig(warp="1 1", extra_args=["--eval"]), max_tics=100000)
    try:
        def hold(name, n):
            x, y, a = e.state["x"], e.state["y"], e.state["angle"]
            for _ in range(n):
                _, _, _, _, info = e.step(name)
                assert info["tics"] == 1, (name, info["tics"])
            d = info["state"]
            return float(np.hypot(d["x"] - x, d["y"] - y)), (d["angle"] - a) % 360
        e.reset(options={"seed": 1})
        moved, turned = hold(action("FORWARD"), 10)
        assert moved > 45 and turned == 0, (moved, turned)
        moved, turned = hold(action(), 40)
        assert moved > 10 and e.state["x"] == e.step(action())[4]["state"]["x"], "coasts, then stops"
        moved, turned = hold(action("TURN_LEFT"), 10)
        assert moved < 3 and 55 <= turned <= 75, (moved, turned)
        moved, turned = hold(action("FORWARD", "TURN_LEFT"), 10)
        assert moved > 40 and 55 <= turned <= 75, (moved, turned)
        hold(action(), 40)
        # d, _ = e.engine.command("TURNL")
        # assert d["tics"] == 10, "a legacy 45-degree turn runs to its end"
        # d, _ = e.engine.command("WALK 0")
        # assert d["tics"] > 10   (TURNL and WALK removed 2026-12-03)
        x, y, a = e.state["x"], e.state["y"], e.state["angle"]
        # for cmd in ("TURNL", "WALK 0", "GOTO 0 0"):   (until 2026-12-26: GOTO is back)
        for cmd in ("TURNL", "WALK 0"):
            d, _ = e.engine.command(cmd)
            assert (d["x"], d["y"], d["angle"]) == (x, y, a), f"{cmd} is removed: it does nothing"
        hold(action(), 1)
    finally:
        e.close()


def test_turn_waste():
    """Wasted rotation, from the facing: a turn against the last 8 tics'
    net turn costs turn_waste per 45 degrees of 2 x min(|turn|, |net|) --
    a steady turn either way, holding still, a turn after the window has
    passed and a teleport cost nothing. Engine faked: one tic per step."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=-45.0, turn_waste_window=8, momentum_flip=0,
                        fall=0, wall_look=0)     # -45 per 45 degrees: reward = -wasted degrees
    e = make_env(rewards=only, max_tics=100000)
    angles = [10, 20, 13, 20, 350, 0, 350] + [350] * 8 + [0]
    xs = [0, 0, 0, 0, 0, 500, 500] + [500] * 8 + [500]          # x jumps 500: a teleport
    states = iter([{"mode": "EXPLORE", "hp": 100, "tics": 1, "x": x, "y": 0, "angle": a}
                   for x, a in zip(xs, angles)])
    e.engine.command = lambda line: (next(states), [])
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 0}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed = 0, None, 0, None, 0
    e._stack.reset(e._frame())
    got = [round(e.step(action())[1], 6) for _ in angles]
    want = [0, 0, -14, 0, -40, 0, 0] + [0] * 8 + [0]
    #  +10 +10, then -7 against +20: 14 wasted; +7 with the net; -30 across
    #  0/360 against +20: 40; teleport resets; -10, then 8 still tics push
    #  it out of the window, so the +10 back costs nothing.
    assert got == want, got


def test_momentum_flip():
    """A step moving momentum_flip_speed (4) or more units a tic, turned more than
    90 degrees from the last such velocity within momentum_flip_window tics,
    costs momentum_flip in any direction; slow wobble, gradual turns, a reversal
    after the window and a teleport don't. Engine faked: one tic per step."""
    only = RewardConfig(turn=0, mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=-1.0, momentum_flip_window=5, momentum_flip_speed=4.0,
                        fall=0, wall_look=0, wall_look_dist=0)
    e = make_env(rewards=only, max_tics=100000)
    pos = [(10, 0), (20, 0), (22, 0), (20, 0), (10, 0),   # east fast, slows, west fast: a flip
           (10, 8), (10, 16), (18, 22),                    # north (exactly 90 from west: none), then a 37-degree turn
           (16, 21), (17, 22), (16, 21),                   # slow wobble: none
           (16, 13),                                       # south, 1 tic after a slow stretch: a flip against NE
           (16, 13), (16, 13), (16, 13), (16, 13), (16, 13), (16, 13),  # 6 still tics: past the window
           (16, 21),                                       # north again: none
           (516, 21), (516, 13)]                           # a teleport, then south: none
    states = iter([{"mode": "EXPLORE", "hp": 100, "tics": 1, "x": x, "y": y, "angle": 0} for x, y in pos])
    e.engine.command = lambda line: (next(states), [])
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 0}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed = 0, None, 0, None, 0
    e._stack.reset(e._frame())
    got = [e.step(action())[1] for _ in pos]
    want = [0, 0, 0, 0, -1.0, 0, 0, 0, 0, 0, 0, -1.0] + [0] * 6 + [0, 0, 0]
    assert got == want, got


def test_momentum_flip_melee():
    """Fists reverse free only with a monster in line of sight (foe_dist);
    a gun pays either way."""
    only = RewardConfig(turn=0, mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=-1.0, fall=0, wall_look=0, wall_look_dist=0, range=0, range_melee=0)

    def flips(weapon, foe):
        st = [({"mode": "EXPLORE", "hp": 100, "tics": 1, "x": x, "y": 0, "angle": 0, "weapon": weapon, "foe_dist": foe}, [])
              for x in (10, 20, 10)]
        e = _fake_explore(only, st)
        return sum(e.step(action())[1] for _ in st)

    assert flips(0, 300) == 0
    assert flips(0, -1) == only.momentum_flip
    assert flips(1, 300) == flips(1, -1) == only.momentum_flip


def _fake_explore(rewards, states):
    """An env on a faked engine: each step returns the next (state, events)."""
    e = make_env(rewards=rewards, max_tics=100000)
    it = iter(states)
    e.engine.command = lambda line: next(it)
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "gametic": 0}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._items_spawned = e._items_picked = 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
    e._stack.reset(e._frame())
    return e


def test_item_approach():
    """While a practice item lies, each unit closed toward it pays
    item_approach and each unit away costs it; nothing once it is picked
    up or its 10 s are up. Engine faked, one tic per step."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0,
                        fall=0, wall_look=0, item_approach=0.01)

    def at(x, events=(), gametic=1):
        return {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": x, "y": 0, "gametic": gametic}, list(events)
    item = {"event": "item", "x": 100, "y": 0, "gametic": 0}
    pick = {"event": "pickup", "kind": "loot", "practice": True}
    walk = action("FORWARD")
    e = _fake_explore(only, [at(0, [item]), at(10), at(20), at(10), at(20, [pick]), at(30)])
    got = [round(e.step(walk)[1], 6) for _ in range(6)]
    assert got == [0, 0.1, 0.1, -0.1, 0.1, 0], got
    e = _fake_explore(only, [at(0, [item]), at(10, gametic=350), at(20, gametic=351)])
    got = [round(e.step(walk)[1], 6) for _ in range(3)]
    assert got == [0, 0.1, 0], got


def test_range():
    """Each unit the nearest monster in sight moves toward the ready
    weapon's band (RANGE_BANDS) pays range, each unit away costs it;
    inside the band, with no monster, or on a jump (another monster)
    nothing. Engine faked, one tic per step."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, range=0.01)

    def at(foe, weapon=4):                       # the rocket launcher: 192..768
        return {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "weapon": weapon, "foe_dist": foe}, []
    walk = action("FORWARD")
    e = _fake_explore(only, [at(100), at(150), at(130), at(300), at(320), at(-1), at(500), at(800), at(810)])
    got = [round(e.step(walk)[1], 6) for _ in range(9)]
    assert got == [0, 0.5, -0.2, 0, 0, 0, 0, 0, -0.1], got
    hi = RANGE_BANDS[0][1]                                           # fists: 0..hi
    e = _fake_explore(only, [at(hi + 20, 0), at(hi - 20, 0), at(hi - 40, 0)])
    got = [round(e.step(walk)[1], 6) for _ in range(3)]
    assert got == [0, round(only.range_melee * 20, 6), 0], got     # 20 units closer at range_melee a unit


def test_reload_back():
    """reload_back (2026-12-14): a step begun reloading a gun in reload_guns
    pays reload_back a map unit the player moved away from each monster within
    reload_safe (near_foes at the step's start; its own move, along the line
    to each) and costs it a unit toward one, in place of range; none near, not
    reloading, or a gun whose reload doesn't show: range as before. Busy
    (wbusy) counts for reload_busy_guns alone. Engine faked, one tic per step."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, range=0.01)
    k, safe = only.reload_back, only.reload_safe
    shown = only.reload_busy_guns[0]
    hidden = next(g for g in RANGE_BANDS if g not in only.reload_guns and g not in MELEE_GUNS)
    off = lambda g, x: max(0, RANGE_BANDS[g][0] - x) + max(0, x - RANGE_BANDS[g][1])
    east, north, far = [300, 0], [-40, 300], [safe + 100, 0]   # north: square to the player at x -40

    def at(x, foes, reload=True, w=shown, busy=False, foe=300):
        return {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": x, "y": 0, "angle": 0, "weapon": w, "foe_dist": foe,
                "foe_rel": 0, "reload": reload, "wbusy": busy, "near_foes": foes}, []
    walk = action("BACK")
    # back 40 from one east; then 20 toward two east (and one north, square to it);
    # then 40 away from one beyond reload_safe; then not reloading
    e = _fake_explore(only, [at(0, [east]), at(-40, [east, east, north]), at(-20, [far]), at(-60, [far], False, foe=280),
                             at(-60, [far], False, foe=320)])
    got = [e.step(walk)[1] for _ in range(5)]
    want = [0, k * 40, -k * 20 * 2, 0, only.range * (off(shown, 280) - off(shown, 320))]
    assert got == pytest.approx(want, abs=1e-6), got
    for state, want in ((lambda x, f: at(x, [east], False, busy=True, foe=f), k * 40),           # busy, a busy gun
                        (lambda x, f: at(x, [east], w=hidden, foe=f), only.range * (off(hidden, 300) - off(hidden, 340)))):  # no reload shown
        e = _fake_explore(only, [state(0, 300), state(-40, 340)])
        got = [e.step(walk)[1] for _ in range(2)]
        assert got == pytest.approx([0, want]), got
    e = _fake_explore(dataclasses.replace(only, reload_back=0), [at(0, [east]), at(-40, [east], foe=340)])
    assert [e.step(walk)[1] for _ in range(2)] == pytest.approx([0, only.range * (off(shown, 300) - off(shown, 340))])


def test_range_own():
    """range_own (2026-12-14): range pays for the player's own move along the line
    to the nearest monster, the band judged at the distance that move alone
    would leave: a monster chasing in pays standing still nothing, backing off
    one under the band pays though it closes faster. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, range=0.01, range_out=0)
    gun = 4
    lo, hi = RANGE_BANDS[gun]

    def at(x, foe):                              # facing east, the monster east
        return {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": x, "y": 0, "angle": 0, "weapon": gun, "foe_dist": foe,
                "foe_rel": 0}, []
    walk = action("FORWARD")
    # beyond the band: 40 in while it closes 20 too; standing while it closes 50; a jump;
    # under the band: 40 back while it closes 10
    e = _fake_explore(only, [at(0, hi + 300), at(40, hi + 240), at(40, hi + 190), at(40, lo - 50), at(0, lo - 60)])
    got = [e.step(walk)[1] for _ in range(5)]
    assert got == pytest.approx([0, only.range * 40, 0, 0, only.range * 40], abs=1e-9), got


def test_face():
    """face (2026-12-16): the degrees the player's own turn closed toward the nearest
    monster in sight (foe_rel, positive left; behind too) pay face each, the degrees
    opened cost the same, so turning back and forth nets nothing; asleep, beyond
    face_reach, or another monster (a jump in distance): nothing. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, range=0, range_out=0,
                        reload_back=0, face=0.01)

    def at(angle, rel, foe=300, awake=True):
        return {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "angle": angle, "weapon": 2, "foe_dist": foe,
                "foe_rel": rel, "foe_awake": awake}, []
    turn = action("TURN_LEFT")
    # behind (170, left): 30 left, then 30 back right; the monster moving: nothing; 180 behind,
    # 20 left; across 180 (wrap): 30 right takes it from 160 left to 170 right; then 20 left
    # with it on the right: away
    e = _fake_explore(only, [at(0, 170), at(30, 140), at(0, 170), at(0, 180), at(20, 160), at(350, -160), at(10, 180)])
    got = [e.step(turn)[1] for _ in range(7)]
    assert got == pytest.approx([0, 0.3, -0.3, 0, 0.2, -0.1, -0.2], abs=1e-9), got
    for states in ([at(0, 170, awake=False), at(30, 140, awake=False)],
                   [at(0, 170, foe=only.face_reach + 10), at(30, 140, foe=only.face_reach + 10)],
                   [at(0, 170, foe=300), at(30, 140, foe=500)]):
        e = _fake_explore(only, states)
        assert [e.step(turn)[1] for _ in range(2)] == [0, 0]


def test_range_out():
    """range_out (2026-12-14): each tic the nearest monster in sight is awake,
    within range_out_reach and outside the ready weapon's band costs range_out;
    inside the band, asleep or farther: nothing. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, range=0, reload_back=0)
    gun = 4
    lo, hi = RANGE_BANDS[gun]
    assert hi < only.range_out_reach

    def at(foe, awake=True):
        return {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "angle": 0, "weapon": gun, "foe_dist": foe,
                "foe_rel": 0, "foe_awake": awake}, []
    e = _fake_explore(only, [at(hi + 10), at(hi + 10), at((lo + hi) // 2), at(lo - 10), at(lo - 10, False),
                             at(only.range_out_reach + 10), at(only.range_out_reach + 10)])
    got = [e.step(action())[1] for _ in range(7)]
    # the cost is judged at the step's start
    assert got == pytest.approx([0, only.range_out, only.range_out, 0, only.range_out, 0, 0]), got


def test_reload_back_cap():
    """reload_max_foes (2026-12-14): only the nearest reload_max_foes monsters
    count toward reload_back. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, range=0, range_out=0)
    n = only.reload_max_foes
    foes = [[100 + 10 * i, 0] for i in range(n + 2)]

    def at(x):
        return {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": x, "y": 0, "angle": 0, "weapon": only.reload_guns[0],
                "foe_dist": 100, "foe_rel": 0, "reload": True, "near_foes": foes}, []
    e = _fake_explore(only, [at(0), at(-40)])
    got = [e.step(action("BACK"))[1] for _ in range(2)]
    assert got == pytest.approx([0, only.reload_back * 40 * n]), got


def test_turn():
    """Each tic a turn key was held costs turn, on its step (2026-11-21; all
    paid when the rollout ended before); CTRL alone isn't a turn, nor a turn in combat (a monster began
    an attack within turn_combat_tics before the step, attack_age). Engine
    faked, one tic per step."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, range=0, orbit=0, turn=-1.0)

    def at(age=-1):
        return {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "attack_age": age}, []
    # The state after step 2 is in combat (a monster began an attack 50 tics
    # ago), so step 3's turn is free; 200 tics ago is past the window.
    e = _fake_explore(only, [at(), at(50), at(200), at(), at()])
    e.cfg.max_tics = 5
    acts = [action("FORWARD", "TURN_LEFT"), action("FIRE"), action("STRAFE_RIGHT", "TURN_LEFT"), action("STRAFE_RIGHT", "TURN_RIGHT", "FIRE"), action("FORWARD")]
    got = [e.step(a)[1] for a in acts]
    assert got == [-1.0, 0, 0, -1.0, 0], got


def test_view():
    """Each hit pays view x its share of the monster's max HP x the monsters
    in the view cone then (the damage event's inview), on the hit's step
    like damage, kept after a death. Engine faked, one tic per step."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, range=0, turn=0,
                        damage=0, kill=0, view=2.0)

    def at(events=(), dead=False):
        return {"mode": "EXPLORE", "hp": 0 if dead else 100, "dead": dead, "tics": 1, "x": 0, "y": 0}, list(events)
    hit = lambda amount, inview: {"event": "damage", "amount": amount, "max": 100, "kill": False, "inview": inview}
    walk = action("FORWARD")
    e = _fake_explore(only, [at([hit(50, 3)]), at([hit(25, 1)]), at()])
    e.cfg.max_tics = 3
    got = [e.step(walk)[1] for _ in range(3)]
    assert got == [pytest.approx(2.0 * 0.5 * 3), pytest.approx(2.0 * 0.25 * 1), 0], got
    e = _fake_explore(only, [at([hit(50, 3)]), at(dead=True)])
    assert [e.step(walk)[1] for _ in range(2)] == [pytest.approx(3.0), 0], "kept after a death"


def test_door_pays_once():
    """A door's own sector never counts (the engine's door_sectors):
    stepping into the door doesn't reach the portal goal, the room behind
    it does, and neither pays (the sector reward, removed 2026-12-14).
    Engine faked: no game needed."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0)
    e = make_env(rewards=only, max_tics=100000, portal_goal=1)
    states = iter([(5, 0), (6, 1), (7, 1)])      # (sectors, door_sectors): room, door, next room

    def command(line):
        sectors, doors = next(states)
        return {"mode": "EXPLORE", "hp": 100, "tics": 1, "sectors": sectors, "door_sectors": doors}, []
    e.engine.command = command
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100, "sectors": 5, "door_sectors": 0}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._best_sectors = e._start_sectors = 5
    e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
    e._stack.reset(e._frame())
    w = action("FORWARD")
    got = [(round(r, 6), term) for _, r, term, _, _ in (e.step(w) for _ in range(3))]
    # assert got == [(0.0, False), (0.0, False), (15.0, True)], got   (the sector reward, before 2026-12-14)
    assert got == [(0.0, False), (0.0, False), (0.0, True)], got


def test_fast_forward():
    """The fast pay goes by the movement's direction against the facing
    (RewardConfig.fast_forward): full forward, about 70% on a forward
    diagonal, nothing strafing or backing up; off, every fast tic pays.
    Engine faked: one tic per step, one fast tic each."""
    def run(dx, dy, angle, forward=True):
        only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                            fast=1.0, fast_forward=forward, look=0, turn_waste=0, momentum_flip=0,
                            fall=0, wall_look=0)
        e = make_env(rewards=only, max_tics=100000)
        e.engine.command = lambda line: ({"mode": "EXPLORE", "hp": 100, "tics": 1, "fast_tics": 1,
                                          "x": 100 + dx, "y": 100 + dy, "z": 0, "angle": angle}, [])
        e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
        e.state = {"mode": "EXPLORE", "hp": 100, "x": 100, "y": 100, "z": 0, "angle": angle}
        e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
        e._best_sectors = e._start_sectors = 0
        e._keys, e._goal, e._group, e._slot, e._seed = 0, None, 0, None, 0
        e._stack.reset(e._frame())
        return e.step(action("FORWARD"))[1]

    assert run(10, 0, 0) == pytest.approx(1.0), "forward (facing east)"
    assert run(0, 10, 90) == pytest.approx(1.0), "forward (facing north)"
    assert run(7, 7, 0) == pytest.approx(np.cos(np.radians(45))), "forward diagonal"
    assert run(0, 10, 0) == pytest.approx(0.0, abs=1e-9), "strafing"
    assert run(-10, 0, 0) == 0.0, "backing up"
    assert run(-10, 0, 0, forward=False) == pytest.approx(1.0), "off: every fast tic pays"


def test_fall_floor():
    """With the engine's floor (2026-11-29): the floor under the player more
    than a step (24) lower than a tic ago costs fall -- a 32-unit ledge too;
    stairs (24 or less a tic, however many), a lift (8 a tic), going up, a
    teleport and a multi-tic step never do. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=-1.0, wall_look=0)

    def run(floors, xs=None, tics=None):
        e = make_env(rewards=only, max_tics=100000)
        xs = xs or [0] * len(floors)
        tics = tics or [1] * len(floors)
        states = iter([{"mode": "EXPLORE", "hp": 100, "tics": t, "x": x, "y": 0, "z": f, "floor": f}
                       for x, f, t in zip(xs[1:], floors[1:], tics[1:])])
        e.engine.command = lambda line: (next(states), [])
        e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
        e.state = {"mode": "EXPLORE", "hp": 100, "x": xs[0], "y": 0, "z": floors[0], "floor": floors[0]}
        e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
        e._best_sectors = e._start_sectors = 0
        e._keys, e._goal, e._group, e._slot, e._seed = 0, None, 0, None, 0
        e._stack.reset(e._frame())
        return [round(e.step(action("FORWARD"))[1], 6) for _ in floors[1:]]

    assert run([64, 32, 32]) == [-1.0, 0.0], "a 32-unit ledge"
    assert run([128, 104, 80, 56, 32, 8]) == [0.0] * 5, "stairs: 24 a step"
    assert run([64, 56, 48, 40, 32, 24, 16, 8, 0]) == [0.0] * 8, "a lift"
    assert run([0, 24, 128, 128]) == [0.0] * 3, "going up"
    assert run([128, 0], xs=[0, 500]) == [0.0], "a teleport"
    assert run([128, 0], tics=[1, 5]) == [0.0], "a multi-tic step"


def test_fall():
    """A freefall of 64+ units (accelerating past 10 units a tic) costs fall,
    once, on landing, whatever its height; a lift lowering 4 or 8 a tic
    (the blazing one), stairs down,
    going up and a teleport never do. Engine faked: one tic per step."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=-1.0, wall_look=0)

    def run(zs, xs=None):
        e = make_env(rewards=only, max_tics=100000)
        xs = xs or [0] * len(zs)
        states = iter([{"mode": "EXPLORE", "hp": 100, "tics": 1, "x": x, "y": 0, "z": z}
                       for x, z in zip(xs[1:], zs[1:])])
        e.engine.command = lambda line: (next(states), [])
        e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
        e.state = {"mode": "EXPLORE", "hp": 100, "x": xs[0], "y": 0, "z": zs[0]}
        e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
        e._best_sectors = e._start_sectors = 0
        e._keys, e._goal, e._group, e._slot, e._seed = 0, None, 0, None, 0
        e._stack.reset(e._frame())
        return [round(e.step(action("FORWARD"))[1], 6) for _ in zs[1:]]

    freefall = [128, 127, 125, 122, 118, 113, 107, 100, 92, 83, 73, 62, 50, 37, 23, 8, 0, 0, 0]
    got = run(freefall)
    assert got[:-2] == [0.0] * (len(got) - 2) and got[-2] == -1.0 and got[-1] == 0.0, got
    deep = [256 - sum(range(i + 1)) for i in range(23)] + [0, 0, 0]
    deep = [max(z, 0) for z in deep]
    got = run(deep)
    assert sorted(got) == [-1.0] + [0.0] * (len(got) - 1), f"a 256-unit fall costs the same: {got}"
    assert run([128 - 4 * i for i in range(33)] + [0, 0]) == [0.0] * 34, "a lift: 4 units a tic"
    assert run([256 - 8 * i for i in range(33)] + [0, 0]) == [0.0] * 34, "a blazing lift: 8 units a tic"
    assert run([256 - 9 * i for i in range(29)] + [4, 4]) == [0.0] * 30, "a lift with truncation noise"
    stairs = [64, 64, 56, 48, 48, 48, 40, 32, 32, 32, 24, 16, 16, 16, 8, 0, 0, 0]
    assert run(stairs) == [0.0] * (len(stairs) - 1), "stairs: short drops with treads between"
    assert run(list(reversed(freefall))) == [0.0] * (len(freefall) - 1), "going up never costs"
    assert run([128, 0, 0], xs=[0, 500, 500]) == [0.0, 0.0], "a teleport is no fall"


def test_wall_look_rule():
    """wall_look charges each tic the wall ahead (look_dist: through
    fences with a monster in view past them, when the engine sends it) is nearer than wall_look_dist, unless a usable wall is in reach (wall_use) or there is
    no wall ahead. Engine faked: one tic per step, no game needed."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0,
                        wall_look=-1.0, wall_look_dist=48.0)
    e = make_env(rewards=only, max_tics=100000)
    states = iter([{"wall_dist": 20, "wall_use": False}, {"wall_dist": 47, "wall_use": False},
                   {"wall_dist": 48, "wall_use": False}, {"wall_dist": -1, "wall_use": False},
                   {"wall_dist": 20, "wall_use": True}, {"wall_dist": 30},
                   {"wall_dist": 20, "look_dist": -1}, {"wall_dist": 20, "look_dist": 90},    # a bare fence: charged
                   {"wall_dist": 20, "look_dist": 90, "foe_rel": 10, "foe_dist": 300},          # a monster in view past it
                   {"wall_dist": 20, "look_dist": 40, "foe_rel": 10, "foe_dist": 300},          # a wall close behind the fence
                   {"wall_dist": 20, "look_dist": 90, "foe_rel": 120, "foe_dist": 300},         # the monster off screen
                   {"wall_dist": 20, "look_dist": 90, "foe_rel": 0, "foe_dist": 15}])           # the monster this side of it
    e.engine.command = lambda line: ({"mode": "EXPLORE", "hp": 100, "tics": 1, **next(states)}, [])
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed = 0, None, 0, None, 0
    e._stack.reset(e._frame())
    got = [e.step(action())[1] for _ in range(12)]
    assert got == [-1.0, -1.0, 0.0, 0.0, 0.0, -1.0, -1.0, -1.0, 0.0, -1.0, -1.0, -1.0], got


@pytest.mark.game
def test_wall_dist():
    """E1M1: the state line's wall_dist is the distance to the wall straight
    ahead: running into one brings it under 48 (charged), facing back into
    the room puts it beyond (or -1, nothing within 128)."""
    only = RewardConfig(turn=0, mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0,
                        wall_look=-1.0, wall_look_dist=48.0)
    e = make_env(engine=EngineConfig(warp="1 1", extra_args=["--eval"]), rewards=only, max_tics=100000)
    try:
        e.reset(options={"seed": 1})
        for _ in range(26):                 # turn round to face the start room's back wall
            e.step(action("TURN_LEFT"))
        for _ in range(60):                 # run until the wall stops the player
            _, r, _, _, info = e.step(action("FORWARD"))
        d = info["state"]
        assert 0 <= d["wall_dist"] < 48 and d["wall_use"] is False and r == -1.0, (d["wall_dist"], r)
        for _ in range(26):                 # turn back round, away from the wall
            _, r, _, _, info = e.step(action("TURN_LEFT"))
        d = info["state"]
        assert (d["wall_dist"] == -1 or d["wall_dist"] >= 48) and r == 0.0, (d["wall_dist"], r)
    finally:
        e.close()


@pytest.mark.game
def test_look_reward():
    """E1M1: turning a full circle in place, every tic pays look x
    max(0, cos(portal_rel)) -- portal_rel, the angle to the nearest
    portal of the current sector into an unvisited sector -- so full
    credit facing it and nothing facing away."""
    only = RewardConfig(turn=0, mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0,
                        loot=0, health=0, fast=0, look=1.0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0)
    e = make_env(engine=EngineConfig(warp="1 1", extra_args=["--eval"]), rewards=only, max_tics=100000)
    try:
        e.reset(options={"seed": 1})
        got = []
        for _ in range(55):                 # about 7 degrees a tic: a full turn
            _, r, _, _, info = e.step(action("TURN_LEFT"))
            rel = info["state"].get("portal_rel")
            assert rel is not None and -180 <= rel <= 180, info["state"]
            assert r == pytest.approx(max(0.0, np.cos(np.radians(rel))), abs=1e-9), (r, rel)
            got.append(r)
        assert max(got) > 0.99 and min(got) == 0.0, (max(got), min(got))
    finally:
        e.close()


@pytest.mark.game
def test_command_batch():
    """Commands joined with ';' run on one tic: PRESS W; PRESS A holds both
    keys (the same run as PRESS WA), PRESS W; USE runs and uses in one
    1-tic decision, and a line without PRESS releases the keys. Separate
    lines still run one per tic."""
    e = make_env(engine=EngineConfig(warp="1 1", extra_args=["--eval"]), max_tics=100000)
    try:
        def run(lines):
            e.reset(options={"seed": 1})
            x, y = e.state["x"], e.state["y"]
            for line in lines:
                d, _ = e.engine.command(line)
                assert d["tics"] == 1, (line, d["tics"])
            return d["x"], d["y"], float(np.hypot(d["x"] - x, d["y"] - y))
        one = run(["PRESS WA"] * 10)
        assert run(["PRESS W; PRESS A"] * 10) == one, "two PRESS commands in a line add up"
        assert run([" PRESS W ;PRESS A; "] * 10) == one, "spaces and an empty piece are ignored"
        assert run(["PRESS W; PRESS S; PRESS A"] * 10) == run(["PRESS A"] * 10), "W and S cancel"
        assert run(["PRESS W; USE"] * 10)[2] > 45, "USE in the line doesn't release the keys"
        held = run(["PRESS W"] * 15)[2]
        released = run(["PRESS W"] * 10 + ["USE"] * 5)[2]
        assert released < held - 5, (released, held)
        e.reset(options={"seed": 1})
        d, _ = e.engine.command("PRESS W\nPRESS A")
        assert d["tics"] == 2, "separate lines: one per tic"
    finally:
        e.close()


def test_key_goal():
    """With key_goal a new key colour ends the rollout (terminated, end
    "key", the key reward paid); one held from the start never does, and
    without key_goal a key only pays. Engine faked: no game needed."""
    only = RewardConfig(mechanism=0, key=25.0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0,
                        loot=0, health=0, fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0)
    for goal in (True, False):
        e = make_env(rewards=only, max_tics=100000, key_goal=goal)
        states = iter([{"mode": "EXPLORE", "hp": 100, "tics": 5, "keys": 1},    # blue held from the start
                       {"mode": "EXPLORE", "hp": 100, "tics": 5, "keys": 3}])   # yellow picked up
        e.engine.command = lambda line: (next(states), [])
        e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
        e.state = {"mode": "EXPLORE", "hp": 100, "keys": 1}
        e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
        e._best_sectors = e._start_sectors = 0
        e._keys, e._goal, e._group, e._slot, e._seed = 1, None, 0, None, 0
        e._stack.reset(e._frame())
        _, r, term, _, info = e.step(0)
        assert (r, term, info["end"], info["key"]) == (0.0, False, None, False)
        _, r, term, _, info = e.step(0)
        assert r == 25.0
        if goal:
            assert term and info["end"] == "key" and info["key"]
        else:
            assert not term and info["end"] is None and not info["key"]


def test_pickup_rewards():
    """Pickup events: loot and armor pay `loot` per item, health pays
    `health` per HP healed, keys and other things pay nothing here (keys
    pay through the state's key mask). Engine faked: no game needed."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0,
                        loot=5.0, health=0.2)
    e = make_env(rewards=only, max_tics=100000)
    st = {"mode": "EXPLORE", "hp": 50, "tics": 5}
    pick = lambda kind, hp=0: {"event": "pickup", "kind": kind, "hp": hp, "gametic": 1}
    steps = iter([[pick("loot")], [pick("health", 25)], [pick("armor"), pick("loot")],
                  [pick("key"), pick("other")], [pick("health", 1)]])
    e.engine.command = lambda line: (dict(st), next(steps))
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = dict(st)
    e._prev_hp, e._tics, e._combat_steps = 50, 0, 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed = 0, None, 0, None, 0
    e._stack.reset(e._frame())
    rewards = [round(e.step(0)[1], 6) for _ in range(5)]
    assert rewards == [5.0, 5.0, 10.0, 0.0, 0.2], rewards


@pytest.mark.game
def test_mechanism_reward_once():
    """In E1M1: the first USE that opens a door pays the mechanism reward;
    reopening the same door once it has closed again pays nothing."""
    rc = RewardConfig(mechanism=100.0, mechanism_once=True)    # large, so it stands out; the once rule (2026-11-30: off by default)
    e = DiabloDoomEnv(EnvConfig(engine=EngineConfig(warp="1 1", extra_args=["--eval"]),
                                max_tics=100000, rewards=rc))
    use, noop = action("USE"), action()
    moves = [a for a in (action("FORWARD"), action("TURN_LEFT"), action("TURN_RIGHT"), action("STRAFE_LEFT"), action("STRAFE_RIGHT"), action("FORWARD", "TURN_LEFT"), action("FORWARD", "TURN_RIGHT"))]
    events = []
    command = e.engine.command

    def logged(line):
        d, ev = command(line)
        events.extend(x for x in ev if x.get("event") == "use")
        return d, ev
    e.engine.command = logged
    try:
        rng = np.random.default_rng(1)
        e.reset(options={"seed": 0})
        found = False
        for _ in range(4000):                 # random explore, heavy on USE, until a door opens
            # a move is held for 8 tics (single random tics barely move)
            act, n_tics = (use, 1) if rng.random() < 0.3 else (int(rng.choice(moves)), 8)
            for _ in range(n_tics):
                n = len(events)
                _, r, term, trunc, _ = e.step(act)
                if len(events) > n:
                    found = True
                    break
                if term or trunc:
                    e.reset(options={"seed": 0})
            if found:
                break
        else:
            pytest.fail("no mechanism used in 4000 random actions")
        first = events[-1]
        assert first["sectors"] and r >= 90, f"the first use pays ({first}, reward {r})"

        reopened = 0
        for _ in range(3):                    # ~340 tics: the door closes, then reopen it
            for _ in range(340):
                e.step(noop)
            n = len(events)
            _, r, *_ = e.step(use)
            if len(events) > n:
                assert events[-1]["sectors"] == first["sectors"]
                assert r < 50, f"reopening the same door pays nothing (reward {r})"
                reopened += 1
        assert reopened > 0, "the door should reopen once it has closed"
    finally:
        e.close()


@pytest.mark.game
def test_spawn_consult():
    """-rlspawn (no map monsters): a practice monster appears on screen
    without starting combat; the engine's CONSULT command removes it (the
    policy has no CONSULT action since 2026-11-30; the harness sends it).
    Spawns follow SEED: the same seed and actions give the same run."""
    def run():
        e = make_env(engine=EngineConfig(warp="1 1", extra_args=["--eval", "-rlspawn", "60"]),
                     max_tics=100000)
        try:
            rng = np.random.default_rng(7)
            _, info = e.reset(options={"seed": 3})
            trace = []
            for _ in range(600):
                s = info["state"]
                assert s["mode"] == "EXPLORE", "a practice monster never starts combat"
                if s["monstervis"]:
                    d, _ = e.engine.command("CONSULT")
                    return trace, s, 0.0, d
                _, _, _, _, info = e.step(int(rng.choice([action(), action(), action("TURN_LEFT"), action("TURN_RIGHT")])))
                trace.append((info["state"]["x"], info["state"]["y"], info["state"]["monstervis"]))
            pytest.fail("no practice monster in 600 steps")
        finally:
            e.close()
    trace, seen, r, after = run()
    assert not after["monstervis"] and after["kills"] == seen["kills"], "removed, not killed"
    assert run()[0] == trace, "spawns are deterministic under SEED"


@pytest.mark.game
def test_practice_items():
    """-rlitems: practice loot appears ahead (an "item" event with its
    position); walking onto it picks it up, pays the loot reward and
    counts in info["items"] as [spawned, picked up]."""
    import math
    e = make_env(engine=EngineConfig(warp="1 1", extra_args=["--eval", "-rlitems", "30"]),
                 max_tics=100000)
    target = None
    command = e.engine.command

    def spy(line):
        nonlocal target
        d, events = command(line)
        for ev in events:
            if ev.get("event") == "item":
                target = (ev["x"], ev["y"])
            elif ev.get("event") == "pickup" and ev.get("practice"):
                target = None
        return d, events
    e.engine.command = spy
    try:
        e.reset(options={"seed": 0})
        idle, w, left, right = (a for a in (action(), action("FORWARD"), action("TURN_LEFT"), action("TURN_RIGHT")))
        loot = 0.0
        for _ in range(2000):
            s, a = e.state, idle
            if target is not None:     # turn to the item, then walk onto it
                rel = (math.degrees(math.atan2(target[1] - s["y"], target[0] - s["x"]))
                       - s["angle"] + 180) % 360 - 180
                a = left if rel > 4 else right if rel < -4 else w
            _, _, _, _, info = e.step(a)
            loot += info["terms"].get("loot", 0.0)
            if info["items"][1] >= 2:
                break
        assert info["items"][1] >= 2, f"two practice items picked up (items {info['items']})"
        assert loot == pytest.approx(RewardConfig().loot * info["items"][1]), "each pays the loot reward"
    finally:
        e.close()


def test_goal_dist():
    """The distance penalty's goal: the nearest portal of the current
    sector (portal_dist); the exit and frontier distances don't count, and
    -1 (none) or a missing field is no distance."""
    from env.env import goal_dist
    assert goal_dist({"portal_dist": 40, "exit_dist": 10, "frontier_dist": 5}) == 40
    assert goal_dist({"portal_dist": 0}) == 0
    assert goal_dist({"portal_dist": -1, "exit_dist": 900}) is None
    assert goal_dist({"exit_dist": 30, "frontier_dist": 40}) is None
    assert goal_dist({"mode": "INTERMISSION"}) is None
    # The walking distance first (path_dist), the straight one without a path.
    assert goal_dist({"path_dist": 300, "portal_dist": 40}) == 300
    assert goal_dist({"path_dist": -1, "portal_dist": 40}) == 40


def test_way_rel():
    """The look reward's angle: along the path (path_rel) when the engine
    has one, else toward the nearest unvisited portal (portal_rel)."""
    from env.env import way_rel
    assert way_rel({"path_rel": -30, "portal_rel": 90}) == -30
    assert way_rel({"path_dist": 50, "portal_rel": 90}) == 90
    assert way_rel({"path_dist": -1}) is None


@pytest.mark.game
def test_path_guidance():
    """E1M1: the state line carries path_dist and path_rel; walking the
    way path_rel points (opening doors on the way) reaches new rooms.
    Engine-side: the grid, the doors, the straight-walkable aim."""
    e = make_env(engine=EngineConfig(warp="1 1", extra_args=["--eval"]),
                 max_tics=100000)
    try:
        e.reset(options={"seed": 0})
        s = e.state
        assert s["path_dist"] >= 0 and "path_rel" in s, s
        w, wl, wr, left, right, use = (a for a in
                                       (action("FORWARD"), action("FORWARD", "TURN_LEFT"), action("FORWARD", "TURN_RIGHT"), action("TURN_LEFT"), action("TURN_RIGHT"), action("USE")))
        last_use = -1000
        for i in range(600):
            s = e.state
            rel = s.get("path_rel")
            if s.get("wall_use") and 0 <= s.get("wall_dist", -1) <= 40 and i - last_use > 70:
                a, last_use = use, i        # once: a second USE would close the door again
            elif rel is None or abs(rel) < 10:
                a = w
            elif abs(rel) < 45:
                a = wl if rel > 0 else wr
            else:
                a = left if rel > 0 else right
            _, _, _, _, info = e.step(a)
        assert info["state"]["sectors"] >= 5, f"following path_rel explores (sectors {info['state']['sectors']})"
    finally:
        e.close()


@pytest.mark.game
def test_time_distance_penalty():
    """E1M1: the state line carries exit_dist, frontier_dist and
    portal_dist, and with every other reward off each step costs time *
    its tics * (1 + d / far_scale), d the mean of its start and end
    distances to the nearest portal of the current sector."""
    only = RewardConfig(turn=0, mechanism=0, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0, fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0,
                        time=1.0, far_scale=256.0)
    e = make_env(engine=EngineConfig(warp="1 1", extra_args=["--eval"]), rewards=only,
                 max_tics=100000)
    try:
        from env.env import goal_dist
        _, info = e.reset(options={"seed": 0})
        s = info["state"]
        assert s["exit_dist"] > 0 and s["frontier_dist"] >= 0 and s["portal_dist"] > 0 and s["keys"] == 0
        rng = np.random.default_rng(2)
        expect, got, prev = 0.0, 0.0, goal_dist(s)
        moves = [a for a in (action("FORWARD"), action("FORWARD"), action("FORWARD", "TURN_LEFT"), action("TURN_LEFT"), action("STRAFE_LEFT"), action())]
        for _ in range(400):
            _, r, term, trunc, info = e.step(int(rng.choice(moves)))
            s2 = info["state"]
            g = goal_dist(s2)
            if info["tics"] > 0:
                expect -= info["tics"] * (1 + (prev + g) / 2 / 256.0)
            prev, s = g, s2
            got += r
            if term or trunc:
                break
        assert abs(got - expect) < 1e-6, (got, expect)
    finally:
        e.close()


@pytest.mark.game
def test_portal_goal():
    """E1M1, portal goal 1: the rollout ends (terminated, portal) on its
    first new sector, and with only the time reward on its return
    is -time * tics (the sector reward, removed 2026-12-14, added 15). Its end state saved with its visited
    list (VISITED) and reinstalled restores that visited count after the
    load (VISIT), so the next rollout's goal is a sector beyond it."""
    only = RewardConfig(mechanism=0, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0, fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0,
                        time=0.01, far_scale=1e12, range=0, turn=0)   # time only
    e = DiabloDoomEnv(EnvConfig(engine=EngineConfig(warp="1 1", extra_args=["--eval"]), rewards=only,
                                max_tics=100000, portal_goal=1))
    try:
        _, info = e.reset(options={"seed": 0})
        start = info["state"]["sectors"]
        rng = np.random.default_rng(0)
        ret = 0.0
        for _ in range(3000):
            _, r, term, trunc, info = e.step(int(rng.choice(
                [action(), action(), action(), action("TURN_LEFT"), action("TURN_RIGHT"), action("STRAFE_LEFT"), action("STRAFE_LEFT", "TURN_LEFT")])))
            ret += r
            if term or trunc:
                break
        assert term and info["portal"], "a new sector ends the rollout"
        assert info["state"]["sectors"] == start + 1
        # assert abs(ret - (15.0 - 0.01 * info["rollout_tics"])) < 1e-6, ret   (the sector reward, before 2026-12-14)
        assert abs(ret - (-0.01 * info["rollout_tics"])) < 1e-6, ret

        visited = e.visited()
        assert bin(int(visited[::-1], 16)).count("1") == start + 1
        data = e.save_state(4)
        e.install_state(4, data, visited)
        _, info = e.reset(options={"seed": 0, "slot": 4})
        assert info["state"]["sectors"] == start + 1, "the visited list survives the load"
        assert e.visited() == visited
    finally:
        e.close()


@pytest.mark.game
def test_map_tics():
    """MAP <tics> keeps the automap up that many game tics (plain MAP: 18)."""
    e = DiabloDoomEnv(EnvConfig(engine=EngineConfig(warp="1 1", extra_args=["--eval"]),
                                max_tics=100000))
    try:
        e.reset(options={"seed": 0})

        def shown_for(cmd):
            d, _ = e.engine.command(cmd)
            assert d["automap"] is True
            t = 0
            while d["automap"]:
                # d, _ = e.engine.command("TURNL")     # 10 tics each   (TURNL removed 2026-12-03)
                d, _ = e.engine.command("PRESS")
                t += d["tics"]
            return t
        assert 10 < shown_for("MAP") <= 20, "plain MAP: 18 tics"
        assert 60 < shown_for("MAP 70") <= 80
    finally:
        e.close()


def test_fast_path():
    """fast_path: the fast pay follows the way on (path_rel at the step's
    start), not the facing: running along it pays in full, running
    forward but across it (a circle's side) pays nothing, at 45 degrees
    about 70%; no way known, the facing as before. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=1.0, look=0, turn_waste=0, momentum_flip=0,
                        fall=0, wall_look=0)

    def pay(path_rel, dx, dy, angle=0):
        e = make_env(rewards=only, max_tics=100000)
        e.engine.command = lambda line: ({"mode": "EXPLORE", "hp": 100, "tics": 1, "fast_tics": 1,
                                          "x": dx, "y": dy, "angle": angle}, [])
        e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
        e.state = dict({"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": angle},
                       **({} if path_rel is None else {"path_rel": path_rel}))
        e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
        e._best_sectors = e._start_sectors = 0
        e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
        e._stack.reset(e._frame())
        return round(e.step(action("FORWARD"))[1], 3)

    assert pay(0, 10, 0) == 1.0               # facing east, way on east, running east
    assert pay(90, 10, 0) == 0.0              # way on north (90 left): running east pays nothing
    assert pay(90, 0, 10) == 1.0              # running north, along the way on (facing east)
    assert pay(45, 10, 0) == 0.707            # 45 degrees off the way on
    assert pay(None, 10, 0) == 1.0            # no way known: the facing


def test_frontier_waypoints():
    """mixed (2026-11-25): WAYPOINT FRONTIER with no count limit; one past a
    door or in the room is reached by touch only; the point just reached again
    is dropped, and a touch with no waypoint set neither counts nor pays."""
    only = RewardConfig(mechanism=0, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        time=0, fast=0, look=0, turn=0, turn_waste=0, momentum_flip=0,
                        fall=0, wall_look=0, waypoint=30.0, waypoint_facing_min=1.0, waypoint_look_approach=0)
    e = make_env(rewards=only, max_tics=100000, waypoints=True)
    sent = []
    front = lambda door=-1, far=0: {"event": "frontierpoint", "door": door, "far": far}
    script = iter([
        ({"waypoint": [50, 0]}, [front()]),                              # in the room, 50 away: not reached by distance
        ({"waypoint": [50, 0]}, []),
        ({"x": 50}, [{"event": "waypoint_reached"}]),                   # touched
        ({"x": 50, "waypoint": [50, 0]}, [front(), {"event": "waypoint_reached"}]),   # the same point again: dropped
        ({"x": 50}, []),
        ({"x": 50}, []),
    ])

    def command(line):
        sent.append(line)
        st, ev = next(script)
        return dict({"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "angle": 0}, **st), ev
    e.engine.command = command
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 0}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
    e._type, e._wp_on, e._wp_count, e._wp_gap = "mixed", True, 0, 0
    e._stack.reset(e._frame())
    p = action()
    infos = [e.step(p)[4] for _ in range(4)]
    assert sent[0].startswith("WAYPOINT FRONTIER;")
    assert [i["terms"].get("waypoint", 0.0) for i in infos] == [0.0, 0.0, 30.0, 0.0]
    assert infos[3]["waypoints"] == [1, 1]           # the repeat neither set nor reached
    assert e._wp is None and e._wp_retry == 35



def test_hurt_edge():
    """hurt_edge (2026-12-06): stepping onto a damaging floor (the state's
    hurt_floor flag) costs it and stepping off pays it back, in the chained
    hurt_floor term, counted in hurt_edges; never across a teleport (over 64
    units in a step), a death or the exit. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        time=0, fast=0, look=0, turn=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, waypoint=0,
                        waypoint_look_approach=0, hurt_floor=0, hurt_edge=10.0)
    def run(steps):
        e = make_env(rewards=only, max_tics=100000)
        script = iter(steps)

        def command(line):
            st, ev = next(script)
            return dict({"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "angle": 0}, **st), ev
        e.engine.command = command
        e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
        e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 0}
        e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
        e._best_sectors = e._start_sectors = 0
        e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
        e._type, e._wp_on = "mixed", False
        e._stack.reset(e._frame())
        got = []
        for _ in steps:
            out = e.step(action())
            got.append(out[4]["terms"].get("hurt_floor", 0.0))
            if out[2] or out[3]:
                break
        return e, got, out[4]["hurt_edges"]
    e, got, edges = run([
        ({"x": 10, "hurt_floor": True}, []),            # on: -10
        ({"x": 20, "hurt_floor": True}, []),            # still on: nothing
        ({"x": 30}, []),                                 # off: +10
        ({"x": 500, "hurt_floor": True}, []),           # teleported on: nothing
        ({"x": 1000}, []),                               # teleported off: nothing
        ({"x": 1010, "hurt_floor": True}, []),          # on: -10
        ({"x": 1020, "hp": 0}, []),                      # off by dying: nothing
    ])
    assert got == [-10.0, 0.0, 10.0, 0.0, 0.0, -10.0, 0.0], got
    assert edges == [2, 1]
    _, got, _ = run([({"x": 10, "hurt_floor": True}, []), ({"x": 20}, [{"event": "exit"}])])
    assert got == [-10.0, 0.0], "off by the exit: nothing"
    assert "hurt_floor" not in e.cfg.rewards.immediate, "chained"


def test_frontier_reset():
    """A frontier waypoint left behind (2026-12-05, frontier_reset_slack): once it
    is that much farther than when it was placed (a teleport, another branch),
    a second or more after the last, WAYPOINT FRONTIER goes out again from where
    the player is -- a new point is a new waypoint, never a reached one; one
    that comes back the same is kept, not counted again, and now measured from
    there. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        time=0, fast=0, look=0, turn=0, turn_waste=0, momentum_flip=0,
                        fall=0, wall_look=0, waypoint=30.0, waypoint_facing_min=1.0, waypoint_look_approach=0)
    e = make_env(rewards=only, max_tics=100000, waypoints=True)
    sent = []
    front = lambda: {"event": "frontierpoint", "door": -1, "far": 0}
    slack = e.cfg.frontier_reset_slack
    script = iter([
        ({"waypoint": [100, 0]}, [front()]),                             # placed 100 away
        ({"x": -slack - 50, "waypoint": [100, 0], "tics": 40}, []),     # teleported: 100 + slack + 50 away
        ({"x": -slack - 50, "waypoint": [-slack - 350, 0]}, [front()]),  # placed again, 300 away
        ({"x": -slack - 50, "waypoint": [-slack - 350, 0], "tics": 40}, []),
        ({"x": 400, "waypoint": [-slack - 350, 0], "tics": 40}, []),    # walked off the other way
        ({"x": 400, "waypoint": [-slack - 350, 0]}, [front()]),          # placed again: the same point
        ({"x": 400, "waypoint": [-slack - 350, 0], "tics": 40}, []),
        ({"x": 400, "waypoint": [-slack - 350, 0], "tics": 40}, []),
    ])

    def command(line):
        sent.append(line)
        st, ev = next(script)
        return dict({"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "angle": 90}, **st), ev
    e.engine.command = command
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 90}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
    e._type, e._wp_on, e._wp_count, e._wp_gap = "mixed", True, 0, 0
    e._stack.reset(e._frame())
    p = action()
    infos = [e.step(p)[4] for _ in range(8)]
    fronts = [i for i, line in enumerate(sent) if line.startswith("WAYPOINT FRONTIER")]
    assert fronts == [0, 2, 5], sent
    assert infos[3]["waypoints"] == [2, 0] and infos[3]["wp_resets"] == 1
    assert infos[7]["waypoints"] == [2, 0] and infos[7]["wp_resets"] == 2, "the same point: not a new one"
    assert e._wp == (-slack - 350, 0) and abs(e._wp_d0 - (slack + 750)) < 1e-6
    assert all(i["terms"].get("waypoint", 0.0) == 0.0 for i in infos)


@pytest.mark.game
def test_corner_point():
    """The engine's WAYPOINT CORNER (2026-11-29): a cornerpoint event and a
    waypoint on the walking path, within the cap (plus up to 2 cells pushed into
    the target room) and never where the player stands; a cap of 64 keeps it
    near. On each start map of Ultimate Doom E1M1-E1M4 there is a path."""
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "UltimateDoom" / "DOOM.WAD"
    if not wad.exists():
        pytest.skip("needs wad/UltimateDoom/DOOM.WAD")
    for warp in ("1 1", "1 2", "1 3", "1 4"):
        e = make_env(engine=EngineConfig(warp=warp, iwad=str(wad), extra_args=["--eval"]), max_tics=100000)
        try:
            e.reset(options={"seed": 1})
            x0, y0 = e.state["x"], e.state["y"]
            for cap in (384, 64):
                d, ev = e.engine.command(f"WAYPOINT CORNER {cap}")
                assert any(x.get("event") == "cornerpoint" for x in ev), (warp, ev)
                wx, wy = d["waypoint"]
                dist = float(np.hypot(wx - x0, wy - y0))
                assert 0 < dist <= cap + 2 * 32 * 1.5, (warp, cap, dist)
        finally:
            e.close()


def test_corner_waypoints():
    """waypoint_place "corner" (2026-11-29, eval's: a route): WAYPOINTS ROUTE when no
    route is active; each point the engine draws (the next, a switch) counts as
    a waypoint set, reached and paid only on the engine's waypoint_reached (no
    env distance reach); a request that builds nothing waits a second. Engine
    faked, one tic per step."""
    only = RewardConfig(mechanism=0, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        time=0, fast=0, look=0, turn=0, turn_waste=0, momentum_flip=0,
                        fall=0, wall_look=0, waypoint=30.0, waypoint_facing_min=1.0, waypoint_look_approach=0)
    e = make_env(rewards=only, max_tics=100000, waypoints=True, waypoint_place="corner")
    sent = []
    reached = {"event": "waypoint_reached"}
    script = iter([
        ({"waypoint": [100, 0], "route": [0, 2]}, []),             # built: point 0
        ({"x": 90, "waypoint": [100, 0], "route": [0, 2]}, []),    # 10 away: the engine's call, not the env's
        ({"x": 100, "waypoint": [200, 0], "route": [1, 2]}, [reached]),   # reached, the next drawn
        ({"x": 100, "waypoint": [50, 0], "route": [0, 2]}, []),    # off course: switched back to point 0
        ({"x": 50}, [reached]),                                    # reached; the route done
        ({"x": 50}, []),                                           # a new route asked: none built
        ({"x": 50}, []),
    ])

    def command(line):
        sent.append(line)
        st, ev = next(script)
        return dict({"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "angle": 0}, **st), ev
    e.engine.command = command
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 0}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
    e._type, e._wp_on, e._wp_count, e._wp_gap = None, True, 0, 0
    e._stack.reset(e._frame())
    p = action()
    infos = [e.step(p)[4] for _ in range(7)]
    assert sent[0].startswith("WAYPOINTS ROUTE 384;")
    assert [i["terms"].get("waypoint", 0.0) for i in infos][:5] == [0.0, 0.0, 30.0, 0.0, 30.0]
    assert infos[4]["waypoints"] == [3, 2], "three points drawn (0, 1, then 0 again), two reached"
    assert sent[5].startswith("WAYPOINTS ROUTE") and not sent[6].startswith("WAYPOINTS"), "none built: a second's wait"


def test_drill_route():
    """The waypoint drill's waypoints are a route too (drill_waypoint_place
    "route", 2026-11-29): WAYPOINTS ROUTE, and the point it draws counts as set.
    Engine faked."""
    # for place, want in (("route", "WAYPOINTS ROUTE"), ("view", "WAYPOINT VIEW")):   ("view" removed 2026-12-03)
    for place, want in (("route", "WAYPOINTS ROUTE"),):
        e = make_env(max_tics=100000, waypoints=True, drill_waypoint_place=place)
        sent = []

        def command(line):
            sent.append(line)
            st = {"waypoint": [100, 0], "route": [0, 3]} if line.startswith("WAYPOINTS ROUTE") else {}
            return dict({"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "angle": 0}, **st), []
        e.engine.command = command
        e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
        e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 0, "path_ahead": [200, 0]}
        e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
        e._best_sectors = e._start_sectors = 0
        e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
        e._type, e._wp_on, e._wp_count, e._wp_gap = "waypoint", True, 0, 0
        e._stack.reset(e._frame())
        info = e.step(action())[4]
        assert sent[0].startswith(want), (place, sent[0])
        if place == "route":
            assert info["waypoints"][0] == 1 and e._wp == (100, 0)


@pytest.mark.game
def test_route_off_course():
    """The engine's routes (2026-11-29): the current point drawn (and the next,
    2026-11-30, waypoint_next); when it
    is unreachable by walking (here outside the map) the nearest reachable
    point takes over within a second ("switch"); none reachable, the route is
    dropped ("lost"); WAYPOINTS ROUTE builds one on the walking path."""
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "UltimateDoom" / "DOOM.WAD"
    if not wad.exists():
        pytest.skip("needs wad/UltimateDoom/DOOM.WAD")
    e = make_env(engine=EngineConfig(warp="1 1", iwad=str(wad), extra_args=["--eval"]), max_tics=100000)
    try:
        e.reset(options={"seed": 1})
        x, y = e.state["x"], e.state["y"]

        def tics(n):
            evs = []
            for _ in range(n):
                d, ev = e.engine.command("PRESS")
                evs += [v["why"] for v in ev if v.get("event") == "route"]
            return d, evs
        d, ev = e.engine.command(f"WAYPOINTS 9000 9000 {x} {y + 96}")
        assert d["waypoint"] == [9000, 9000] and d["route"] == [0, 2]
        assert d["waypoint_next"] == [x, y + 96], "the next point drawn too (2026-11-30)"
        d, why = tics(40)
        assert why == ["switch"] and d["waypoint"] == [x, y + 96] and d["route"] == [1, 2]
        assert "waypoint_next" not in d, "the last point has no next"
        e.engine.command("WAYPOINTS 9000 9000 -9000 -9000")
        d, why = tics(40)
        assert why == ["lost"] and "waypoint" not in d and "route" not in d
        d, ev = e.engine.command("WAYPOINTS ROUTE 384")
        assert [v["why"] for v in ev if v.get("event") == "route"] == ["set"] and d["route"][1] >= 1
    finally:
        e.close()


@pytest.mark.game
def test_id_drill():
    """The id drill (2026-11-30): a SPOT scene every
    id_scene_tics, the kinds by id_mix, the same for two
    rollouts of one seed; scenes counted by kind with their USE and fire
    presses; a teleport is no fall, turn or momentum flip."""
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "UltimateDoom" / "DOOM.WAD"
    if not wad.exists():
        pytest.skip("needs wad/UltimateDoom/DOOM.WAD")
    e = DiabloDoomEnv(EnvConfig(engine=EngineConfig(warp="1 2", iwad=str(wad)), max_tics=100000,
                                # id_scene_tics=10, id_door_tics=10))   (before key scenes, 2026-12-18)
                                id_scene_tics=10, id_door_tics=10, id_key_tics=10))
    spots = []
    command = e.engine.command

    def logged(line):
        d, ev = command(line)
        spots.extend(x for x in ev if x.get("event") == "spot")
        return d, ev
    e.engine.command = logged
    try:
        runs = []
        for _ in range(2):
            spots.clear()
            e.reset(options={"seed": 5, "type": "id"})
            use = action("USE")
            terms = collections.Counter()
            for i in range(60):
                _, _, _, _, info = e.step(use if i % 3 == 0 else action())
                terms.update(info["terms"].keys())
            runs.append([(s["kind"], s.get("ok")) for s in spots])
            sc = info["scenes"]
            assert sum(v[0] for v in sc.values()) == sum(1 for s in spots if s.get("ok")), (sc, spots)
            assert all(v[1] <= v[0] for v in sc.values())
            assert len(spots) >= 6 and any(s.get("ok") for s in spots)
            assert not {"fall", "turn_waste", "momentum_flip"} & set(terms), terms
        assert runs[0] == runs[1], "one seed, one scene sequence"
    finally:
        e.close()


@pytest.mark.game
def test_eval_drill():
    """The eval drill (2026-12-18): the map's own monsters shown, no drill monster,
    no sector marked visited, a gun, and a route of waypoints (eval's WAYPOINTS ROUTE)."""
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "UltimateDoom" / "DOOM.WAD"
    if not wad.exists():
        pytest.skip("needs wad/UltimateDoom/DOOM.WAD")
    e = DiabloDoomEnv(EnvConfig(engine=EngineConfig(warp="1 1", iwad=str(wad)), max_tics=525, waypoints=True))
    sent = []
    command = e.engine.command

    def logged(line):
        sent.extend(c.strip() for c in line.split(";"))
        return command(line)
    e.engine.command = logged
    try:
        _, info = e.reset(options={"type": "eval", "seed": 4})
        assert "MONSTERS SHOW" in sent and not any(c.startswith(("DRILL ON", "VISIT ")) for c in sent)
        assert any(c.startswith("GIVEGUN") for c in sent)
        for _ in range(70):
            _, _, term, trunc, info = e.step(action("FORWARD"))
        assert any(c.startswith("WAYPOINTS ROUTE") for c in sent) and info["waypoints"][0] >= 1
        assert info["type"] == "eval" and info["combat"][0] == 1
    finally:
        e.close()


@pytest.mark.game
def test_eval_drill_frontier_slot():
    """The eval drill's frontier slot (2026-12-18, model.EVAL_FRONTIER_SLOT): a progress
    save installed there is where a reset from it starts, its visited list replayed;
    slot 4 still loads the map start."""
    from pathlib import Path

    from model import EVAL_FRONTIER_SLOT, SAVE_SLOT
    wad = Path(__file__).resolve().parents[3] / "wad" / "UltimateDoom" / "DOOM.WAD"
    if not wad.exists():
        pytest.skip("needs wad/UltimateDoom/DOOM.WAD")
    e = DiabloDoomEnv(EnvConfig(engine=EngineConfig(warp="1 1", iwad=str(wad)), max_tics=525, waypoints=True))
    try:
        _, info = e.reset(options={"type": "eval", "seed": 4})
        x0 = (info["state"]["x"], info["state"]["y"])
        for _ in range(60):
            _, _, _, _, info = e.step(action("FORWARD"))
        here = (info["state"]["x"], info["state"]["y"])
        assert np.hypot(here[0] - x0[0], here[1] - x0[1]) > 64, "walked off the start"
        data, vis = e.save_state(SAVE_SLOT), e.visited()
        assert data is not None
        e.install_state(EVAL_FRONTIER_SLOT, data, vis)
        _, info = e.reset(options={"type": "eval", "seed": 4, "slot": EVAL_FRONTIER_SLOT})
        assert np.hypot(info["state"]["x"] - here[0], info["state"]["y"] - here[1]) < 2
        assert info["state"]["sectors"] >= bin(int(vis, 16)).count("1") > 0
        _, info = e.reset(options={"type": "eval", "seed": 4})
        assert (info["state"]["x"], info["state"]["y"]) == x0, "slot 4: the map start"
    finally:
        e.close()


@pytest.mark.game
def test_id_keyswitch_scene():
    """Key-switch scenes (2026-12-18): SPOT KEYSWITCH puts the player in front of a
    switch that lowers a key raised out of reach (Freedoom E1M2 has two); every scene
    first puts the switch, its floor and the keys back, so pressing pays mechanism in
    each scene, and walking to the key once it came down pays key and ends the scene."""
    import math
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "FreedoomPhase1" / "FREEDOOM1.WAD"
    if not wad.exists():
        pytest.skip("needs wad/FreedoomPhase1/FREEDOOM1.WAD")
    cfg = EnvConfig(engine=EngineConfig(warp="1 2", iwad=str(wad)), max_tics=100000, id_mix="keyswitch=1")
    e = DiabloDoomEnv(cfg)
    cur = {}
    command = e.engine.command

    def logged(line):
        d, ev = command(line)
        for x in ev:
            if x.get("event") == "spot" and x.get("ok"):
                cur.clear()
                cur.update(x, t0=e._tics)
        return d, ev
    e.engine.command = logged
    try:
        _, info = e.reset(options={"seed": 5, "type": "id"})
        mech = key = 0.0
        for _ in range(4 * cfg.id_keyswitch_tics):
            s, k = info.get("state", {}), e._tics - cur.get("t0", 10 ** 9)
            if not cur or k < 0 or 2 <= k < 50:
                a = action()
            elif k < 2:
                a = action("USE")
            else:     # steer to the key (the spot event's kx, ky)
                rel = (math.degrees(math.atan2(cur["ky"] - s["y"], cur["kx"] - s["x"])) - s["angle"] + 180) % 360 - 180
                a = action("TURN_LEFT") if rel > 12 else action("TURN_RIGHT") if rel < -12 else action("FORWARD")
            _, _, _, _, info = e.step(a)
            mech += info["terms"].get("mechanism", 0)
            key += info["terms"].get("key", 0)
        n, used, _, got = info["scenes"]["keyswitch"]
        assert n >= 3 and used == n
        assert mech == pytest.approx(cfg.rewards.mechanism * n), "each scene's switch works again"
        assert got >= n - 1 and key == pytest.approx(cfg.rewards.key * got)
    finally:
        e.close()

@pytest.mark.game
def test_aim_drill_group():
    """Groups (2026-12-18): an aim drill rollout drawn for a group keeps that many drill
    monsters at once (DRILL ON AIM ... GROUP; near_foes counts two or more within 512),
    logged as crowd; the rest one."""
    cfg = EnvConfig(max_tics=100000, aim_drill_group_share=1.0, drill_high_share=0.0, drill_ambush_share=0.0)
    e = DiabloDoomEnv(cfg)
    try:
        for seed in range(6):
            _, info = e.reset(options={"seed": seed, "type": "aim"})
            n = info.get("crowd") or e._crowd
            assert cfg.aim_drill_group[0] <= n <= cfg.aim_drill_group[1]
            most = 0
            for _ in range(35):
                _, _, _, _, info = e.step(action())
                most = max(most, len(info["state"].get("near_foes") or []))
            assert info["crowd"] == n and most >= 2, (seed, n, most)
        e.cfg.aim_drill_group_share = 0.0
        e.reset(options={"seed": 1, "type": "aim"})
        _, _, _, _, info = e.step(action())
        assert info["crowd"] is None
    finally:
        e.close()

@pytest.mark.game
def test_drill_high():
    """Elevation rollouts (2026-12-18): HIGHSPOT teleports the aim and proj drills' player
    to a spot looking at a floor drill_high_dz above (or below), and DRILL ... HIGH spawns
    the monsters at that height difference: the log's high counts them, and with the
    crosshair on the aim drill's (autoaim), aim_dz has the chosen sign. Off by share, no counts."""
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "UltimateDoom" / "DOOM.WAD"
    if not wad.exists():
        pytest.skip("needs wad/UltimateDoom/DOOM.WAD")
    for up in (True, False):
        cfg = EnvConfig(engine=EngineConfig(warp="1 2", iwad=str(wad)), max_tics=100000,
                        drill_high_share=1.0, drill_high_up_share=1.0 if up else 0.0)
        e = DiabloDoomEnv(cfg)
        try:
            for typ in ("aim", "proj"):
                e.reset(options={"seed": 3, "type": typ})
                dzs = []
                for _ in range(70):
                    _, _, _, _, info = e.step(action())
                    s = info["state"]
                    if s.get("aim_on") and s.get("aim_dz") is not None:
                        dzs.append(s["aim_dz"])
                found, high, _ = info["high"]
                assert found == 1 and high >= 1, (typ, up, info["high"])
                if typ == "aim":     # the proj drill's monsters can stand anywhere around, off the crosshair
                    assert dzs and sum((dz > 0) == up for dz in dzs) > len(dzs) / 2, (typ, up, dzs)
            e.cfg.drill_high_share = 0.0
            e.reset(options={"seed": 3, "type": "aim"})
            _, _, _, _, info = e.step(action())
            assert info["high"] is None and "drill_high" not in info["state"]
        finally:
            e.close()


@pytest.mark.game
def test_id_key_scene():
    """The id drill's key scenes (2026-12-18): SPOT KEY puts the player in sight of
    one of the map's keys, id_key_dist off; walking straight on picks it up, which
    pays key each time (the keys taken and put back every scene), ends the scene
    early and counts in scenes; no key is paid without a scene's pickup."""
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "UltimateDoom" / "DOOM.WAD"
    if not wad.exists():
        pytest.skip("needs wad/UltimateDoom/DOOM.WAD")
    cfg = EnvConfig(engine=EngineConfig(warp="1 3", iwad=str(wad)), max_tics=100000, id_mix="key=1")
    e = DiabloDoomEnv(cfg)
    spots = []
    command = e.engine.command

    def logged(line):
        d, ev = command(line)
        spots.extend(x for x in ev if x.get("event") == "spot")
        return d, ev
    e.engine.command = logged
    try:
        e.reset(options={"seed": 5, "type": "id"})
        pay, steps = 0.0, 4 * cfg.id_key_tics
        for _ in range(steps):
            _, _, _, _, info = e.step(action("FORWARD"))
            pay += info["terms"].get("key", 0)
        ok = [s for s in spots if s.get("ok")]
        assert ok and all(s["kind"] == "key" for s in ok)
        assert all(cfg.id_key_dist[0] <= s["dist"] <= cfg.id_key_dist[1] for s in ok)
        n, _, _, got = info["scenes"]["key"]
        assert n == len(ok) and n > steps // cfg.id_key_tics, "a pickup ends the scene early"
        assert got >= n - 1 and pay == pytest.approx(cfg.rewards.key * got)
    finally:
        e.close()


@pytest.mark.game
def test_id_door_waypoint():
    """The id drill's door scenes (2026-11-30): a waypoint id_door_past units past
    the door's line, straight on from the spot, drawn with the next action; USE
    and walking through reaches it (touch) and pays waypoint and the approach;
    the next scene clears an unreached one."""
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "UltimateDoom" / "DOOM.WAD"
    if not wad.exists():
        pytest.skip("needs wad/UltimateDoom/DOOM.WAD")
    cfg = EnvConfig(engine=EngineConfig(warp="1 2", iwad=str(wad)), max_tics=100000,
                    id_mix="door=1", id_door_tics=140)
    e = DiabloDoomEnv(cfg)
    spots = []
    command = e.engine.command

    def logged(line):
        d, ev = command(line)
        spots.extend(x for x in ev if x.get("event") == "spot" and x.get("ok"))
        return d, ev
    e.engine.command = logged
    try:
        e.reset(options={"seed": 3, "type": "id"})
        _, _, _, _, info = e.step(action())     # the scene's teleport
        assert spots, "a door spot"
        sp = spots[-1]
        _, _, _, _, info = e.step(action("USE"))       # the waypoint goes out with it
        wp = info["state"].get("waypoint")
        assert wp is not None
        dx, dy = sp["tx"] - sp["x"], sp["ty"] - sp["y"]
        past = np.hypot(wp[0] - sp["tx"], wp[1] - sp["ty"])
        assert past == pytest.approx(cfg.id_door_past, abs=2)
        assert (wp[0] - sp["tx"]) * dx + (wp[1] - sp["ty"]) * dy > 0, "past the door, not before it"
        terms = collections.Counter()
        for _ in range(40):                                   # the door opens
            _, _, _, _, info = e.step(action())
        for _ in range(cfg.id_door_tics - 45):                # walk to the waypoint, steering
            st = info["state"]
            rel = (np.degrees(np.arctan2(wp[1] - st["y"], wp[0] - st["x"])) - st["angle"] + 540) % 360 - 180
            _, _, _, _, info = e.step(action("FORWARD", "TURN_LEFT") if rel > 8 else action("FORWARD", "TURN_RIGHT") if rel < -8 else action("FORWARD"))
            terms.update(info["terms"])
            if "waypoint" in info["terms"]:
                break
        assert terms["waypoint"] > 0 and terms["waypoint_look_approach"] > 0, terms
        # A scene left unreached: the next one clears its waypoint.
        n = len(spots)
        for _ in range(cfg.id_door_tics + 5):
            _, _, _, _, info = e.step(action())
            if len(spots) > n:
                break
        assert len(spots) > n and info["state"].get("waypoint") is None
    finally:
        e.close()


@pytest.mark.game
def test_route_retarget_skip():
    """The nearest next point (2026-11-30): a built route whose room stops
    being the nearest unvisited one is built again from where the player is
    ("retarget": Ultimate Doom E1M1's start route points at a room just behind
    the player, and walking on makes the rooms ahead nearer); a later point
    nearer by walking than the current one takes over ("skip")."""
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "UltimateDoom" / "DOOM.WAD"
    if not wad.exists():
        pytest.skip("needs wad/UltimateDoom/DOOM.WAD")
    e = make_env(engine=EngineConfig(warp="1 1", iwad=str(wad), extra_args=["--eval"]), max_tics=100000)
    try:
        e.reset(options={"seed": 1})
        x, y = e.state["x"], e.state["y"]
        d, ev = e.engine.command("WAYPOINTS ROUTE 384")
        first = d["waypoint"]
        whys = []
        for _ in range(60):
            d, ev = e.engine.command("PRESS W")
            whys += [v["why"] for v in ev if v.get("event") == "route"]
        assert "retarget" in whys and d.get("waypoint") != first, whys
        # A set route: point 0 far off, point 1 near: point 1 takes over within a second.
        e.engine.command(f"WAYPOINTS {x - 432} {y + 400} {d['x']} {d['y'] - 96}")
        whys = []
        for _ in range(40):
            d, ev = e.engine.command("PRESS")
            whys += [v["why"] for v in ev if v.get("event") == "route"]
        assert "skip" in whys and d["route"][0] == 1, (whys, d.get("route"))
    finally:
        e.close()


@pytest.mark.game
def test_route_swing():
    """Swing points (2026-11-30): a built route lists its points on "set"
    ([x, y, swing]); wherever the next point is a swing point it lies within
    the turn limit of the way the route came into the current one (the
    player's facing for the first), so it is on screen where the last is
    reached. Routes from wandered-to spots on Ultimate Doom E1M1-E1M4; some
    turn sharply enough to get swing points."""
    import math
    import random
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "UltimateDoom" / "DOOM.WAD"
    if not wad.exists():
        pytest.skip("needs wad/UltimateDoom/DOOM.WAD")
    limit = 30 + 2          # RL_ROUTE_TURN, plus whole-unit rounding of the points
    rng = random.Random(3)
    swings = 0
    for warp in ("1 1", "1 2", "1 3", "1 4"):
        e = make_env(engine=EngineConfig(warp=warp, iwad=str(wad), extra_args=["--eval"]), max_tics=100000)
        try:
            e.reset(options={"seed": 1})
            for _ in range(6):
                keys = rng.choice(["W", "WL", "WR", "L", "R"])
                for _ in range(rng.randint(20, 100)):
                    d, _ = e.engine.command("PRESS " + keys)
                for _ in range(40):
                    e.engine.command("PRESS")       # at rest: the route is built before the tic moves the player
                d, ev = e.engine.command("WAYPOINTS ROUTE 384")
                sets = [v for v in ev if v.get("event") == "route" and v.get("why") == "set"]
                if not sets:
                    continue
                pts = sets[0]["points"]
                assert len(pts) == sets[0]["n"] and d["waypoint"] == pts[0][:2]
                px, py, h = d["x"], d["y"], math.radians(d["angle"])
                for x, y, sw in pts:
                    a = math.atan2(y - py, x - px)
                    if sw:
                        swings += 1
                        turn = abs((a - h + math.pi) % (2 * math.pi) - math.pi)
                        assert math.degrees(turn) <= limit, (warp, pts, (px, py), math.degrees(turn))
                    h, px, py = a, x, y
        finally:
            e.close()
    assert swings > 0


def test_use_miss():
    """use_miss (2026-11-24): a USE with no use event, no switch or closed
    door in reach (wall_use) and no wall within use_reach (wall_dist) at the
    step's start costs use_miss; one in reach, against a plain wall
    (2026-12-04), or one that sets something going, costs nothing. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        time=0, fast=0, look=0, turn=0, turn_waste=0, momentum_flip=0,
                        fall=0, wall_look=0, waypoint=0, use_miss=-1.0)
    e = make_env(rewards=only, max_tics=100000)
    script = iter([
        ({"wall_use": True}, []),                                       # next step starts with a door in reach
        ({"wall_dist": int(only.use_reach)}, []),                       # next step starts at a plain wall in reach
        ({"wall_dist": int(only.use_reach) + 1}, []),                   # next step starts at one out of reach
        ({}, []),
        ({}, [{"event": "use", "sectors": [5], "lines": []}]),          # set something going
    ])

    def command(line):
        st, ev = next(script)
        return dict({"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "angle": 0}, **st), ev
    e.engine.command = command
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 0}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
    e._stack.reset(e._frame())
    u = action("USE")
    got = [e.step(u)[4]["terms"].get("use_miss", 0.0) for _ in range(5)]
    assert got == [-1.0, 0.0, 0.0, -1.0, 0.0]


def test_mechanism_skips_doors():
    """mechanism_once (until 2026-11-30 the only rule) leaves the door sectors
    out (2026-11-24; the door reward paid them until 2026-11-29, since nothing):
    opening a door pays no mechanism, a switch's line still pays once. Engine faked."""
    only = RewardConfig(mechanism=5.0, mechanism_once=True, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        time=0, fast=0, look=0, turn=0, turn_waste=0, momentum_flip=0,
                        fall=0, wall_look=0, waypoint=0, use_miss=0)
    e = make_env(rewards=only, max_tics=100000)
    door = {"event": "use", "sectors": [7], "lines": [], "doors": [7], "closed": [7]}
    script = iter([
        ({}, [door]),                                                          # opens shut door 7
        ({}, [dict(door, closed=[])]),                                        # 7 again, not shut: nothing
        ({}, [door]),                                                          # 7 shut again: pays again
        ({}, [{"event": "use", "sectors": [9], "lines": [3], "doors": [9], "closed": []}]),   # a switch moving door 9
    ])

    def command(line):
        st, ev = next(script)
        return dict({"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "angle": 0, "wall_use": True}, **st), ev
    e.engine.command = command
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 0, "wall_use": True}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
    e._stack.reset(e._frame())
    u = action("USE")
    got = [e.step(u)[4]["terms"] for _ in range(4)]
    # assert [t.get("door", 0.0) for t in got] == [10.0, 0.0, 10.0, 0.0]   (the door reward, until 2026-11-29)
    assert not any("door" in t for t in got)
    assert [t.get("mechanism", 0.0) for t in got] == [0.0, 0.0, 0.0, 5.0]


def test_mechanism_every_use():
    """mechanism (2026-11-30, mechanism_once False): every USE step that sets a
    mechanism going pays, doors included, the same door or switch again too,
    once a step; one that shut a door pays only mechanism_shut. Engine faked."""
    only = RewardConfig(mechanism=5.0, mechanism_shut=-7.0, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        time=0, fast=0, look=0, turn=0, turn_waste=0, momentum_flip=0,
                        fall=0, wall_look=0, waypoint=0, use_miss=0)
    e = make_env(rewards=only, max_tics=100000)
    door = {"event": "use", "sectors": [7], "lines": [], "doors": [7], "closed": [7], "shut": []}
    script = iter([
        ({}, [door]),                                                     # opens door 7
        ({}, [door]),                                                     # 7 again, once it shut
        ({}, [{"event": "use", "sectors": [], "lines": [3]}, door]),      # a switch and a door: once a step
        ({}, [dict(door, closed=[], shut=[7])]),                          # sends 7 closing
        ({}, [{"event": "use", "sectors": [4, 7], "lines": [], "doors": [7], "shut": [7]}]),   # a lift, but 7 shut
    ])

    def command(line):
        st, ev = next(script)
        return dict({"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "angle": 0, "wall_use": True}, **st), ev
    e.engine.command = command
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 0, "wall_use": True}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
    e._stack.reset(e._frame())
    u = action("USE")
    infos = [e.step(u)[4] for _ in range(5)]
    got = [i["terms"] for i in infos]
    assert [t.get("mechanism", 0.0) for t in got] == [5.0, 5.0, 5.0, -7.0, -7.0]
    assert [i["shuts"] for i in infos] == [0, 0, 0, 1, 2]    # counted for the log, no term of its own
    assert "mechanism_shut" not in got[-1]


def test_mechanism_shut():
    """mechanism_shut (2026-11-29): a USE that sends an opening or open door
    closing (the use event's shut list) pays mechanism_shut into mechanism,
    once a step, and is no use_miss; one that opens or moves nothing doesn't
    pay it. Engine faked."""
    only = RewardConfig(mechanism=5.0, mechanism_shut=-7.0, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        time=0, fast=0, look=0, turn=0, turn_waste=0, momentum_flip=0,
                        fall=0, wall_look=0, waypoint=0, use_miss=-1.0)
    e = make_env(rewards=only, max_tics=100000)
    use = lambda sectors=(), shut=(): {"event": "use", "sectors": list(sectors), "lines": [],
                                       "doors": [], "closed": [], "shut": list(shut)}
    script = iter([
        ({}, [use(sectors=[4])]),                # a lift set going: +mechanism
        ({}, [use(shut=[7])]),                   # a door shut
        ({}, [use(shut=[7, 8])]),                # two at once: still once a step
        ({}, []),                                # nothing in reach: use_miss
    ])

    def command(line):
        st, ev = next(script)
        return dict({"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "angle": 0}, **st), ev
    e.engine.command = command
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 0}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
    e._stack.reset(e._frame())
    u = action("USE")
    got = [e.step(u)[4]["terms"] for _ in range(4)]
    assert [t.get("mechanism", 0.0) for t in got] == [5.0, -7.0, -7.0, 0.0]
    assert [t.get("use_miss", 0.0) for t in got] == [0.0, 0.0, 0.0, -1.0]


def test_waypoint_foe():
    """waypoint_foe (2026-12-01): with a monster on screen (monstervis) at
    either end of the step, ground closed toward the waypoint pays
    waypoint_foe times as much (a cost when negative); ground lost costs
    as ever; with none on screen it pays as usual. Reaching it goes by
    waypoint_threat (2026-12-16): a monster on screen but none in threat
    range pays it as usual. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        time=0, fast=0, look=0, turn=0, turn_waste=0, momentum_flip=0,
                        fall=0, wall_look=0)
    e = make_env(rewards=only, max_tics=100000, waypoints=True, waypoint_noise=0.0,
                 waypoint_min=0.0, waypoint_place="path")
    script = iter([
        ({"x": 10, "monstervis": 1}, []),                        # closing with a foe in view: a cost
        ({"x": 20}, []),                                         # foe at the step's start only: a cost too
        ({"x": 30}, []),                                         # clear: pays
        ({"x": 20, "monstervis": 1}, []),                        # losing ground with a foe: costs as ever
        ({"x": 30, "monstervis": 1}, [{"event": "waypoint_reached"}]),   # reached with a foe out of threat range: pays
    ])
    last = {}

    def command(line):
        ev = []
        if "PRESS" in line:
            st, ev = next(script)
            last.clear()
            last.update(st)
        return dict({"mode": "EXPLORE", "hp": 100, "tics": 1, "y": 0, "angle": 0, "path_ahead": [100, 0],
                     "waypoint": [100, 0]}, **last), ev
    e.engine.command = command
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 0, "path_ahead": [100, 0], "waypoint": [100, 0]}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
    e._wp_on, e._wp = True, (100, 0)
    e._stack.reset(e._frame())
    got = [e.step(action("FORWARD"))[4]["terms"] for _ in range(5)]
    k, f = only.waypoint_look_approach, only.waypoint_foe
    assert [t.get("waypoint_look_approach", 0.0) for t in got] == pytest.approx([10 * k * f, 10 * k * f, 10 * k, -10 * k, 10 * k * f])
    # assert got[4]["waypoint"] == pytest.approx(only.waypoint * f)   (before waypoint_threat, 2026-12-16)
    assert got[4]["waypoint"] == pytest.approx(only.waypoint * e._wp_facing({"x": 20, "y": 0, "angle": 0}, (100, 0)))


def test_waypoint_threat():
    """waypoint_threat (2026-12-16): reaching a waypoint under a threat -- the
    threat head's test: a monster in view within threat_dist at the step's start
    or end, or the red flash of a monster's damage showing, from before the step
    or a hit in it -- pays waypoint_threat times waypoint; otherwise as usual
    (a monster in view past threat_dist, the floor's damage). Engine faked."""
    only = RewardConfig(mechanism=0, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        time=0, fast=0, look=0, turn=0, turn_waste=0, momentum_flip=0,
                        fall=0, wall_look=0, waypoint_look_approach=0, waypoint_facing_min=1.0,
                        waypoint_threat=0.5)
    reached = {"event": "waypoint_reached"}

    def reach(start: dict, end: dict, events: list[dict], flash: int = 0) -> float:
        e = make_env(rewards=only, max_tics=100000, waypoints=True, waypoint_noise=0.0,
                     waypoint_min=0.0, waypoint_place="path")
        base = {"mode": "EXPLORE", "hp": 100, "tics": 1, "y": 0, "angle": 0, "path_ahead": [100, 0]}
        e.engine.command = lambda line: (dict(base, x=100, **end), events if "PRESS" in line else [])
        e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
        e.state = dict(base, x=90, waypoint=[100, 0], **start)
        e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
        e._best_sectors = e._start_sectors = 0
        e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
        e._wp_on, e._wp = True, (100, 0)
        e._threat_flash = flash
        e._stack.reset(e._frame())
        return e.step(action("FORWARD"))[4]["terms"].get("waypoint", 0.0)

    far = EnvConfig().threat_dist
    under = only.waypoint * only.waypoint_threat
    assert reach({}, {}, [reached]) == pytest.approx(only.waypoint), "no threat: in full"
    assert reach({"view_foe_dist": far}, {}, [reached]) == pytest.approx(under), "in view at the start"
    assert reach({}, {"view_foe_dist": 10}, [reached]) == pytest.approx(under), "in view at the end"
    assert reach({"view_foe_dist": far + 1}, {"view_foe_dist": far + 1}, [reached]) == pytest.approx(only.waypoint), "past threat_dist"
    assert reach({}, {}, [reached], flash=5) == pytest.approx(under), "the flash still showing"
    assert reach({}, {}, [reached], flash=1) == pytest.approx(only.waypoint), "the flash over by the step's end"
    hit = {"event": "hurt", "amount": 3, "kind": "hitscan"}
    assert reach({}, {}, [reached, dict(hit, monster=True)]) == pytest.approx(under), "a monster's hit in the step"
    assert reach({}, {}, [reached, dict(hit, monster=False, kind="world")]) == pytest.approx(only.waypoint), "the floor's hit: no threat"
    # A damaging floor's ramp (2026-12-16): the threat t, reach paid t * waypoint_threat + (1 - t) in full.
    ramp = EnvConfig().hurt_ramp
    assert reach({}, {"hurt_dist": 0}, [reached]) == pytest.approx(under), "on a damaging floor"
    half = only.waypoint * (0.5 * only.waypoint_threat + 0.5)
    assert reach({"hurt_dist": ramp // 2}, {"hurt_dist": ramp}, [reached]) == pytest.approx(half), "half way up the ramp"
    assert reach({"hurt_dist": ramp}, {"hurt_dist": -1}, [reached]) == pytest.approx(only.waypoint), "past the ramp"


def test_waypoint_signed_approach():
    """waypoint_look_approach (2026-11-24): closing pays closed * cos a, so
    backing in costs and strafing in pays nothing; losing ground costs in
    full whichever way the player faces. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        time=0, fast=0, look=0, turn=0, turn_waste=0, momentum_flip=0,
                        fall=0, wall_look=0, waypoint=0)
    e = make_env(rewards=only, max_tics=100000, waypoints=True, waypoint_noise=0.0,
                 waypoint_min=0.0, waypoint_place="path")
    script = iter([
        {"x": 10, "y": 0, "angle": 180},     # backing in: 100 -> 90, facing away
        {"x": 0, "y": 0, "angle": 90},       # walking away, facing away: 90 -> 100 (the facing is the step's start)
        {"x": 10, "y": 0, "angle": 90},      # strafing in: 100 -> 90, facing across
    ])

    def command(line):
        return dict({"mode": "EXPLORE", "hp": 100, "tics": 1, "path_ahead": [100, 0], "waypoint": [100, 0]},
                    **next(script)), []
    e.engine.command = command
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 180, "path_ahead": [100, 0]}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
    e._wp_on = True
    e._stack.reset(e._frame())
    k = RewardConfig().waypoint_look_approach
    s = action("BACK")
    got = [e.step(s)[4]["terms"].get("waypoint_look_approach", 0.0) for _ in range(3)]
    assert got == pytest.approx([-10 * k, -10 * k, 0.0], abs=1e-9)


def test_waypoints():
    """EnvConfig.waypoints: the first step sends WAYPOINT at path_ahead with
    the action; no clock runs (no "time"; "waypoint_time" before
    2026-11-20), the distance closed facing it pays waypoint_look_approach
    (look pays nothing), fast points at it; reaching it pays waypoint and clears it, and the next comes
    waypoint_gap tics later. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        time=1.0, far_scale=100.0, fast=1.0, look=1.0, turn_waste=0, momentum_flip=0,
                        fall=0, wall_look=0, waypoint_facing_min=1.0)
    e = make_env(rewards=only, max_tics=100000, waypoints=True, waypoint_noise=0.0, waypoint_gap=2, waypoint_min=0.0,
                 waypoint_place="path")
    sent = []
    script = iter([
        # (state after the step, events)
        ({"x": 10, "y": 0, "waypoint": [100, 0]}, []),        # running east, toward it
        ({"x": 10, "y": 10, "waypoint": [100, 0]}, []),       # north: across it
        ({"x": 70, "y": 0}, [{"event": "waypoint_reached"}]),
        ({"x": 70, "y": 0}, []),
        ({"x": 70, "y": 0}, []),
        ({"x": 70, "y": 0, "waypoint": [300, 0]}, []),
    ])

    def command(line):
        sent.append(line)
        st, ev = next(script)
        return dict({"mode": "EXPLORE", "hp": 100, "tics": 1, "fast_tics": 1, "angle": 0,
                     "path_ahead": [300, 0] if len(sent) > 2 else [100, 0]}, **st), ev
    e.engine.command = command
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 0, "path_ahead": [100, 0]}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
    e._wp_on = True
    e._stack.reset(e._frame())
    w = action("FORWARD")
    _, _, _, _, i1 = e.step(w)
    assert sent[0] == "WAYPOINT 100 0;PRESS W"
    t = i1["terms"]
    assert "time" not in t and "waypoint_time" not in t
    assert t["waypoint_look_approach"] == pytest.approx(RewardConfig().waypoint_look_approach * 10)   # distance 100 -> 90, facing it
    assert t["fast"] == pytest.approx(1.0) and "look" not in t
    _, _, _, _, i2 = e.step(w)
    assert sent[1] == "PRESS W"                       # not due again
    assert "fast" not in i2["terms"]                   # moved north: across the way to it
    assert i2["terms"]["waypoint_look_approach"] == pytest.approx(RewardConfig().waypoint_look_approach * (90 - np.hypot(90, 10)))   # a step away, facing it
    _, _, _, _, i3 = e.step(w)                         # reached
    assert e._wp is None and i3["waypoints"] == [1, 1] and i3["terms"]["waypoint"] == RewardConfig().waypoint
    e.step(w)                                          # 0 and 1 tics since: the gap is 2
    e.step(w)
    assert ";" not in sent[3] and ";" not in sent[4]
    _, _, _, _, i6 = e.step(w)
    assert sent[5] == "WAYPOINT 300 0;PRESS W"
    assert i6["waypoints"] == [2, 1]


def test_waypoints_sector():
    """waypoint_place "sector": the env sends WAYPOINT RANDOM <seed> <min>
    with the action and takes the point the engine picked from the state
    line; none picked (no point far enough), none set. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        time=1.0, fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0)
    e = make_env(rewards=only, max_tics=100000, waypoints=True, waypoint_gap=1)
    sent, picks = [], iter([None, [50, 60]])

    def command(line):
        sent.append(line)
        st = {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "angle": 0}
        if line.startswith("WAYPOINT RANDOM"):
            p = next(picks)
            if p is not None:
                st["waypoint"] = p
        elif e._wp is not None:
            st["waypoint"] = list(e._wp)
        return st, []
    e.engine.command = command
    e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
    e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 0}
    e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
    e._best_sectors = e._start_sectors = 0
    e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
    e._wp_on = True
    e._stack.reset(e._frame())
    w = action("FORWARD")
    _, _, _, _, i1 = e.step(w)
    assert sent[0].startswith("WAYPOINT RANDOM ") and sent[0].endswith(" 256;PRESS W")
    assert e._wp is None and i1["waypoints"] == [0, 0] and "time" not in i1["terms"]
    _, _, _, _, i2 = e.step(w)                         # 1 tic later: asks again
    assert sent[1].startswith("WAYPOINT RANDOM ")
    assert e._wp == (50, 60) and i2["waypoints"] == [1, 0] and "waypoint_time" not in i2["terms"]
    for _ in range(300):                               # kept until reached: never replaced
        e.step(w)
    assert not any(l.startswith("WAYPOINT") for l in sent[2:]) and e._wp == (50, 60)


def test_waypoint_facing():
    """RewardConfig.waypoint_facing_min (2026-11-24): the waypoint reward's
    share is max(min, cos a), a from the facing at the step's start to it."""
    e = make_env(rewards=RewardConfig(waypoint_facing_min=0.25))
    at = {"x": 0, "y": 0, "angle": 0}
    assert e._wp_facing(at, (100, 0)) == pytest.approx(1.0)             # walked in facing it
    assert e._wp_facing(at, (0, 100)) == pytest.approx(0.25)            # side on
    assert e._wp_facing(at, (-100, 0)) == pytest.approx(0.25)           # backed in
    assert e._wp_facing({"x": 0, "y": 0, "angle": 0}, (100, 100)) == pytest.approx(np.cos(np.radians(45)))
    assert e._wp_facing({}, (100, 0)) == 1.0                             # unknown facing
    e.close()


def test_waypoint_count_and_goal():
    """waypoint_count (2026-11-19): no more are set once that many have
    been; a goal ending the rollout early (here the portal) pays
    waypoint for each not reached. Engine faked: each waypoint is reached
    on the step after it is set."""
    only = RewardConfig(mechanism=0, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        time=0, fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0,
                        waypoint=2.0, waypoint_look_approach=0, waypoint_facing_min=1.0)

    def run(count, portal_at, steps):
        e = make_env(rewards=only, max_tics=100000, waypoints=True, waypoint_gap=1,
                     waypoint_count=count, portal_goal=1)
        sent = []

        def command(line):
            sent.append(line)
            st = {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "angle": 0, "sectors": 0}
            ev = []
            if line.startswith("WAYPOINT RANDOM"):
                st["waypoint"] = [50, 60]
            elif e._wp is not None:
                ev = [{"event": "waypoint_reached"}]
            if len(sent) == portal_at:
                st["sectors"] = 1                      # a new sector: the portal goal
            return st, ev
        e.engine.command = command
        e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
        e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 0, "sectors": 0}
        e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
        e._best_sectors = e._start_sectors = 0
        e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
        e._wp_on = True
        e._stack.reset(e._frame())
        paid, info, term = 0.0, None, False
        for _ in range(steps):
            _, _, term, _, info = e.step(action("FORWARD"))
            paid += info["terms"].get("waypoint", 0.0)
            if term:
                break
        return sent, paid, info, term

    sent, paid, info, term = run(2, 0, 20)            # both reached, then no more
    assert sum(l.startswith("WAYPOINT RANDOM") for l in sent) == 2
    assert paid == 4.0 and info["waypoints"] == [2, 2] and not term
    sent, paid, info, term = run(3, 7, 20)            # the third set on step 7, as the portal ends it
    assert term and info["end"] == "portal" and info["waypoints"] == [3, 2]
    assert paid == 3 * 2.0                            # 2 reached + 1 paid at the end


def test_combat_rewards():
    """Combat (2026-11-18): damage pays per a monster's full HP dealt,
    kill on the kill, a miss nothing (damage_miss removed 2026-11-21); since 2026-11-20 damage and kill are paid on the
    hit's step, kept whatever comes after (a death included; at the
    rollout's end before, nothing after a death); info["combat"] counts
    them. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        time=0, fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0,
                        damage=10.0, kill=4.0)

    def run(end):
        e = make_env(rewards=only, max_tics=4)
        script = iter([
            [{"event": "shot", "hit": True, "proj": False}, {"event": "damage", "amount": 30, "max": 60, "kill": False}],
            [{"event": "shot", "hit": False, "proj": False}, {"event": "hurt", "amount": 8, "monster": True, "kind": "proj", "gametic": 2},
             {"event": "hurt", "amount": 8, "monster": True, "kind": "hitscan", "gametic": 2}],
            [{"event": "shot", "hit": False, "proj": True}],
            [{"event": "damage", "amount": 50, "max": 60, "kill": True}],    # overkill: capped at max
        ])
        n = [0]

        def command(line):
            n[0] += 1
            st = {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "angle": 0}
            if n[0] == 4:
                st.update(end)
            return st, next(script)
        e.engine.command = command
        e._frame = lambda: np.zeros((200, 320), dtype=np.uint8)
        e.state = {"mode": "EXPLORE", "hp": 100, "x": 0, "y": 0, "angle": 0}
        e._prev_hp, e._tics, e._combat_steps = 100, 0, 0
        e._best_sectors = e._start_sectors = 0
        e._keys, e._goal, e._group, e._slot, e._seed, e._used = 0, None, 0, None, 0, set()
        e._combat_on = True
        e._stack.reset(e._frame())
        fire = action("FIRE")
        rs = [e.step(fire)[1] for _ in range(3)]
        _, r4, term, trunc, info = e.step(action())
        assert term or trunc
        return rs, r4, info

    rs, r4, info = run({"hp": 60})
    assert rs == [pytest.approx(30 / 60 * 10.0), 0.0, 0.0]   # the hit pays on its step
    assert r4 == pytest.approx(50 / 60 * 10.0 + 4.0)   # capped at max, plus the kill
    assert info["combat"] == [1, 3, 1, 1, 80]
    rs, r4, info = run({"hp": 0, "dead": True})
    assert rs[0] == pytest.approx(5.0) and r4 == pytest.approx(50 / 60 * 10.0 + 4.0), "kept after a death"
    assert "damage" not in RewardConfig().immediate


def test_fire_prior():
    """A fresh policy (2026-11-19) fires FIRE_PRIOR of the time, not half
    (2026-11-28: the per-action head's FIRE)."""
    import torch
    from env.env import ACTIONS
    from model import FIRE_PRIOR, Policy
    torch.manual_seed(0)
    p = torch.sigmoid(Policy().policy_head.bias).expand(200000, -1)
    fired = torch.bernoulli(p)[:, ACTIONS.index("FIRE")] > 0
    # assert ... == pytest.approx(FIRE_PRIOR * float((1 - p[0, -2]) * (1 - p[0, -1])), abs=3e-3)   (USE, CONSULT last; CONSULT overrode fire, until 2026-11-30)
    assert float(fired.float().mean()) == pytest.approx(FIRE_PRIOR, abs=3e-3)


@pytest.mark.game
def test_monsters_hide_show():
    """MONSTERS HIDE takes E1M1's map monsters out of the world (no
    targets, no damage), SHOW puts them back; firing sends shot events,
    and a hit a damage event. Real game, map monsters on."""
    e = Engine(EngineConfig(warp="1 1"))
    try:
        e.start()
        st, _ = e.command("MONSTERS HIDE")
        st, _ = e.command("STATE")
        assert not st["monstervis"]
        st, ev = e.command("MONSTERS SHOW")
        st, ev = e.command("PRESS CTRL")
        shots = []
        for _ in range(20):
            st, ev = e.command("PRESS CTRL")
            shots += [v for v in ev if v.get("event") == "shot"]
        assert shots and all("hit" in s and "proj" in s for s in shots)
    finally:
        e.close()


def test_aim():
    """aim (2026-11-21): a fire press while a monster is in line of sight
    (foe_dist) in the state it acted on: +aim with the crosshair on a monster
    (aim_on), aim_off without -- with no monster in sight too since
    2026-11-24 (nothing before); no fire, an engine without aim_on, or no
    hitscan gun ready (a rocket launcher: 4), nothing -- but since 2026-11-24
    a projectile gun pays aim_off for a press with no monster in sight, and
    fists (0) are judged by aim_on like a hitscan gun.
    One-off (2026-11-22). Engine faked."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, range=0, turn=0,
                        damage=0, kill=0, view=0, aim=0.5, aim_off=-0.25, proj_hit=0, proj_miss=0,
                        aim_off_proj_fired=False)   # by press (test_aim_off_proj_fired: by shot)

    def at(foe, on=None, weapon=1):
        d = {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "foe_dist": foe, "weapon": weapon,
             "monstervis": True}
        if on is not None:
            d["aim_on"] = on
        return d, []
    # Each step is judged by the state the one before returned (the first by
    # the initial state, no monster).
    e = _fake_explore(only, [at(300, True), at(300, False), at(300, True), at(-1, False), at(300),
                             at(300, True, weapon=4), at(300, False, weapon=8), at(300, True),
                             at(-1, weapon=4), at(-1, False, weapon=0), at(40, True, weapon=0), at(300, False, weapon=0)])
    acts = [action("FIRE"), action("FIRE"), action("FIRE"), action("TURN_LEFT"), action("FIRE"), action("FIRE"),
            action("FIRE"), action("FORWARD", "FIRE"),
            action("TURN_LEFT"), action("FIRE"), action("FIRE"), action("FIRE")]   # rocket blind: aim_off; fists off target: aim_off; fists on: aim
    got, info = [], None
    for x in acts:
        _, r, _, _, info = e.step(x)
        got.append(r)
    # assert got == [0.0, 0.5, -0.25, 0.0, 0.0, 0.0, 0.0, -0.25], got   (no monster in sight paid nothing, before 2026-11-24)
    assert got == [0.0, 0.5, -0.25, 0.0, -0.25, 0.0, 0.0, -0.25, 0.0, -0.25, -0.25, 0.5], got
    assert "aim" in RewardConfig().immediate


def test_aim_off_proj_fired():
    """aim_off_proj_fired (2026-11-29): a projectile gun pays aim_off with no
    monster on screen (aim_off_proj_screen, 2026-12-14; none in sight before)
    only for a press that fires (its shot event, a tic late, credited back to
    the press's step); a press that fires nothing, or a shot with a monster on
    screen, is free; one with a monster in sight but off screen pays, unless
    aim_off_proj_screen is off. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, range=0, turn=0,
                        damage=0, kill=0, view=0, aim=0.5, aim_off=-0.25, proj_hit=0, proj_miss=0)
    shot = {"event": "shot", "hit": False, "proj": True, "gametic": 0}

    def at(foe, vis, events=()):
        return {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "foe_dist": foe, "monstervis": vis,
                "weapon": 4}, list(events)
    # press (no monster before it, no shot); press, nothing in sight, fires nothing; the
    # next press, nothing in sight, fires; a press with a monster on screen fires;
    # a press with one in sight off screen fires.
    states = [at(-1, False), at(-1, False), at(300, True, [shot]), at(300, False), at(300, False, [shot]),
              at(300, False, [shot])]
    acts = [action("FIRE"), action("FIRE"), action("FIRE"), action("FIRE"), action(), action()]
    for screen, off_screen in ((True, [[1, "aim", -0.25]]), (False, [])):
        e = _fake_explore(dataclasses.replace(only, aim_off_proj_screen=screen), states)
        got = []
        for x in acts:
            _, r, _, _, info = e.step(x)
            got.append((r, [b for b in info["reward_back"] if b[1] == "aim"]))
        assert got == [(0, []), (0, []), (0, [[1, "aim", -0.25]]), (0, []), (0, []), (0, off_screen)], (screen, got)


def test_proj_miss_near():
    """proj_miss by distance (2026-12-14): a miss costs proj_miss times its end
    point's distance to the nearest monster (proj_end near) over
    proj_miss_span, at least proj_miss_near and at most all of it; no near
    (an older engine) or no monster (-1): all of it; a hit or a self-hit is
    unchanged. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, range=0, turn=0,
                        damage=0, kill=0, view=0, aim=0, proj_hit=2.0, proj_miss=-1.0, proj_self=-5.0)
    span = only.proj_miss_span

    def end(n=0, near=None, me=0):
        return {"event": "proj_end", "hits": n, "self": me, "type": 33, **({} if near is None else {"near": near})}
    cases = [(end(near=span / 2), only.proj_miss / 2), (end(near=0), only.proj_miss * only.proj_miss_near),
             (end(near=10 * span), only.proj_miss), (end(near=-1), only.proj_miss), (end(), only.proj_miss),
             (end(n=1, near=0), only.proj_hit), (end(near=span / 2, me=1), only.proj_self)]
    e = _fake_explore(only, [({"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0}, [ev]) for ev, _ in cases])
    got = [e.step(action())[1] for _ in cases]
    assert got == pytest.approx([v for _, v in cases]), got
    e = _fake_explore(dataclasses.replace(only, proj_miss_span=0.0),
                      [({"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0}, [end(near=0)])])
    assert e.step(action())[1] == pytest.approx(only.proj_miss), "span 0: flat"


def test_track():
    """track (2026-11-22): an on-target press pays track back to each step
    that held the target (the engine's aim_streak), at most track_tics, each
    step once; an off-target press pays none but spends its steps."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, range=0, turn=0,
                        damage=0, kill=0, view=0, aim=0, proj_hit=0, proj_miss=0,
                        track=0.5, track_tics=6)

    def at(streak, on=True):
        return {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "foe_dist": 300, "weapon": 1,
                "monstervis": True, "aim_on": on, "aim_streak": streak}, []
    # Step i acts on the state step i-1 returned.
    states = [at(1), at(2), at(3), at(4), at(0, False), at(1), at(1)] + [at(2 + k) for k in range(8)]
    acts = ([action("TURN_LEFT")] * 3 + [action("FIRE")] * 4
            + [action("TURN_LEFT")] * 7 + [action("FIRE")])
    e = _fake_explore(only, states)
    backs = []
    for x in acts:
        _, r, _, _, info = e.step(x)
        assert r == 0.0, r
        backs.append([k for k, name, v in info["reward_back"] if name == "track" and v == 0.5])
    assert backs[3] == [1, 2, 3], backs           # a streak of 3: the 3 steps that held it
    assert backs[4] == [1], backs                 # right after a press: only the press step
    assert backs[5] == [], backs                  # off target: nothing
    assert backs[6] == [1], backs                 # a new streak of 1
    assert backs[14] == [1, 2, 3, 4, 5, 6], backs   # 8 steps since, a streak of 8: capped at 6
    # track_tics 0: no limit, the whole streak since the last press.
    e = _fake_explore(dataclasses.replace(only, track_tics=0), states)
    for x in acts:
        _, _, _, _, info = e.step(x)
    assert [k for k, name, v in info["reward_back"] if name == "track"] == list(range(1, 9))
    assert "track" in RewardConfig().immediate


def test_proj():
    """proj (2026-11-21): a player projectile's proj_end event pays proj_hit
    per monster it damaged (a rocket into 3 pays 3x) and costs proj_miss when
    it damaged none; a hit counts in the combat stats' hits. One-off since
    2026-11-22, credited back to the step that pulled the trigger (the step
    before its shot event: the press acts a tic late) through
    info["reward_back"]; a proj_end with no known shot pays on its own step.
    One that hurt its shooter costs proj_self instead (2026-11-23).
    Engine faked."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, range=0, turn=0,
                        damage=0, kill=0, view=0, aim=0, proj_hit=2.0, proj_miss=-1.0, proj_self=-5.0)

    def at(events):
        return {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "monstervis": True}, events
    shot = lambda g: {"event": "shot", "hit": False, "proj": True, "gametic": g}
    end = lambda n, g=None, me=0: {"event": "proj_end", "hits": n, "self": me, "type": 33, **({} if g is None else {"fired": g})}
    # Step 1's shot was pulled by step 0, step 2's by step 1. They end on steps
    # 3 (3 monsters) and 4 (2, but it hurt the player: proj_self alone, 2026-11-23);
    # an unknown one ends on step 4 too.
    e = _fake_explore(only, [at([]), at([shot(10)]), at([shot(11)]), at([end(3, 10)]), at([end(2, 11, me=1), end(1)])])
    got, backs = [], []
    for _ in range(5):
        _, r, _, _, info = e.step(action("TURN_LEFT"))
        got.append(r)
        backs.append(info["reward_back"])
    assert got == [0.0, 0.0, 0.0, 0.0, 2.0], got
    assert backs == [[], [], [], [[3, "proj", 6.0]], [[3, "proj", -5.0]]], backs
    assert e._combat_stats[1] == 3
    assert info["proj_stats"] == [2, 3, 6], info["proj_stats"]   # fired, hitting any, monsters hit
    assert "proj" in RewardConfig().immediate and "aim" in RewardConfig().immediate


def test_hurt_floor():
    """hurt_floor (2026-12-04): each tic standing on a damaging floor (the
    engine's hurt_floor event) costs hurt_floor, counted in hurt_floor_tics.
    Engine faked."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, range=0, turn=0,
                        damage=0, kill=0, view=0, aim=0, hurt_floor=-2.0)
    tic = lambda g: {"event": "hurt_floor", "special": 7, "gametic": g}

    def at(events):
        return {"mode": "EXPLORE", "hp": 100, "tics": len(events) or 1, "x": 0, "y": 0}, events
    e = _fake_explore(only, [at([]), at([tic(1), tic(2), tic(3)]), at([tic(4)])])
    got, info = [], None
    for _ in range(3):
        _, r, _, _, info = e.step(action())
        got.append(r)
    assert got == [0.0, only.hurt_floor * 3, only.hurt_floor], got
    assert info["hurt_floor_tics"] == 4


@pytest.mark.game
def test_waypoint_drill_hurt():
    """The waypoint drill's damaging floors (2026-12-04): with drill_hurt_share
    1 a rollout starts at a damaging floor's edge (SPOT HURT), the same spot
    for one seed; with 0 none; the player's max HP is drill_player_hp x in the
    waypoint drill and 1x in another type."""
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "FreedoomPhase1" / "FREEDOOM1.WAD"
    if not wad.exists():
        pytest.skip("needs wad/FreedoomPhase1/FREEDOOM1.WAD")
    e = DiabloDoomEnv(EnvConfig(engine=EngineConfig(warp="2 1", iwad=str(wad)), max_tics=100000, drill_hurt_share=1.0))
    spots, sent = [], []
    command = e.engine.command

    def logged(line):
        sent.append(line)
        d, ev = command(line)
        spots.extend(x for x in ev if x.get("event") == "spot")
        return d, ev
    e.engine.command = logged
    try:
        got = []
        for _ in range(2):
            spots.clear()
            e.reset(options={"seed": 5, "type": "waypoint"})
            assert spots and spots[-1]["kind"] == "hurt" and spots[-1]["ok"], spots
            got.append((spots[-1]["x"], spots[-1]["y"]))
            hp_wp = e.step(action())[4]["state"]["hp"]
        assert got[0] == got[1], "one seed, one spot"
        # e.reset(options={"seed": 5, "type": "maze"})   (the maze type removed 2026-12-18)
        e.reset(options={"seed": 5, "type": "mixed"})
        hp_maze = e.step(action())[4]["state"]["hp"]
        assert hp_wp == hp_maze * e.cfg.drill_player_hp, (hp_wp, hp_maze)
        e.cfg.drill_hurt_share = 0.0
        sent.clear()
        e.reset(options={"seed": 5, "type": "waypoint"})
        assert not any(l.startswith("SPOT HURT") for l in sent), sent
    finally:
        e.close()


@pytest.mark.game
def test_drill_waypoints():
    """Waypoints in the aim, proj and melee drills (2026-12-05), a lure never meant to be
    reached: with the drill's share 1 a rollout gets one (WAYPOINT RING) on floor
    drill_wp_ring away and says so (info["drill_wp"]); it hops to a new point
    once the player is within drill_wp_near, not counted as reached, and once it
    is off the policy's map (DRILL_WP_VIEW: wider than tall); with share 0 none."""
    from pathlib import Path
    from env.env import DRILL_WP_VIEW
    wad = Path(__file__).resolve().parents[3] / "wad" / "FreedoomPhase1" / "FREEDOOM1.WAD"
    if not wad.exists():
        pytest.skip("needs wad/FreedoomPhase1/FREEDOOM1.WAD")
    e = DiabloDoomEnv(EnvConfig(engine=EngineConfig(warp="1 9", iwad=str(wad)), max_tics=100000,
                                waypoints=True, proj_waypoint_share=1.0, aim_waypoint_share=1.0,
                                melee_waypoint_share=1.0))
    sent = []
    command = e.engine.command

    def logged(line):
        sent.append(line)
        return command(line)
    e.engine.command = logged
    stay = action()

    def run(kind, n=10):
        sent.clear()
        e.reset(options={"seed": 3, "type": kind})
        info = None
        for _ in range(n):
            info = e.step(stay)[4]
        return info
    try:
        lo, hi = e.cfg.drill_wp_ring
        for kind in ("proj", "aim", "melee"):
            info = run(kind)
            s = info["state"]
            assert info["drill_wp"] and any(l.startswith("WAYPOINT RING") for l in sent), (kind, sent[-20:])
            assert s.get("waypoint") is not None and e._wp == tuple(s["waypoint"]), kind
            assert lo - 32 <= np.hypot(s["waypoint"][0] - s["x"], s["waypoint"][1] - s["y"]) <= hi + 32, kind   # FREEDOOM1 E1M9: room for the band
        # Too close: a new point every step, never reached.
        first = e._wp
        e.cfg.drill_wp_near = 10000.0
        seen = {first}
        for _ in range(4):
            info = e.step(stay)[4]
            seen.add(e._wp)
        assert len(seen) > 2 and info["waypoints"][1] == 0, (seen, info["waypoints"])
        e.cfg.drill_wp_near = 192.0
        # Off the map: the map is wider than tall, so 1000 units ahead is off it, to the side on it.
        s = e.state
        ang = np.radians(s["angle"])
        far = lambda a: (s["x"] + 1000 * np.cos(ang + a), s["y"] + 1000 * np.sin(ang + a))
        assert DRILL_WP_VIEW[1] < 1000 < DRILL_WP_VIEW[0]
        e._wp, e._wp_pending, e._wp_retry = far(np.pi / 2), False, 0
        assert e._drill_wp_due(s, 100) is None, "to the side: on the map"
        e._wp = far(0.0)
        assert (e._drill_wp_due(s, 100) or "").startswith("WAYPOINT RING"), "ahead: off the map"
        e.cfg.proj_waypoint_share = e.cfg.aim_waypoint_share = e.cfg.melee_waypoint_share = 0.0
        for kind in ("proj", "aim", "melee"):
            assert not run(kind)["drill_wp"] and not any(l.startswith("WAYPOINT") for l in sent), kind
    finally:
        e.close()


def test_band_stats():
    """band_stats (2026-12-04, the proj drill's range health): of the
    projectiles fired with a monster in sight at the press, how many left from
    within the gun's RANGE_BANDS; one fired with none in sight isn't counted.
    Engine faked: each shot event's press is two states back."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, range=0, turn=0,
                        damage=0, kill=0, view=0, aim=0, proj_hit=0, proj_miss=0, proj_self=0)
    rocket = next(k for k, v in GUN_NAMES.items() if v == "rocket")
    lo, hi = RANGE_BANDS[rocket]
    shot = {"event": "shot", "hit": False, "proj": True, "gametic": 1}

    def at(fd, events=()):
        return {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "weapon": rocket, "foe_dist": fd}, list(events)
    near, inside = max(lo - 50, 0), (lo + hi) // 2
    e = _fake_explore(only, [at(near), at(near), at(near, [shot]), at(inside), at(inside), at(inside, [shot]),
                             at(-1), at(-1), at(-1, [shot])])
    for _ in range(9):
        _, _, _, _, info = e.step(action("TURN_LEFT"))
    assert info["band_stats"] == [2, 1], info["band_stats"]   # in sight: fired, in band


def test_miss_scale():
    """set_miss_scale (2026-11-30, train.py's --miss-ramp): aim_off and
    proj_miss are paid times the scale; aim and proj_hit are not. Engine faked."""
    only = RewardConfig(mechanism=0, key=0, time=0, hit_unavoidable=0, hit_avoidable=0, death=0, loot=0, health=0,
                        fast=0, look=0, turn_waste=0, momentum_flip=0, fall=0, wall_look=0, range=0, turn=0,
                        damage=0, kill=0, view=0, aim=0.5, aim_off=-0.25, proj_hit=2.0, proj_miss=-1.0,
                        aim_off_proj_fired=False)

    def at(on, events=()):
        return {"mode": "EXPLORE", "hp": 100, "tics": 1, "x": 0, "y": 0, "foe_dist": 300, "weapon": 1,
                "monstervis": True, "aim_on": on}, list(events)
    shot = {"event": "shot", "hit": False, "proj": True, "gametic": 5}
    miss, hit = ({"event": "proj_end", "hits": n, "self": 0, "type": 33, "fired": 5} for n in (0, 1))
    for scale in (1.0, 0.2):
        e = _fake_explore(only, [at(True), at(False), at(True), at(True, [shot]), at(True, [miss]),
                                 at(True, [shot]), at(True, [hit])])
        e.set_miss_scale(scale)
        got, backs = [], []
        for x in [action(), action("FIRE"), action("FIRE"), action(), action(), action(), action()]:
            _, r, _, _, info = e.step(x)
            got.append(r)
            backs += [v for _, name, v in info["reward_back"] if name == "proj"]
        assert got[1:3] == [pytest.approx(only.aim), pytest.approx(only.aim_off * scale)], got
        assert backs == [pytest.approx(only.proj_miss * scale), pytest.approx(only.proj_hit)], backs


def test_depth_preprocess():
    """Depth (2026-11-22): [gray, depth code] a frame; the depth is the
    nearest of each output pixel's area, so a thin near object survives
    the 2.5x shrink over a far wall; the code is near-bright log2 (255 the
    status bar and weapon, 0 the sky). Four frames stack to 8 channels."""
    from env.obs import FrameStack, Preprocessor, depth_code
    assert list(depth_code(np.array([0, 16, 128, 512, 4096, 65535], np.uint16))) == [255, 254, 159, 96, 1, 0]
    pre = Preprocessor(320, 200, 128, 80, depth=True)
    pix = np.zeros((200, 320), np.uint8)
    pal = np.zeros((256, 3), np.uint8)
    d = np.full((200, 320), 1000, np.uint16)
    d[50:60, 101] = 100                                   # one source column, near
    out = pre(pix, pal, d)
    assert out.shape == (2, 80, 128) and out.dtype == np.uint8
    assert out[1, 22, 40] == depth_code(np.array([100], np.uint16))[0] > out[1, 22, 50]
    rng = np.random.default_rng(0)
    r = rng.integers(0, 65536, (200, 320), dtype=np.uint16)
    assert (pre.nearest(r) == r[pre._sy].min(axis=1)[:, pre._sx].min(axis=2)).all(), "fast path = general"
    with pytest.raises(ValueError, match="depth buffer"):
        pre(pix, pal)
    st = FrameStack(4, 80, 128)                     # any stack size: 4 here
    assert st.reset(out).shape == (8, 80, 128) and (st.push(out)[6:] == out).all()


@pytest.mark.game
def test_map_channel():
    """The map (2026-12-03, EnvConfig.map): one more channel after the frame
    stack, the engine's egocentric automap in grayscale -- the seen walls
    drawn, and turning turns it (the player's own spot stays put at the
    centre); a dropped action keeps it with the stack."""
    e = make_env(map=True, engine=EngineConfig(warp="1 1", extra_args=["--eval"]))
    try:
        obs, _ = e.reset(seed=0)
        # n = e.cfg.frame_stack * (2 if e.cfg.depth else 1)   (every frame's gray, until 2026-12-11)
        n = len(stack_channels(e._stack.offsets, e.cfg.depth, e._stack.gray))
        assert obs.shape == (n + 1, e.cfg.height, e.cfg.width) == e.observation_space.shape
        # drawn at the policy's size (shm v4, 2026-12-14): the channel is the engine's map as is
        assert (e.engine.map_w, e.engine.map_h) == (e.cfg.width, e.cfg.height)
        _, pal, _ = e.engine.frame()
        luma = np.clip((pal.astype(np.float32) * np.array([0.299, 0.587, 0.114], np.float32)).sum(axis=1) + 0.5, 0, 255)
        luma = np.minimum(luma, 254.0)      # the waypoint's index alone is 255 (MAP_WP_INDEX, 2026-12-15)
        luma[MAP_WP_INDEX] = 255.0
        assert np.abs(luma[e.engine.automap()].astype(np.uint8).astype(int) - obs[-1]).max() <= 1, "no resize"
        before = obs[-1].copy()
        assert (before > 0).sum() > 50, "the seen walls"
        turn = action("TURN_LEFT")
        for _ in range(8):
            obs, *_ = e.step(turn)
        assert (obs[-1] != before).sum() > 50, "it turns with the facing"
    finally:
        e.close()


def test_threat_label():
    """The threat head's targets (env._threat, 2026-12-16): a monster on screen within
    threat_dist is a threat, in view, with its angle (positive left) and distance (log,
    1 at threat_dist); farther, or none, it is not -- unless the red flash of monster
    damage shows (threat_flash: a hit adds its damage, at most THREAT_FLASH_MAX, counting
    down a tic at a time; the floor's damage adds none). A damaging floor near is a
    threat by the map (2026-12-16): 1 on one, ramping to 0 at hurt_ramp from its edge,
    nothing in view. No game needed."""
    from env.env import THREAT_FLASH_MAX, threat_flash
    e = DiabloDoomEnv.__new__(DiabloDoomEnv)
    e.cfg = EnvConfig()
    far, ramp = e.cfg.threat_dist, e.cfg.hurt_ramp
    e._threat_flash = 0
    none = {"hurt_dist": -1}
    t = e._threat({"view_foe_dist": far, "view_foe_rel": 30, **none})
    assert t[:2] == [1.0, 1.0] and t[2] == pytest.approx(np.sin(np.radians(30))) and t[3] == pytest.approx(np.cos(np.radians(30)))
    assert t[4] == pytest.approx(1.0) and e._threat({"view_foe_dist": far // 4, "view_foe_rel": 0, **none})[4] < 1.0
    assert e._threat({"view_foe_dist": far + 1, "view_foe_rel": 0, **none}) == [0.0] * 5
    assert e._threat({"view_foe_dist": -1, **none}) == [0.0] * 5
    assert e._threat({"view_foe_dist": 100, **none})[0] == -1.0, "an engine without view_foe_rel: unknown"
    assert e._threat({"view_foe_dist": -1})[0] == -1.0, "an engine without hurt_dist: unknown"
    assert e._threat({"view_foe_dist": -1, "hurt_dist": 0}) == [1.0, 0.0, 0.0, 0.0, 0.0], "on a damaging floor"
    assert e._threat({"view_foe_dist": -1, "hurt_dist": ramp // 4})[0] == pytest.approx(0.75), "near its edge"
    assert e._threat({"view_foe_dist": -1, "hurt_dist": ramp}) == [0.0] * 5, "the ramp's end"
    assert e._threat({"view_foe_dist": far, "view_foe_rel": 0, "hurt_dist": ramp // 2})[:2] == [1.0, 1.0], "the larger"
    e._threat_flash = threat_flash(0, 1, [{"event": "hurt", "amount": 10, "monster": True},
                                          {"event": "hurt", "amount": 50, "monster": False}])
    assert e._threat_flash == 10
    assert e._threat({"view_foe_dist": -1, **none}) == [1.0, 0.0, 0.0, 0.0, 0.0], "the flash alone: a threat, nothing in view"
    assert threat_flash(10, 9, []) == 1 and threat_flash(10, 10, []) == 0
    assert threat_flash(90, 1, [{"amount": 40, "monster": True}]) == THREAT_FLASH_MAX


@pytest.mark.game
def test_threat_in_view():
    """The engine's view_foe_rel (2026-12-16) with view_foe_dist: in the aim drill,
    turning in place puts monsters on screen; info["threat"] marks them in view, the
    angle within the 40-degree probe and the same as foe_rel when the nearest monster
    in sight is that one. The waypoint drill hides the map's monsters: never in view."""
    e = make_env(max_tics=100000, engine=EngineConfig(warp="1 2", extra_args=["--eval"]))
    try:
        _, info = e.reset(options={"seed": 0, "type": "aim"})
        seen = same = 0
        for _ in range(300):
            _, _, term, trunc, info = e.step(action("TURN_LEFT"))
            d, t = e.state, info["threat"]
            vd = d.get("view_foe_dist", -1)
            assert t[1] == float(0 <= vd <= e.cfg.threat_dist)
            if t[1]:
                seen += 1
                assert -40 <= d["view_foe_rel"] <= 40 and t[0] == 1.0
                assert np.degrees(np.arctan2(t[2], t[3])) == pytest.approx(d["view_foe_rel"], abs=1e-6)
                if d.get("foe_dist") == vd:
                    same += 1
                    assert abs(d["foe_rel"] - d["view_foe_rel"]) <= 1
            if term or trunc:
                break
        assert seen > 10 and same > 0
        _, info = e.reset(options={"seed": 0, "type": "waypoint"})
        for _ in range(150):
            _, _, term, trunc, info = e.step(action("TURN_LEFT"))
            assert info["threat"][1] == 0.0 and e.state.get("view_foe_dist", -1) == -1
            if term or trunc:
                break
    finally:
        e.close()


@pytest.mark.game
def test_hurt_dist():
    """The engine's hurt_dist (2026-12-16): map units to the nearest damaging floor's
    edge, 0 on one. A waypoint drill rollout that starts at a damaging floor's edge
    (SPOT HURT, drill_hurt_dist out, facing it) is within that of one, info["threat"]
    its floor_threat; walking ahead it steps on: 0, threat 1."""
    from env.env import floor_threat
    e = make_env(max_tics=100000, drill_hurt_share=1.0, engine=EngineConfig(warp="1 1", extra_args=["--eval"]))
    try:
        _, info = e.reset(options={"seed": 0, "type": "waypoint"})
        hd = e.state["hurt_dist"]
        assert 0 < hd <= e.cfg.drill_hurt_dist[1] + 1, hd
        assert info["threat"][0] == pytest.approx(floor_threat(hd, e.cfg.hurt_ramp))
        dists = [hd]
        for _ in range(80):
            _, _, term, trunc, info = e.step(action("FORWARD"))
            dists.append(e.state["hurt_dist"])
            if e.state.get("hurt_floor"):
                break
            if term or trunc:
                break
        assert e.state.get("hurt_floor") and e.state["hurt_dist"] == 0 and info["threat"][0] == 1.0, dists
        assert all(b <= a + 1 for a, b in zip(dists, dists[1:])), dists
    finally:
        e.close()


@pytest.mark.game
def test_drill_wp_random():
    """drill_wp_random_share (2026-12-17): a waypoint drill rollout so marked starts
    with random sectors visited, so its route leads elsewhere than the usual one from
    the map start: more sectors visited, and the first waypoints differ by seed where
    the unmarked rollouts' are all the same."""
    firsts, sectors = {}, {}
    for share in (0.0, 1.0):
        e = make_env(max_tics=100000, waypoints=True, drill_hurt_share=0.0, drill_wp_random_share=share,
                     engine=EngineConfig(warp="1 1", extra_args=["--eval"]))
        try:
            for seed in range(4):
                _, info = e.reset(options={"seed": seed, "type": "waypoint"})
                assert info.get("wp_random", e._wp_random) == (share == 1.0)
                sectors[share, seed] = e.state["sectors"]
                for _ in range(3):
                    e.step(action("FORWARD"))
                    if e.state.get("waypoint"):
                        break
                firsts[share, seed] = tuple(e.state["waypoint"][:2])
        finally:
            e.close()
    assert len({firsts[0.0, s] for s in range(4)}) == 1, firsts
    assert len({firsts[1.0, s] for s in range(4)}) > 1, firsts
    assert all(sectors[1.0, s] > sectors[0.0, s] for s in range(4)), sectors


@pytest.mark.game
def test_drill_ambush():
    """drill_ambush_share (2026-12-16): an ambush rollout of the aim drill has one more
    monster, behind the player where there is room, the one drill monster that attacks;
    the first comes drill_ambush_first tics in. Turning in place, the player takes no
    monster's hit before it, then one with none in view (info["threat"]: the flash, not
    in view). Without the ambush no drill monster ever hits. The player's max HP is
    aim_drill_player_hp times its own."""
    first = 200

    def run(share, php):
        e = make_env(max_tics=100000, drill_ambush_share=share, drill_ambush_first=(first, first), aim_drill_player_hp=php,
                     engine=EngineConfig(warp="1 2", extra_args=["--eval"]))
        try:
            _, info = e.reset(options={"seed": 3, "type": "aim"})
            hits = []
            for i in range(900):
                _, _, term, trunc, info = e.step(action("TURN_LEFT"))
                if e._threat_flash > 0:
                    hits.append((i, info["threat"][1]))
                if term or trunc:
                    break
            return info["ambush"], hits, e.state["hp_max"]
        finally:
            e.close()

    php = EnvConfig().aim_drill_player_hp
    on, hits, hp_max = run(1.0, php)
    assert on and hits, "an ambush"
    assert hits[0][0] >= first - 1, f"none before drill_ambush_first: {hits[0]}"
    assert any(view == 0.0 for _, view in hits), "hit with none in view"
    off, none, hp_max_one = run(0.0, 1)
    assert not off and not none, "drill monsters never attack"
    assert hp_max == hp_max_one * php


def test_map_waypoint_mark():
    """The policy's map waypoint (2026-12-15): Preprocessor(mark=MAP_WP_INDEX)
    makes that palette index 255 and every other at most 254, under any
    palette -- a tinted one (pain, pickup) included, where white comes out
    darker and another colour may be brighter. No game needed."""
    rng = np.random.default_rng(0)
    pal = rng.integers(0, 256, (256, 3)).astype(np.uint8)
    pal[MAP_WP_INDEX] = (90, 10, 10)            # the mark, tinted dark red
    pal[7] = (255, 255, 255)                    # another index brighter than it
    pix = rng.integers(0, 256, (80, 128)).astype(np.uint8)
    pix[pix == MAP_WP_INDEX] = 7
    pix[40, 64] = MAP_WP_INDEX
    out = Preprocessor(128, 80, 128, 80, mark=MAP_WP_INDEX)(pix, pal)
    assert out[40, 64] == 255 and (out == 255).sum() == 1
    plain = Preprocessor(128, 80, 128, 80)(pix, pal)
    assert plain[pix == 7].min() == 255 and plain[40, 64] < 255, "without mark, the palette decides"


def test_map_waypoint_mark_size():
    """mark_size (2026-12-17, MAP_WP_SIZE): the mark grown to a block that wide, clipped
    at the map's edge; nothing else becomes 255."""
    rng = np.random.default_rng(0)
    pal = rng.integers(0, 256, (256, 3)).astype(np.uint8)
    pix = rng.integers(0, 256, (80, 128)).astype(np.uint8)
    pix[pix == MAP_WP_INDEX] = 7
    k = MAP_WP_SIZE
    for y, x, n in ((40, 64, k * k), (0, 127, (k // 2 + 1) ** 2)):
        p = pix.copy(); p[y, x] = MAP_WP_INDEX
        out = Preprocessor(128, 80, 128, 80, mark=MAP_WP_INDEX, mark_size=k)(p, pal)
        assert (out == 255).sum() == n and out[y, x] == 255
        assert (out[max(0, y - k // 2):y + k // 2 + 1, max(0, x - k // 2):x + k // 2 + 1] == 255).all()
    assert (Preprocessor(128, 80, 128, 80, mark=MAP_WP_INDEX, mark_size=k)(pix, pal) == 255).sum() == 0


@pytest.mark.game
def test_map_waypoint_pixel():
    """The engine draws the waypoint on the policy's map as one pixel of
    MAP_WP_INDEX (2026-12-15), the env grows it to a MAP_WP_SIZE block (2026-12-17):
    the map channel's only 255s, centred where the waypoint lies relative to the
    player (egocentric, facing up, the map's units a pixel)."""
    e = make_env(map=True, max_tics=100000, waypoints=True, drill_hurt_share=0.0,
                 engine=EngineConfig(warp="1 1", extra_args=["--eval"]))
    try:
        e.reset(options={"seed": 0, "type": "waypoint"})
        seen = 0
        for _ in range(200):
            obs, *_ = e.step(action("TURN_LEFT"))
            d = e.state
            wp = d.get("waypoint")
            if not wp or "x" not in d:
                continue
            hits = np.argwhere(obs[-1] == 255)
            dx, dy = wp[0] - d["x"], wp[1] - d["y"]
            a = np.radians(d["angle"])
            fwd, right = dx * np.cos(a) + dy * np.sin(a), dx * np.sin(a) - dy * np.cos(a)
            upp = 2560 / e.engine.map_w                       # the map's units a pixel (RL_MAP_UPP)
            col, row = e.engine.map_w / 2 + right / upp, e.engine.map_h / 2 - fwd / upp
            r = MAP_WP_SIZE // 2 + 1
            if not (r <= col < e.engine.map_w - r and r <= row < e.engine.map_h - r):
                continue
            # assert len(hits) == 1, hits   (one pixel, until 2026-12-17)
            assert len(hits) == MAP_WP_SIZE ** 2, hits     # the env's block (MAP_WP_SIZE)
            cy, cx = hits.mean(axis=0)
            assert abs(cy - row) <= 1.5 and abs(cx - col) <= 1.5, (cy, cx, row, col)
            seen += 1
        assert seen > 20, "a waypoint on the map most steps"
    finally:
        e.close()


def test_shot_aim_by_pellet():
    """Aim by pellet (2026-11-28): a shot pays aim for its share of pellets
    that hit, aim_off for each missed pellet by how far beside the monster
    it passed (aim_off_near up close, all of it far off or with none in
    sight), and aim_center by the facing ray; credited to the press's step,
    the one before, with track only when a pellet lands."""
    import types
    rc = RewardConfig()
    fake = types.SimpleNamespace(cfg=types.SimpleNamespace(rewards=rc), _track_paid=-1, _miss_scale=1.0)
    fake._miss_share = lambda m: DiabloDoomEnv._miss_share(fake, m)
    share = fake._miss_share
    assert share(0) == rc.aim_off_near and share(rc.aim_off_span / 2) == 0.5 and share(-1) == share(10 ** 4) == 1.0

    def shot(e, streak=0, step=20, weapon=2):
        now, back = {}, []
        DiabloDoomEnv._shot_aim(fake, e, {"weapon": weapon, "aim_streak": streak}, step,
                                lambda t, v: now.__setitem__(t, now.get(t, 0) + v), back)
        return now, back
    miss = [0, rc.aim_off_span / 2, 500, -1]
    now, back = shot({"pellets": 7, "hits": 3, "miss": miss, "center": True}, streak=5)
    want = rc.aim * 3 / 7 + rc.aim_off * sum(map(share, miss)) / 7 + rc.aim_center
    assert not now and back[0] == [1, "aim", pytest.approx(want)]
    assert [b[0] for b in back[1:]] == [2, 3, 4, 5, 6] and all(b[1] == "track" for b in back[1:]), back
    fake._track_paid = -1
    now, back = shot({"pellets": 1, "hits": 0, "miss": [rc.aim_off_span], "center": False, "center_miss": 0}, streak=5)
    assert back == [[1, "aim", pytest.approx(rc.aim_off - rc.aim_center * rc.aim_off_near)]], "a miss pays no track"
    assert fake._track_paid == 18, "the steps up to the press are spent"
    now, back = shot({"pellets": 1, "hits": 1, "miss": [], "center": True}, step=0)
    assert now == {"aim": rc.aim + rc.aim_center} and not back, "no step before: on its own"


@pytest.mark.game
def test_fence_look():
    """look_dist (2026-12-10) sees through a see-through fence where wall_dist
    stops at it: Freedoom E3M8's start, turned to face the vines ringing a planter
    with a wall close behind."""
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "FreedoomPhase1" / "FREEDOOM1.WAD"
    if not wad.exists():
        pytest.skip("needs wad/FreedoomPhase1/FREEDOOM1.WAD")
    e = Engine(EngineConfig(warp="3 8", iwad=str(wad)))
    try:
        e.start()
        e.command("MONSTERS HIDE")
        seen = []
        for _ in range(90):
            d, _ = e.command("PRESS L")
            seen.append((d["wall_dist"], d["look_dist"]))
        assert any(0 <= w < l for w, l in seen), ("a fence with a wall behind in reach", seen)
        assert all(l == -1 or l >= w for w, l in seen), seen
    finally:
        e.close()


def test_eval_drill_exit_route():
    """The eval drill's route (2026-12-19, eval_route): WAYPOINTS ROUTE EXIT, to the
    exit through the keys on the way; "room" the nearest unvisited room's route;
    the waypoint drill keeps its room route either way."""
    for kind, route, want in (("eval", "exit", "WAYPOINTS ROUTE EXIT "), ("eval", "room", "WAYPOINTS ROUTE 3"),
                              ("waypoint", "exit", "WAYPOINTS ROUTE 3")):
        e = make_env(max_tics=100000, waypoints=True, eval_route=route)
        e._type, e._wp_on, e._wp_count, e._wp, e._drill_wp = kind, True, 0, None, False
        e._tics = e._wp_tic = e._route_retry = 0
        assert e._waypoint_due({"mode": "EXPLORE"}).startswith(want), (kind, route)


@pytest.mark.game
def test_route_exit():
    """WAYPOINTS ROUTE EXIT (2026-12-19): from Ultimate Doom E1M1's start the exit can
    be walked to, so a route there; from E1M3's both exits are behind locked doors,
    so a route to a key first; from Freedoom E1M1's neither, so the nearest room's."""
    from pathlib import Path
    wads = Path(__file__).resolve().parents[3] / "wad"
    if not (wads / "UltimateDoom" / "DOOM.WAD").exists():
        pytest.skip("needs wad/UltimateDoom/DOOM.WAD")
    for wad, warp, goal in (("UltimateDoom/DOOM.WAD", "1 1", "exit"), ("UltimateDoom/DOOM.WAD", "1 3", "key"),
                            ("FreedoomPhase1/FREEDOOM1.WAD", "1 1", "room")):
        e = make_env(engine=EngineConfig(warp=warp, iwad=str(wads / wad), extra_args=["--eval"]), max_tics=100000)
        try:
            e.reset(options={"seed": 1})
            d, ev = e.engine.command("WAYPOINTS ROUTE EXIT 384")
            got = [x["goal"] for x in ev if x.get("event") == "routeexit"]
            assert got == [goal], (wad, warp, got)
            assert d.get("waypoint") is not None and d.get("route") is not None, (wad, warp)
        finally:
            e.close()


def test_untyped_exit_route():
    """eval.py's training-style rollouts (untyped) with --waypoint-mode exit (2026-12-19):
    waypoint_place "exit" runs corner's route schedule with WAYPOINTS ROUTE EXIT."""
    for place, want in (("exit", "WAYPOINTS ROUTE EXIT "), ("corner", "WAYPOINTS ROUTE 3")):
        e = make_env(max_tics=100000, waypoints=True, waypoint_place=place)
        e._type, e._wp_on, e._wp_count, e._wp, e._drill_wp = None, True, 0, None, False
        e._tics = e._wp_tic = e._route_retry = 0
        assert e._route_mode() and e._waypoint_due({"mode": "EXPLORE"}).startswith(want), place


@pytest.mark.game
def test_spot_corpse():
    """SPOT CORPSE (2026-12-19, the id drill's corpse scenes): a body of one of the map's
    own monster kinds in sight, not a live monster (no monstervis)."""
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "UltimateDoom" / "DOOM.WAD"
    if not wad.exists():
        pytest.skip("needs wad/UltimateDoom/DOOM.WAD")
    e = make_env(engine=EngineConfig(warp="1 2", iwad=str(wad)), max_tics=100000)
    try:
        e.reset(options={"seed": 1})
        e.engine.command("MONSTERS HIDE")
        kinds = set()
        for s in range(6):
            d, ev = e.engine.command(f"SPOT CORPSE {s} 64 256 10")
            (spot,) = [x for x in ev if x.get("event") == "spot"]
            assert spot["ok"] == 1 and spot["kind"] == "corpse", spot
            kinds.add(spot["thing"])
            d, _ = e.engine.command("PRESS")
            assert not d.get("monstervis"), "a corpse is no live monster"
        assert kinds, kinds
    finally:
        e.close()


@pytest.mark.game
def test_use_cooldown():
    """The USE cooldown (2026-12-20): a USE right after one that ran is silently
    ignored, so a door just opened isn't shut by the next press; a USE well after it
    runs again (here it shuts the open door)."""
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "UltimateDoom" / "DOOM.WAD"
    if not wad.exists():
        pytest.skip("needs wad/UltimateDoom/DOOM.WAD")
    e = make_env(engine=EngineConfig(warp="1 1", iwad=str(wad)), max_tics=100000)
    try:
        e.reset(options={"seed": 1})
        e.engine.command("MONSTERS HIDE")
        e.engine.command("SPOT DOOR 0 20 44 10")
        uses = []
        for c in ["USE", "PRESS", "PRESS", "USE"] + ["PRESS"] * 70 + ["USE"]:
            _, ev = e.engine.command(c)
            if c == "USE":
                uses.append([x for x in ev if x.get("event") == "use"])
        opened, spam, later = uses
        assert opened and opened[0]["closed"], opened
        assert spam == [], "the press right after is ignored"
        assert later and later[0]["shut"], "a press after the cooldown runs"
    finally:
        e.close()


@pytest.mark.game
def test_respawn_keeps_keys():
    """RESPAWN keeps the level (2026-12-20), whose key pickups are gone once taken:
    a key held at death is still held after it."""
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "UltimateDoom" / "DOOM.WAD"
    if not wad.exists():
        pytest.skip("needs wad/UltimateDoom/DOOM.WAD")
    e = make_env(engine=EngineConfig(warp="1 3", iwad=str(wad)), max_tics=100000)
    try:
        e.reset(options={"seed": 5})
        c = e.engine.command
        c("MONSTERS HIDE")
        c("SPOT KEY 5 64 128 0")
        for _ in range(80):
            d, _ = c("PRESS W")
            if d.get("keys"):
                break
        keys = d.get("keys")
        assert keys, "walked onto the key"
        c("SPOT HURT 1 0 0 0")
        for i in range(6000):
            d, _ = c("PRESS W" if i < 20 else "PRESS")
            if d.get("dead"):
                break
        assert d.get("dead"), "died on the damaging floor"
        c("RESPAWN")
        d, _ = c("PRESS")
        assert not d.get("dead") and d.get("keys") == keys
    finally:
        e.close()


@pytest.mark.game
def test_repair():
    """REPAIR <slot|backpack_index> (2026-12-26): a damaged piece shows its
    Essence cost to full in [GEAR] (dur N/M repair C) beside the ESSENCE total;
    REPAIR refuses while the Essence is short, and once a salvage pays for it
    restores the piece to full for exactly that cost. Real game: a damaging floor
    wears the kit."""
    import re
    import time as _time
    e = Engine(EngineConfig())

    def log_after(start, want):
        for _ in range(50):
            text = e.log_path.read_bytes()[start:].decode(errors="replace")
            if want in text:
                return text
            _time.sleep(0.1)
        return text

    def gear(start):
        e.command("INVENTORY")
        text = log_after(start, "[GEAR] ESSENCE")
        e.command("INVENTORY")
        worn = {m[0]: (int(m[1]), int(m[2]), int(m[3]))
                for m in re.findall(r"^\[GEAR\] ([A-Z0-9]+): .* dur (\d+)/(\d+) repair (\d+)$", text, re.M)}
        return worn, int(re.findall(r"^\[GEAR\] ESSENCE (\d+)$", text, re.M)[-1])

    try:
        e.start()
        e.command("GIVEGUN 1 KIT")
        _, ev = e.command("SPOT HURT 7 0 0 0")
        sp = [v for v in ev if v.get("event") == "spot"][0]
        assert sp["ok"], "a damaging floor on the map"
        # e.command(f"GOTO {sp['tx'] + (sp['tx'] - sp['x']) * 40} {sp['ty'] + (sp['ty'] - sp['y']) * 40}")
        #   (a no-op while GOTO was removed; SPOT HURT alone puts the player on the floor. 2026-12-26)
        for _ in range(200):
            e.command("PRESS")
        worn, essence = gear(e.log_path.stat().st_size)
        assert worn and essence == 0, "the floor wore a piece; a fresh kit has no Essence"
        slot, (dur, full, cost) = next(iter(worn.items()))
        assert dur < full and cost > 0

        start = e.log_path.stat().st_size
        e.command(f"REPAIR {slot}")
        e.command("REPAIR NOPE")
        text = log_after(start, "[REPAIR] NOPE")
        assert f"[REPAIR] {slot}: need {cost} Essence (have 0)" in text
        assert "[REPAIR] NOPE: (bad slot or index)" in text

        e.command("UNEQUIP 4")                       # RING1 into the backpack, then salvaged for Essence
        e.command("SALVAGE 0")
        _, paid = gear(e.log_path.stat().st_size)
        assert paid >= cost, "a ring pays for the repair"
        start = e.log_path.stat().st_size
        e.command(f"REPAIR {slot}")
        assert f"[ESSENCE] repaired {slot} -> -{cost} (total {paid - cost})" in log_after(start, "[ESSENCE] repaired")
        worn, essence = gear(e.log_path.stat().st_size)
        assert slot not in worn and essence == paid - cost, "back to full: no repair cost left"
    finally:
        e.close()


def test_death_cause():
    """A death's cause (2026-12-26): under -rlposlog, stepping onto a damaging
    floor logs one [HAZARD] line, and the death logs [DEATH] at (x,y): damaging
    floor, with a matching "death" event. Real game: the player stands on one
    until it dies."""
    import re
    import time as _time
    e = Engine(EngineConfig(extra_args=["-rlposlog", "--eval"]))
    try:
        e.start()
        _, ev = e.command("SPOT HURT 7 0 0 0")
        sp = [v for v in ev if v.get("event") == "spot"][0]
        assert sp["ok"], "a damaging floor on the map"
        _setup_goto(e, sp['tx'] + (sp['tx'] - sp['x']) * 48, sp['ty'] + (sp['ty'] - sp['y']) * 48)   # 48 in
        deaths = []
        for _ in range(5000):
            d, ev = e.command("PRESS")
            deaths += [v for v in ev if v.get("event") == "death"]
            if d.get("dead"):
                break
        assert d.get("dead"), "the floor kills a player standing on it"
        assert len(deaths) == 1 and deaths[0]["cause"] == "damaging floor"
        for _ in range(50):
            text = e.log_path.read_text(errors="replace")
            if "[DEATH]" in text:
                break
            _time.sleep(0.1)
        assert f"[DEATH] at ({deaths[0]['x']},{deaths[0]['y']}): damaging floor" in text
        assert len(re.findall(r"^\[HAZARD\] onto damaging floor at \(-?\d+,-?\d+\) hp \d+$", text, re.M)) == 1, \
            "one line on stepping on, not one a tic"
    finally:
        e.close()


def _goto_log(e, start, want=("[GOTO] arrived", "[GOTO] blocked", "[GOTO] interrupted")):
    # (2026-12-27 to 12-28: stepped the policy, PRESS W, until the walk's end)
    import time as _time
    for _ in range(50):
        text = e.log_path.read_bytes()[start:].decode(errors="replace")
        if any(w in text for w in want):
            break
        _time.sleep(0.1)
    return [line for line in text.splitlines() if line.startswith(("[GOTO]", "[HAZARD]", "[WAIT]"))]


def _setup_goto(e, x, y):
    """A test's setup walk: a sighting that ends it (a key coming into view, 2026-12-30)
    walks it again; the key, seen once, doesn't stop it twice."""
    for _ in range(3):
        start = e.log_path.stat().st_size
        e.command(f"GOTO {x} {y}")
        if not any(" in sight at " in l for l in _goto_log(e, start)):
            return


def test_goto():
    """GOTO x1 y1 x2 y2 ... (2026-12-26): straight lines through the points, the
    policy without input until the walk ends (the command's decision comes
    after it; decisions kept coming 2026-12-27 to 12-28): each point logs
    [GOTO] reached i/n within GOTO_REACH of it, then [GOTO] arrived. A point
    inside a wall ends it as blocked. Real game, no monsters."""
    import math
    import re
    e = Engine(EngineConfig(warp="1 1", extra_args=["--eval"]))
    try:
        d0 = e.start()
        x0, y0, a = d0["x"], d0["y"], math.radians(d0["angle"])
        pts = [(round(x0 + 64 * math.cos(a)), round(y0 + 64 * math.sin(a))), (x0, y0)]
        start = e.log_path.stat().st_size
        d, _ = e.command("GOTO " + " ".join(f"{x} {y}" for x, y in pts))
        lines = _goto_log(e, start)
        reached = [tuple(map(int, m)) for m in re.findall(r"\[GOTO\] reached \d/2 at \((-?\d+),(-?\d+)\)", "\n".join(lines))]
        assert len(reached) == 2 and any(l.startswith("[GOTO] arrived") for l in lines), lines
        for (rx, ry), (px, py) in zip(reached, pts):
            assert math.hypot(rx - px, ry - py) <= 16, (reached, pts)
        assert d["tics"] > 10, "one decision for the whole walk"
        assert math.hypot(d["x"] - x0, d["y"] - y0) <= 16, "back at the start"

        start = e.log_path.stat().st_size
        e.command(f"GOTO {round(x0 - 4000 * math.cos(a))} {round(y0 - 4000 * math.sin(a))}")
        assert any("[GOTO] blocked" in l for l in _goto_log(e, start)), "a wall in the line"
    finally:
        e.close()


def test_realtime_pacing():
    """-rlrealtime (2026-12-28, the user's: drive.py's game runs): the engine
    keeps 35 tics a second itself -- a policy's steps, and a command that holds
    decisions back (SURVEY's 36-tic spin) alike. A consult-long wait between
    decisions is taken out of the clock, so no sprint after it. Without the flag
    (training) it runs as fast as it can. Real game."""
    import time as _time

    def timed(e, line, n=1):
        t0, tics = _time.monotonic(), 0
        for _ in range(n):
            d, _ = e.command(line)
            tics += d["tics"]
        return _time.monotonic() - t0, tics

    e = Engine(EngineConfig(warp="1 1", extra_args=["--eval", "-rlrealtime"]))
    try:
        e.start()
        wall, tics = timed(e, "PRESS", 70)
        assert wall >= 0.9 * tics / 35, (wall, tics)
        wall, tics = timed(e, "SURVEY")
        assert tics >= 30 and wall >= 0.9 * tics / 35, (wall, tics)
        _time.sleep(1.5)                        # a consult
        wall, tics = timed(e, "PRESS", 35)
        assert wall >= 0.9 * tics / 35, ("sprinted after the wait", wall, tics)
    finally:
        e.close()
    e = Engine(EngineConfig(warp="1 1", extra_args=["--eval"]))
    try:
        e.start()
        wall, tics = timed(e, "PRESS", 70)
        assert wall < 0.5 * tics / 35, ("training paced", wall, tics)
    finally:
        e.close()


def test_wait():
    """WAIT (back 2026-12-28, the user's): holds every later command for its
    70-tic beat while the world ticks; under -rlrealtime the beat lasts its 2 s.
    A GOTO queued behind it starts only once [WAIT] elapsed, its walk the one
    decision after. Real game, no monsters."""
    import math
    import time as _time
    e = Engine(EngineConfig(warp="1 1", extra_args=["--eval", "-rlrealtime"]))
    try:
        d0 = e.start()
        x0, y0, a = d0["x"], d0["y"], math.radians(d0["angle"])
        p = (round(x0 + 64 * math.cos(a)), round(y0 + 64 * math.sin(a)))
        t0 = _time.monotonic()
        e.send("WAIT")
        e.send(f"GOTO {p[0]} {p[1]}")
        d, _ = e.wait_decision()
        wall = _time.monotonic() - t0
        assert d["tics"] > 70 and wall >= 0.9 * d["tics"] / 35, (d["tics"], wall)
        lines = [l for l in _goto_log(e, 0) if l.startswith(("[WAIT] elapsed", "[GOTO] 1 point", "[GOTO] arrived"))]
        assert [l.split()[1] for l in lines] == ["elapsed", "1", "arrived"], lines
        assert math.hypot(d["x"] - p[0], d["y"] - p[1]) <= 16
    finally:
        e.close()


def test_goto_hazard_escape():
    """A damaging floor's damage never ends a GOTO (2026-12-26, the user's): a
    walk off one, started on it, arrives. Real game."""
    import math
    e = Engine(EngineConfig(extra_args=["-rlposlog", "--eval"]))
    try:
        e.start()
        _, ev = e.command("SPOT HURT 7 0 0 0")
        sp = [v for v in ev if v.get("event") == "spot"][0]
        assert sp["ok"]
        ux, uy = sp["tx"] - sp["x"], sp["ty"] - sp["y"]      # one unit across the edge
        _setup_goto(e, sp['tx'] + ux * 48, sp['ty'] + uy * 48)
        for _ in range(64):
            d, _ = e.command("PRESS")
        assert d["hp"] < 100, "standing on the damaging floor"
        start = e.log_path.stat().st_size
        e.command(f"GOTO {sp['x'] - ux * 32} {sp['y'] - uy * 32}")
        lines = _goto_log(e, start)
        assert any(l.startswith("[GOTO] arrived") for l in lines), lines
        assert not any("interrupted" in l for l in lines)
    finally:
        e.close()


def test_hurt_trapped():
    """hurt_trapped (the state, drive.py's emergency call since 2026-12-28): on a
    damaging floor with no walk off it. Real game, Freedoom E1M3: a sealed
    nukage pit beside the walkway is a trap; a pool with a way off is not."""
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "FreedoomPhase1" / "FREEDOOM1.WAD"
    if not wad.exists():
        pytest.skip("needs wad/FreedoomPhase1/FREEDOOM1.WAD")
    seen = {}
    for seed in (0, 1):            # SPOT HURT's pick on this map: a pit, then a pool
        e = Engine(EngineConfig(iwad=str(wad), warp="1 3", extra_args=["--eval"]))
        try:
            e.start()
            _, ev = e.command(f"SPOT HURT {seed} 0 0 0")
            sp = [v for v in ev if v.get("event") == "spot"][0]
            assert sp["ok"]
            ux, uy = sp["tx"] - sp["x"], sp["ty"] - sp["y"]
            e.command(f"GOTO {sp['tx'] + ux * 48} {sp['ty'] + uy * 48}")
            for _ in range(30):
                d, _ = e.command("PRESS")
            assert d["hurt_floor"], "on the damaging floor"
            seen[seed] = d["hurt_trapped"]
        finally:
            e.close()
    assert seen == {0: True, 1: False}, seen


def test_corpse_logged():
    """[CORPSE] (2026-12-28, the user's): where the player's corpse lies, at a respawn
    and at every load, "in a trap" when it lies on a damaging floor with no walk off
    it. Real game, no monsters: dying in Freedoom E1M3's sealed nukage pit leaves
    a trapped corpse, on a damaging floor with a way off a plain one; a save after
    the respawn logs it again on LOAD."""
    import re
    from pathlib import Path
    wad = Path(__file__).resolve().parents[3] / "wad" / "FreedoomPhase1" / "FREEDOOM1.WAD"
    if not wad.exists():
        pytest.skip("needs wad/FreedoomPhase1/FREEDOOM1.WAD")
    # E1M3's sealed pit; the default map's floor from test_save_refused_when_unsafe, which has a
    # way off (E1M3's pool with one, SPOT HURT 1, never hurts: hp stays 100)
    for cfg, seed, trapped in ((dict(iwad=str(wad), warp="1 3"), 0, True), (dict(), 7, False)):
        e = Engine(EngineConfig(**cfg, extra_args=["--eval"]))
        try:
            e.start()
            _, ev = e.command(f"SPOT HURT {seed} 0 0 0")
            sp = [v for v in ev if v.get("event") == "spot"][0]
            ux, uy = sp["tx"] - sp["x"], sp["ty"] - sp["y"]
            _setup_goto(e, sp['tx'] + ux * 48, sp['ty'] + uy * 48)
            for _ in range(5000):
                d, _ = e.command("PRESS")
                if d.get("dead"):
                    break
            assert d.get("dead"), "the floor killed it"
            x, y = d["x"], d["y"]
            start = e.log_path.stat().st_size
            e.command("RESPAWN")
            for _ in range(140):            # past SAVE's 3 s since the last hit
                e.command("PRESS")
            e.command("SAVE 3")             # drive.py's slot: a plain SAVE writes no world under -rlenv
            for _ in range(5):
                e.command("PRESS")
            assert "[SAVE] Doom savegame written to slot 3" in e.log_path.read_bytes()[start:].decode(errors="replace")
            e.command("LOAD 3")
            for _ in range(5):
                e.command("PRESS")
            lines = [ln for ln in e.log_path.read_bytes()[start:].decode(errors="replace").splitlines()
                     if ln.startswith("[CORPSE]")]
            assert len(lines) >= 2, ("at the respawn and the load", lines)
            for ln in lines:
                cx, cy = map(int, re.search(r"at \((-?\d+),(-?\d+)\)", ln).groups())
                assert abs(cx - x) <= 2 and abs(cy - y) <= 2, (ln, x, y)
                assert ("in a trap" in ln) == trapped, (seed, ln)
        finally:
            e.close()


def test_corpse_survives_save():
    """A corpse in a save (2026-12-31, layout 2): a save made after the respawn and
    loaded keeps the corpse's whole inventory, equipped and packed, with its
    wear (layout 1 kept 40 packed items and brought the wear back full), and
    walking onto it recovers every piece. Real game: a damaging floor wears the
    kit and kills the player."""
    import re
    import time as _time
    e = Engine(EngineConfig(extra_args=["--eval"]))   # no monsters

    def gear():
        # (name, dur, full) for every piece, worn or packed; dur and full None when it has none
        start = e.log_path.stat().st_size
        e.command("INVENTORY")
        for _ in range(50):
            text = e.log_path.read_bytes()[start:].decode(errors="replace")
            n = re.search(r"^\[GEAR\] backpack (\d+) items:$", text, re.M)
            if n and len(re.findall(r"^\[GEAR\] BP \d+:", text, re.M)) >= int(n.group(1)):
                break
            _time.sleep(0.1)
        e.command("INVENTORY")
        return sorted((m[0], int(m[1]) if m[1] else None, int(m[2]) if m[2] else None) for m in
                      re.findall(r"^\[GEAR\] (?:[A-Z0-9]+|BP \d+): (.+?) \(\w+\).*? dur (?:(\d+)/(\d+)|n/a)",
                                 text, re.M))

    try:
        e.start()
        e.command("GIVEGUN 1 KIT")
        e.command("UNEQUIP 4")                  # RING1 and the helm packed, the rest worn
        e.command("UNEQUIP 0")
        _, ev = e.command("SPOT HURT 7 0 0 0")
        sp = [v for v in ev if v.get("event") == "spot"][0]
        assert sp["ok"], "a damaging floor on the map"
        _setup_goto(e, sp['tx'] + (sp['tx'] - sp['x']) * 48, sp['ty'] + (sp['ty'] - sp['y']) * 48)
        for _ in range(200):
            e.command("PRESS")
        before = gear()
        assert len(before) >= 5 and any(d is not None and d < full for _, d, full in before), "the floor wore a piece"
        for _ in range(5000):
            d, _ = e.command("PRESS")
            if d.get("dead"):
                break
        assert d.get("dead"), "the floor killed it"
        cx, cy = d["x"], d["y"]
        e.command("RESPAWN")
        assert gear() == [], "the gear lies on the corpse"
        for _ in range(140):                    # past SAVE's 3 s since the last hit
            e.command("PRESS")
        start = e.log_path.stat().st_size
        e.command("SAVE 3")
        e.command("LOAD 3")
        for _ in range(5):
            e.command("PRESS")
        text = e.log_path.read_bytes()[start:].decode(errors="replace")
        assert "[SAVE] Doom savegame written to slot 3" in text and "[CORPSE]" in text, text[-2000:]
        e.command("SPOT HURT 7 0 0 0")          # back beside the floor it died on
        start = e.log_path.stat().st_size
        _setup_goto(e, cx, cy)
        for _ in range(50):
            text = e.log_path.read_bytes()[start:].decode(errors="replace")
            if "CORPSE_RECOVERED" in text or "[GOTO] blocked" in text:
                break
            _time.sleep(0.1)
        assert "CORPSE_RECOVERED" in text, text[-2000:]
        after = gear()
        assert [n for n, _, _ in after] == [n for n, _, _ in before], ("every piece back", before, after)
        worn = {n: d for n, d, _ in after}
        for n, d, full in before:
            if d is not None and d < full:
                assert worn[n] < full, f"{n} came back worn, not full"
    finally:
        e.close()


def test_consult_on_arrive():
    """CONSULT_ON_ARRIVE x y <side> (2026-12-30, the user's): the player far enough
    past the point on that side, within the side's cone, fires an [ARRIVE] line and
    an "arrived" event once -- at arming when it already holds, else on the tic it
    comes to, a GOTO walk's included -- then disarms; a LOAD clears it, and a side
    not one of the 8 compass words is ignored."""
    import math
    sides = ["EAST", "NORTHEAST", "NORTH", "NORTHWEST", "WEST", "SOUTHWEST", "SOUTH", "SOUTHEAST"]
    e = Engine(EngineConfig(extra_args=["--eval"]))
    try:
        e.start()
        d, _ = e.command("PRESS")
        k = round(d["angle"] / 45) % 8
        u = (math.cos(math.radians(45 * k)), math.sin(math.radians(45 * k)))
        a = math.radians(d["angle"])
        here, ahead = (d["x"], d["y"]), (round(d["x"] + 48 * math.cos(a)), round(d["y"] + 48 * math.sin(a)))

        def point(back):                 # a point `back` units behind the player along the side
            d, _ = e.command("PRESS")
            return round(d["x"] - back * u[0]), round(d["y"] - back * u[1])

        def arrived(ev):
            return [v for v in ev if v.get("event") == "arrived"]

        _, ev = e.command(f"CONSULT_ON_ARRIVE {' '.join(map(str, point(400)))} {sides[k]}")
        assert arrived(ev) and arrived(ev)[0]["side"] == sides[k], "already there: it fires at arming"
        _, ev = e.command(f"GOTO {ahead[0]} {ahead[1]} {here[0]} {here[1]}")
        assert not arrived(ev), "fired once, then disarmed"
        far = point(400)
        _, ev = e.command(f"CONSULT_ON_ARRIVE {far[0]} {far[1]} {sides[(k + 4) % 8]}")
        assert not arrived(ev), "the other side: not there"
        near = point(80)                 # a GOTO stops within about 12 of its point: 48 ahead walks 36 or more
        _, ev = e.command(f"CONSULT_ON_ARRIVE {near[0]} {near[1]} {sides[k]}")
        assert not arrived(ev), "not far enough past the point"
        _, ev = e.command(f"GOTO {ahead[0]} {ahead[1]}")
        hit = arrived(ev)
        assert hit and hit[0]["at"] == list(near), "the walk comes to it"
        e.command(f"GOTO {here[0]} {here[1]}")
        for _ in range(140):
            e.command("PRESS")
        e.command(f"CONSULT_ON_ARRIVE {' '.join(map(str, point(80)))} {sides[k]}")
        start = e.log_path.stat().st_size
        e.command("SAVE 3")
        for _ in range(5):
            e.command("PRESS")
        assert "[SAVE] Doom savegame written to slot 3" in e.log_path.read_bytes()[start:].decode(errors="replace")
        e.command("LOAD 3")
        for _ in range(5):
            e.command("PRESS")
        d, _ = e.command("PRESS")
        _, ev = e.command(f"GOTO {round(d['x'] + 48 * math.cos(a))} {round(d['y'] + 48 * math.sin(a))}")
        assert not arrived(ev), "a LOAD cleared it"
        start = e.log_path.stat().st_size
        e.command(f"CONSULT_ON_ARRIVE 0 0 UP")
        e.command("PRESS")
        assert "[ARRIVE] ignored" in e.log_path.read_bytes()[start:].decode(errors="replace")
    finally:
        e.close()


@pytest.mark.game
def test_consult_on_switch_seen():
    """CONSULT_ON_SWITCH_SEEN (2026-12-30, the user's): armed, the next switch face
    seen -- any switch -- fires one "switch_seen" event with the player's stand,
    then disarms; OFF clears it, and so does a LOAD. E1M3: a map with several
    switches, for one new switch face after another (SPOT SWITCH faces one: its
    `line`, new since the last load)."""
    e = Engine(EngineConfig(warp="1 3", extra_args=["--eval"]))
    seed, faced = 0, set()

    def run(n=6):
        evs = []
        for _ in range(n):
            evs += e.command("PRESS")[1]
        return [v for v in evs if v.get("event") == "switch_seen"]

    def next_sighting():                 # a SPOT SWITCH facing a switch not faced since the load: its seen events
        nonlocal seed
        for _ in range(200):
            seed += 1
            d, ev = e.command(f"SPOT SWITCH {seed} 64 192 0")
            spot = [v for v in ev if v.get("event") == "spot" and v.get("ok")]
            seen = [v for v in ev if v.get("event") == "switch_seen"] + run()
            if spot and spot[0]["line"] not in faced:
                faced.add(spot[0]["line"])
                return d, seen
            assert not seen, "a switch faced before: no new sighting"
        raise AssertionError("no new switch in sight")
    try:
        e.start()
        e.command("CONSULT_ON_SWITCH_SEEN")
        d, seen = next_sighting()
        assert len(seen) == 1 and (seen[0]["x"], seen[0]["y"]) == (d["x"], d["y"]), "the stand that saw it"
        _, seen = next_sighting()
        assert not seen, "fired once, then disarmed"
        e.command("CONSULT_ON_SWITCH_SEEN")
        e.command("CONSULT_ON_SWITCH_SEEN OFF")
        _, seen = next_sighting()
        assert not seen, "OFF cleared it"
        e.command("CONSULT_ON_SWITCH_SEEN")
        e.command("SAVE 3")
        run(5)
        e.command("LOAD 3")
        run(5)
        faced.clear()                    # a load: every face new again
        _, seen = next_sighting()
        assert not seen, "a LOAD cleared it"
    finally:
        e.close()


@pytest.mark.game
def test_key_seen():
    """The key_seen call (2026-12-30, the user's): always on, no command. A key's
    first sighting since the level loaded sends one "key_seen" event with the
    player's stand; the same key in view again sends none until a LOAD forgets the
    sightings. No [KEY] line in the log."""
    e = Engine(EngineConfig(extra_args=["--eval"]))

    def seen_after(cmd):
        d, ev = e.command(cmd)
        for _ in range(6):
            ev += e.command("PRESS")[1]
        return d, [v for v in ev if v.get("event") == "key_seen"]

    try:
        e.start()
        start = e.log_path.stat().st_size
        d, seen = seen_after("SPOT KEY 1 64 192 0")
        assert len(seen) == 1 and (seen[0]["x"], seen[0]["y"]) == (d["x"], d["y"]), "the stand that saw it"
        _, seen = seen_after("SPOT KEY 2 64 192 0")
        assert not seen, "the same key: one call"
        e.command("SAVE 3")
        seen_after("PRESS")
        _, seen = seen_after("LOAD 3")   # saved facing the key: in view again once loaded
        assert len(seen) == 1, "a LOAD forgets the sightings"
        assert "[KEY]" not in e.log_path.read_bytes()[start:].decode(errors="replace")
    finally:
        e.close()


@pytest.mark.game
def test_goto_interrupted_by_sighting():
    """A sighting that calls the VLM ends a GOTO walk (2026-12-30, the user's): a key
    not seen since the load coming into view as the walk turns the player toward it
    stops the walk where it was seen, with [GOTO] interrupted by a key in sight."""
    import math
    e = Engine(EngineConfig(extra_args=["--eval"]))
    try:
        e.start()
        d, _ = e.command("SPOT KEY 1 128 192 0")
        a, x, y = d["angle"], d["x"], d["y"]
        for _ in range(200):             # back to the key
            if abs(((a + 180) - d["angle"] + 540) % 360 - 180) < 8:
                break
            d, _ = e.command("PRESS L")
        e.command("SAVE 3")
        for _ in range(5):
            e.command("PRESS")
        e.command("LOAD 3")              # the sighting forgotten, the key out of view
        for _ in range(5):
            e.command("PRESS")
        start = e.log_path.stat().st_size
        tx, ty = round(x + 120 * math.cos(math.radians(a))), round(y + 120 * math.sin(math.radians(a)))
        d, ev = e.command(f"GOTO {tx} {ty}")
        for _ in range(10):
            ev += e.command("PRESS")[1]
        seen = [v for v in ev if v.get("event") == "key_seen"]
        log = e.log_path.read_bytes()[start:].decode(errors="replace")
        assert len(seen) == 1 and "[GOTO] interrupted by a key in sight" in log
        assert "[GOTO] arrived" not in log and math.hypot(d["x"] - tx, d["y"] - ty) > 32, "stopped short of its point"
    finally:
        e.close()


def test_save_refused_when_unsafe():
    """SAVE runs the autosave's safety checks (2026-12-27, the user's): a death
    would reload into the same trouble. On a damaging floor, [SAVE] refused
    with the reason and no savegame; off it, once the floor's last hit is past
    the checks' window, the same SAVE writes. Real game."""
    import time as _time
    e = Engine(EngineConfig(extra_args=["-rlposlog", "--eval"]))
    try:
        e.start()
        _, ev = e.command("SPOT HURT 7 0 0 0")
        sp = [v for v in ev if v.get("event") == "spot"][0]
        assert sp["ok"]
        ux, uy = sp["tx"] - sp["x"], sp["ty"] - sp["y"]
        _setup_goto(e, sp['tx'] + ux * 48, sp['ty'] + uy * 48)
        # e.command("PRESS")   (until 2026-12-27: the walk was the GOTO's one decision)
        for _ in range(64):
            e.command("PRESS")

        def save_line():
            start = e.log_path.stat().st_size
            e.command("SAVE 3")
            for _ in range(50):
                text = e.log_path.read_bytes()[start:].decode(errors="replace")
                lines = [l for l in text.splitlines() if l.startswith("[SAVE]")]
                if lines:
                    return lines[0]
                _time.sleep(0.1)
            return None

        line = save_line()
        assert line is not None and line.startswith("[SAVE] refused: "), line
        assert not (e.savedir / "doomsav3.dsg").exists()
        e.command(f"GOTO {sp['x'] - ux * 32} {sp['y'] - uy * 32}")
        refused = 0
        for _ in range(20):
            line = save_line()
            if line is None or not line.startswith("[SAVE] refused"):
                break
            refused += 1
            for _ in range(35):
                e.command("PRESS")
        assert line is not None and "written to slot 3" in line, line
        assert (e.savedir / "doomsav3.dsg").exists()
    finally:
        e.close()


def test_goto_interrupt():
    """A killable monster's landed hit ends a GOTO (2026-12-26, the user's): no
    walking past enemies. [GOTO] interrupted by <MONSTER> names it, and the
    policy's decisions come back. Real game: the AMBUSH drill's attacker
    behind the player while it walks back and forth."""
    import math
    e = Engine(EngineConfig(warp="1 1", extra_args=["--eval"]))
    try:
        d0 = e.start()
        e.command("DRILL ON AIM 100 AMBUSH 1 1 1 1")
        x0, y0, a = d0["x"], d0["y"], math.radians(d0["angle"])
        p = (round(x0 + 48 * math.cos(a)), round(y0 + 48 * math.sin(a)))
        start = e.log_path.stat().st_size
        e.command("GOTO " + " ".join(f"{x} {y}" for x, y in [p, (x0, y0)] * 32))
        lines = _goto_log(e, start)
        hit = [l for l in lines if l.startswith("[GOTO] interrupted by ")]
        assert hit and not any(l.startswith("[GOTO] arrived") for l in lines), lines
        d, _ = e.command("PRESS")
        assert d["tics"] == 1, "the policy's decisions are back"
    finally:
        e.close()
