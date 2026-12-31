#!/usr/bin/env python3
"""Driving a game with the trained policy (2026-12-02): shared by rollout.py
(training and eval rollouts), eval.py (watching it play) and the farm
(agent/doom_loop.sh).

- pick_actions / act: one decision for a batch of observations,
  the policy's actions sampled at a temperature. rollout.py's batched rollouts
  and the live drive below act through the same code.
- load_policy / default_checkpoint: the policy from a checkpoint, at the
  observation size it was trained on.
- OnnxPolicy (2026-12-03): the policy from its .onnx (export_onnx.py), run by
  onnxruntime with numpy (pick_actions_np): no torch, so the
  Muse VM installs only the `drive` extra. --hub-repo downloads it.
- Observer: the live game's frame (and depth) -> the 4-frame stack the
  policy was trained on (env.obs, as DiabloDoomEnv builds it).
- drive: one live game driven by the policy, decision by decision: a gun at
  the start (optional), death handling, an inbox
  of outside commands (SAVE, LOAD, REPLAY, SCREENSHOT, QUIT, ...) put in front
  of the policy's next action. It never sends a SAVE on its own (2026-12-03: periodic
  saves and a save at the stop before): saving is the VLM's decision, an inbox SAVE,
  and the game's own autosaves (--autosave, 2026-12-07). Waypoints come only from
  outside -- the VLM's, through the inbox -- or a caller's before_action hook:
  automatic ones (the engine's routes, from its whole map) are training's
  alone, training/autowaypoint.py (2026-12-03; drive's own before).
- Consult (2026-12-02): asking the VLM. When a trigger fires (never by
  default; --consult-stuck the struggle meter, --consult-every a timer, --consult-loot
  a pickup of that tier or better, 2026-12-03; --consult-full a pickup failing on a full
  backpack, 2026-12-11; every spawn, the run's start and each
  respawn or LOAD after a death, 2026-12-04), the screen and the automap (MAPSHOT) are
  saved and a numbered request written into --consult-dir, and the driver
  freezes -- the game waits -- until the VLM's answer comes into the inbox (headed
  ANSWER <id> since 2026-12-09: a batch for a request not open is dropped; RESUME
  ends it). An answer resumes the game first (2026-12-28): the automap up for
  --consult-map game seconds (2 by default, 2026-12-20; not over an open inventory),
  the player standing still, then its commands in order, looks too. One that
  SURVEYs or INSPECTs is followed at its RESUME by another request with what the
  look showed (2026-12-03); otherwise the policy drives on. doom_loop.sh --subagent drive_loop hands requests to the VLM and
  its commands back.

As a script it is the farm's driver: it launches the game under -rlenv (or
-rldrive with --no-lockstep) and drives it until QUIT arrives in the inbox,
SIGTERM, the level's exit (fired through the intermission first, so the next
level's start autosaves, 2026-12-09), or --max-decisions. Saves are kept in --savedir
across runs: the game's -savedir itself (2026-12-23; the farm's is the game's own
per-IWAD folder), the newer of SAVE_SLOT and AUTO_SLOT (the game's autosave) loaded
at launch. The game's own autosaves (loot pickups,
level starts, ...) run under -rlenv too with --autosave (-rlautosave, the
default since 2026-12-07); training's and eval's games never pass it.
Under -rlenv the game's SAVE 0 (the autosave pair) writes nothing, so an
inbox SAVE or SAVE 0 goes to SAVE_SLOT, a plain Doom savegame (the Diablo
inventory included).

Usage (from agent/rl):
    .venv/bin/python drive.py --iwad ../../wad/FreedoomPhase1/FREEDOOM1.WAD --checkpoint runs/stage1/doom-runner.pt \\
        --savedir ~/doomfarm/save --inbox /tmp/doom_cmd.txt --capture-dir /tmp/doomshots
    .venv/bin/python drive.py --iwad ... --hub-repo user/name     # the repo's doom-runner.onnx, no torch needed
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import struct
import sys
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np

from envmake import CKPT_NAME, ONNX_NAME, avatar_args  # torch-free (envmake.py also puts env on sys.path)
from env import ACTIONS, N_ACTIONS, Engine, EngineConfig, EngineError, action_name, command  # noqa: E402
from env.env import EXPLORE  # noqa: E402
from env.obs import MAP_WP_INDEX, MAP_WP_SIZE, FrameStack, Preprocessor, stack_offsets  # noqa: E402

# torch only for a .pt checkpoint (2026-12-03): a .onnx policy drives without it.
try:
    import torch
    from model import (ACT_BF16, Policy, checkpoint_impala, checkpoint_feat_norm, checkpoint_map_fine, checkpoint_map_norm, checkpoint_obs_depth, checkpoint_obs_gray, checkpoint_obs_map, checkpoint_obs_offsets,
                       checkpoint_obs_size,
                       get_privileged_info, action_logp, load_policy_weights, load_weights, pack_actions)
except ModuleNotFoundError as e:
    if e.name != "torch":
        raise
    torch = None

HERE = Path(__file__).resolve().parent
MAX_DROPPED = 20      # policy steps in combat before giving up (EnvConfig.max_combat_steps)
EXIT_REACHED = 3      # the script's exit code when the policy reached the level's exit (doom_loop.sh ends its run)
GAME_QUIT = 4         # ... when the game was quit (the player closed it; doom_loop.sh ends its run, no relaunch)
GAME_ERROR = 5        # ... when the game crashed or stopped answering (the only stop doom_loop.sh relaunches)
# LOOKS = ("SURVEY", "INSPECT", "INVENTORY")   (run in place while frozen, the rest held, until 2026-12-28)
WAIT_TICS = 70        # the game's WAIT beat (CMD_WAIT_TICS, t_turn.c)
SAVE_SLOT = 3         # the driver's save slot: a plain Doom savegame (SAVE 0 writes nothing under -rlenv)
# AUTO_SLOT = 0       (auto slot 1, until 2026-12-07)
AUTO_SLOT = 2         # the game's autosave pair: doomsav2.dsg + progress_auto3.dat, LOAD 2 (-rlautosave)
SYNC_EVERY = 35       # decisions between copies of the game's autosaves out to --savedir (-rlautosave)


def waypoint_to(line: str) -> str:
    """The VLM's WAYPOINT x y as WAYPOINT TO x y (2026-12-08): the engine routes
    it by the walking path, each leg a straight walk as in training, clamped to
    the nearest reachable spot. Anything else as it is."""
    parts = line.split()
    if len(parts) == 3 and parts[0] == "WAYPOINT" and all(p.lstrip("-").isdigit() for p in parts[1:]):
        return f"WAYPOINT TO {parts[1]} {parts[2]}"
    return line


def save_slot(savedir: Path) -> int | None:
    """The slot to load from a save folder: the newer of SAVE_SLOT and
    AUTO_SLOT (the game's autosave pair, -rlautosave), else None."""
    # for n in (SAVE_SLOT, 0):   (SAVE_SLOT first, before -rlautosave, 2026-12-07)
    #     if (savedir / f"doomsav{n}.dsg").exists():
    #         return n
    have = [n for n in (SAVE_SLOT, AUTO_SLOT) if (savedir / f"doomsav{n}.dsg").exists()]
    return max(have, key=lambda n: (savedir / f"doomsav{n}.dsg").stat().st_mtime) if have else None


def slot_line(line: str, savedir: Path) -> str | None:
    """The VLM's SAVE (SAVE 0) and bare LOAD (2026-12-31) on the driver's slots:
    SAVE into SAVE_SLOT, LOAD the newest save (save_slot); None for a LOAD with
    no save. Any other line as it is."""
    if line in ("SAVE", "SAVE 0"):
        return f"SAVE {SAVE_SLOT}"
    if line == "LOAD":
        slot = save_slot(savedir)
        return None if slot is None else f"LOAD {slot}"
    return line


# ---------------------------------------------------------------------------
# Acting
# ---------------------------------------------------------------------------

def pick_actions(logits: torch.Tensor, temperature: float = 1.0) -> torch.Tensor:
    """Actions (env.ACTIONS, 0/1) sampled at a temperature, each on with p^(1/T)
    / (p^(1/T) + (1-p)^(1/T)) (2026-11-28, the per-action head: they are
    independent, so no chain rule): at 1 the policy as trained, toward 0
    each on when p > 1/2; 0 (or less) is that limit. (pick_keys until
    2026-12-28; pick_actions then folded them into the old table's index.)"""
    if temperature <= 0:
        return (logits > 0).float()
    return torch.bernoulli(torch.sigmoid(logits.float() / temperature))


def act(policy: Policy, obs, priv, h: torch.Tensor, device: torch.device,
        temperature: float = 1.0, logits_out: list | None = None) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    """One decision for a batch: (the decisions [N], bit i ACTIONS[i] (env.action),
    their log-prob [N], the GRU's next state [N, CORE]), on the device, from
    its state h (2026-12-13). priv only feeds the value head, which acting doesn't use.
    logits_out (2026-12-17, the fire log): the actions' logits appended to it.
    (Until 2026-12-28 also the keys, and the decision as an index of the old table.)"""
    with torch.no_grad():
        # logits, _, h = policy(torch.as_tensor(obs, device=device), torch.as_tensor(priv, device=device),
        #                       h.to(device))   (fp32, before 2026-12-15)
        logits, _, h = policy(torch.as_tensor(obs, device=device), torch.as_tensor(priv, device=device),
                              h.to(device), bf16=ACT_BF16 and device.type == "cuda")
        acts = pick_actions(logits, temperature)
        if logits_out is not None:
            logits_out.append(logits)
        return pack_actions(acts), action_logp(logits, acts), h


_A = {a: i for i, a in enumerate(ACTIONS)}
_BITS = 1 << np.arange(N_ACTIONS, dtype=np.int64)
# The .onnx files exported before 2026-12-28 name the same outputs as keys, in this order.
_OLD_KEYS = ["W", "S", "A", "D", "L", "R", "CTRL", "USE"]


def pick_actions_np(logits: np.ndarray, temperature: float, rng: np.random.Generator) -> np.ndarray:
    """pick_actions in numpy (2026-12-03, the .onnx policy's), packed: the decisions [N]."""
    if temperature <= 0:
        on = logits > 0
    else:
        p = 1.0 / (1.0 + np.exp(-logits.astype(np.float64) / temperature))
        on = rng.random(p.shape) < p
    return (on.astype(np.int64) * _BITS).sum(-1)


# ---------------------------------------------------------------------------
# The policy
# ---------------------------------------------------------------------------

def default_checkpoint() -> Path | None:
    """The newest run checkpoint (runs/*/doom-runner.pt; without torch, 2026-12-03, runs/*/doom-runner.onnx)."""
    name = CKPT_NAME if torch is not None else ONNX_NAME
    found = sorted(HERE.glob(f"runs/*/{name}"), key=lambda p: p.stat().st_mtime)
    return found[-1] if found else None


class OnnxPolicy:
    """The policy from its .onnx (2026-12-03, export_onnx.py): the keys' logits
    on the CPU through onnxruntime; obs_size / obs_depth / obs_map from the
    file's metadata, for Observer, as a Policy has them."""

    def __init__(self, path: Path):
        try:
            import onnxruntime as ort
        except ModuleNotFoundError:
            raise SystemExit(f"{path}: a .onnx policy needs onnxruntime (install the drive extra: "
                             f"uv pip install --python .venv/bin/python -e '.[drive]')")
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        self.sess = ort.InferenceSession(str(path), opts, providers=["CPUExecutionProvider"])
        meta = self.sess.get_modelmeta().custom_metadata_map
        names = json.loads(meta["actions"]) if "actions" in meta else json.loads(meta.get("keys", "[]"))
        if names not in (list(ACTIONS), _OLD_KEYS):
            raise SystemExit(f"{path}: the policy's actions {names} aren't this game's ({', '.join(ACTIONS)})")
        self.obs_size = tuple(json.loads(meta["obs_size"]))
        self.obs_depth, self.obs_map = meta["obs_depth"] == "1", meta["obs_map"] == "1"
        self.obs_frames = int(meta.get("frames", 4))     # the stack (2026-12-04; 4 in older files)
        self.obs_offsets = (tuple(json.loads(meta["offsets"])) if "offsets" in meta   # 2026-12-06
                            else stack_offsets(self.obs_frames))
        self.obs_gray = (tuple(json.loads(meta["gray"])) if "gray" in meta   # 2026-12-11; every frame's before
                         else self.obs_offsets)
        self.iteration = int(meta["iteration"]) if "iteration" in meta else None
        if "core" not in meta:
            raise SystemExit(f"{path}: from before the IMPALA CNN and GRU (2026-12-13): export it again from a new run")
        self.core = int(meta["core"])

    def initial_state(self, n: int, device=None) -> np.ndarray:
        """The GRU's state at a start (2026-12-13), as Policy.initial_state."""
        return np.zeros((n, self.core), dtype=np.float32)

    def logits(self, obs: np.ndarray, h: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """The actions' logits and the GRU's next state."""
        logits, h = self.sess.run(["logits", "h_out"], {"obs": np.ascontiguousarray(obs, dtype=np.uint8),
                                                         "h": np.ascontiguousarray(h, dtype=np.float32)})
        return logits, h


def decide(policy, obs: np.ndarray, d: dict, device, temperature: float, rng: np.random.Generator,
           memory: "Observer") -> int:
    """One live decision (bit i ACTIONS[i]), from a Policy (act) or an OnnxPolicy
    (numpy); memory.h is the GRU's state (2026-12-13), carried to the next;
    memory.p_fire the fire key's probability at this temperature (2026-12-17, the fire log)."""
    if memory.h is None:
        memory.h = policy.initial_state(1, device)
    if isinstance(policy, OnnxPolicy):
        logits, memory.h = policy.logits(obs[None], memory.h)
        memory.p_fire = fire_prob(float(logits[0, _A["FIRE"]]), temperature)
        return int(pick_actions_np(logits, temperature, rng)[0])
    # _, _, a_t, memory.h = act(policy, obs[None], np.array([get_privileged_info({"state": d})], dtype=np.float32),
    #                           memory.h, device, temperature)   (before the fire log, 2026-12-17)
    out = []
    a_t, _, memory.h = act(policy, obs[None], np.array([get_privileged_info({"state": d})], dtype=np.float32),
                           memory.h, device, temperature, logits_out=out)
    memory.p_fire = fire_prob(float(out[0][0, _A["FIRE"]]), temperature)
    return int(a_t[0])



def fire_prob(logit: float, temperature: float) -> float:
    """FIRE's chance of being on at a temperature, as pick_actions samples it."""
    if temperature <= 0:
        return float(logit > 0)
    return float(1.0 / (1.0 + np.exp(-logit / temperature)))


def open_policy(path: Path, device):
    """A .onnx (OnnxPolicy) or a .pt checkpoint (load_policy, needs torch)."""
    if path.suffix == ".onnx":
        return OnnxPolicy(path)
    if torch is None:
        raise SystemExit(f"{path}: a .pt checkpoint needs torch; drive its .onnx instead "
                         f"(--hub-repo, or export_onnx.py where torch is)")
    return load_policy(path, device)


def load_policy(path: Path, device: torch.device) -> Policy:
    """The checkpoint's policy, at the observation size it was trained on
    (policy.obs_size)."""
    weights = load_weights(str(path))
    n = weights["policy_head.weight"].shape[0]
    if n != N_ACTIONS:
        why = (" (one softmax over the old action table: from before the per-action head, 2026-11-28)" if n > 20
               else " (CONSULT was a 9th output until 2026-11-30)" if n == 9 else "")
        raise SystemExit(f"{path}: the policy has {n} outputs{why}; this game's policy has one an action, "
                         f"{N_ACTIONS} ({', '.join(ACTIONS)})")
    ckpt = torch.load(str(path), map_location="cpu", weights_only=False)
    if not checkpoint_impala(ckpt):
        raise SystemExit(f"{path}: from before the IMPALA CNN and GRU (2026-12-13): it doesn't load")
    policy = Policy(obs_size=checkpoint_obs_size(ckpt), depth=checkpoint_obs_depth(ckpt),
                    map=checkpoint_obs_map(ckpt), offsets=checkpoint_obs_offsets(ckpt),
                    gray=checkpoint_obs_gray(ckpt), feat_norm=checkpoint_feat_norm(ckpt),
                    map_fine=checkpoint_map_fine(ckpt),
                    map_norm=checkpoint_map_norm(ckpt)).to(device)   # its own map encoder and norm (2026-12-15)
    load_policy_weights(policy, weights)
    policy.eval()
    return policy


class Observer:
    """A live game's frames as the policy's stack (reset after a
    jump: a start, a respawn, a LOAD), and the automap after it when the
    policy has the map (2026-12-03, as DiabloDoomEnv adds it). h: the
    policy's GRU state (2026-12-13, decide), forgotten at each reset as a
    training rollout starts from zeros."""

    def __init__(self, engine: Engine, policy):
        w, h = policy.obs_size
        self.engine, self.depth, self.map = engine, policy.obs_depth, policy.obs_map
        self.pre = Preprocessor(engine.width, engine.height, w, h, depth=policy.obs_depth)
        # self.map_pre = Preprocessor(engine.width, engine.height, w, h) if self.map else None   (before shm v4)
        # self.map_pre = Preprocessor(engine.map_w, engine.map_h, w, h) if self.map else None   (before the 1-pixel waypoint, 2026-12-15)
        # self.map_pre = Preprocessor(engine.map_w, engine.map_h, w, h, mark=MAP_WP_INDEX) if self.map else None   (one pixel, until 2026-12-17)
        self.map_pre = Preprocessor(engine.map_w, engine.map_h, w, h, mark=MAP_WP_INDEX, mark_size=MAP_WP_SIZE) if self.map else None
        # self.stack = FrameStack(4, h, w)   (4 always, until 2026-12-04)
        # self.stack = FrameStack(policy.obs_frames, h, w)   (the last N decisions, until 2026-12-06)
        # self.stack = FrameStack(policy.obs_frames, h, w, policy.obs_offsets)   (every frame's gray, until 2026-12-11)
        self.stack = FrameStack(policy.obs_frames, h, w, policy.obs_offsets, policy.obs_gray if policy.obs_depth else None)
        self.h = None
        self.p_fire = None                  # the last decision's fire probability (decide, 2026-12-17)

    def _screen(self) -> np.ndarray:
        pix, pal, _ = self.engine.frame()
        self._pal = pal
        return self.pre(pix, pal, self.engine.depth() if self.depth else None)

    def _with_map(self, obs: np.ndarray) -> np.ndarray:
        if not self.map:
            return obs
        m = self.engine.automap()
        if m is None:
            raise SystemExit("the policy sees the automap; this engine has none (shm before v3): rebuild it")
        return np.concatenate([obs, self.map_pre(m, self._pal)[None]])

    def reset(self) -> np.ndarray:
        self.h = None
        return self._with_map(self.stack.reset(self._screen()))

    def push(self) -> np.ndarray:
        return self._with_map(self.stack.push(self._screen()))


# ---------------------------------------------------------------------------
# The inbox
# ---------------------------------------------------------------------------

class Inbox:
    """Outside commands, one a line, appended to a plain file (the farm's
    send_cmd); taken whole by renaming it, so a line written meanwhile lands
    in a new file, never lost."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        if self.path.is_fifo():
            self.path.unlink()      # the plain game's FIFO from an earlier launch

    def take(self) -> list[str]:
        try:
            if self.path.stat().st_size == 0:
                return []
        except FileNotFoundError:
            return []
        tmp = self.path.with_name(self.path.name + f".taking.{os.getpid()}")
        try:
            os.replace(self.path, tmp)
        except FileNotFoundError:
            return []
        lines = [l.strip() for l in tmp.read_text(errors="replace").splitlines() if l.strip()]
        tmp.unlink(missing_ok=True)
        return lines


# ---------------------------------------------------------------------------
# Consulting the VLM
# ---------------------------------------------------------------------------

def write_png(path: Path, rgb: np.ndarray, scale: int = 1) -> None:
    """An RGB image [H, W, 3] as a PNG (no imaging library in the venv),
    each pixel scale x scale."""
    rgb = np.ascontiguousarray(np.repeat(np.repeat(rgb.astype(np.uint8), scale, 0), scale, 1))
    h, w, _ = rgb.shape

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + rgb[y].tobytes() for y in range(h))
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(png)
    os.replace(tmp, path)


# The automap is egocentric (2026-12-03): turned rot degrees counterclockwise
# about the player (cx, cy) so its facing points up; north up before, the rule
# then just (x0 + px * upp, y0 + (h - py) * upp).
# MAP_VIEW_RULE = ("the map is turned so the player's facing points up. Scale the mapshot to 320x200; for its "
#                  ...   (the mapshot came 1600x1200 with aspect_ratio_correct until 2026-12-09)
# North up again (2026-12-30, the user's: the VLM's maps as vanilla; the policy's stays turned):
# MAP_VIEW_RULE = ("the map is turned so the player's facing points up. The mapshot is 320x200 pixels; for its "
#                  "pixel (px, py) take u = x0 + px * upp - cx, v = y0 + (h - py) * upp - cy and r = -rot in "
#                  "radians: the map point is (cx + u cos r - v sin r, cy + u sin r + v cos r)")
# OVERVIEW_RULE = ("the overview is the mapshot's map at the same scale and turn (the player's facing up), "
#                  "on a canvas of w x h pixels grown to every wall seen; for its pixel (px, py) take "
#                  "u = x0 + px * upp - cx, v = y0 + (h - py) * upp - cy and r = -rot in radians: the map "
#                  "point is (cx + u cos r - v sin r, cy + u sin r + v cos r)")
MAP_VIEW_RULE = ("the map is north up: right is east (+x), up is north (+y). The mapshot is 320x200 pixels; "
                 "its pixel (px, py) is the map point (x0 + px * upp, y0 + (h - py) * upp)")
OVERVIEW_RULE = ("the overview is the mapshot's map at the same scale, north up, on a canvas of w x h pixels "
                 "grown to every wall seen; its pixel (px, py) is the map point (x0 + px * upp, y0 + (h - py) * upp)")


class Struggle:
    """The struggle meter: game seconds since the last record --
    a new room (the visited-room count grows; rooms are door/lift-separated
    areas, so sector boundaries inside one area are not progress), or the
    nearest the player has been to the current waypoint beaten by WP_GAIN units (or the waypoint
    reached). Blocked and going in circles both stop setting records. A new
    waypoint restarts its best distance without counting as one. Only what
    the player could know: its own position, rooms it has been in, the VLM's
    waypoint (no path or exit distances)."""

    WP_GAIN = 16.0

    def __init__(self):
        self.reset(0)

    def reset(self, tics: int, d: dict | None = None) -> None:
        """Start over (a LOAD, a respawn, a consult answered)."""
        self.room_tic = self.wp_tic = tics
        self.rooms = self._rooms(d) if d else None
        self.wp, self.wp_best = None, None

    @staticmethod
    def _rooms(d: dict) -> int:
        # Rooms visited; an engine without the field falls back to sectors.
        return d.get("rooms", d.get("sectors", 0))

    def update(self, d: dict, events: list[dict], tics: int) -> None:
        rooms = self._rooms(d)
        if self.rooms is None or rooms < self.rooms:
            self.rooms = rooms
        elif rooms > self.rooms:
            self.rooms, self.room_tic = rooms, tics
        if any(ev.get("event") == "waypoint_reached" for ev in events):
            self.wp_tic = tics
        wp = tuple(d["waypoint"]) if d.get("waypoint") is not None else None
        if wp is None or None in (d.get("x"), d.get("y")):
            self.wp, self.wp_best = wp, None
            return
        dist = float(np.hypot(wp[0] - d["x"], wp[1] - d["y"]))
        if wp != self.wp or self.wp_best is None:
            self.wp, self.wp_best = wp, dist
        elif dist < self.wp_best - self.WP_GAIN:
            self.wp_best, self.wp_tic = dist, tics

    def seconds(self, tics: int) -> float:
        return (tics - max(self.room_tic, self.wp_tic)) / 35

    def report(self, tics: int) -> dict:
        return {"seconds": round(self.seconds(tics), 1), "since_room": round((tics - self.room_tic) / 35, 1),
                "since_waypoint_gain": round((tics - self.wp_tic) / 35, 1),
                "waypoint_best": None if self.wp_best is None else round(self.wp_best)}


class Consult:
    """The VLM's requests in a folder: request-<n>.json (why, the recent frames
    recent-<n>_NN.png, the last the screen at the call, the automap map-<n>.png and its view,
    the state, the struggle meter), answered when request-<n>.answered appears. One pending
    at a time; while it is, the driver is frozen. Requests left by an earlier
    driver are marked answered (stale) at start.

    A look the VLM asks for (2026-12-03) is a consult of its own: an answer that
    SURVEYs, INSPECTs or opens the inventory (2026-12-04) is followed at its
    RESUME (once its commands have run, the game ticking, 2026-12-28) by a request with what it showed -- survey, the 36 frames
    survey-<n>_NN_AAAdeg.png in turn order; inspect, the [INSPECT] lines; gear, the [GEAR] lines of an INVENTORY opened;
    inventory, true (the last recent frame shows the backpack) -- instead of resuming
    (note_look, then ask)."""

    # REPLAYS = 2                       # replay segments a request lists (until 2026-12-25)

    # The game's rarity roll (P_RollRarityTier, p_inter.c, no magic find): each tier's share of P_Random's 256.
    TIER_ODDS = {4: 15, 3: 38 - 15, 2: 89 - 38, 1: 191 - 89, 0: 256 - 191}

    # def __init__(self, folder: str | Path, every: float = 0.0, stuck: float = 0.0, loot: int | None = None):   (before loot_rarity, 2026-12-09)
    # def __init__(self, folder: str | Path, every: float = 0.0, stuck: float = 0.0, loot: int | None = None,
    #              loot_rarity: bool = False, seed: int = 0):   (before full, 2026-12-11)
    def __init__(self, folder: str | Path, every: float = 0.0, stuck: float = 0.0, loot: int | None = None,
                 loot_rarity: bool = False, seed: int = 0, full: bool = False):
        self.dir = Path(folder)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.every = every            # game seconds between timer requests (0: never)
        self.stuck = stuck            # struggle meter seconds that ask (0: never)
        self.loot = loot              # the lowest pickup tier that asks (2 rare .. 4 unique; None: never)
        self.loot_rarity = loot_rarity    # 2026-12-09: each such pickup asks with loot_chance(tier), not always
        self.rng = np.random.default_rng([seed, 2])
        self.picked: list[int] = []   # such pickups' tiers not yet in a request
        self.full = full              # 2026-12-11: a pickup failing on a full backpack asks
        self.full_was = False         # the state's backpack_full at the last decision
        self.full_count: int | None = None   # bp_count at the last full request: none again until it drops
        self.full_due = False
        self.struggle = Struggle()
        ids = [int(p.stem.split("-")[1]) for p in self.dir.glob("request-*.json")]
        for n in ids:
            done = self.dir / f"request-{n}.answered"
            if not done.exists():
                done.write_text("stale: an earlier driver\n")
        self.n = max(ids, default=0) + 1
        self.pending: int | None = None
        self.last_tic = 0
        self.looks: dict[str, object] = {}   # what the answer's SURVEY / INSPECT / INVENTORY showed, for the next request
        # CONSULT_ON_DONE (2026-12-27, the user's): a call (why: done) once every
        # command in flight has finished -- no GOTO walking (GOTO's decision comes
        # when it ends) and no waypoint or route set (reached or dropped). Once;
        # a death drops it.
        self.on_done = False
        # Trapped (2026-12-28, the user's): an emergency call (why: trapped) as the
        # state's hurt_trapped turns on -- a damaging floor with no walk off it
        # (RL_HurtTrapped) -- outside a GOTO walk; once until it turns off.
        self.trapped_was = False
        self.trapped: dict | None = None     # where it was trapped, for the request
        self.spawned = True           # 2026-12-04: every spawn asks (the run's start, a respawn or LOAD after a death)

    @classmethod
    def loot_chance(cls, tier: int) -> float:
        """A tier's chance to ask under loot_rarity: a unique's drop odds over the
        tier's, so every tier asks about as often as uniques drop (unique always)."""
        return min(1.0, cls.TIER_ODDS[4] / cls.TIER_ODDS[tier])

    def due(self, d: dict, events: list[dict], res: "DriveResult") -> str | None:
        """Why to ask now, or None. Triggers: the struggle meter (stuck > 0),
        the timer (every > 0), a pickup of tier loot or better (one while a
        request is pending asks once it is answered), a pickup failing on a
        full backpack (full: the state's backpack_full turning on; once until
        the backpack holds fewer items than at that request), and first of all
        the state's hurt_trapped turning on outside a GOTO walk (2026-12-28: an
        emergency; once until it turns off, a death drops it). (CONSULT_ON_DONE's
        done call is done_now's, before the policy acts.)"""
        self.struggle.update(d, events, res.tics)
        self.note_death(events)
        self.note_arrived(events)
        self.note_switch_seen(events)
        self.note_key_seen(events)
        now = bool(d.get("hurt_trapped")) and not d.get("goto") and not d.get("dead")
        if now and not self.trapped_was:
            self.trapped = {"x": d.get("x"), "y": d.get("y"), "hp": d.get("hp")}
        self.trapped_was = now
        if self.full:
            now, count = bool(d.get("backpack_full")), d.get("bp_count")
            if self.full_count is not None and count is not None and count < self.full_count:
                self.full_count = None
            if now and not self.full_was and self.full_count is None:
                self.full_due = True
            self.full_was = now
        if self.loot is not None:
            # self.picked += [ev["tier"] for ev in events if ev.get("event") == "pickup" and not ev.get("practice")
            #                 and ev.get("tier") is not None and ev["tier"] >= self.loot]   (every one, until 2026-12-09)
            self.picked += [ev["tier"] for ev in events if ev.get("event") == "pickup" and not ev.get("practice")
                            and ev.get("tier") is not None and ev["tier"] >= self.loot
                            and (not self.loot_rarity or self.rng.random() < self.loot_chance(ev["tier"]))]
        if self.pending is not None:
            return None
        if self.trapped is not None:
            return "trapped"
        # if "arrived" in self.looks:
        #     return "arrived"   (before switch_seen, 2026-12-30)
        if self.called():
            return self.called()
        if self.picked:
            return "loot"
        if self.full_due:
            return "full"
        if self.stuck > 0 and self.struggle.seconds(res.tics) >= self.stuck:
            return "stuck"
        if self.every > 0 and res.tics - self.last_tic >= self.every * 35:
            return "timer"
        return None

    def note_look(self, engine: Engine, line: str, log_from: int, d: dict | None = None) -> None:
        """After an answer's SURVEY, INSPECT or INVENTORY: keep what it showed
        for the follow-up request. log_from: the game log's size before the
        command; d: the state after it."""
        word = line.split()[0]
        if word == "INVENTORY":
            if d is not None and d.get("inventory"):   # opened (closing it is no look)
                self.looks["inventory"] = True
                # The equipped set, its STR needs and the totals (2026-12-08): the game's [GEAR] dump on opening.
                self.looks["gear"] = [l for l in self._log_since(engine, log_from) if l.startswith("[GEAR]")]
        elif word == "SURVEY":
            for f in sorted((engine.workdir / "doomshots").glob("survey_*.png")):
                parts = f.stem.split("_")             # survey, date, time, NN, AAAdeg
                dest = self.dir / f"survey-{self.n}_{parts[3]}_{parts[4]}.png"
                shutil.move(str(f), dest)
                self.looks.setdefault("survey", []).append(str(dest))   # type: ignore[union-attr]
        elif word == "INSPECT":
            new = self._log_since(engine, log_from)
            self.looks.setdefault("inspect", []).extend(l for l in new if l.startswith("[INSPECT]"))   # type: ignore[union-attr]

    @staticmethod
    def _log_since(engine: Engine, log_from: int) -> list[str]:
        """The game log's lines from log_from on."""
        with open(engine.log_path, "rb") as fh:
            fh.seek(log_from)
            return fh.read().decode(errors="replace").splitlines()

    def note_line(self, line: str) -> bool:
        """An answer's line: True for CONSULT_ON_DONE (the driver's, not the
        game's), which arms the done call."""
        if line.split()[:1] == ["CONSULT_ON_DONE"]:
            self.on_done = True
            return True
        return False

    def done_now(self, d: dict) -> bool:
        """Armed, no request open and nothing in flight (no waypoint set, alive):
        the done call is due now; disarms."""
        # (2026-12-27 to 12-28 also d.get("goto"): a GOTO walk withholds decisions again)
        if not self.on_done or self.pending is not None or d.get("dead") or d.get("waypoint") is not None:
            return False
        self.on_done = False
        return True

    def note_death(self, events: list[dict]) -> None:
        """The player's death, for the next request (2026-12-26): where, and its
        cause ("damaging floor", "killed by IMP", ...) -- a load wipes the frames."""
        for ev in events:
            if ev.get("event") == "death":
                self.looks["death"] = {"x": ev["x"], "y": ev["y"], "cause": ev["cause"]}
                self.on_done = False
                self.trapped = None

    def note_arrived(self, events: list[dict]) -> None:
        """CONSULT_ON_ARRIVE's arrival (2026-12-30): the game's "arrived" event, for
        the arrived call -- the armed point and side, where the player stood."""
        for ev in events:
            if ev.get("event") == "arrived":
                self.looks["arrived"] = {"at": ev["at"], "side": ev["side"], "player": [ev["x"], ev["y"]]}

    def note_switch_seen(self, events: list[dict]) -> None:
        """CONSULT_ON_SWITCH_SEEN's sighting (2026-12-30, the user's): the game's
        "switch_seen" event, for the switch_seen call -- where the player stood."""
        for ev in events:
            if ev.get("event") == "switch_seen":
                self.looks["switch_seen"] = {"player": [ev["x"], ev["y"]]}

    def note_key_seen(self, events: list[dict]) -> None:
        """The key_seen call (2026-12-30, the user's): always on -- the game's
        "key_seen" event, a key's first sighting, where the player stood."""
        for ev in events:
            if ev.get("event") == "key_seen":
                self.looks["key_seen"] = {"player": [ev["x"], ev["y"]]}

    def called(self) -> str:
        """The game's event calls that fired (arrived and switch_seen, armed by the
        VLM; key_seen, always on), as a why."""
        # return "+".join(k for k in ("arrived", "switch_seen") if k in self.looks)   (before key_seen, 2026-12-30)
        return "+".join(k for k in ("key_seen", "arrived", "switch_seen") if k in self.looks)

    def note_route(self, events: list[dict]) -> None:
        """After a WAYPOINT TO: a point no walk reaches, for the next request
        (waypoint_moved: the asked point, the route's end instead, how far off)."""
        self.note_death(events)
        self.note_arrived(events)
        self.note_switch_seen(events)
        self.note_key_seen(events)
        for ev in events:
            if ev.get("event") == "routeto" and ev.get("clamped"):
                self.looks["waypoint_moved"] = {"asked": [ev["x"], ev["y"]], "route_end": ev["to"],
                                                "moved": ev["moved"]}

    FRAMEDUMP = "FRAMEDUMP 4 515"     # 4 frames spread over the last 515 (about 14.7 s at 35 a second)

    def dump_recent(self, engine: Engine, n: int) -> None:
        """FRAMEDUMP the last seconds of play into the consult folder as
        recent-<n>_NN.png, oldest first, for the request (looks["recent"]); the
        last is the screen now. Without frames (no replay buffer, or none yet)
        the screen alone, as recent-<n>_01.png."""
        shots = engine.workdir / "doomshots"
        for f in shots.glob("framedump_*.png"):
            f.unlink()                    # an earlier dump's leftovers
        _latest(engine, *engine.command(self.FRAMEDUMP))
        for f in sorted(shots.glob("framedump_*.png")):
            dest = self.dir / f"recent-{n}_{f.stem.rsplit('_', 1)[1]}.png"
            shutil.move(str(f), dest)
            self.looks.setdefault("recent", []).append(str(dest))   # type: ignore[union-attr]
        if not self.looks.get("recent"):
            dest = self.dir / f"recent-{n}_01.png"
            write_png(dest, engine.frame_rgb(), 2)
            self.looks["recent"] = [str(dest)]

    def ask(self, engine: Engine, d: dict, res: "DriveResult", why: str) -> dict:
        """Save the recent frames and the automap, write the request, freeze. A
        loot request (2026-12-04) takes the automap first, then opens the
        inventory and dumps the frames, so the last shows the backpack. Returns
        the decision after the last command's tic."""
        n = self.n
        self.n += 1
        res.consults[why] = res.consults.get(why, 0) + 1
        if engine.cfg.capture_dir:
            engine.command("REPLAYSKIP 1")    # the consult's frames stay out of the replay (2026-12-06)
        # The recent frames replace the screenshot (2026-12-04, FRAMEDUMP): the
        # last is the screen at the call. A loot request shows the backpack: the
        # inventory opened after the mapshot (the character screen would show
        # under the map) and before the dump.
        # shot = self.dir / f"shot-{n}.png"   (the screenshot, until 2026-12-04)
        # backpack = "loot" in why.split("+") and not d.get("inventory")   (before full, 2026-12-11)
        backpack = bool({"loot", "full"} & set(why.split("+"))) and not d.get("inventory")
        if not backpack:
            self.dump_recent(engine, n)
        d2, events = _latest(engine, *engine.command("MAPSHOT"))
        if backpack:
            log_from = engine.log_path.stat().st_size
            d2, more = _latest(engine, *engine.command("INVENTORY"))
            events += more
            if d2.get("inventory"):
                self.looks["inventory"] = True
                self.looks["gear"] = [l for l in self._log_since(engine, log_from) if l.startswith("[GEAR]")]
            self.dump_recent(engine, n)
        ev = next((e for e in events if e.get("event") == "mapshot"), None)
        mapshot, view = None, None
        if ev is not None and (engine.workdir / ev["file"]).exists():
            mapshot = self.dir / f"map-{n}.png"
            shutil.move(str(engine.workdir / ev["file"]), mapshot)
            # view = {k: ev[k] for k in ("x0", "y0", "upp", "w", "h", "rot", "cx", "cy")}   (turned, before 2026-12-30)
            view = {k: ev[k] for k in ("x0", "y0", "upp", "w", "h")}
            view["rule"] = MAP_VIEW_RULE
        # The overview (2026-12-20, the user's): the mapshot's scale (and north up) on a canvas
        # grown to every seen wall; the same rule with its own x0, y0, w, h.
        overview, oview = None, None
        if ev is not None and ev.get("overview") and (engine.workdir / ev["overview"]).exists():
            overview = self.dir / f"overview-{n}.png"
            shutil.move(str(engine.workdir / ev["overview"]), overview)
            # oview = {"x0": ev["ox0"], "y0": ev["oy0"], "upp": ev["oupp"], "w": ev["ow"], "h": ev["oh"],
            #          "rot": ev["rot"], "cx": ev["cx"], "cy": ev["cy"], "rule": OVERVIEW_RULE}   (turned, before 2026-12-30)
            oview = {"x0": ev["ox0"], "y0": ev["oy0"], "upp": ev["oupp"], "w": ev["ow"], "h": ev["oh"],
                     "rule": OVERVIEW_RULE}
        req = {
            "id": n, "why": why, "frozen": True,
            "mapshot": str(mapshot) if mapshot else None, "map_view": view,
            "overview": str(overview) if overview else None, "overview_view": oview,
            "state": {"x": d2.get("x"), "y": d2.get("y"), "angle": d2.get("angle"), "hp": d2.get("hp"),
                      "sector": d2.get("sector"),
                      "rooms_gained": d2.get("rooms", 0) - res.first.get("rooms", 0),
                      "sectors_gained": d2.get("sectors", 0) - res.first.get("sectors", 0),
                      "keys": d2.get("keys"), "waypoint": d2.get("waypoint"), "route": d2.get("route"),
                      "episode": d2.get("episode"), "map": d2.get("map"),
                      "mode": d2.get("mode"), "deaths": res.deaths, "decisions": res.n,
                      "game_seconds": round(res.tics / 35, 1)},
            "struggle": self.struggle.report(res.tics),
            # The engine's own log (2026-12-21, the user's): its file, in
            # every consult, with the ask to use it -- a bare path in the
            # JSON created no step in the VLM's loop (15:00 run: unread).
            "game_log": str(engine.log_path),
            # "grep it for [SWITCH] and [KEY] lines, factor any "   (until 2026-12-26)
            # "grep it for [SWITCH], [KEY], [HAZARD] and [DEATH] lines, factor any "   (until 2026-12-27)
            # "game_log_instruction": "Read the game_log file as part of this consult: "
            #                         "grep it for [SWITCH], [KEY], [HAZARD], [DEATH] and [SAVE] lines, factor any "
            #                         "sighting into your decision, and record it in "
            #                         "the notebook's open leads if it is not "
            #                         "already recorded there. Also take the last "   (until 2026-12-30: no key or
            #                         switch sightings in the log, no open leads)
            "game_log_instruction": "Read the game_log file as part of this consult: "
                                    "grep it for [HAZARD], [DEATH], [CORPSE], [GOTO] and [SAVE] lines and "
                                    "factor them into your decision. Also take the last "
                                    "16 [POS] lines: the player's trajectory over "
                                    "the recent frames' 15 seconds.",
        }
        if why == "loot":
            req["loot_tiers"], self.picked = self.picked, []    # 2 rare, 3 set, 4 unique
        if why == "full":
            self.full_due, self.full_count = False, d2.get("bp_count", d.get("bp_count"))
        if why == "trapped":
            req["trapped"], self.trapped = self.trapped, None
        req.update(self.looks)
        self.looks = {}
        # if engine.cfg.capture_dir:   (every request, until 2026-12-06)
        # if engine.cfg.capture_dir and why != "spawn":   # the newest 15 s replay segments (until 2026-12-25: the VLM sees FRAMEDUMP frames only)
        #     segs = sorted(Path(engine.cfg.capture_dir).glob("diablodoom_*.mp4"))[-self.REPLAYS:]
        #     req["replays"] = [str(p) for p in segs]
        tmp = self.dir / f"request-{n}.json.tmp"
        tmp.write_text(json.dumps(req, indent=1))
        os.replace(tmp, self.dir / f"request-{n}.json")
        self.pending, self.last_tic = n, res.tics
        self.struggle.reset(res.tics, d2)     # the VLM's answer is a fresh start
        return d2

    def answer(self) -> int | None:
        """Mark the pending request answered (the inbox's RESUME); its id."""
        n, self.pending = self.pending, None
        if n is not None:
            (self.dir / f"request-{n}.answered").write_text(time.strftime("%Y-%m-%d %H:%M:%S\n"))
        return n


# ---------------------------------------------------------------------------
# Driving
# ---------------------------------------------------------------------------

@dataclass
class DriveConfig:
    temperature: float = 1.0
    max_decisions: int = 0            # 0: no limit
    lockstep: bool = True             # -rlenv: pace to 35 tics a second (the game waits for each decision)
    delay: float = 0.0                # seconds before each action, for watching
    on_death: str = "respawn"         # respawn (RESPAWN, a new gun with give_gun) | load (the last save, else respawn) | stop
    give_gun: bool = False            # GIVEGUN at the start and each respawn, as training's rollouts
    gun_kit: bool = True
    gun_seed: int = 0
    # waypoints: bool = False / waypoint_mode: str = "corner"   (automatic waypoints, until 2026-12-03:
    # training's now, training/autowaypoint.py, through before_action)
    # A command to send with a decision's action, or None (2026-12-03): before_action(d, res)
    # with the decision d and the result so far (eval.py --iwad: training's automatic waypoints).
    before_action: Callable[[dict, "DriveResult"], str | None] | None = None
    seed: int = 0                     # a .onnx policy's key sampling
    inbox: str | None = None
    # save_every: float = 0.0   (periodic saves to SAVE_SLOT, until 2026-12-03: saving is the VLM's decision)
    save_hook: Callable[[], None] | None = None   # after every SAVE's decision and every SYNC_EVERY decisions (the farm copies the saves out)
    consult_dir: str | None = None    # the VLM's requests (Consult); None: never asks
    consult_every: float = 0.0        # game seconds between timer requests (0: never)
    consult_stuck: float = 0.0        # struggle meter seconds that ask (0: never)
    consult_loot: int | None = None   # a pickup of this tier or better asks (2 rare; None: never)
    consult_loot_rarity: bool = False  # 2026-12-09: each such pickup asks with Consult.loot_chance(tier)
    consult_full: bool = False        # 2026-12-11: a pickup failing on a full backpack asks
    consult_map: float = 2.0          # 2026-12-20: game seconds of automap after each answered consult (0: none)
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
    counts: np.ndarray = field(default_factory=lambda: np.zeros(1 << N_ACTIONS, dtype=np.int64))   # by decision (bit i ACTIONS[i])
    wp_stats: list = field(default_factory=lambda: [0, 0])      # [set, reached], whoever set them
    practice: dict = field(default_factory=lambda: dict(seen=0, spawned=0, picked=0, uniques=0))
    saves: int = 0
    # The harness's own time (2026-12-05), wall-clock seconds summed over the run
    # (run_summary): infer the policy (decide, every call), obs the frame stack and
    # automap after a step, engine the step's send and wait for the game, sleep
    # lockstep's hold to game speed, frozen waiting for the VLM, wall the run.
    timing: dict = field(default_factory=lambda: dict(infer=0.0, obs=0.0, engine=0.0, sleep=0.0,
                                                      frozen=0.0, wall=0.0))
    infers: int = 0                   # decide calls (steps and combat-dropped ones)
    late: int = 0                     # lockstep steps already behind game speed (no hold)
    consults: dict = field(default_factory=dict)   # why -> requests
    inbox: int = 0                    # outside commands run (RESUME not counted)
    reloads: int = 0                  # LOADs and RESPAWNs (inbox and after deaths)


def _latest(engine: Engine, d: dict, events: list[dict]) -> tuple[dict, list[dict]]:
    """A decision can also arrive unprompted (combat, death, level end); the
    newest one is the screen to act on."""
    for ev in engine.poll():
        events.append(ev)
        if ev.get("event") == "decision":
            d = ev
    return d, events


def _show_map(engine: Engine, d: dict, res: "DriveResult", seconds: float) -> tuple[dict, list[dict]]:
    """After a consult (2026-12-20, the user's): the automap up for `seconds`, the
    player standing still. Driver commands since 2026-12-28 (the user's): MAP for
    whole WAIT beats, then the WAITs -- the engine keeps real time (-rlrealtime),
    and they hold the answer's lines behind them. Returns the state and the
    events (2026-12-28: a death under the map was lost)."""
    beats = max(1, round(seconds * 35 / WAIT_TICS))
    events: list[dict] = []
    if d.get("automap") or d.get("mode") != EXPLORE or d.get("dead"):
        return d, events
    d, ev = _latest(engine, *engine.command(f"MAP {beats * WAIT_TICS}"))
    events += ev
    res.tics += max(int(d.get("tics") or 0), 0)
    for _ in range(beats):
        if not d.get("automap") or d.get("dead") or d.get("mode") != EXPLORE:
            break
        d, ev = _latest(engine, *engine.command("WAIT"))
        events += ev
        res.tics += max(int(d.get("tics") or 0), 0)
    # Until 2026-12-28: a PRESS a tic (no keys), paced by wall clock here:
    # for i in range(tics + 35):
    #     if not d.get("automap") or d.get("dead") or d.get("mode") != EXPLORE:
    #         break
    #     d, ev = _latest(engine, *engine.command("PRESS"))
    #     events += ev
    #     res.tics += max(int(d.get("tics") or 0), 0)
    return d, events


INTERMISSION_MAX = 35 * 60   # tics: give up on getting past the intermission after a minute


def _past_intermission(engine: Engine, d: dict, log: Callable[[str], None] = print) -> dict:
    """After the exit (2026-12-09): fire through the intermission, pressed
    and released, as a player skips it, until the next level starts -- the
    game autosaves at a level's start (G_DoLoadLevel), never at the exit, so
    without this a run's last save was in the finished level. The episode's
    end (FINALE) has no next level."""
    seen = False
    for i in range(INTERMISSION_MAX):
        seen = seen or d.get("mode") in ("INTERMISSION", "FINALE")
        if seen and d.get("mode") != "INTERMISSION":
            break
        d, _ = _latest(engine, *engine.command("PRESS CTRL" if i % 2 == 0 else "PRESS"))
    mode = d.get("mode")
    if mode == "FINALE" or mode == "INTERMISSION":
        log(f"[drive] the exit: still in {mode}, no next level to save at")
    else:
        log(f"[drive] the exit: on to E{d.get('episode')}M{d.get('map')}, its start autosaved")
    return d


def drive(engine: Engine, d: dict, policy, device, cfg: DriveConfig,
          log: Callable[[str], None] = print, stop: Callable[[], bool] | None = None) -> DriveResult:
    """Drive a started game (d: its first decision) until the exit, a death
    (on_death stop), combat (turn-based only), max_decisions, QUIT in the
    inbox, or stop() turning true."""
    res = DriveResult(first=d, last=d)
    obs_maker = Observer(engine, policy)
    obs = obs_maker.reset()
    inbox = Inbox(cfg.inbox) if cfg.inbox else None
    dropped = 0
    start_sectors = d.get("sectors", 0)
    start_rooms = d.get("rooms", 0)
    seeing = False
    # (automatic waypoints -- engine routes, WAYPOINT RANDOM -- were set here until
    # 2026-12-03: training's now, training/autowaypoint.py, through cfg.before_action)
    act_rng = np.random.default_rng([cfg.seed or 0, 1])   # a .onnx policy's key sampling (torch's RNG for a .pt)
    wp_cur = None                     # the waypoint counted as set and not yet reached
    give_gun = cfg.give_gun
    consult = Consult(cfg.consult_dir, cfg.consult_every, cfg.consult_stuck, cfg.consult_loot,
                      cfg.consult_loot_rarity, cfg.seed or 0, cfg.consult_full) if cfg.consult_dir else None
    frozen_at = None                  # monotonic time the driver froze for a consult
    t_start = time.monotonic()
    t_wall = t_start                  # the run's start (res.timing["wall"]); t_start moves with lockstep's pauses
    dropping = False                  # inside an ANSWER batch for a request not open, through its RESUME
    # held / after_resume: an answer's lines held until its RESUME (2026-12-28, a day): the game resumes first now
    answering = None                  # the request whose answer is running, the game resumed, until its RESUME
    looked: list[str] = []            # the looks the running answer asked for (SURVEY, INSPECT, INVENTORY)
    mapped = False                    # the running answer's automap shown

    def resume(n: int) -> None:
        """An answer opens (2026-12-28, the user's: RESUME first, then MAP and WAIT,
        then the VLM's lines in order, looks too, the game ticking): request n
        answered, the frozen time booked, the automap shown unless the inventory
        covers it (then at the answer's end, once it is closed)."""
        nonlocal d, obs, frozen_at, t_start, answering, looked, mapped
        answering, looked, mapped = n, [], False
        log(f"[drive] consult {n} answered; driving on")
        if engine.cfg.capture_dir:
            d, _ = _latest(engine, *engine.command("REPLAYSKIP 0"))
        if frozen_at is not None:
            res.timing["frozen"] += time.monotonic() - frozen_at
            if cfg.lockstep:
                t_start += time.monotonic() - frozen_at    # the pause isn't game time to catch up
        frozen_at = None
        if not d.get("inventory"):
            show_map()

    def show_map() -> None:
        nonlocal d, obs, mapped
        mapped = True
        if cfg.consult_map > 0:
            t0_map = res.tics
            # d = _show_map(engine, d, res, cfg.consult_map)   (its events dropped, until 2026-12-28)
            d, map_events = _show_map(engine, d, res, cfg.consult_map)
            if consult is not None:
                consult.note_route(map_events)    # a death under the map reaches the next request
            log(f"[drive] the automap shown {res.tics - t0_map} tics")
            obs = obs_maker.push()

    def answer_end() -> None:
        """The answer's RESUME: a look asked for brings its own consult now, the
        game frozen again; otherwise an open inventory closes and the policy drives on."""
        nonlocal d, obs, frozen_at, answering
        n, answering = answering, None
        if looked:
            why = "+".join(k for k in ("survey", "inventory", "inspect") if k in consult.looks)
            if why:
                d = consult.ask(engine, d, res, why)
                obs = obs_maker.push()
                frozen_at = time.monotonic()
                log(f"[drive] consult {n} answered with a look; consult {consult.pending} ({why})")
                return
        if d.get("inventory"):                   # never drive with the character screen up
            # WAIT holds the close for its fixed 2 s beat with the
            # inventory on screen, so the replay shows it.
            d, _ = _latest(engine, *engine.command("WAIT"))
            log("[drive] closing the inventory left open")
            d, _ = _latest(engine, *engine.command("INVENTORY"))
        if not mapped:
            show_map()

    (engine.workdir / "doomshots").mkdir(exist_ok=True)   # SURVEY's frames (the game writes there, never makes it)
    try:
        while not cfg.max_decisions or res.n < cfg.max_decisions:
            if stop is not None and stop():
                res.why = "stopped"
                break
            outside = inbox.take() if inbox else []
            if "QUIT" in outside:
                outside = outside[:outside.index("QUIT")]
                quitting = True
            else:
                quitting = False
            for line in outside:      # session commands go on their own, each to its decision
                # ANSWER <id> (2026-12-09, drive_loop): the batch through its RESUME answers request
                # <id>; one for a request not open (a retried or late answer) is dropped whole.
                if line.split()[0] == "ANSWER":
                    want = line.split()[1] if len(line.split()) > 1 else ""
                    dropping = consult is None or consult.pending is None or want != str(consult.pending)
                    if dropping:
                        log(f"[drive] dropped an answer to request {want}: "
                            + (f"request {consult.pending} is open" if consult is not None and consult.pending is not None else "none is open"))
                        continue
                if dropping:
                    dropping = line.split()[0] != "RESUME"
                    continue
                # The answer opens with the game resumed (2026-12-28, the user's): its
                # header, or its first line when it comes unheaded.
                if consult is not None and consult.pending is not None and answering is None:
                    resume(consult.answer())
                    if line.split()[0] == "ANSWER":
                        continue
                if line.split()[0] == "ANSWER":
                    continue
                if consult is not None and consult.note_line(line):
                    log(f"[drive] inbox: {line} (a call once the destination is reached)")
                    continue
                if line.split()[0] == "RESUME":
                    if answering is not None:
                        answer_end()
                    continue
                # if line in ("SAVE", "SAVE 0"):
                #     line = f"SAVE {SAVE_SLOT}"   (until 2026-12-31: slot_line, with the bare LOAD)
                line = slot_line(line, engine.savedir)
                if line is None:
                    log("[drive] inbox: LOAD with no save to load; dropped")
                    continue
                line = waypoint_to(line)
                log(f"[drive] inbox: {line}")
                res.inbox += 1
                res.reloads += line.split()[0] in ("LOAD", "RESPAWN")
                looking = answering is not None and line.split()[0] in ("SURVEY", "INSPECT", "INVENTORY")
                if looking:
                    looked.append(line.split()[0])
                log_from = engine.log_path.stat().st_size if looking else 0
                d, events = _latest(engine, *engine.command(line))
                # The walk's tics: GOTO's one decision comes when it ends (2026-12-26; from
                # 2026-12-27 to 12-28 the policy's steps played it, their keys dropped).
                if line.split()[0] == "GOTO":
                    res.tics += max(int(d.get("tics") or 0), 0)
                    log(f"[drive] GOTO walked {d.get('tics')} tics, now at ({d.get('x')}, {d.get('y')}) hp {d.get('hp')}")
                if looking:
                    consult.note_look(engine, line, log_from, d)
                if consult is not None:
                    consult.note_route(events)
                if line.split()[0] == "LOAD":
                    obs = obs_maker.reset()
                    give_gun = False
                    if consult is not None:
                        consult.struggle.reset(res.tics, d)
                        consult.spawned = True    # a spawn call from the loaded game, once the answer ends (2026-12-31)
                elif line.split()[0] == "SAVE":
                    res.saves += 1
                    if cfg.save_hook:
                        cfg.save_hook()
            if quitting:
                res.why = "QUIT"
                break
            if consult is not None and consult.pending is not None:
                time.sleep(0.1)       # frozen: the game waits for the VLM's answer
                continue
            if answering is not None:
                time.sleep(0.05)      # the answer's lines still coming: its RESUME ends it
                continue
            if consult is not None and consult.spawned and not d.get("dead"):
                consult.spawned = False
                d = consult.ask(engine, d, res, "spawn")   # before the policy's first action
                obs = obs_maker.push()
                frozen_at = time.monotonic()
                log(f"[drive] consult {consult.pending} (spawn): waiting for the VLM")
                continue
            if consult is not None and consult.done_now(d):
                # d = consult.ask(engine, d, res, "done")   (before a sighting could end the GOTO, 2026-12-30)
                why = "+".join(w for w in ("done", consult.called()) if w)
                d = consult.ask(engine, d, res, why)       # every command finished, before the policy moves
                obs = obs_maker.push()
                frozen_at = time.monotonic()
                log(f"[drive] consult {consult.pending} ({why}): waiting for the VLM")
                continue
            # if consult is not None and consult.pending is None and "arrived" in consult.looks and not d.get("dead"):
            #     d = consult.ask(engine, d, res, "arrived")   (before switch_seen, 2026-12-30)
            if consult is not None and consult.pending is None and consult.called() and not d.get("dead"):
                why = consult.called()
                d = consult.ask(engine, d, res, why)  # CONSULT_ON_ARRIVE / _SWITCH_SEEN fired in the answer: before the policy moves
                obs = obs_maker.push()
                frozen_at = time.monotonic()
                log(f"[drive] consult {consult.pending} ({why}): waiting for the VLM")
                continue
            if d.get("dead"):
                res.deaths += 1
                if cfg.on_death == "stop":
                    res.why = "the player died"
                    break
                slot = save_slot(engine.savedir) if cfg.on_death == "load" else None
                again = "RESPAWN" if slot is None else f"LOAD {slot}"
                log(f"[drive] the player died ({res.deaths}); {again}")
                # One WAIT beat (2 s) on the death screen before it (2026-12-31; at once before)
                d, _ = _latest(engine, *engine.command("WAIT"))
                res.tics += max(int(d.get("tics") or 0), 0)
                engine.send(again)
                res.reloads += 1
                d, _ = _latest(engine, *engine.wait_decision())
                obs = obs_maker.reset()
                give_gun = cfg.give_gun and again == "RESPAWN"
                if consult is not None:
                    consult.struggle.reset(res.tics, d)
                    consult.spawned = True
                continue
            # keys, _, a_t = act(policy, obs[None], np.array([get_privileged_info({"state": d})], dtype=np.float32),
            #                    device, cfg.temperature)   (a Policy alone until 2026-12-03)
            t0 = time.perf_counter()
            a = decide(policy, obs, d, device, cfg.temperature, act_rng, obs_maker)
            res.timing["infer"] += time.perf_counter() - t0
            res.infers += 1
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
            line = command(a)
            if give_gun:
                # A random gun, as every training rollout starts with (GIVEGUN;
                # a new one each respawn).
                kit = " KIT" if cfg.gun_kit else ""
                line = f"GIVEGUN {(cfg.gun_seed + res.deaths) % 2 ** 28 * 7 + 3}{kit};{line}"
                give_gun = False
            pre = cfg.before_action(d, res) if cfg.before_action else None
            if pre:
                line = f"{pre};{line}"
            # (a periodic SAVE {SAVE_SLOT} here until 2026-12-03: the VLM's decision now, through the inbox)
            t0 = time.perf_counter()
            engine.send(line)
            res.counts[a] += 1
            prev = d
            d, events = _latest(engine, *engine.wait_decision())
            t1 = time.perf_counter()
            obs = obs_maker.push()
            t2 = time.perf_counter()
            res.timing["engine"] += t1 - t0
            res.timing["obs"] += t2 - t1
            res.n += 1
            if cfg.save_hook and res.n % SYNC_EVERY == 0:
                cfg.save_hook()           # the game's autosaves since (-rlautosave): only newer files are copied
            step_tics = max(int(d.get("tics") or 0), 0)
            res.tics += step_tics
            # Lockstep's hold to game speed, until 2026-12-28: the engine paces
            # itself now (-rlrealtime), commands that withhold decisions too.
            # if cfg.lockstep:      # -rlenv runs as fast as it can: hold it to game speed
            #     hold = res.tics / 35.0 - (time.monotonic() - t_start)
            #     if hold > 0:
            #         time.sleep(hold)
            #         res.timing["sleep"] += hold
            #     else:
            #         res.late += 1
            # Reached: only the waypoint counted as set (wp_cur), once.
            if wp_cur is not None and any(ev.get("event") == "waypoint_reached" for ev in events):
                res.wp_stats[1] += 1
                wp_cur = None
            # Set: each new point drawn, whoever set it (the VLM's, a route's next, a hook's).
            cur = tuple(d["waypoint"]) if d.get("waypoint") is not None else None
            # if cur is not None and cur != wp_cur and (route or wp_asked):   (the automatic ones alone, until 2026-12-03)
            if cur is not None and cur != wp_cur:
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
                log(f"[watch {res.n:4d}] {action_name(a):<20s} -> {d.get('mode', '?'):<8s} at ({d.get('x')},{d.get('y')}) "
                    f"rooms {d.get('rooms', 0) - start_rooms:+d} sectors {d.get('sectors', 0) - start_sectors:+d} "
                    f"tics {d.get('tics')}")
            elif res.tics // 350 != (res.tics - step_tics) // 350:      # every 10 s of game time
                log(f"[drive] {res.tics / 35:6.0f} s  decisions {res.n}  rooms {d.get('rooms', 0) - start_rooms:+d}  "
                    f"sectors {d.get('sectors', 0) - start_sectors:+d}  "
                    f"hp {d.get('hp')}  deaths {res.deaths}  waypoints {res.wp_stats[1]}/{res.wp_stats[0]}"
                    + (f"  struggle {consult.struggle.seconds(res.tics):.0f} s" if consult is not None else ""))
            if any(ev.get("event") == "exit" for ev in events):
                res.why = "reached the exit"
                d = _past_intermission(engine, d, log)    # the next level's start autosaves (2026-12-09)
                break
            why = consult.due(d, events, res) if consult is not None else None
            if why:
                d = consult.ask(engine, d, res, why)
                obs = obs_maker.push()
                frozen_at = time.monotonic()
                log(f"[drive] consult {consult.pending} ({why}): waiting for the VLM")
    except KeyboardInterrupt:
        res.why = "interrupted"
    except EngineError as e:
        if engine.proc is not None and engine.proc.poll() == 0:
            res.why = "the game was quit"     # a clean exit: the player quit it (a crash exits otherwise)
        else:
            log(f"[drive] game error: {e}")
            res.why = "game error"
    if frozen_at is not None:         # stopped waiting for the VLM
        res.timing["frozen"] += time.monotonic() - frozen_at
    res.timing["wall"] = time.monotonic() - t_wall
    res.last = d
    return res


def run_summary(res: DriveResult, policy=None, lockstep: bool = True) -> list[str]:
    """The run's harness report (2026-12-05), for the end of a drive: the policy's
    inference time a decision and a tic, where the rest of the wall time went, the
    pace against game speed, and the consults, inbox and reloads."""
    t, ms = res.timing, lambda s, n: 1000.0 * s / n if n else 0.0
    game_s, wall = res.tics / 35.0, t["wall"]
    playing = max(wall - t["frozen"], 1e-9)          # wall time the game was running
    kind = "onnxruntime (CPU)" if isinstance(policy, OnnxPolicy) else (
        f"torch ({next(policy.parameters()).device})" if policy is not None else "?")
    tpd = res.tics / res.n if res.n else 0.0
    lines = [
        f"[summary] policy {kind}: {res.infers} inferences, {ms(t['infer'], res.infers):.2f} ms each, "
        f"{ms(t['infer'], res.tics):.2f} ms a tic ({tpd:.1f} tics a decision)",
        f"[summary] a decision: engine step {ms(t['engine'], res.n):.2f} ms, obs {ms(t['obs'], res.n):.2f} ms, "
        f"inference {ms(t['infer'], res.n):.2f} ms" + (f", lockstep hold {ms(t['sleep'], res.n):.2f} ms" if lockstep else ""),
        f"[summary] time: wall {wall:.1f} s = playing {playing:.1f} s + waiting for the VLM {t['frozen']:.1f} s; "
        f"game {game_s:.1f} s, {game_s / playing:.2f}x game speed while playing"
        + (f"; {res.late}/{res.n} steps behind game speed" if lockstep else ""),
        f"[summary] harness overhead (playing, outside engine, obs, inference and hold): "
        f"{max(playing - t['engine'] - t['obs'] - t['infer'] - t['sleep'], 0.0):.1f} s",
        f"[summary] consults {sum(res.consults.values())}"
        + (" (" + ", ".join(f"{k} {v}" for k, v in sorted(res.consults.items())) + ")" if res.consults else "")
        + (f", {t['frozen'] / sum(res.consults.values()):.1f} s average wait" if res.consults else "")
        + f"; inbox commands {res.inbox}; saves {res.saves}; reloads {res.reloads}; walked {res.dist:.0f} units",
    ]
    return lines


# ---------------------------------------------------------------------------
# The farm's driver
# ---------------------------------------------------------------------------

# (sync_saves, the copy of the game's saves out to --savedir, until 2026-12-23: the game saves there in place)
# def sync_saves(src: Path, dst: Path) -> None:
#     """Every save file of src newer than its copy in dst, copied over."""
#     dst.mkdir(parents=True, exist_ok=True)
#     for f in src.iterdir():
#         t = dst / f.name
#         if f.is_file() and (not t.exists() or f.stat().st_mtime > t.stat().st_mtime):
#             shutil.copy2(f, t)


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--iwad", required=True, help="the IWAD file to play")
    p.add_argument("--warp", default="1 1", help="level, as -warp args (default: E1M1); a loaded save overrides it")
    p.add_argument("--skill", type=int, default=3)
    p.add_argument("--checkpoint", default=None,
                   help="policy checkpoint, .pt or .onnx (default: the newest runs/*/doom-runner.pt; "
                        "without torch, runs/*/doom-runner.onnx)")
    p.add_argument("--hub-repo", default=None,
                   help="Hugging Face model repo (e.g. user/name): drive its doom-runner.onnx, downloaded into "
                        "--hub-dir (current copies aren't fetched again; uses the hf CLI)")
    p.add_argument("--hub-dir", default=str(HERE / "runs" / "hub-drive"), help="where --hub-repo's policy lands")
    p.add_argument("--device", default="cuda" if torch is not None and torch.cuda.is_available() else "cpu",
                   help="a .pt policy's device (a .onnx runs on the CPU)")
    p.add_argument("--temperature", type=float, default=1.0)
    p.add_argument("--savedir", default=None,
                   help="where the saves live across runs: the game's -savedir, saved into in place (the newer of "
                        "SAVE_SLOT and AUTO_SLOT loaded at launch when there is one; one folder per IWAD)")
    p.add_argument("--inbox", default=None, help="a file of outside commands, one a line (the farm's /tmp/doom_cmd.txt)")
    # --save-every (game seconds between the driver's own saves, 60) until 2026-12-03: it never saves on its own
    p.add_argument("--consult-dir", default=None,
                   help="the VLM's requests (request-<n>.json, recent-<n>_NN.png, map-<n>.png); the driver freezes on one "
                        "until RESUME arrives in the inbox")
    p.add_argument("--consult-every", type=float, default=0.0,
                   help="game seconds between timer requests (default 0: never)")
    p.add_argument("--consult-stuck", type=float, default=0.0,
                   help="ask when the struggle meter reaches this many game seconds with no new room and no "
                        "waypoint progress (default 0: never)")
    p.add_argument("--consult-loot", type=int, default=None, choices=range(1, 5), metavar="TIER",
                   help="ask when an item of this tier or better is picked up: 1 magic, 2 rare, 3 set, 4 unique "
                        "(default: never)")
    p.add_argument("--consult-loot-rarity", action="store_true",
                   help="each such pickup asks with a chance from its tier's drop odds: a unique's odds over the "
                        "tier's (unique always, set ~2/3, rare ~3/10, magic ~1/7); without it, every one asks. The "
                        "item stays in the backpack for a later consult either way")
    p.add_argument("--consult-full", action="store_true",
                   help="ask when walking over an item fails because the backpack is full (once until the backpack "
                        "holds fewer items than at that request)")
    p.add_argument("--consult-map", type=float, default=2.0,
                   help="game seconds the automap is shown after each answered consult, the player standing "
                        "still (default 2; 0: none)")
    # p.add_argument("--on-death", choices=["load", "respawn", "stop"], default="load",
    #                help="load the last save (default; RESPAWN with none), RESPAWN at the map start, or stop")   (until 2026-12-31)
    p.add_argument("--on-death", choices=["load", "respawn", "stop"], default="respawn",
                   help="RESPAWN at the map start for a corpse run (default; the VLM may LOAD the last save "
                        "from its spawn call), load the last save (RESPAWN with none), or stop")
    # --waypoints (engine routes, on by default) until 2026-12-03: automatic waypoints are training's
    # (training/autowaypoint.py); the farm's come from the VLM alone
    p.add_argument("--give-gun", action=argparse.BooleanOptionalAction, default=False,
                   help="a random gun at the start and each respawn, as training's rollouts (default: the player's own gear)")
    p.add_argument("--lockstep", action=argparse.BooleanOptionalAction, default=True,
                   help="-rlenv paced to 35 tics a second (default), or -rldrive: real time, not waiting for the policy")
    p.add_argument("--capture-dir", default=None, help="continuous 15 s replay segments into this directory")
    p.add_argument("--replay-waypoint", action=argparse.BooleanOptionalAction, default=False,
                   help="draw the waypoint into the replay MP4s (-replaywaypoint, 2026-12-04); never the consult's recent "
                        "frames (FRAMEDUMP, 2026-12-23) or the policy's own frame (default: off)")
    p.add_argument("--autosave", action=argparse.BooleanOptionalAction, default=True,
                   help="the game's own autosaves (loot pickups, level starts, ...) under -rlenv (-rlautosave, "
                        "2026-12-07), into --savedir as they happen (default: on)")
    p.add_argument("--headless", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--max-decisions", type=int, default=0)
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--verbose", action="store_true", help="a line a decision")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    seed = args.seed if args.seed is not None else int(time.time()) % 2 ** 31
    if torch is not None:
        torch.manual_seed(seed)
    if args.hub_repo:
        sys.path.insert(0, str(HERE / "training"))
        from hub import hub_fetch
        ckpt = hub_fetch(args.hub_repo, ONNX_NAME, Path(args.hub_dir))
        if ckpt is None:
            raise SystemExit(f"no policy from {args.hub_repo} (see above)")
    else:
        ckpt = Path(args.checkpoint) if args.checkpoint else default_checkpoint()
    if ckpt is None or not ckpt.exists():
        raise SystemExit("no checkpoint: pass --checkpoint or --hub-repo, or train first (./train.sh)")
    device = torch.device(args.device) if torch is not None else None
    policy = open_policy(ckpt, device)
    if isinstance(policy, OnnxPolicy):
        device = "cpu (onnxruntime" + (f", iteration {policy.iteration})" if policy.iteration is not None else ")")
    savedir = Path(args.savedir).expanduser().resolve() if args.savedir else None
    if savedir is not None:
        savedir.mkdir(parents=True, exist_ok=True)
    cfg = EngineConfig(warp=args.warp, skill=args.skill, drive=not args.lockstep, headless=args.headless,
                       extra_args=avatar_args() + (["-replaywaypoint"] if args.replay_waypoint else [])
                       + (["-rlautosave"] if args.autosave else [])
                       # -rlposlog: the engine logs [POS] a second; the VLM
                       # greps them from the game log itself.
                       + (["-rlposlog"] if args.consult_dir else [])
                       # -rlrealtime (2026-12-28, the user's): the engine keeps
                       # 35 tics a second itself, every command included.
                       + (["-rlrealtime"] if args.lockstep else []),
                       step_timeout=120.0, capture_dir=args.capture_dir, sound=True,
                       game_log="/tmp/doom_game.log",
                       # savedir_template=str(savedir) if savedir is not None else None)   (copied in and out until 2026-12-23)
                       savedir=str(savedir) if savedir is not None else None)
    cfg.iwad = str(Path(args.iwad).resolve())
    engine = Engine(cfg, tag="drive")
    stopping = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(True))
    print(f"[drive] {ckpt} driving {Path(cfg.iwad).stem} on {device}, seed {seed}", flush=True)
    d = engine.start()
    # save_hook = (lambda: sync_saves(engine.savedir, savedir)) if savedir is not None else None   (until 2026-12-23)
    save_hook = None                  # the game saves into --savedir itself
    slot = save_slot(engine.savedir) if savedir is not None else None
    if slot is not None:
        print(f"[drive] loading slot {slot}", flush=True)
        d, _ = engine.command(f"LOAD {slot}")
    dcfg = DriveConfig(temperature=args.temperature, max_decisions=args.max_decisions, lockstep=args.lockstep,
                       on_death=args.on_death, give_gun=args.give_gun, gun_seed=seed,
                       seed=seed, inbox=args.inbox, save_hook=save_hook,
                       consult_dir=args.consult_dir, consult_every=args.consult_every, consult_stuck=args.consult_stuck,
                       consult_loot=args.consult_loot, consult_loot_rarity=args.consult_loot_rarity,
                       consult_full=args.consult_full, consult_map=args.consult_map, verbose=args.verbose)
    log = lambda s: print(s, flush=True)
    res = drive(engine, d, policy, device, dcfg, log=log, stop=lambda: bool(stopping))
    log(f"[drive] stopped after {res.n} decisions ({res.tics / 35:.0f} s): {res.why}; deaths {res.deaths}, "
        f"saves {res.saves}, waypoints {res.wp_stats[1]}/{res.wp_stats[0]}")
    for line in run_summary(res, policy, args.lockstep):
        log(line)
    # (a SAVE {SAVE_SLOT} before closing on QUIT / stop / interrupt until 2026-12-03: the driver never saves on its own)
    if save_hook:
        save_hook()                   # the last autosave (-rlautosave)
    engine.close()
    return {"game error": GAME_ERROR, "reached the exit": EXIT_REACHED, "the game was quit": GAME_QUIT}.get(res.why, 0)


if __name__ == "__main__":
    sys.exit(main())
