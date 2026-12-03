#!/usr/bin/env python3
"""Driving a game with the trained policy (2026-12-02): shared by rollout.py
(training and eval rollouts) and eval.py (watching it play).

- pick_keys / pick_actions / act: one decision for a batch of observations,
  the policy's keys sampled at a temperature. rollout.py's batched rollouts
  and the live drive below act through the same code.
- load_policy / default_checkpoint: the policy from a checkpoint, at the
  observation size it was trained on.
- Observer: the live game's frame (and depth) -> the 4-frame stack the
  policy was trained on (env.obs, as DiabloDoomEnv builds it).
- drive: one live game driven by the policy, decision by decision: a gun at
  the start (optional), engine routes as waypoints, death handling.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np
import torch

from model import (KEYS, Policy, checkpoint_obs_depth, checkpoint_obs_size, get_privileged_info,
                   key_logp, keys_to_actions, load_policy_weights, load_weights)
from env import ACTIONS, Engine, EngineError  # noqa: E402  (model.py put env on sys.path)
from env.env import EXPLORE, EnvConfig  # noqa: E402
from env.obs import FrameStack, Preprocessor  # noqa: E402

HERE = Path(__file__).resolve().parent
MAX_DROPPED = 20      # policy steps in combat before giving up (EnvConfig.max_combat_steps)


# ---------------------------------------------------------------------------
# Acting
# ---------------------------------------------------------------------------

def pick_keys(logits: torch.Tensor, temperature: float = 1.0) -> torch.Tensor:
    """Keys (env.KEYS, 0/1) sampled at a temperature, each on with p^(1/T)
    / (p^(1/T) + (1-p)^(1/T)) (2026-11-28, the per-key head: the keys are
    independent, so no chain rule): at 1 the policy as trained, toward 0
    each key on when p > 1/2; 0 (or less) is that limit."""
    if temperature <= 0:
        return (logits > 0).float()
    return torch.bernoulli(torch.sigmoid(logits.float() / temperature))


def pick_actions(logits: torch.Tensor, temperature: float = 1.0) -> torch.Tensor:
    """ACTIONS indices from keys picked at a temperature (pick_keys). Before
    2026-11-28 (one softmax over ACTIONS) it sampled key by key with the
    chain rule: move / USE / CONSULT (removed 2026-11-30), forward, strafe given it, turn, fire."""
    return keys_to_actions(pick_keys(logits, temperature))


def act(policy: Policy, obs, priv, device: torch.device,
        temperature: float = 1.0) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    """One decision for a batch: (keys [N, N_KEYS] 0/1, their log-prob [N],
    ACTIONS indices [N]), on the device. priv only feeds the value head,
    which acting doesn't use."""
    with torch.no_grad():
        logits, _ = policy(torch.as_tensor(obs, device=device), torch.as_tensor(priv, device=device))
        keys = pick_keys(logits, temperature)
        return keys, key_logp(logits, keys), keys_to_actions(keys)


# ---------------------------------------------------------------------------
# The policy
# ---------------------------------------------------------------------------

def default_checkpoint() -> Path | None:
    """The newest run checkpoint (runs/*/doom-runner.pt)."""
    found = sorted(HERE.glob("runs/*/doom-runner.pt"), key=lambda p: p.stat().st_mtime)
    return found[-1] if found else None


def load_policy(path: Path, device: torch.device) -> Policy:
    """The checkpoint's policy, at the observation size it was trained on
    (policy.obs_size)."""
    weights = load_weights(str(path))
    n = weights["policy_head.weight"].shape[0]
    if n != len(KEYS):
        why = (" (one softmax over the actions: from before the per-key head, 2026-11-28)" if n > 20
               else " (CONSULT was a 9th key until 2026-11-30)" if n == 9 else "")
        raise SystemExit(f"{path}: the policy has {n} outputs{why}; this game's policy has one a key, "
                         f"{len(KEYS)} ({', '.join(KEYS)})")
    ckpt = torch.load(str(path), map_location="cpu", weights_only=False)
    policy = Policy(obs_size=checkpoint_obs_size(ckpt), depth=checkpoint_obs_depth(ckpt)).to(device)
    load_policy_weights(policy, weights)
    policy.eval()
    return policy


class Observer:
    """A live game's frames as the policy's 4-frame stack (reset after a
    jump: a start, a respawn, a LOAD)."""

    def __init__(self, engine: Engine, policy: Policy):
        w, h = policy.obs_size
        self.engine, self.depth = engine, policy.obs_depth
        self.pre = Preprocessor(engine.width, engine.height, w, h, depth=policy.obs_depth)
        self.stack = FrameStack(4, h, w)

    def _screen(self) -> np.ndarray:
        pix, pal, _ = self.engine.frame()
        return self.pre(pix, pal, self.engine.depth() if self.depth else None)

    def reset(self) -> np.ndarray:
        return self.stack.reset(self._screen())

    def push(self) -> np.ndarray:
        return self.stack.push(self._screen())


# ---------------------------------------------------------------------------
# Driving
# ---------------------------------------------------------------------------

@dataclass
class DriveConfig:
    temperature: float = 1.0
    max_decisions: int = 0            # 0: no limit
    lockstep: bool = True             # -rlenv: pace to 35 tics a second (the game waits for each decision)
    delay: float = 0.0                # seconds before each action, for watching
    on_death: str = "respawn"         # respawn (RESPAWN, a new gun with give_gun) | stop
    give_gun: bool = False            # GIVEGUN at the start and each respawn, as training's rollouts
    gun_kit: bool = True
    gun_seed: int = 0
    waypoints: bool = False
    waypoint_mode: str = "corner"     # corner: engine routes (WAYPOINTS ROUTE); random: WAYPOINT RANDOM
    seed: int = 0                     # WAYPOINT RANDOM's points
    verbose: bool = False             # a line a decision


@dataclass
class DriveResult:
    why: str = "max decisions"
    n: int = 0
    deaths: int = 0
    tics: int = 0
    dist: float = 0.0
    first: dict = field(default_factory=dict)
    last: dict = field(default_factory=dict)
    counts: np.ndarray = field(default_factory=lambda: np.zeros(len(ACTIONS), dtype=np.int64))
    wp_stats: list = field(default_factory=lambda: [0, 0])      # [set, reached]
    practice: dict = field(default_factory=lambda: dict(seen=0, spawned=0, picked=0, uniques=0))


def _latest(engine: Engine, d: dict, events: list[dict]) -> tuple[dict, list[dict]]:
    """A decision can also arrive unprompted (combat, death, level end); the
    newest one is the screen to act on."""
    for ev in engine.poll():
        events.append(ev)
        if ev.get("event") == "decision":
            d = ev
    return d, events


def drive(engine: Engine, d: dict, policy: Policy, device: torch.device, cfg: DriveConfig,
          log: Callable[[str], None] = print) -> DriveResult:
    """Drive a started game (d: its first decision) until the exit, a death
    (on_death stop), combat (turn-based only) or max_decisions."""
    res = DriveResult(first=d, last=d)
    obs_maker = Observer(engine, policy)
    obs = obs_maker.reset()
    dropped = 0
    start_sectors = d.get("sectors", 0)
    seeing = False
    # Waypoints, on the training env's schedule (EnvConfig): corner (2026-11-29,
    # the default) a route (WAYPOINTS ROUTE), run by the engine (RL_RouteTick: the
    # next point on reaching one, back on course after a fall, done once its room
    # is visited), a new one when none is active; random, WAYPOINT RANDOM.
    wcfg, wp_rng, wp_tic = EnvConfig(), np.random.default_rng(cfg.seed), -10 ** 9
    route = cfg.waypoint_mode == "corner"
    wp_cur = None                     # the waypoint counted as set and not yet reached
    give_gun = cfg.give_gun
    t_start = time.monotonic()
    try:
        while not cfg.max_decisions or res.n < cfg.max_decisions:
            if d.get("dead"):
                res.deaths += 1
                if cfg.on_death == "stop":
                    res.why = "the player died"
                    break
                # Respawn and play on (2026-11-18), with a new gun.
                log(f"[drive] the player died ({res.deaths}); respawning")
                engine.send("RESPAWN")
                d, _ = _latest(engine, *engine.wait_decision())
                obs = obs_maker.reset()
                give_gun = cfg.give_gun
                continue
            keys, _, a_t = act(policy, obs[None], np.array([get_privileged_info({"state": d})], dtype=np.float32),
                               device, cfg.temperature)
            a = int(a_t[0])
            if d.get("mode") != EXPLORE:
                # Combat (turn-based only): in training every action is dropped here.
                dropped += 1
                if dropped >= MAX_DROPPED:
                    res.why = "combat started"
                    break
                continue
            dropped = 0
            if cfg.delay:
                time.sleep(cfg.delay)
            line, wp_asked = ACTIONS[a], False
            if give_gun:
                # A random gun, as every training rollout starts with (GIVEGUN;
                # a new one each respawn).
                kit = " KIT" if cfg.gun_kit else ""
                line = f"GIVEGUN {(cfg.gun_seed + res.deaths) % 2 ** 28 * 7 + 3}{kit};{line}"
                give_gun = False
            if route and cfg.waypoints and d.get("route") is None and d.get("waypoint") is None and res.tics >= wp_tic:
                line = f"WAYPOINTS ROUTE {int(wcfg.waypoint_corner_max)};{line}"
                wp_tic = res.tics + wcfg.waypoint_gap             # none built: try again in a second
            elif not route and cfg.waypoints and (d.get("waypoint") is None or wcfg.waypoint_every > 0) \
                    and res.tics - wp_tic >= (wcfg.waypoint_gap if d.get("waypoint") is None else wcfg.waypoint_every):
                line = f"WAYPOINT RANDOM {int(wp_rng.integers(0, 2 ** 31))} {int(wcfg.waypoint_min)};{line}"
                wp_tic, wp_asked = res.tics, True
            engine.send(line)
            res.counts[a] += 1
            prev = d
            d, events = _latest(engine, *engine.wait_decision())
            obs = obs_maker.push()
            res.n += 1
            step_tics = max(int(d.get("tics") or 0), 0)
            res.tics += step_tics
            if cfg.lockstep:      # -rlenv runs as fast as it can: hold it to game speed
                time.sleep(max(0.0, res.tics / 35.0 - (time.monotonic() - t_start)))
            # Reached: only the waypoint counted as set (wp_cur), once.
            if wp_cur is not None and any(ev.get("event") == "waypoint_reached" for ev in events):
                res.wp_stats[1] += 1
                wp_tic, wp_cur = res.tics, None
            # Set: RANDOM's point, or each new point a route draws (the next, a switch back on course).
            cur = tuple(d["waypoint"]) if d.get("waypoint") is not None else None
            if cur is not None and cur != wp_cur and (route or wp_asked):
                res.wp_stats[0] += 1
                wp_cur = cur
            elif cur is None:
                wp_cur = None
            for ev in events:
                if ev.get("event") == "item":
                    res.practice["spawned"] += 1
                elif ev.get("event") == "pickup" and ev.get("practice"):
                    res.practice["picked"] += 1
                if ev.get("event") == "pickup" and ev.get("tier") == 4:
                    res.practice["uniques"] += 1
            vis = bool(d.get("monstervis"))
            if vis and not seeing:
                res.practice["seen"] += 1
            seeing = vis
            if None not in (prev.get("x"), prev.get("y"), d.get("x"), d.get("y")):
                moved = float(np.hypot(d["x"] - prev["x"], d["y"] - prev["y"]))
                if moved <= 64 * max(step_tics, 1):     # a jump is a teleport, not movement
                    res.dist += moved
            if cfg.verbose:
                log(f"[watch {res.n:4d}] {ACTIONS[a]:<8s} -> {d.get('mode', '?'):<8s} at ({d.get('x')},{d.get('y')}) "
                    f"sectors {d.get('sectors', 0) - start_sectors:+d} tics {d.get('tics')}")
            if any(ev.get("event") == "exit" for ev in events):
                res.why = "reached the exit"
                break
    except KeyboardInterrupt:
        res.why = "interrupted"
    except EngineError as e:
        log(f"[drive] game error: {e}")
        res.why = "game error"
    res.last = d
    return res

