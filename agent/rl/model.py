"""Shared pieces of the trainer (SPEC.md §6, §7.1, §7.4): the policy
network, the env factory, IWAD/group allocation and map rotation, progress
saves (Frontier), tic budgets and checkpoint I/O. Used by train.py, with
rollout.py (rollouts, logs, held-out eval), learn.py (the update) and
hub.py (the Hugging Face Hub copy of the checkpoint)."""

from __future__ import annotations

import argparse
import os
import random
import sys
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn

sys.path.insert(0, str(Path(__file__).resolve().parent))
from env import ACTIONS, KEYS  # noqa: E402
from env.env import N_MOVE, USE, USE_PRESS  # noqa: E402

# Warm-up uses movement only (no CONSULT, no fire: 2026-11-18), each action held for
# WARMUP_HOLD tics (decisions are per tic: single random tics would
# barely move the player).
# WARMUP_ACTIONS = [i for i in range(len(ACTIONS)) if i != CONSULT and not ACTIONS[i].endswith("CTRL")]   (before USE combined, 2026-11-29)
# WARMUP_ACTIONS = [i for i in range(CONSULT) if not ACTIONS[i].endswith("CTRL")]   (CONSULT removed 2026-11-30)
WARMUP_ACTIONS = [i for i in range(USE + 1) if not ACTIONS[i].endswith("CTRL")]
WARMUP_HOLD = 15
N_PRIV = 2  # privileged critic inputs: HP/100, exit path distance (SPEC.md §6)
N_GUNS = 9  # the auxiliary gun head's classes (2026-11-28): weapontype_t 0..8, env.GUN_NAMES


# ---------------------------------------------------------------------------
# Environment factory: moved to envmake.py (2026-11-26), torch-free so the game
# workers don't import torch; re-exported here under the same names.
# ---------------------------------------------------------------------------

from env.obs import stack_channels, stack_offsets  # noqa: E402
from envmake import (AVATAR_PWAD, CKPT_NAME, DEFAULT_OBS_DEPTH, DEFAULT_OBS_FRAMES, DEFAULT_OBS_MAP, DEFAULT_OBS_SIZE,  # noqa: E402,F401
                     DEFAULT_OBS_OFFSETS, DEFAULT_OBS_GRAY,
                     ONNX_NAME, avatar_args, make_env)


def run_env(args, slots: list[int], iwad: str | None, warp: str, capture_dir: str | None = None,
            held_out: bool = False):
    """The env factory for training and for the held-out eval alike, so
    both are built from the same arguments and scored by the same rewards
    (the time penalty included). Only the rollout rules differ: held out,
    a rollout runs the full --eval-max-tics, never ended early by the
    portal or key goal, so its sectors compare across versions."""
    import functools
    rules = (dict(max_tics=args.eval_max_tics) if held_out else
             dict(max_tics=args.max_tics, portal_goal=args.portal_goal, key_goal=True))
    return functools.partial(make_env, iwad, warp, args.stage, args.skill, slots_dir=args.slots_dir,
                             slots=slots, capture_dir=capture_dir, spawn_tics=args.spawn_tics,
                             item_tics=getattr(args, "item_tics", 0),
                             nodraw=args.nodraw, noblit=args.noblit, time_penalty=args.time_penalty,
                             waypoints=getattr(args, "waypoints", False),
                             # waypoint_place="corner" if getattr(args, "waypoint_mode", None) == "corner" else None,   (before "exit", 2026-12-19)
                             waypoint_place=(getattr(args, "waypoint_mode", None)
                                             if getattr(args, "waypoint_mode", None) in ("corner", "exit") else None),
                             combat=getattr(args, "combat", 0.5),
                             headless=getattr(args, "headless", True),
                             obs_size=getattr(args, "obs_size", None) or DEFAULT_OBS_SIZE,
                             obs_depth=getattr(args, "obs_depth", DEFAULT_OBS_DEPTH),
                             obs_map=getattr(args, "obs_map", False),
                             obs_frames=getattr(args, "obs_frames", DEFAULT_OBS_FRAMES),
                             obs_offsets=getattr(args, "obs_offsets", None),
                             obs_gray=getattr(args, "obs_gray", None), **rules)


def get_privileged_info(info: dict) -> list[float]:
    s = info.get("state", {})
    exit_dist = s.get("exit_dist")      # -1: the level has no exit line
    return [s.get("hp", 0) / 100.0, (exit_dist / 4096.0) if exit_dist is not None and exit_dist >= 0 else 0.0]


N_THREAT = 5   # the threat head's outputs: threat, in view (logits); sin, cos, distance (env._threat)


def get_threat_label(info: dict) -> list[float]:
    """The threat head's targets (2026-12-16): env's info["threat"], [threat, in view,
    sin, cos, distance]; -1 for threat when unknown (an env from before)."""
    t = info.get("threat")
    return [float(v) for v in t] if t is not None and len(t) == N_THREAT else [-1.0] + [0.0] * (N_THREAT - 1)


def get_gun_label(info: dict) -> int:
    """The auxiliary gun head's target: the ready weapon (weapontype_t), -1 unknown."""
    w = info.get("state", {}).get("weapon")
    return int(w) if isinstance(w, (int, float)) and 0 <= w < N_GUNS else -1


# ---------------------------------------------------------------------------
# Policy (SPEC.md §6, step 1: feedforward)
# ---------------------------------------------------------------------------

def layer_init(layer: nn.Module, std: float = np.sqrt(2), bias: float = 0.0) -> nn.Module:
    nn.init.orthogonal_(layer.weight, std)
    nn.init.constant_(layer.bias, bias)
    return layer


def conv_out(n: int) -> int:
    """A frame side n after the trunk's three convs (kernel/stride 8/4, 4/2,
    3/1): conv_out(n) = ((n - 8) // 4 + 1 - 4) // 2 + 1 - 2
    (conv_out(W) = 12 at W = 128, conv_out(H) = 6 at H = 80)."""
    return ((n - 8) // 4 + 1 - 4) // 2 + 1 - 2


# The trunk (2026-12-13, the user's; Nature's three convs before): IMPALA's CNN
# (Espeholt et al. 2018), three stages of a 3x3 conv, a 3x3 max-pool at stride 2
# and two residual blocks, at IMPALA_CHANNELS: every pixel seen at full
# resolution before anything shrinks, a small monster's strongest response kept
# by the pools; then the 512 features into a GRU (CORE), the memory the frame
# stack was.
IMPALA_CHANNELS = (16, 32, 32)
CORE = 512           # the GRU's state
SEQ_LEN = 128        # the decisions a training sequence spans (backpropagation through time)
FIRST_CONV = "trunk.0.conv.weight"   # the trunk's first conv, which sees the stack's channels
SEQ_BF16 = True      # forward_seq (the update) runs the convs in bf16; acting and the .onnx stay fp32
# ACT_BF16 (2026-12-15, the user's): acting on a GPU (drive.act: rollouts, eval, play) runs the convs in
# bf16 too, as the update does; the .onnx export stays fp32.
ACT_BF16 = True


def impala_out(n: int) -> int:
    """A frame side n after the trunk's three pools (3x3, stride 2, padding 1):
    each halves it, rounding up (16 at W = 128, 10 at H = 80)."""
    for _ in IMPALA_CHANNELS:
        n = (n + 1) // 2
    return n


class ResNetBlock(nn.Module):
    """x + conv(relu(conv(relu(x)))), 3x3 convs at x's channels."""

    def __init__(self, c: int):
        super().__init__()
        self.conv0 = layer_init(nn.Conv2d(c, c, 3, padding=1))
        self.conv1 = layer_init(nn.Conv2d(c, c, 3, padding=1))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return x + self.conv1(torch.relu(self.conv0(torch.relu(x))))


class ImpalaStage(nn.Module):
    """A 3x3 conv, a 3x3 max-pool at stride 2, two residual blocks."""

    def __init__(self, cin: int, cout: int):
        super().__init__()
        self.conv = layer_init(nn.Conv2d(cin, cout, 3, padding=1))
        self.pool = nn.MaxPool2d(3, stride=2, padding=1)
        self.res0, self.res1 = ResNetBlock(cout), ResNetBlock(cout)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.res1(self.res0(self.pool(self.conv(x))))


def parse_obs_size(s: str) -> tuple[int, int]:
    """--obs-size: "WxH" (e.g. 160x100), or one number, the width W, with
    the height that keeps the screen's 320x200 aspect:
    H = round(W * 200 / 320) (H = 80 at W = 128)."""
    try:
        parts = [int(p) for p in s.lower().split("x")]
    except ValueError:
        raise argparse.ArgumentTypeError(f"--obs-size {s!r}: expected WxH, e.g. 84x84 or 160x100")
    if len(parts) == 1:
        parts.append(round(parts[0] * 200 / 320))
    if len(parts) != 2 or min(parts) < 36 or max(parts) > 320:
        raise argparse.ArgumentTypeError(f"--obs-size {s!r}: expected WxH, each 36..320")
    return parts[0], parts[1]


def checkpoint_obs_size(ckpt: dict) -> tuple[int, int]:
    """The (width, height) a checkpoint's policy was trained on."""
    return tuple(ckpt["obs_size"])


def checkpoint_obs_depth(ckpt: dict) -> bool:
    """Whether a checkpoint's policy sees depth; one from before 2026-11-22
    (no obs_depth) saw grayscale only."""
    return bool(ckpt.get("obs_depth", False))


def checkpoint_obs_frames(ckpt: dict) -> int:
    """The stack a checkpoint was trained with (2026-12-04); one from before
    (no obs_frames) had 4."""
    return int(ckpt.get("obs_frames", 4))


def checkpoint_obs_offsets(ckpt: dict) -> tuple[int, ...]:
    """Each stacked frame's decisions back, oldest first (2026-12-06); one from
    before (no obs_offsets) stacked its last obs_frames decisions."""
    if "obs_offsets" in ckpt:
        return tuple(int(o) for o in ckpt["obs_offsets"])
    return stack_offsets(checkpoint_obs_frames(ckpt))


def checkpoint_obs_gray(ckpt: dict) -> tuple[int, ...]:
    """The stacked frames that keep their gray channel (2026-12-11); one from
    before (no obs_gray) kept every frame's."""
    if ckpt.get("obs_gray") is not None:
        return tuple(int(o) for o in ckpt["obs_gray"])
    return checkpoint_obs_offsets(ckpt)


# def convert_stack_weights(weights: dict, old: tuple[int, ...], new: tuple[int, ...], depth: bool) -> dict:
#     (2026-12-06 .. 12-11: whole frames; every older frame's weights summed onto new's nearest older one,
#      so a frame in both, as 64 and 16 from (64, 16, 4, 0) to (64, 16, 4, 1, 0), lost its own)
def convert_stack_weights(weights: dict, old: tuple[int, ...], new: tuple[int, ...], depth: bool,
                          old_gray: tuple[int, ...] | None = None, new_gray: tuple[int, ...] | None = None) -> dict:
    """A policy trained on the stack old (frames decisions back, old_gray of them
    with gray), for the stack new (2026-12-06; per channel 2026-12-11): the
    trunk's first conv keeps each channel's weights where new has the same
    frame's same channel; a channel new lacks is summed onto new's of the same
    kind (gray / depth) nearest it -- the current frame's for the current
    frame's, an older one for an older one where new has one -- and the rest
    start at zero: on a still scene it acts as before."""
    w = weights[FIRST_CONV]
    src, dst = stack_channels(old, depth, old_gray), stack_channels(new, depth, new_gray)
    out = torch.zeros(w.shape[0], len(dst), *w.shape[2:], dtype=w.dtype)
    for i, (o, kind) in enumerate(src):
        if (o, kind) in dst:
            j = dst.index((o, kind))
        else:
            same = [p for p, k in dst if k == kind and (p > 0) == (o > 0)] or [p for p, k in dst if k == kind]
            j = dst.index((min(same, key=lambda p: (abs(p - o), -p)), kind))
        out[:, j] += w[:, i]
    return {**weights, FIRST_CONV: out}


def checkpoint_impala(ckpt: dict) -> bool:
    """Whether a checkpoint's policy is this network, the IMPALA CNN and the GRU
    (2026-12-13); one from before has Nature's convs (or the fine ones,
    2026-12-12) and no GRU, which don't load."""
    return FIRST_CONV in ckpt["policy"] and "core.weight_hh_l0" in ckpt["policy"]


# LayerNorm over the 512 features before their ReLU (2026-12-13, the user's): a fresh
# run's features grew ~8x in 100 updates (|h| 10 -> 84), and the policy head used their
# common part as a bias far faster than its own, fire's logit -11 on every frame.
DEFAULT_FEAT_NORM = True


def checkpoint_feat_norm(ckpt: dict) -> bool:
    """Whether a checkpoint's policy normalizes its features (2026-12-13); its weights tell."""
    return any(k.startswith(NORM_PREFIX) for k in ckpt["policy"])


# The map encoder's fine first layer (2026-12-15, the user's): 3x3 convs at stride 2
# (16, 32, 32 channels), where 8x8 at stride 4 (8, 16, 16) stepped 4 pixels at a time
# and a waypoint hop is 5 pixels from the player. New runs and resumed ones build it
# (the old encoder's weights don't fit: it starts fresh, its output at zero).
DEFAULT_MAP_FINE = True


# The map branch's own LayerNorm (2026-12-15, the user's): the map encoder's 512 outputs
# normalized before they are added to the trunk's, so the map enters at a scale of its own
# choosing (the gains, MAP_NORM_LR_MULT x the lr) and not by the trunk's size (~140 against
# the map's ~6-14 then). A run resumed without it measures the gains once, on the first
# batch it acts on (Policy.map_norm_calib): the map's output spread then, so the policy
# acts about as before; a new run starts them at 1.
DEFAULT_MAP_NORM = True
# MAP_NORM_LR_MULT = 10.0   (2026-12-15 12:51 to the next restart: KL 0.031 -> 0.046, clipfrac 0.31, aim kills 0.63 -> 0.40)
# MAP_NORM_LR_MULT = 3.0   (2026-12-15 16:18 to the next restart: the gains moved 0.71 -> 0.76 in 1,300 iterations, settled)
MAP_NORM_LR_MULT = 1.0     # 2026-12-15, the user's: one lr for the whole model; a resumed run takes it (load_optimizer_state)


def checkpoint_map_norm(ckpt: dict) -> bool:
    """Whether a checkpoint's map branch has its own LayerNorm (2026-12-15); its weights tell."""
    return any(k.startswith(MAP_NORM_PREFIX) for k in ckpt["policy"])


def checkpoint_map_fine(ckpt: dict) -> bool:
    """Whether a checkpoint's map encoder is the fine one (2026-12-15); its weights tell."""
    w = ckpt["policy"].get(MAP_PREFIX + "0.weight")
    return w is not None and tuple(w.shape[-2:]) == (3, 3)


def checkpoint_obs_map(ckpt: dict) -> bool:
    """Whether the checkpoint's policy sees the automap (2026-12-03); one
    from before (no obs_map) doesn't."""
    return bool(ckpt.get("obs_map", False))


FIRE_PRIOR = 0.1
N_KEYS = len(KEYS)
MAX_ENT = N_KEYS * float(np.log(2))   # every key a coin flip (ln len(ACTIONS) before 2026-11-28)
_K = {k: i for i, k in enumerate(KEYS)}
# Keys masked off (2026-11-30): their logit pinned to MASK_LOGIT in Policy.forward,
# so they are never pressed (sigmoid ~1e-13) and every user of the logits -- sampling,
# the learner's log-probabilities, entropy, KL, eval -- sees the same distribution; no
# gradient reaches them. CONSULT was, until it left KEYS at the fresh start (2026-11-30).
# MASKED_KEYS = ("CONSULT",)
MASKED_KEYS: tuple = ()
MASK_LOGIT = -30.0


def key_dist(logits: torch.Tensor) -> torch.distributions.Bernoulli:
    """The policy's action distribution (2026-11-28): one independent
    on/off per key (KEYS); a sample's log-probability and entropy are the
    sums over its keys (key_logp, key_entropy)."""
    return torch.distributions.Bernoulli(logits=logits.float())


def key_logp(logits: torch.Tensor, keys: torch.Tensor) -> torch.Tensor:
    return key_dist(logits).log_prob(keys.float()).sum(-1)


def key_entropy(logits: torch.Tensor) -> torch.Tensor:
    return key_dist(logits).entropy().sum(-1)


def key_kl(old: torch.Tensor, new: torch.Tensor) -> torch.Tensor:
    """KL(old || new) between two per-key distributions, exactly (2026-12-19, the user's: not a
    sampled estimate): the keys are independent, so the sum of each key's Bernoulli KL, from
    the logits (log-sigmoids: no overflow at large logits). [..., N_KEYS] -> [...]."""
    old, new = old.float(), new.float()
    ls = nn.functional.logsigmoid
    p = torch.sigmoid(old)
    return (p * (ls(old) - ls(new)) + (1 - p) * (ls(-old) - ls(-new))).sum(-1)


def pack_keys(keys: torch.Tensor) -> torch.Tensor:
    """[N, N_KEYS] 0/1 -> one int a sample, bit i key i (rollout records)."""
    return (keys.long() << torch.arange(N_KEYS, device=keys.device)).sum(-1)


def unpack_keys(bits: torch.Tensor) -> torch.Tensor:
    return ((bits.long()[..., None] >> torch.arange(N_KEYS, device=bits.device)) & 1).float()


def keys_to_actions(keys: torch.Tensor) -> torch.Tensor:
    """[N, N_KEYS] 0/1 -> ACTIONS indices (env.KEYS: opposite keys cancel;
    USE goes with the PRESS keys, 2026-11-29: it
    overrode them before)."""
    k = keys.bool()

    def axis(a, b):
        return (k[:, _K[a]] & ~k[:, _K[b]]).long() + 2 * (k[:, _K[b]] & ~k[:, _K[a]]).long()
    press = 18 * axis("W", "S") + 6 * axis("A", "D") + 2 * axis("L", "R") + k[:, _K["CTRL"]].long()
    # out = torch.where(k[:, _K["USE"]], torch.full_like(press, USE), press)   (USE alone, before 2026-11-29)
    use = torch.where(press == 0, torch.full_like(press, USE), press + (USE_PRESS - 1))
    return torch.where(k[:, _K["USE"]], use, press)
    # return torch.where(k[:, _K["CONSULT"]], torch.full_like(press, CONSULT), out)   (CONSULT won, until 2026-11-30)


def head_prior() -> torch.Tensor:
    """The per-key head's starting biases: CTRL on FIRE_PRIOR of the time
    (2026-11-19; as the CTRL actions' share before), USE (and CONSULT until 2026-11-30) about
    as rare as one action of the old softmax (1 in len(ACTIONS)), the move
    keys even."""
    b = torch.zeros(N_KEYS)
    b[_K["CTRL"]] = float(np.log(FIRE_PRIOR / (1 - FIRE_PRIOR)))
    b[_K["USE"]] = float(-np.log(len(ACTIONS) - 1))
    return b


class Policy(nn.Module):
    """IMPALA CNN -> 512 features -> GRU (CORE) -> action logits; value head on
    the GRU's detached output plus privileged inputs (critic, training only).
    The GRU's state h carries what the policy remembers from one decision to
    the next: zeros at a rollout's start (initial_state), forward() one step,
    forward_seq() a training sequence from its first step's state.

    Map (2026-12-03, obs_map): the observation's last channel is the
    egocentric automap (Engine.automap), read by its own small CNN (map_enc)
    whose output is added to the trunk's 512 before their ReLU. Its last layer
    starts at zero, so a policy initialised from one without the map acts the
    same until training moves it."""

    def __init__(self, n_actions: int = N_KEYS, frames: int = DEFAULT_OBS_FRAMES,
                 obs_size: tuple[int, int] = DEFAULT_OBS_SIZE, depth: bool = DEFAULT_OBS_DEPTH,
                 map: bool = False, offsets: tuple[int, ...] | None = None, gray: tuple[int, ...] | None = None,
                 feat_norm: bool = DEFAULT_FEAT_NORM, map_fine: bool = DEFAULT_MAP_FINE,
                 map_norm: bool = DEFAULT_MAP_NORM):
        super().__init__()
        if offsets is None:     # the default stack, else the last frames decisions (2026-12-06)
            offsets = DEFAULT_OBS_OFFSETS if frames == len(DEFAULT_OBS_OFFSETS) else stack_offsets(frames)
            if gray is None and offsets == DEFAULT_OBS_OFFSETS:
                gray = DEFAULT_OBS_GRAY          # its gray too (2026-12-11)
        frames = len(offsets)
        self.obs_offsets = tuple(offsets)
        self.obs_size = tuple(obs_size)          # (W, H) of each frame
        self.obs_depth = depth
        self.obs_map = map
        self.obs_frames = frames                 # the stack (2026-12-04: 3 for new runs, 4 before)
        self.obs_gray = tuple(gray) if gray is not None and depth else self.obs_offsets   # 2026-12-11
        # channels = frames * (2 if depth else 1)  # [gray, depth] a frame (2026-11-22)   (until 2026-12-11)
        channels = len(stack_channels(self.obs_offsets, depth, self.obs_gray))   # depth a frame, gray for obs_gray's
        self.obs_channels = channels + (1 if map else 0)
        w, h = self.obs_size
        conv_w, conv_h = conv_out(w), conv_out(h)    # the map encoder's
        if conv_w < 1 or conv_h < 1:
            raise ValueError(f"observation size {w}x{h} is too small for the CNN (at least 36x36)")
        imp_w, imp_h = impala_out(w), impala_out(h)
        # self.trunk = nn.Sequential(
        #     layer_init(nn.Conv2d(channels, 32, 8, stride=4)), nn.ReLU(),
        #     layer_init(nn.Conv2d(32, 64, 4, stride=2)), nn.ReLU(),
        #     layer_init(nn.Conv2d(64, 64, 3, stride=1)), nn.ReLU(),
        #     nn.Flatten(),
        #     layer_init(nn.Linear(64 * conv_w * conv_h, 512)), nn.ReLU(),
        # )   (until 2026-12-13)
        c = (channels, *IMPALA_CHANNELS)
        self.trunk = nn.Sequential(
            *[ImpalaStage(c[i], c[i + 1]) for i in range(len(IMPALA_CHANNELS))], nn.ReLU(),
            nn.Flatten(),
            layer_init(nn.Linear(c[-1] * imp_w * imp_h, 512)), nn.ReLU(),   # in = 32 * impala_out(W) * impala_out(H) (32 * 16 * 10 = 5120)
        )
        self.core = nn.GRU(512, CORE, batch_first=True)
        for name, q in self.core.named_parameters():
            if name.startswith("weight"):
                for g in q.data.chunk(3):          # each gate's block (reset, update, new)
                    nn.init.orthogonal_(g)
            else:
                nn.init.zeros_(q)
        # Per key (2026-11-28): N_KEYS logits, one on/off each (key_dist);
        # len(ACTIONS) logits of one softmax before, the CTRL actions' biases
        # set so that they took FIRE_PRIOR in all.
        self.policy_head = layer_init(nn.Linear(CORE, n_actions), std=0.01)
        if n_actions == N_KEYS:
            with torch.no_grad():
                self.policy_head.bias.copy_(head_prior())
        self.value_head = layer_init(nn.Linear(CORE + N_PRIV, 1), std=1.0)
        self.feat_norm = nn.LayerNorm(512) if feat_norm else None   # 2026-12-13 (DEFAULT_FEAT_NORM)
        # Auxiliary gun head (2026-11-28, training only): names the ready gun
        # from the features, supervised by the state line's weapon, so the
        # trunk encodes which gun is up (the policy still acts on frames alone).
        self.gun_head = layer_init(nn.Linear(CORE, N_GUNS), std=0.01)
        # Auxiliary threat head (2026-12-16, the user's; training only): from the GRU's
        # state, whether a threat shows -- a monster on screen within EnvConfig.threat_dist,
        # or the red flash of monster damage -- and the monster's direction and distance,
        # so the policy carries a threat signal of its own to tell fighting from moving on.
        self.threat_head = layer_init(nn.Linear(CORE, N_THREAT), std=0.01)
        self.map_fine = map_fine
        if map and map_fine:
            fw, fh = w, h
            for _ in range(3):
                fw, fh = (fw + 1) // 2, (fh + 1) // 2        # 128 x 80 -> 16 x 10
            self.map_enc = nn.Sequential(
                layer_init(nn.Conv2d(1, 16, 3, stride=2, padding=1)), nn.ReLU(),
                layer_init(nn.Conv2d(16, 32, 3, stride=2, padding=1)), nn.ReLU(),
                layer_init(nn.Conv2d(32, 32, 3, stride=2, padding=1)), nn.ReLU(),
                nn.Flatten(),
                # zero: no effect at the start; with the map norm small, not zero (a norm of
                # zeros passes gradients x 1/sqrt(eps), ~300) -- the norm sets the scale
                layer_init(nn.Linear(32 * fw * fh, 512), std=0.0 if not map_norm else 0.01),
            )
        elif map:   # the coarse one (2026-12-03 to 12-15; checkpoints from then)
            self.map_enc = nn.Sequential(
                layer_init(nn.Conv2d(1, 8, 8, stride=4)), nn.ReLU(),
                layer_init(nn.Conv2d(8, 16, 4, stride=2)), nn.ReLU(),
                layer_init(nn.Conv2d(16, 16, 3, stride=1)), nn.ReLU(),
                nn.Flatten(),
                layer_init(nn.Linear(16 * conv_w * conv_h, 512), std=0.0),   # zero: no effect at the start
            )
        self.map_norm = nn.LayerNorm(512) if map and map_norm else None   # 2026-12-15 (DEFAULT_MAP_NORM)
        self.map_norm_calib = False         # set the gains from the next batch's map output (a resumed run)
        self.map_norm_calibrated = False    # done here, not yet handed to the learner (train.py)

    def features(self, obs: torch.Tensor, bf16: bool = False) -> torch.Tensor:
        x = obs.float() / 255.0
        # if self.obs_map:   (before the feature norm, 2026-12-13)
        #     x, m = x[:, :-1], x[:, -1:]
        #     return self.trunk[-1](self.trunk[:-1](x) + self.map_enc(m))    # the trunk's last ReLU over both
        # return self.trunk(x)
        # if self.obs_map:   (before bf16, 2026-12-13)
        #     x, m = x[:, :-1], x[:, -1:]
        #     pre = self.trunk[:-1](x) + self.map_enc(m)
        # else:
        #     pre = self.trunk[:-1](x)
        m = None
        if self.obs_map:
            x, m = x[:, :-1], x[:, -1:]
        with torch.autocast(x.device.type, dtype=torch.bfloat16, enabled=bf16):
            x = self.trunk[:-2](x)                                       # the convs and their ReLU, flattened
            if m is not None:
                m = self.map_enc[:-1](m)
        pre = self.trunk[-2](x.float())                                  # the linear layers in fp32
        if m is not None:
            # pre = pre + self.map_enc[-1](m.float())   (before the map's own norm, 2026-12-15)
            y = self.map_enc[-1](m.float())
            if self.map_norm is not None:
                if self.map_norm_calib:
                    self.calibrate_map_norm(y)
                y = self.map_norm(y)
            pre = pre + y
        if self.feat_norm is not None:
            pre = self.feat_norm(pre)
        return self.trunk[-1](pre)                                       # the trunk's last ReLU

    def head_logits(self, h: torch.Tensor) -> torch.Tensor:
        logits = self.policy_head(h)
        if MASKED_KEYS and logits.shape[-1] == N_KEYS:
            mask = torch.zeros(N_KEYS, dtype=torch.bool, device=logits.device)
            mask[[_K[k] for k in MASKED_KEYS]] = True
            logits = logits.masked_fill(mask, MASK_LOGIT)
        return logits

    @torch.no_grad()
    def calibrate_map_norm(self, y: torch.Tensor) -> None:
        """The map norm's gains from a batch of the encoder's outputs y [N, 512]:
        their mean spread, so the normalized map comes out about as large as y
        did; bias 0. Once (map_norm_calib), on a resumed run's first batch."""
        s = float(y.float().std(dim=1, unbiased=False).mean())
        if s > 1e-6:
            self.map_norm.weight.fill_(s)
        self.map_norm.bias.zero_()
        self.map_norm_calib, self.map_norm_calibrated = False, True
        print(f"[map norm] gains set to {s:.4f} from {len(y)} maps (the encoder's output spread)")

    def initial_state(self, n: int, device=None) -> torch.Tensor:
        """The GRU's state at a rollout's start: zeros, [n, CORE]."""
        return torch.zeros(n, CORE, device=device)

    def core_step(self, f: torch.Tensor, h: torch.Tensor) -> torch.Tensor:
        """One GRU step, written out (the same weights as self.core, which runs
        the training sequences): what acting and the .onnx export use."""
        gi = nn.functional.linear(f, self.core.weight_ih_l0, self.core.bias_ih_l0)
        gh = nn.functional.linear(h, self.core.weight_hh_l0, self.core.bias_hh_l0)
        ir, iz, i_n = gi.chunk(3, -1)
        hr, hz, hn = gh.chunk(3, -1)
        r, z = torch.sigmoid(ir + hr), torch.sigmoid(iz + hz)
        n = torch.tanh(i_n + r * hn)
        return (1 - z) * n + z * h

    def actor_logits(self, obs: torch.Tensor, h: torch.Tensor | None = None) -> tuple[torch.Tensor, torch.Tensor]:
        """The keys' logits and the next state alone (2026-12-03; the state
        2026-12-13; h None: a start's): what acting needs, and all the .onnx
        export holds (export_onnx.py)."""
        if h is None:
            h = self.initial_state(len(obs), obs.device)
        h = self.core_step(self.features(obs), h)
        return self.head_logits(h), h

    def forward(self, obs: torch.Tensor, priv: torch.Tensor, h: torch.Tensor | None = None, aux: bool = False,
                bf16: bool = False):
        """One decision for a batch: (logits, value, the next state[, gun logits]);
        h None: a start's; bf16: the convs in bf16 (ACT_BF16, 2026-12-15)."""
        if h is None:
            h = self.initial_state(len(obs), obs.device)
        # h = self.core_step(self.features(obs), h)   (fp32 always, before 2026-12-15)
        h = self.core_step(self.features(obs, bf16=bf16), h)
        logits = self.head_logits(h)
        value = self.value_head(torch.cat([h.detach(), priv], dim=1)).squeeze(1)
        if aux:
            return logits, value, h, self.gun_head(h)
        return logits, value, h

    def forward_seq(self, obs: torch.Tensor, priv: torch.Tensor, h0: torch.Tensor, aux: bool = False):
        """Training sequences: obs [B, T, C, H, W], priv [B, T, N_PRIV] from the
        states h0 [B, CORE] -> logits [B, T, keys], value [B, T][, gun logits]."""
        b, t = obs.shape[:2]
        f = self.features(obs.flatten(0, 1), bf16=SEQ_BF16).view(b, t, -1)
        out, _ = self.core(f, h0.unsqueeze(0).contiguous())
        logits = self.head_logits(out)
        value = self.value_head(torch.cat([out.detach(), priv], dim=-1)).squeeze(-1)
        if aux:
            # return logits, value, self.gun_head(out)   (before the threat head, 2026-12-16)
            return logits, value, self.gun_head(out), self.threat_head(out)
        return logits, value


AUX_PREFIX = "gun_head."
THREAT_PREFIX = "threat_head."
MAP_PREFIX = "map_enc."
MAP_NORM_PREFIX = "map_norm."
NORM_PREFIX = "feat_norm."


def load_policy_weights(policy: Policy, weights: dict) -> list[str]:
    """Load weights. From a checkpoint before 2026-11-28, what doesn't fit
    starts fresh: the gun head (missing) and the policy head (a softmax
    over len(ACTIONS), now N_KEYS logits); into a policy with the map, from
    one without it (2026-12-03), the map encoder; into one with the feature
    norm, from one without it (2026-12-13, --init), the norm; into the fine map
    encoder, from the coarse one (2026-12-15), the encoder. Returns the fresh parameters."""
    own = policy.state_dict()
    # fresh = [k for k, v in weights.items()
    #          if k.startswith("policy_head.") and k in own and v.shape != own[k].shape]   (before the fine map encoder, 2026-12-15)
    fresh = [k for k, v in weights.items()
             if k.startswith(("policy_head.", MAP_PREFIX)) and k in own and v.shape != own[k].shape]
    if any(k.startswith(MAP_PREFIX) for k in fresh):    # another map encoder: all of it fresh, its last bias too
        fresh += [k for k in weights if k.startswith(MAP_PREFIX) and k not in fresh]
    res = policy.load_state_dict({k: v for k, v in weights.items() if k not in fresh}, strict=False)
    # bad = [k for k in res.missing_keys if not k.startswith((AUX_PREFIX, MAP_PREFIX, "policy_head."))]   (before 2026-12-13)
    # bad = [k for k in res.missing_keys if not k.startswith((AUX_PREFIX, MAP_PREFIX, NORM_PREFIX, "policy_head."))]   (before the map norm, 2026-12-15)
    # bad = [k for k in res.missing_keys if not k.startswith((AUX_PREFIX, MAP_PREFIX, MAP_NORM_PREFIX, NORM_PREFIX, "policy_head."))]   (before the threat head, 2026-12-16)
    bad = [k for k in res.missing_keys if not k.startswith((AUX_PREFIX, THREAT_PREFIX, MAP_PREFIX, MAP_NORM_PREFIX, NORM_PREFIX,
                                                           "policy_head."))]
    if bad or res.unexpected_keys:
        raise RuntimeError(f"policy weights don't match: missing {bad}, unexpected {res.unexpected_keys}")
    return list(res.missing_keys)


def make_optimizer(policy: Policy, lr: float) -> torch.optim.Optimizer:
    """Adam: the trunk and heads in one group, the gun head in a second, the map
    norm (2026-12-15) in a third at MAP_NORM_LR_MULT x the lr (its "lr_mult"), the
    threat head (2026-12-16) in the last."""
    # main = [q for n, q in policy.named_parameters() if not n.startswith(AUX_PREFIX)]   (before the map norm, 2026-12-15)
    # main = [q for n, q in policy.named_parameters() if not n.startswith((AUX_PREFIX, MAP_NORM_PREFIX))]   (before the threat head, 2026-12-16)
    main = [q for n, q in policy.named_parameters() if not n.startswith((AUX_PREFIX, MAP_NORM_PREFIX, THREAT_PREFIX))]
    opt = torch.optim.Adam(main, lr=lr, eps=1e-5)
    opt.add_param_group({"params": [q for n, q in policy.named_parameters() if n.startswith(AUX_PREFIX)]})
    norm = [q for n, q in policy.named_parameters() if n.startswith(MAP_NORM_PREFIX)]
    if norm:
        opt.add_param_group({"params": norm, "lr": lr * MAP_NORM_LR_MULT, "lr_mult": MAP_NORM_LR_MULT})
    # the threat head's last (2026-12-16): a checkpoint without it gets the group fresh
    opt.add_param_group({"params": [q for n, q in policy.named_parameters() if n.startswith(THREAT_PREFIX)]})
    return opt


def load_optimizer_state(opt: torch.optim.Optimizer, state: dict) -> None:
    """Load a saved Adam state; one saved as a single group (before the gun
    head's group, 2026-11-28) is split, the gun head's moments starting fresh."""
    groups = state["param_groups"]
    # if len(groups) == 1 and len(opt.param_groups) == 2:   (before the map norm's and threat head's groups)
    if len(groups) == 1 and len(opt.param_groups) >= 2:
        ids = list(groups[0]["params"])
        n_main, n_aux = len(opt.param_groups[0]["params"]), len(opt.param_groups[1]["params"])
        # aux = ids[n_main:]   (before the threat head, 2026-12-16: one group's ids past the gun head's are dropped)
        aux = ids[n_main:n_main + n_aux]
        nxt = max(ids, default=-1) + 1
        aux += list(range(nxt, nxt + n_aux - len(aux)))
        state = {"state": state["state"],
                 "param_groups": [{**groups[0], "params": ids[:n_main]}, {**groups[0], "params": aux}]}
    # Groups the saved state lacks (the map norm's, 2026-12-15) start fresh, at the
    # saved main lr times their lr_mult.
    if len(state["param_groups"]) < len(opt.param_groups):
        groups = [dict(g) for g in state["param_groups"]]
        nxt = max((i for g in groups for i in g["params"]), default=-1) + 1
        for g in opt.param_groups[len(groups):]:
            n = len(g["params"])
            groups.append({**{k: v for k, v in g.items() if k != "params"},
                           "lr": groups[0]["lr"] * g.get("lr_mult", 1.0), "params": list(range(nxt, nxt + n))})
            nxt += n
        state = {"state": state["state"], "param_groups": groups}
    # Moments whose shape no longer fits (the policy head, 2026-11-28) start fresh.
    params = [q for g in opt.param_groups for q in g["params"]]
    ids = [i for g in state["param_groups"] for i in g["params"]]
    keep = {i: s for i, q in zip(ids, params) if (s := state["state"].get(i)) is not None
            and all(v.shape == q.shape for k, v in s.items() if k != "step" and torch.is_tensor(v))}
    opt.load_state_dict({"state": keep, "param_groups": state["param_groups"]})
    # A group's lr_mult is the code's, not the saved one (MAP_NORM_LR_MULT 10 -> 3, 2026-12-15):
    # its lr follows from the main group's; its Adam moments stay.
    for g in opt.param_groups[1:]:
        if "lr_mult" in g:
            g["lr_mult"] = MAP_NORM_LR_MULT
            g["lr"] = opt.param_groups[0]["lr"] * MAP_NORM_LR_MULT


def parse_mix(text: str) -> dict[str, int]:
    """--mix "aim=2,waypoint=2,mixed=2" -> {type: groups}, every
    type of env.TYPES present (0 when left out), and "auto" (2026-12-01): the
    drill groups train.py's automix moves between the drills in the mix."""
    from env.env import TYPES
    out = dict.fromkeys(TYPES + ("auto",), 0)
    for part in (p.strip() for p in text.split(",") if p.strip()):
        name, _, n = part.partition("=")
        name = name.strip()
        if name not in out or not n.strip().isdigit():
            raise SystemExit(f"--mix: bad entry {part!r} (types: {', '.join(TYPES)}; e.g. waypoint=2)")
        out[name] = int(n)
    if sum(out.values()) == 0:
        raise SystemExit("--mix: no groups")
    return out


def load_weights(path: str) -> dict:
    return torch.load(path, map_location="cpu", weights_only=False)["policy"]


# ---------------------------------------------------------------------------
# IWADs, maps and group allocation (SPEC.md §7.1)
# ---------------------------------------------------------------------------

def parse_list(s: str) -> list[str]:
    return [x.strip() for x in s.split(",") if x.strip()]


def resolve_iwads(paths: list[str] | None) -> list[str | None]:
    """None stands for the env's default IWAD."""
    return [str(Path(w).resolve()) for w in paths] if paths else [None]


def iwad_label(w: str | None) -> str:
    return Path(w).stem if w else "default"


def env_label(w: str | None, m: str, iwads: list[str | None]) -> str:
    return f"{iwad_label(w)}:{m}" if len(iwads) > 1 else m


def capture_dirs(env_pairs: list, n: int, root: Path) -> list[str | None]:
    """Replay directories for --capture-envs n: the first n envs of each
    IWAD record (groups take the IWADs in rotation, so "the first n envs"
    alone would all be the first IWAD), into root/<IWAD>_<map>/ (2026-11-20;
    root/env<i>_<IWAD>/ before, which kept a moved env's later maps there
    too): an env that moves to another map (set_map) records into that
    map's folder."""
    from env.env import replay_dir_name
    seen: dict = {}
    out = []
    for i, (w, m) in enumerate(env_pairs):
        k = seen.get(w, 0)
        seen[w] = k + 1
        out.append(str(root / replay_dir_name(w, m)) if k < n else None)
    return out


def capture_group_dirs(env_pairs: list, group_types: list[str], group_size: int, types: list[str], n: int,
                       root: Path) -> list[str | None]:
    """Replay directories for --capture-types (2026-12-03): the first n envs of
    the first group of each listed type, into root/<type>/<IWAD>_<map>/ (the
    map's folder follows the env, set_map). A type's first group keeps that
    type through --mix auto=N: automix.reassign frees a type's last groups."""
    from env.env import replay_dir_name
    out: list[str | None] = [None] * len(env_pairs)
    for t in types:
        if t not in group_types:
            raise SystemExit(f"--capture-types: no {t} group in this run's mix")
        g = group_types.index(t)
        for i in range(g * group_size, min(g * group_size + n, (g + 1) * group_size)):
            w, m = env_pairs[i]
            out[i] = str(root / t / replay_dir_name(w, m))
    return out


def all_pairs(iwads: list[str | None], maps: list[str]) -> list[tuple[str | None, str]]:
    """Every IWAD/map pair, map by map with every IWAD on each: E1M1 on
    each IWAD, then E1M2 on each, ..."""
    return [(w, m) for m in maps for w in iwads]


def allocate_groups(iwads: list[str | None], maps: list[str], groups: int,
                    tag: str = "train", rotation: int | None = None,
                    pairs: list | None = None) -> list[tuple[str | None, str]]:
    """Group g -> (iwad, map): pair (rotation * groups + g) of all_pairs,
    wrapping around. Rotation 0 gives group g maps[(g // I) % M] on
    iwads[g % I]; I*M groups cover every pair at once. With fewer groups
    each rotation (MapRotation) moves them on to the next pairs, so every
    pair gets its turn; rotation None (no rotation) warns about the pairs
    no group plays. `pairs`: the pair order to deal from (MapRotation's
    shuffled one), all_pairs' by default."""
    pairs = pairs or all_pairs(iwads, maps)
    r = rotation or 0
    out = [pairs[(r * groups + g) % len(pairs)] for g in range(groups)]
    missing = [env_label(w, m, iwads) for w, m in pairs if (w, m) not in out]
    if missing and rotation is None:
        print(f"[{tag}] warning: {groups} groups don't cover {missing}; use --rotate-every to "
              f"take turns, or --groups {len(pairs)} to train every IWAD/map pair at once")
    return out


# Maps whose exit needs a boss death (E1M8's walls, E2M8/E3M8/E4M6/E4M8
# end the level when the boss dies; Doom II's MAP07 and MAP30): with
# stage 1's --eval (no monsters) they can't be finished, so --maps all skips them.
BOSS_MAPS = {"1 8", "2 8", "3 8", "4 6", "4 8", "7", "30"}
# The drill maps (2026-11-20 until 2026-11-24, removed with the combat drill, their last
# user; the waypoint drill plays every map since): {"DOOM": ["3 2", "1 2"], "FREEDOOM1":
# ["1 8", "4 3"]}, from a survey of every E1-E4 map for the most open area connected to
# the player start with ~400 units of sightline ahead.


# The proj drill's maps (2026-11-23): open space at the start -- OPENSPACE 0.05
# or more (5% of the points 384-1280 units away in sight).
# PROJ_MAPS = {"DOOM": ["1 1", "1 6", "2 9", "3 5", "3 6", "4 3", "4 9"],
#              "FREEDOOM1": ["1 1", "1 2", "1 5", "1 9", "2 1", "2 2", "3 1", "3 2", "3 4",
#                            "4 3", "4 4", "4 5", "4 6", "4 9"]}   (OPENSPACE >= 0.05 alone, before the crowd test)
# The crowd test (2026-11-23): at most 0.35 of the drill's monsters within 256 units
# of a player standing at the start, on average -- islands, ledges and windows
# keep them off (Freedoom E1M9's kind), so the player's own splash is avoidable.
# PROJ_MAPS = {"DOOM": ["1 2", "4 2"], ...}   (E4M2 until 2026-11-27)
PROJ_MAPS = {"DOOM": ["1 2"],                      # E4M1 passed the crowd test but needs moving into position first; E4M2 dropped 2026-11-27: 18 of the run's 21 deaths, a fall then floor damage, -1000 each
             "FREEDOOM1": ["1 4", "1 9", "2 2", "3 2", "3 3"]}


def proj_pairs(iwads: list, skip=()) -> list[tuple]:
    """The (iwad, warp) pairs the proj drill rotates over (PROJ_MAPS), minus
    `skip` (the session's held-out eval maps)."""
    return [(w, m) for w in iwads if w for m in PROJ_MAPS.get(iwad_label(w).upper(), []) if m not in skip]


def balance_iwads(pairs: list[tuple]) -> list[tuple]:
    """(iwad, warp) pairs interleaved IWAD by IWAD, an IWAD with fewer maps cycling
    through them again (2026-12-18, the user's: the proj drill played Freedoom almost
    4x as often as Ultimate Doom), so a rotation over the list gives every IWAD the
    same share; each IWAD's maps keep their order."""
    by: dict = {}
    for w, m in pairs:
        by.setdefault(w, []).append((w, m))
    n = max((len(v) for v in by.values()), default=0)
    return [v[i % len(v)] for i in range(n) for v in by.values()]


# The waypoint drill's maps (2026-12-16, the user's: flat maps, walls and obstacles but
# no elevation or trenches for a policy still learning to follow): a one-off WAD survey
# of every E1-E4 map but the boss maps -- at most 25% of the floor area (damaging floor
# aside) more than 64 units off the main level, and at most 20% of the walkable two-sided
# lines with a drop over 24 units (ledges, pits, trenches); small steps allowed. Their
# waypoint drill reach since iteration 11000: 3.03 a rollout against 2.17 on the other
# 51 maps (reach went with drops at -0.45 across maps, with steps at +0.37). Nine of the
# eleven keep damaging floor (DOOM E3M2 and Freedoom E3M5 have none). Every map before.
WAYPOINT_MAPS = {"DOOM": ["2 3", "2 5", "2 6", "2 9", "3 2", "3 4", "3 5"],
                 "FREEDOOM1": ["2 3", "3 2", "3 5", "4 9"]}


def waypoint_pairs(iwads: list, skip=()) -> list[tuple]:
    """The (iwad, warp) pairs the waypoint drill rotates over (WAYPOINT_MAPS), minus
    `skip` (the session's held-out eval maps)."""
    return [(w, m) for w in iwads if w for m in WAYPOINT_MAPS.get(iwad_label(w).upper(), []) if m not in skip]


# The door drill's maps (2026-11-24): a one-off WAD scan from the player start --
# keyless manual doors reachable without keys or lifts, with a room at least 192
# units across in front, and damaging sectors reachable: Ultimate Doom E4M9 (14
# doors, 10 with room, no damaging floor), E1M5 (12, 6, 5 nukage sectors), E1M2
# (4, 3, none), Freedoom E1M4 (7, 3, none).
# DOOR_MAPS = {"DOOM": ["4 9", "1 5", "1 2"], "FREEDOOM1": ["1 4"]}   (the door drill's, removed 2026-11-29)


# def door_pairs(iwads: list, skip=()) -> list[tuple]:   (the door drill's maps minus the eval maps; removed 2026-11-29)
#     return [(w, m) for w in iwads if w for m in DOOR_MAPS.get(iwad_label(w).upper(), []) if m not in skip]


# --groups default: one group per IWAD/map pair, at most this many (the
# rest take turns, --rotate-every).
FREE_CORES = 2   # logical cores the default group count leaves unused


def available_cores() -> int:
    """Logical cores this process may run on (its CPU affinity)."""
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:            # not Linux
        return os.cpu_count() or 1


def max_default_groups(cores: int | None = None) -> int:
    """The default group count's ceiling: the logical cores minus
    FREE_CORES (at least 1)."""
    return max(1, (available_cores() if cores is None else cores) - FREE_CORES)


def wad_maps(path: str) -> list[str]:
    """The maps in a WAD, as -warp args ("1 1" for E1M1, "1" for MAP01)."""
    import struct
    with open(path, "rb") as f:
        head = f.read(12)
        n, off = struct.unpack_from("<4xii", head)
        f.seek(off)
        d = f.read(16 * n)
    out = []
    for i in range(n):
        name = d[16 * i + 8:16 * i + 16].rstrip(b"\0").decode("ascii", "replace").upper()
        if len(name) == 4 and name[0] == "E" and name[2] == "M" and name[1].isdigit() and name[3].isdigit():
            out.append(f"{name[1]} {name[3]}")
        elif len(name) == 5 and name.startswith("MAP") and name[3:].isdigit():
            out.append(str(int(name[3:])))
    return out


def shared_maps(iwads: list[str | None]) -> tuple[list[str], list[str]]:
    """The maps every IWAD has, in the first IWAD's order, and that IWAD's
    whole map list."""
    from env.engine import DEFAULT_IWAD
    lists = [wad_maps(w or str(DEFAULT_IWAD)) for w in iwads]
    return [m for m in lists[0] if all(m in l for l in lists[1:])], lists[0]


def pick_eval_maps(spec: str, count: int, maps_spec: str, iwads: list[str | None], stage: int,
                   rng: np.random.Generator, tag: str = "train") -> list[str]:
    """--eval-maps: a comma-separated -warp list, '' (no evals), or
    "random": `count` maps drawn with `rng` (a fresh seed each session)
    from the maps every IWAD has, minus the training maps (unless --maps
    is "all", which is chosen after the eval maps and leaves them out)
    and, in stage 1, BOSS_MAPS. Listed in map order."""
    if spec.strip().lower() != "random":
        return parse_list(spec)
    pool, _ = shared_maps(iwads)
    skip = set(BOSS_MAPS) if stage == 1 else set()
    if maps_spec.strip().lower() != "all":
        skip |= set(parse_list(maps_spec))
    pool = [m for m in pool if m not in skip]
    if count <= 0 or not pool:
        print(f"[{tag}] --eval-maps random: no maps to hold out" + ("" if pool else " (none left)")
              + "; evals off")
        return []
    picked = set(rng.choice(len(pool), size=min(count, len(pool)), replace=False).tolist())
    return [m for i, m in enumerate(pool) if i in picked]


def resolve_maps(spec: str, iwads: list[str | None], stage: int, eval_maps: list[str],
                 tag: str = "train") -> list[str]:
    """--maps: a comma-separated -warp list, or "all": every map all the
    IWADs have, minus the held-out eval maps and, in stage 1, BOSS_MAPS."""
    if spec.strip().lower() != "all":
        return parse_list(spec)
    maps, first = shared_maps(iwads)
    skip = set(eval_maps) | (BOSS_MAPS if stage == 1 else set())
    maps = [m for m in maps if m not in skip]
    print(f"[{tag}] --maps all: {len(maps)} maps ({', '.join(maps)}); skipped "
          f"{sorted(skip & set(first))} (held out" + (", boss exits" if stage == 1 else "") + ")")
    return maps


def default_groups(iwads: list, maps: list, cores: int | None = None) -> int:
    """One group per IWAD/map pair, at most the logical cores minus
    FREE_CORES (more pairs than that rotate, MapRotation)."""
    return min(len(iwads) * len(maps), max_default_groups(cores))


class MapRotation:
    """Groups take turns on the IWAD/map pairs when there are more pairs
    than groups: every `every` batches they move on to the next block of
    pairs (allocate_groups' rotation), so all of them get trained. Off
    (one fixed allocation) when the groups cover every pair or every is 0.
    `rng`: shuffle the pair order once (train.py: a fresh seed each
    session), so each session rotates through the pairs in its own order
    and groups get different pairs; None keeps all_pairs' order."""

    def __init__(self, iwads: list, maps: list, groups: int, every: int, tag: str = "train",
                 rng: np.random.Generator | None = None):
        self.iwads, self.maps, self.groups, self.tag = iwads, maps, groups, tag
        self.pairs = all_pairs(iwads, maps)
        if rng is not None:
            self.pairs = [self.pairs[i] for i in rng.permutation(len(self.pairs))]
        self.n_pairs = len(self.pairs)
        self.every = every if every > 0 and groups < self.n_pairs else 0
        self.rotation: int | None = None

    def at(self, batch: int) -> list | None:
        """The group pairs for batch `batch` if they change (the first
        call always returns them), else None."""
        r = batch // self.every if self.every else 0
        if r == self.rotation:
            return None
        self.rotation = r
        return allocate_groups(self.iwads, self.maps, self.groups, self.tag,
                               rotation=r if self.every else None, pairs=self.pairs)


def miss_scale(it: int, ramp: int, start: float) -> float:
    """aim_off and proj_miss's scale at update `it` (--miss-ramp, --miss-start):
    start at 0, rising in a straight line to 1 at `ramp`."""
    if ramp <= 0:
        return 1.0
    return start + (1.0 - start) * min(it / ramp, 1.0)


def move_groups(vec, frontier, budget, old_pairs: list, new_pairs: list) -> list[int]:
    """Move the envs whose (iwad, map) changed: their games restart on the
    new map at the next reset (set_map), and the frontier and tic budget
    follow. Returns the moved envs."""
    by_pair: dict = {}
    for i, (o, n) in enumerate(zip(old_pairs, new_pairs)):
        if o != n:
            by_pair.setdefault(n, []).append(i)
    for (w, m), idx in by_pair.items():
        vec.call(idx, "set_map", (w, m))
    moved = sorted(i for idx in by_pair.values() for i in idx)
    frontier.assign(vec, new_pairs, moved)
    budget.assign(new_pairs)
    return moved


def parse_obs_gray(text: str) -> tuple[int, ...]:
    """--obs-gray "0" -> (0,): the stacked frames that keep their gray channel, the current (0) among them."""
    out = tuple(sorted({int(t) for t in text.split(",") if t.strip()}, reverse=True))
    if 0 not in out or min(out) < 0:
        raise argparse.ArgumentTypeError(f"{text!r}: decisions back, some of --obs-offsets, 0 among them (e.g. 0)")
    return out


def parse_obs_offsets(text: str) -> tuple[int, ...]:
    """--obs-offsets "64,16,4,0" -> (64, 16, 4, 0): oldest first, the current (0) last."""
    out = tuple(int(t) for t in text.split(",") if t.strip())
    if not out or out[-1] != 0 or any(a <= b for a, b in zip(out, out[1:])) or out[0] < 0:
        raise argparse.ArgumentTypeError(f"{text!r}: decisions back, oldest first, ending at 0 (e.g. 64,16,4,0)")
    return out


def add_env_args(p) -> None:
    """Arguments shared by everything that spawns training envs."""
    p.add_argument("--obs-offsets", type=parse_obs_offsets, default=None, metavar="A,B,...,0",
                   help="each stacked frame's decisions back, oldest first (default: a resumed run's own, else "
                        f"{','.join(map(str, DEFAULT_OBS_OFFSETS))}). Given for a run trained on others, its first "
                        "conv is converted (model.convert_stack_weights). eval.py takes it from the checkpoint")
    p.add_argument("--obs-gray", type=parse_obs_gray, default=None, metavar="A,...,0",
                   help="the stacked frames that keep their gray channel beside their depth (default: a resumed "
                        f"run's own, else {','.join(map(str, DEFAULT_OBS_GRAY))}). Given for a run trained on others, "
                        "its first conv is converted (model.convert_stack_weights)")
    p.add_argument("--obs-size", type=parse_obs_size, default=None, metavar="WxH",
                   help="observation frame size, width x height, or just the width, the height then "
                        "keeping the screen's 320x200 aspect (default: a resumed run's own, else "
                        f"{DEFAULT_OBS_SIZE[0]}x{DEFAULT_OBS_SIZE[1]}). A run keeps the size it started "
                        "with: resuming with another size stops. eval.py takes it from the checkpoint")
    p.add_argument("--stage", type=int, choices=[1, 2], default=1,
                   help="1: --combat of the groups fight the map monsters, the rest have them hidden "
                        "(no map monsters at all before 2026-11-18); 2: every group fights. train.py: only untyped resets (eval.py); --mix sets the training groups since 2026-11-20")
    p.add_argument("--combat", type=float, default=0.5,
                   help="stage 1: the share of groups that fight (the rest explore with the map "
                        "monsters hidden; per group, from its seed). train.py: only untyped resets; "
                        "--mix sets the training groups since 2026-11-20")
    p.add_argument("--spawn-tics", type=int, default=0,   # 350 before 2026-11-18: the policy fights now
                   help="mean game tics between practice monsters spawned on screen while exploring "
                        "(-rlspawn: frozen practice monsters; "
                        "0: none, the default)")
    p.add_argument("--item-tics", type=int, default=420,
                   help="mean game tics between practice items (random Diablo loot: weapons, armor...) "
                        "spawned on screen on the way to a portal, to walk to and pick up (-rlitems; 0: none)")
    p.add_argument("--noblit", action=argparse.BooleanOptionalAction, default=True,   # False before 2026-11-19
                   help="launch the games with -noblit: skip the SDL blit nobody sees headless "
                        "(~4x more decisions/s; frames and replays unchanged; the default, --no-noblit to blit)")
    p.add_argument("--nodraw", action=argparse.BooleanOptionalAction, default=False,
                   help="launch the games with -nodraw: no rendering at all (faster still), but the "
                        "observation frame is never drawn, so the policy is blind, and replay "
                        "capture is off (benchmarks only)")
    p.add_argument("--iwads", nargs="+", default=None, metavar="WAD",
                   help="IWADs to train on (default: the env's, Freedoom Phase 1). Group g plays "
                        "maps[(g // I) %% M] on iwads[g %% I]: every map on every IWAD, map by map; "
                        "the default --groups I*M covers every IWAD/map pair")
    p.add_argument("--maps", default="1 1,1 2,1 3,1 4",
                   help="training maps as -warp args, comma-separated, or 'all': every map the IWADs "
                        "share, minus --eval-maps and (stage 1) the boss-exit maps")
    p.add_argument("--rotate-every", type=int, default=10,
                   help="with more IWAD/map pairs than groups: batches a group plays its map before "
                        "the groups move on to the next pairs (0: no rotation, the extra pairs never play)")
    p.add_argument("--eval-maps", default="random",
                   help="held-out maps for evaluation, comma-separated ('' to skip); 'random' (default): "
                        "--eval-count maps drawn fresh each session from the maps every IWAD has, minus "
                        "the training maps and (stage 1) the boss-exit maps")
    p.add_argument("--eval-count", type=int, default=2, help="--eval-maps random: how many maps")
    p.add_argument("--map-seed", type=int, default=None,
                   help="seed for the session's map choices (the --rotate-every order and --eval-maps "
                        "random); default: a fresh one each session, printed and saved in config.json")
    p.add_argument("--eval-episodes", type=int, default=2, help="rollouts per eval map")
    p.add_argument("--skill", type=int, default=2,   # 3 before 2026-11-20
                   help="Doom skill 1-5; 2 places the easy set of monsters (no skill-3 ambush closets) "
                        "at normal damage")
    p.add_argument("--slots-dir", default=None, help="prepared save slots copied into each instance")
    p.add_argument("--slots", default="", help="start slots in --slots-dir, e.g. '3,4,5'")
    p.add_argument("--groups", type=int, default=None,
                   help="GRPO groups (default: one per IWAD/map pair, len(--iwads) x len(--maps), "
                        "at most the logical cores minus 2; with more pairs than groups they take "
                        "turns, --rotate-every)")
    p.add_argument("--group-size", type=int, default=8)
    # p.add_argument("--mix", default="combat=3,waypoint=2,maze=1,mixed=2",   # combat=2,waypoint=2,maze=2,mixed=2 before 2026-11-20
    # p.add_argument("--mix", default="aim=1,proj=1,melee=1,waypoint=2,maze=1,mixed=2",   # the combat drill's 3 groups to aim, proj, melee (2026-11-24)
    # p.add_argument("--mix", default="aim=1,proj=1,melee=1,waypoint=1,maze=2,mixed=2",   # late 2026-11-24
    p.add_argument("--mix", default="aim=1,proj=1,melee=1,waypoint=1,mixed=4",   # 2026-11-29: no maze (its 2 groups to mixed)
                   help="groups per rollout type (2026-11-20; env.TYPES), adding up to --groups (whose default becomes their sum): aim (2026-11-22: the aim drill: one monster ahead at a time, every sector visited from the start, a hitscan gun (pistol, shotgun, chaingun or super shotgun) and a monster that never attacks and takes EnvConfig.aim_drill_damage (10) %% damage; it rotates over the training maps, --maps ('all' for every map), not the drill maps), proj (2026-11-23: the proj drill: a rocket launcher, plasma gun or BFG, 10 monsters 384-1280 units off in any direction that never attack but chase, EnvConfig.proj_drill_damage (10) %% damage, the player's own splash too; it rotates over PROJ_MAPS, the maps with open space at the start, minus the eval maps), waypoint (the waypoint drill: every map, endless waypoints in view, frequent practice items), melee (2026-11-24: the melee drill: the aim drill's world and maps with fists or the chainsaw), id (2026-11-30: scenes in front of map objects), eval (2026-12-18: eval.py's world as a drill: the training maps from their start with their own monsters, any gun, a route of waypoints), mixed (the rotating maps, monsters and waypoints; maze, the rotating maps with monsters hidden and no waypoints, removed 2026-12-18). The drills (the combat drill removed 2026-11-24) rotate over their maps every --rotate-every batches, always start at the map start and end only on the exit or --drill-tics (a death respawns at once at the map start with the same gun, 2026-11-22; it ended them before); mixed rotates over the maps with the frontier and tic budget, and the eval drill keeps a frontier of its own (2026-12-18). Every type has the same reward function. auto=N (2026-12-01, automix.py): N more drill groups moved update by update to the drills (those in --mix) furthest below their own best. E.g. waypoint=8: the waypoint drill alone")
    # p.add_argument("--drill-tics", type=int, default=1050,   (30 s, before 2026-11-26)
    p.add_argument("--drill-tics", type=int, default=525,
                   help="a drill rollout's limit in game tics (combat, aim, proj, melee, waypoint and door; default 15 s; 30 s before 2026-11-26)")
    p.add_argument("--max-tics", type=int, default=525,
                   help="rollout limit in game tics (35/s; default 15 s)")
    p.add_argument("--portal-goal", type=int, default=1,
                   help="a rollout ends (+portal bonus) once it enters this many sectors not yet "
                        "visited -- through a portal; with --frontier the next batch starts beyond it "
                        "(0: rollouts run to the exit, death or --max-tics)")
    p.add_argument("--time-penalty", type=float, default=1 / 3,
                   help="reward lost per game second until the rollout ends, so the faster portal "
                        "crossing wins its group (default 1/3: a point every 3 s)")
    p.add_argument("--waypoints", action=argparse.BooleanOptionalAction, default=True,
                   help="the env sets WAYPOINTs at random points of the current sector, standing in for "
                        "the VLM in production; the clock, fast and look follow them (2026-11-18); "
                        "eval.py --iwad sends them on the same schedule")
    p.add_argument("--eval-max-tics", type=int, default=4200,  # 2100 before 2026-11-18
                   help="held-out eval rollout limit (the training rewards, but no portal or key goal "
                        "ending it early: sectors visited in 120 s, comparable across versions)")
    p.add_argument("--frontier", action=argparse.BooleanOptionalAction, default=True,
                   help="keep progress: every group loads its start from save slot 4; after each "
                        "batch, each map's highest-scoring rollout that made progress saves to slot 5 "
                        "(with its visited sectors) and slots 4 and 5 swap, so the next batch starts "
                        "from it and training moves on portal by portal past the --max-tics limit; an "
                        "exit, or --frontier-patience batches without progress, clears it (slot 4 holds "
                        "the map start again). --no-frontier: always the map start (still slot 4)")
    p.add_argument("--frontier-patience", type=int, default=5,
                   help="batches in a row without progress from a map's frontier, at the full "
                        "--max-tics-cap, before it is cleared (a dead end: back to the map start)")
    p.add_argument("--max-tics-cap", type=int, default=2100,
                   help="per-map tic budget: after a batch where no rollout on a map reaches a new "
                        "sector (or the exit), that map's rollout limit grows by --tics-growth, up to "
                        "this; progress puts it back to --max-tics (cap <= --max-tics: off)")
    p.add_argument("--miss-ramp", type=int, default=100,
                   help="updates over which aim_off and proj_miss grow from --miss-start to full, "
                        "counted from update 0, so a resumed run past it is at full (2026-11-30: a "
                        "fresh policy firing at random was taught never to fire within 10 updates); "
                        "0 turns it off")
    p.add_argument("--miss-start", type=float, default=0.2,
                   help="aim_off and proj_miss's scale at update 0 (--miss-ramp)")
    p.add_argument("--tics-growth", type=float, default=1.5,
                   help="factor the per-map tic budget grows by after a batch without progress")
    p.add_argument("--warmup-max", type=int, default=0,   # 40 before 2026-11-20
                   help="random warm-up actions per group start (0..N, each held for WARMUP_HOLD "
                        "tics), for start-state variety; off by default: with real-time combat "
                        "the random walk got the player hurt or killed before the rollout began")


# ---------------------------------------------------------------------------
# Frontier starts (SPEC.md §5.4): progress kept across the rollout limit
# ---------------------------------------------------------------------------

# Every group loads its start from slot 4 (the env keeps the map start
# there, EnvConfig.bootstrap_slot, until a frontier replaces it); the best
# rollout saves its progress to slot 5, so the start is never overwritten
# mid-batch; then slots 4 and 5 swap on every instance of that map.
FRONTIER_SLOT = 4
SAVE_SLOT = 5
FRONTIER_HP = 0.8   # a progress save needs this share of max HP (2026-11-19)
# The eval drill's frontier (2026-12-18): its starts in slot 3, the one manual slot
# left (0-2 are the Diablo autosaves), so slot 4 stays the map start every other
# drill on the same game loads; its progress saves go through slot 5 like the rest.
EVAL_FRONTIER_SLOT = 3


class Frontier:
    """Per (IWAD, map): the end state of the best rollout so far, as a
    start state. After each batch, the highest-return rollout on a map
    that ended alive, exploring, at FRONTIER_HP of max HP or more, with no
    monster in its sector after the player, short of the exit and with progress
    (a new sector: with a portal goal, through the portal; or a new key,
    which ends a training rollout) -- only the
    highest score -- saves the game to slot 5 (SAVE 5, where it stopped;
    slot 4, the start every group loaded, stays untouched) with its
    visited sectors (VISITED). The save is copied into slot 5 of every
    instance on that map, and then slots 4 and 5 swap there: the
    progress is the next batch's start in slot 4 (the visited list is
    replayed after each load, so the portal it came through is not new),
    and the old start sits in 5. The saves live only in memory and in
    the instances: a new run (a restart, another machine) starts every
    map from its beginning, while the map rotation resumes from the
    checkpoint's iteration. Every group starts from slot 4, so all members of a
    group start from the identical state: the agent moves on portal by
    portal. A batch without
    progress keeps the current start (and grows the map's tic budget,
    TicBudget); `patience` of them in a row at the full budget (a
    dead end) clear the map's frontier, and so does a rollout reaching
    the exit (the level is done): slot 4 holds the map start again for
    the next batch. Every rollout of the batch still runs to its own
    end; an exit stops none of the others.

    start_slot (2026-12-18): the slot the starts are kept in and loaded from (the
    eval drill's EVAL_FRONTIER_SLOT); an env_pairs entry None (a drill group of
    another type) is no part of it."""

    # def __init__(self, enabled: bool, env_pairs: list, tag: str = "train", patience: int = 5):   (before start_slot)
    def __init__(self, enabled: bool, env_pairs: list, tag: str = "train", patience: int = 5,
                 start_slot: int = FRONTIER_SLOT):
        self.enabled, self.tag, self.patience, self.start_slot = enabled, tag, patience, start_slot
        self.labels = self._labels(env_pairs)
        self.data: dict[str, bytes] = {}
        self.visited: dict[str, str | None] = {}
        self.stale: dict[str, int] = {}
        # What the last update did per map, for the rollout log:
        # {label: {"result": saved|exit|stale|kept, "env": i, "stale": n}}.
        self.last: dict[str, dict] = {}

    @staticmethod
    def _labels(env_pairs: list) -> list[str | None]:
        return [f"{iwad_label(p[0])}_{p[1].replace(' ', '_')}" if p is not None else None for p in env_pairs]

    def _envs(self, label: str) -> list[int]:
        return [i for i, l in enumerate(self.labels) if l == label]

    def assign(self, vec, env_pairs: list, moved: list[int]) -> None:
        """The envs now play env_pairs (MapRotation): the moved envs get
        their new map's frontier (kept per map while other maps have their
        turn, so a map picks up where it was left)."""
        self.labels = self._labels(env_pairs)
        for label in set(self.labels[i] for i in moved) - {None}:
            idx = [i for i in moved if self.labels[i] == label]
            if label in self.data:
                vec.call(idx, "install_state", (self.start_slot, self.data[label], self.visited.get(label)))

    def options(self, options: list[dict], G: int) -> list[dict]:
        """Start every group (all G members alike) on a map with a
        frontier from it. The other groups keep their start: the map
        start, in the same slot, unless --slots picked a prepared one."""
        for g in range(len(options) // G):
            if self.enabled and self.labels[g * G] in self.data:
                for o in options[g * G:(g + 1) * G]:
                    o["slot"] = self.start_slot
                    o["frontier"] = True
        return options

    def update(self, vec, recs: list[dict], hold=frozenset()) -> dict:
        """After a batch: save each map's best rollout end state (or clear
        the map's frontier on an exit: every rollout still ran to its own
        end). Returns {label: return saved}.
        A batch without progress on a map in `hold` (its tic budget is
        still growing, TicBudget.growing) doesn't count towards patience."""
        self.last = {}
        if not self.enabled:
            return {}
        saved = {}
        for label in sorted(set(self.labels) - {None}):
            idx = self._envs(label)
            if any(recs[i]["exit"] for i in idx):
                self._clear(vec, label, idx)
                saved[label] = None
                self.last[label] = {"result": "exit", "env": next(i for i in idx if recs[i]["exit"])}
                continue
            ok = [i for i in idx if not recs[i]["death"]
                  and (recs[i]["sectors_gained"] > 0 or recs[i].get("key"))
                  and recs[i]["end_info"].get("mode") == "EXPLORE"
                  and self._safe(recs[i]["end_info"].get("state", {}))]
            data = None
            if ok:
                best = max(ok, key=lambda i: recs[i]["ret"])   # only the highest score is saved
                data = vec.call([best], "save_state", (SAVE_SLOT,))[0]
            if data is None:
                # No progress from this start: keep it, unless it has
                # been a dead end for `patience` batches in a row.
                self.last[label] = {"result": "kept", "stale": self.stale.get(label, 0)}
                if label in self.data and label not in hold:
                    self.stale[label] = self.stale.get(label, 0) + 1
                    self.last[label]["stale"] = self.stale[label]
                    if self.stale[label] >= self.patience:
                        self._clear(vec, label, idx)
                        saved[label] = None
                        self.last[label]["result"] = "stale"
                continue
            visited = vec.call([best], "visited")[0]
            if visited is None and not getattr(self, "_warned", False):
                self._warned = True
                print(f"[{self.tag}] warning: the game sent no VISITED reply (a binary older than "
                      f"2026-11-14? rebuild with scripts/build.sh --release): progress saves carry no "
                      f"visited list, so the portal a rollout came in by counts as new")
            self.data[label], self.visited[label], self.stale[label] = data, visited, 0
            self.last[label] = {"result": "saved", "env": best}
            vec.call(idx, "install_state", (SAVE_SLOT, data, visited))   # the new progress in 5...
            vec.call(idx, "swap_slots", (self.start_slot, SAVE_SLOT))   # ...becomes the start in 4 (start_slot)
            saved[label] = round(recs[best]["ret"], 2)
        return saved

    @staticmethod
    def _safe(s: dict) -> bool:
        """Healthy, not hunted (the state line's hunted: a monster in
        the player's sector targets the player) and not trapped on a damaging
        floor (hurt_trapped, 2026-11-25: a portal goal ended rollouts the tic they
        stepped into a nukage pit, still healthy, and the next batch started there;
        a pool it can walk out of is fine -- hurt_floor, any damaging floor, at first that day)."""
        # return not s.get("hunted") and s.get("hp", 0) >= FRONTIER_HP * (s.get("hp_max") or 100)
        return (not s.get("hunted") and not s.get("hurt_trapped")
                and s.get("hp", 0) >= FRONTIER_HP * (s.get("hp_max") or 100))

    def _clear(self, vec, label: str, idx: list[int]) -> None:
        """Back to the map start: forget the map's frontier everywhere."""
        self.stale.pop(label, None)
        self.visited.pop(label, None)
        if label in self.data:
            del self.data[label]
            vec.call(idx, "install_state", (self.start_slot, None))


class TicBudget:
    """Per (IWAD, map): the rollout limit in game tics. It starts at
    `base` (--max-tics); after a batch where no rollout on the map reached
    a new sector, a new key or the exit, it grows by `growth`, up to `cap`
    (--max-tics-cap), and any progress puts it back to `base`. Progress
    still means getting through a portal (or a key): a longer budget gives the agent
    time to find the path, without rewarding a start that only got near
    one. Not saved: like the progress saves, a new run starts every map
    over, at `base`."""

    def __init__(self, env_pairs: list, base: int, cap: int, growth: float = 1.5):
        self.base, self.cap, self.growth = base, max(cap, base), growth
        self.tics: dict[str, int] = {}
        self._applied: dict[int, int] = {}   # env -> the limit it was last sent
        self.assign(env_pairs)

    def assign(self, env_pairs: list) -> None:
        """The envs now play env_pairs (MapRotation); a map's budget is
        kept while other maps have their turn."""
        self.labels = [f"{iwad_label(w)}_{m.replace(' ', '_')}" for w, m in env_pairs]
        for label in self.labels:
            self.tics.setdefault(label, self.base)

    def _envs(self, label: str) -> list[int]:
        return [i for i, lab in enumerate(self.labels) if lab == label]

    def apply(self, vec) -> None:
        """Before a batch: set each env's map limit where it changed."""
        by_n: dict[int, list[int]] = {}
        for i, label in enumerate(self.labels):
            n = self.tics[label]
            if self._applied.get(i) != n:
                by_n.setdefault(n, []).append(i)
                self._applied[i] = n
        for n, idx in sorted(by_n.items()):
            vec.call(idx, "set_max_tics", (n,))

    def growing(self) -> frozenset:
        """Maps in play whose budget is still below the cap."""
        return frozenset(label for label in self.labels if self.tics[label] < self.cap)

    def update(self, recs: list[dict], cleared=()) -> dict:
        """After a batch: grow or reset each map's budget; a map whose
        frontier was cleared (back to the map start) resets too. Returns
        {label: new limit} for the maps that changed."""
        changed = {}
        for label in sorted(set(self.labels)):
            idx = self._envs(label)
            progress = label in cleared or any(recs[i]["sectors_gained"] > 0 or recs[i]["exit"] or recs[i].get("key")
                                                for i in idx)
            n = self.base if progress else min(self.cap, int(round(self.tics[label] * self.growth)))
            if n != self.tics[label]:
                self.tics[label] = changed[label] = n
        return changed


def check_slots(iwads: list[str | None], slots: list[int]) -> None:
    # Save slots are IWAD-specific (a save loaded under another IWAD's
    # maps is garbage), so they can't be mixed.
    if len(iwads) > 1 and slots:
        sys.exit("--slots can't be combined with several --iwads (save slots are IWAD-specific)")
    if FRONTIER_SLOT in slots or SAVE_SLOT in slots:
        sys.exit(f"--slots can't use slots {FRONTIER_SLOT} or {SAVE_SLOT}: training loads its start from "
                 f"{FRONTIER_SLOT} and saves progress to {SAVE_SLOT}")


# ---------------------------------------------------------------------------
# Atomic files and checkpoints (SPEC.md §7.4)
# ---------------------------------------------------------------------------

def _fsync_dir(d: Path) -> None:
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_torch_save(obj, path: Path) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        torch.save(obj, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


# CKPT_NAME = "doom-runner.pt"   (here until 2026-12-03; envmake.py's now, imported above)


def save_checkpoint(path: Path, state: dict) -> None:
    atomic_torch_save(state, path)


def load_latest_checkpoint(run_dir: Path, quiet: bool = False) -> dict | None:
    """run_dir's checkpoint (CKPT_NAME); None when there is none.
    Exits if the checkpoint can't be loaded: a silent fresh start would
    replace it (and the Hub's copy) at the next save."""
    for tmp in run_dir.glob("*.pt.tmp"):
        tmp.unlink(missing_ok=True)       # interrupted write
    path = run_dir / CKPT_NAME
    if not path.exists():
        return None
    try:
        ckpt = torch.load(path, map_location="cpu", weights_only=False)
    except Exception as e:
        sys.exit(f"[ckpt] cannot load {path}: {e}; move it aside to start this run directory fresh")
    if not quiet:
        print(f"[ckpt] resuming from {path} (iteration {ckpt['iteration']})")
    return ckpt


def rng_state(sampler: np.random.Generator | None = None) -> dict:
    return {
        "python": random.getstate(),
        "numpy": np.random.get_state(),
        "torch": torch.get_rng_state(),
        "cuda": torch.cuda.get_rng_state_all() if torch.cuda.is_available() else None,
        "sampler": sampler.bit_generator.state if sampler is not None else None,
    }


def restore_rng(state: dict, sampler: np.random.Generator | None = None) -> None:
    random.setstate(state["python"])
    np.random.set_state(state["numpy"])
    torch.set_rng_state(state["torch"])
    if state.get("cuda") is not None and torch.cuda.is_available():
        torch.cuda.set_rng_state_all(state["cuda"])
    if sampler is not None and state.get("sampler") is not None:
        sampler.bit_generator.state = state["sampler"]
