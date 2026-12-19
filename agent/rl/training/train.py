#!/usr/bin/env python3
"""GRPO trainer for the DiabloDoom level runner, single box (SPEC.md §6,
§7.1, §7.4).

Each iteration runs `groups` GRPO groups of `group_size` rollouts. Every
rollout in a group starts from the same state (same map, save slot,
RNG seed and warm-up actions) and differs only through sampled actions.
Every decision gets a group-normalized process advantage: per-step
rewards summed from each step onward, less the group's baseline, plus
the step's own one-off rewards. The policy is updated with the clipped-ratio loss
for a few epochs per batch. The value head (critic, with privileged
HP/exit-distance inputs) is trained alongside on detached features, so
it never shapes the policy during GRPO; Phase 6 PPO will need it.

This runs rollouts and updates in one process, strictly alternating
(--overlap plays the next batch during the update); rollout.py has the
rollout and held-out eval pieces, learn.py the update.

Usage (from agent/rl):
    .venv/bin/python training/train.py --run-dir runs/stage1                # stage 1
    .venv/bin/python training/train.py --run-dir runs/stage1                # resumes; 100 more updates each run (--more)
    .venv/bin/python training/train.py --stage 2 --run-dir runs/stage2 \\
        --init runs/stage1/doom-runner.pt
    .venv/bin/python training/train.py --iwads FREEDOOM1.WAD DOOM.WAD --groups 8   # two IWADs
    .venv/bin/python training/train.py --run-dir runs/stage1 --hub-repo user/name  # resume from / push to the Hub
"""

from __future__ import annotations

import argparse
import copy
import json
import secrets
import signal
import sys
import threading
import time
from pathlib import Path

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # agent/rl: model, drive, env (training/, 2026-12-02)

from model import (Frontier, MapRotation, TicBudget, add_env_args, all_pairs, balance_iwads, EVAL_FRONTIER_SLOT, capture_dirs, capture_group_dirs, check_slots, proj_pairs, waypoint_pairs,
                   load_policy_weights, parse_mix, CORE, SEQ_LEN, SEQ_BF16,
                   FREE_CORES, available_cores, default_groups, env_label, miss_scale, move_groups,
                   pick_eval_maps, resolve_maps,
                   iwad_label, run_env, resolve_iwads, rng_state,
                   save_checkpoint, load_latest_checkpoint, CKPT_NAME)
from automix import AutoMix, reassign
from hub import HubUploader, add_hub_args, hub_pull
from export_onnx import try_export_checkpoint  # noqa: E402  (agent/rl, 2026-12-03)
from env import cleanup_stale  # noqa: E402  (model.py put env on sys.path)
from env.vector import GroupVecEnv  # noqa: E402
from rollout import (heldout_eval, make_heldout_vec, nvtx, print_eval, print_eval_delta, run_rollouts, sample_group_options,
                  write_rollout_log)
from env.env import RewardConfig  # noqa: E402
from learn import (GRAD_WINDOW, add_learn_args, build_batch, chain_gamma_tic, group_advantages, print_train, setup_learner,
                   term_advantages, train_metrics, training_health, policy_update, redundant_pairs)


def parse_args():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--run-dir", default="runs/grpo")
    add_env_args(p)
    add_hub_args(p)
    add_learn_args(p)
    p.set_defaults(iterations=None)
    p.add_argument("--more", type=int, default=100,
                   help="without --iterations: train this many updates past the newest checkpoint "
                        "(a fresh run: this many in all)")
    p.add_argument("--eval-every", type=int, default=0,
                   help="also a held-out eval every N updates; 0 (default): only at the start and end of "
                        "the run (--eval-maps '' turns evals off; nothing in training reads them)")
    # p.add_argument("--overlap", action="store_true", ...)   (off by default until 2026-12-17)
    p.add_argument("--overlap", action=argparse.BooleanOptionalAction, default=True,
                   help="update on the GPU while the games play the next batch with the weights from "
                        "before the update (batches one version old; the clipped ratio allows for it); "
                        "default on (2026-12-17), --no-overlap plays and updates in turn")
    p.add_argument("--capture-envs", type=int, default=0,
                   help="training envs per IWAD (the first of each) that record continuous replay "
                        "segments into <run-dir>/replays/env<i>_<IWAD>/ (default 0: none; "
                        "train.sh --capture sets 1)")
    p.add_argument("--capture-types", default="",
                   help="comma-separated rollout types (e.g. waypoint,id) whose first group records instead: "
                        "--capture-envs of its envs (1 when 0) into <run-dir>/replays/<type>/<IWAD>_<map>/ "
                        "(2026-12-03; --capture-envs alone takes the first envs of each IWAD, the first groups)")
    # p.add_argument("--eval-type", choices=("maze", "mixed"), default="mixed", ...)   (maze removed 2026-12-18)
    p.add_argument("--eval-type", choices=("mixed",), default="mixed",
                   help="the held-out eval's rollout type (2026-12-03): mixed, the map's monsters and waypoints "
                        "(the mixed rollouts' frontier placement); maze, monsters hidden and no waypoints, every "
                        "eval before 2026-12-03, went with the maze type (2026-12-18)")
    p.add_argument("--onnx", action=argparse.BooleanOptionalAction, default=True,
                   help="write the policy as doom-runner.onnx beside the checkpoint with each Hub push and at the "
                        "end, uploaded with it (export_onnx.py; skipped with a warning without the export extra)")
    p.add_argument("--capture-eval", action="store_true",
                   help="also record the eval envs (<run-dir>/replays/eval<i>/)")
    p.add_argument("--auto-mix-every", type=int, default=10,
                   help="updates between --mix auto=N decisions (the groups follow by credit every update)")
    p.add_argument("--auto-mix-window", type=int, default=20,
                   help="updates --mix auto=N averages each key metric over")
    p.add_argument("--auto-mix-deadzone", type=float, default=0.25,
                   help="--mix auto=N: a drill under its best by less than this share isn't in need (window noise)")
    p.add_argument("--auto-mix-cap", type=int, default=2,
                   help="--mix auto=N: the most auto groups one drill can take")
    return p.parse_args()


# DRILL_ORDER = ("aim", "proj", "melee", "waypoint", "id")   (before the eval drill, 2026-12-18)
DRILL_ORDER = ("aim", "proj", "melee", "waypoint", "id", "eval")   # the drill groups' order after mixed
DEFAULT_GROUPS = 8      # --groups' default (2026-11-26; 16 earlier that day; the --mix sum before)


def scale_mix(mix: dict[str, int], groups: int) -> dict[str, int]:
    """--mix's groups scaled to add up to `groups` (2026-11-26): each type
    its share, rounded by largest remainder, at least 1 for a type in the mix."""
    present = {t: n for t, n in mix.items() if n > 0}
    if groups < len(present):
        raise SystemExit(f"--groups {groups} is fewer than the {len(present)} types in --mix")
    total = sum(present.values())
    exact = {t: n * groups / total for t, n in present.items()}
    out = {t: max(1, int(x)) for t, x in exact.items()}
    while sum(out.values()) < groups:
        t = max(exact, key=lambda t: exact[t] - out[t])
        out[t] += 1
    while sum(out.values()) > groups:
        t = max((t for t in out if out[t] > 1), key=lambda t: out[t] - exact[t])
        out[t] -= 1
    return {t: out.get(t, 0) for t in mix}


def labels_of(env_pairs: list, iwads: list, n_reg: int) -> list[str]:
    """Each env's label for the logs: its IWAD and map, with "DRILL:" in
    front for the drill groups' envs (from n_reg on)."""
    return [("" if i < n_reg else "DRILL:") + env_label(w, m, iwads) for i, (w, m) in enumerate(env_pairs)]


class OffsetVec:
    """vec.call on envs counted from `base` (2026-12-18: the drill envs, for the eval
    drill's Frontier, which counts its envs from 0)."""

    def __init__(self, vec, base: int):
        self.vec, self.base = vec, base

    def call(self, idx, name, args=()):
        return self.vec.call([i + self.base for i in idx], name, args)


def format_duration(seconds: float) -> str:
    """A wall-clock duration as h:mm:ss (days added past 24 hours)."""
    s = int(round(seconds))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return (f"{d}d " if d else "") + f"{h}:{m:02d}:{s:02d}"


def main():
    t_start = time.time()
    args = parse_args()
    run_dir = Path(args.run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    device = torch.device(args.device)
    slots = [int(s) for s in args.slots.split(",") if s.strip()]
    iwads = resolve_iwads(args.iwads)
    # The session's map choices: a fresh seed each session unless
    # --map-seed fixes it (saved in config.json below, so it can be rerun).
    if args.map_seed is None:
        args.map_seed = secrets.randbelow(2 ** 31)
    map_rng = np.random.default_rng(args.map_seed)
    eval_maps = pick_eval_maps(args.eval_maps, args.eval_count, args.maps, iwads, args.stage, map_rng)
    maps = resolve_maps(args.maps, iwads, args.stage, eval_maps)
    # Rollout types (--mix, 2026-11-20): the rotating groups (maze, mixed)
    # first, then the drills (combat, waypoint), rotating over the drill maps
    # outside the rotation, frontier and tic budget.
    mix = parse_mix(args.mix)
    # if args.groups is None:
    #     args.groups = sum(mix.values())
    # elif args.groups != sum(mix.values()):
    #     raise SystemExit(f"--mix {args.mix} adds up to {sum(mix.values())} groups, not --groups {args.groups}")
    # (before 2026-11-26: --groups defaulted to the mix's sum, and had to match it)
    # --groups defaults to DEFAULT_GROUPS (2026-11-26); --mix gives the shares,
    # scaled to --groups when they add up to something else.
    if args.groups is None:
        args.groups = DEFAULT_GROUPS
    if args.groups != sum(mix.values()):
        mix = scale_mix(mix, args.groups)
        args.mix = ",".join(f"{t}={n}" for t, n in mix.items() if n)
        print(f"[train] --mix scaled to {args.groups} groups: {args.mix}")
    G, groups = args.group_size, args.groups
    n_envs = G * groups
    check_slots(iwads, slots)
    if mix["eval"] and EVAL_FRONTIER_SLOT in slots:
        raise SystemExit(f"--slots can't use slot {EVAL_FRONTIER_SLOT} with the eval drill: its frontier starts load from it")
    # rot_types = [t for t in ("maze", "mixed") for _ in range(mix[t])]   (maze removed 2026-12-18)
    rot_types = [t for t in ("mixed",) for _ in range(mix[t])]
    # drill_types = [t for t in ("combat", "aim", "proj", "waypoint") for _ in range(mix[t])]
    # drill_types = [t for t in ("combat", "aim", "proj", "waypoint", "door") for _ in range(mix[t])]   (before melee)
    # drill_types = [t for t in ("combat", "aim", "proj", "melee", "waypoint", "door") for _ in range(mix[t])]   (the combat drill removed 2026-11-24)
    # drill_types = [t for t in ("aim", "proj", "melee", "waypoint", "door") for _ in range(mix[t])]   (the door drill removed 2026-11-29)
    # drill_types = [t for t in ("aim", "proj", "melee", "waypoint") for _ in range(mix[t])]   (before the id drill, 2026-11-30)
    drill_types = [t for t in DRILL_ORDER for _ in range(mix[t])]
    # --mix auto=N (automix.py, 2026-12-01): N more drill groups whose types
    # change update by update; the maze and mixed groups stay as --mix has them.
    automix = None
    if mix["auto"]:
        if not drill_types:
            raise SystemExit(f"--mix {args.mix}: auto groups need a drill ({', '.join(DRILL_ORDER)}) to go to")
        automix = AutoMix({t: mix[t] for t in DRILL_ORDER if mix[t]}, mix["auto"], window=args.auto_mix_window,
                          every=args.auto_mix_every, deadzone=args.auto_mix_deadzone, cap=args.auto_mix_cap)
        drill_types = [t for t, n in automix.start().items() for _ in range(n)]
    group_types = rot_types + drill_types
    # dpairs = drill_pairs(iwads)            # the drill maps (model.DRILL_MAPS; the combat drill's, removed 2026-11-24)
    # The aim drill (2026-11-22): every training map (--maps; 'all' for every
    # map), shuffled once, not only the drill maps (all drills did before).
    apairs = all_pairs(iwads, maps)
    apairs = [apairs[i] for i in np.random.default_rng(args.map_seed + 1).permutation(len(apairs))]
    # The proj drill (2026-11-23): the maps with open space at the start
    # (model.PROJ_MAPS), any episode, minus the eval maps, shuffled once.
    ppairs = proj_pairs(iwads, eval_maps)
    ppairs = [ppairs[i] for i in np.random.default_rng(args.map_seed + 2).permutation(len(ppairs))]
    # The waypoint drill (2026-11-24): every map the IWADs share (--maps all,
    # whatever --maps is), minus the eval and (stage 1) boss-exit maps, shuffled once;
    # the drill maps before.
    # wpairs = all_pairs(iwads, resolve_maps("all", iwads, args.stage, eval_maps)) if "waypoint" in drill_types else []   (every map, until 2026-12-16)
    # The flat maps (model.WAYPOINT_MAPS, 2026-12-16, the user's), minus the eval maps.
    wpairs = waypoint_pairs(iwads, eval_maps) if "waypoint" in drill_types else []
    wpairs = [wpairs[i] for i in np.random.default_rng(args.map_seed + 3).permutation(len(wpairs))]
    # pairs_of = {"combat": dpairs, "waypoint": dpairs, "aim": apairs, "proj": ppairs}
    # The door drill (2026-11-24): model.DOOR_MAPS minus the eval maps, shuffled once.
    # (removed 2026-11-29: door_pairs(iwads, eval_maps), shuffled with --map-seed + 4)
    # The melee drill (2026-11-24): the aim drill's maps (--maps), its own shuffle.
    mpairs = all_pairs(iwads, maps)
    mpairs = [mpairs[i] for i in np.random.default_rng(args.map_seed + 5).permutation(len(mpairs))]
    # pairs_of = {"combat": dpairs, "waypoint": wpairs, "aim": apairs, "proj": ppairs, "door": opairs, "melee": mpairs}
    # pairs_of = {"waypoint": wpairs, "aim": apairs, "proj": ppairs, "door": opairs, "melee": mpairs}   (before 2026-11-29)
    # The id drill (2026-11-30): every map (the waypoint drill's until 2026-12-16), its own shuffle.
    rpairs = all_pairs(iwads, resolve_maps("all", iwads, args.stage, eval_maps)) if "id" in drill_types else []
    rpairs = [rpairs[i] for i in np.random.default_rng(args.map_seed + 6).permutation(len(rpairs))]
    # pairs_of = {"waypoint": wpairs, "aim": apairs, "proj": ppairs, "melee": mpairs}   (before the id drill)
    # The eval drill (2026-12-18): the training maps (--maps), from their start as eval's, its own shuffle.
    epairs = all_pairs(iwads, maps)
    epairs = [epairs[i] for i in np.random.default_rng(args.map_seed + 7).permutation(len(epairs))]
    # pairs_of = {"waypoint": wpairs, "aim": apairs, "proj": ppairs, "melee": mpairs, "id": rpairs}   (before the eval drill)
    pairs_of = {"waypoint": wpairs, "aim": apairs, "proj": ppairs, "melee": mpairs, "id": rpairs, "eval": epairs}
    # Every drill's IWADs the same share whatever filtered its maps (2026-12-18, the user's:
    # the proj drill played Freedoom almost 4x as often as Ultimate Doom, the waypoint
    # drill Ultimate Doom almost 2x): IWADs interleaved, one with fewer maps cycling them.
    pairs_of = {t: balance_iwads(v) for t, v in pairs_of.items()}
    if "proj" in drill_types and not ppairs:
        raise SystemExit(f"--mix {args.mix}: the proj drill needs an IWAD with PROJ_MAPS in --iwads (DOOM, FREEDOOM1)")
    if "waypoint" in drill_types and not wpairs:
        raise SystemExit(f"--mix {args.mix}: the waypoint drill needs an IWAD with WAYPOINT_MAPS in --iwads (DOOM, FREEDOOM1)")
    # if any(t != "aim" for t in drill_types) and not dpairs:   (before the proj drill)
    # if any(t in ("combat", "waypoint") for t in drill_types) and not dpairs:   (before the waypoint drill's every map)
    D = len(drill_types)
    n_reg_groups, n_reg = groups - D, G * (groups - D)
    # Drills only (no maze or mixed group): a placeholder rotation no env plays.
    rotation = MapRotation(iwads, maps if n_reg_groups else maps[:1], max(n_reg_groups, 1),
                           args.rotate_every if n_reg_groups else 0, rng=map_rng)

    # SIGTERM (the execution environment stopping) -> clean shutdown;
    # the last checkpoint is at the previous update boundary.
    # Only the first one: a second (nsys and supervisors resend it) would
    # interrupt the shutdown itself and leave the games running.
    def on_sigterm(signum, frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_sigterm)
    cleanup_stale()

    # --hub-repo: the repo's checkpoint joins run_dir's, so the newest of
    # the two is resumed below.
    if args.hub_repo and args.hub_download:
        hub_pull(args.hub_repo, run_dir)
    elif args.hub_repo:
        print(f"[hub] --no-hub-download: not pulling from {args.hub_repo}")

    sampler = np.random.default_rng(args.seed)
    policy, optimizer, ref, start_it, total_steps, total_tics, run_id = \
        setup_learner(args, run_dir, device, sampler)
    # --iterations is the run's total number of updates; without it, each
    # run of this script adds --more updates (100) to what's there.
    if args.iterations is None:
        args.iterations = start_it + args.more
    if start_it >= args.iterations:
        print(f"[train] {run_dir} already has {start_it} updates (--iterations {args.iterations}); "
              f"nothing to do: pass a higher --iterations, or leave it out to train --more ({args.more}) more")

    group_pairs = rotation.at(start_it)     # a resumed run picks up its rotation
    if automix is not None:                 # a resumed run picks up its mix state too
        ck = load_latest_checkpoint(run_dir, quiet=True)
        if ck is not None and ck.get("automix"):
            automix.load_state_dict(ck["automix"])
        del ck
    hub = HubUploader(args.hub_repo, run_dir) if args.hub_repo and args.hub_upload else None
    onnx_warned: list = []                  # --onnx: the missing-extra warning once
    if args.hub_repo and not args.hub_upload:
        print(f"[hub] --no-hub-upload: not pushing to {args.hub_repo}")
    saved_it = None                         # the last iteration saved by this run
    (run_dir / "config.json").write_text(json.dumps({**vars(args), "run_id": run_id}, indent=2))
    n_params = sum(p.numel() for p in policy.parameters())
    print(f"[train] run {run_id}: {n_envs} envs ({groups} groups x {G}), stage {args.stage}, "
          f"maps {maps}, eval {eval_maps}, {n_params / 1e6:.2f}M params, "
          f"obs {args.obs_size[0]}x{args.obs_size[1]} {'gray + depth' if args.obs_depth else 'gray'}"
          f" x{args.obs_frames} {list(args.obs_offsets)} back (gray {list(args.obs_gray)}){' + map' if args.obs_map else ''}, "
          f"IMPALA CNN{' + feature norm' if args.feat_norm else ''} + GRU {CORE} (sequences of {SEQ_LEN}{', convs in bf16' if SEQ_BF16 else ''}), "
          f"device {device}, map seed {args.map_seed}")
    print(f"[train] iwads {[iwad_label(w) for w in iwads]}; groups: "
          f"{[env_label(w, m, iwads) for w, m in group_pairs] if n_reg_groups else 'drills only'}")
    if rotation.every:
        print(f"[train] {rotation.n_pairs} IWAD/map pairs, {groups} groups: they move on to the next "
              f"pairs every {rotation.every} batches (a full cycle is "
              f"{-(-rotation.n_pairs // groups) * rotation.every} batches)")

    def drill_at(it: int) -> list:
        """Each drill group's (iwad, warp) at batch `it`: the drill maps in
        turn, moving on one every --rotate-every batches."""
        r = it // args.rotate_every if args.rotate_every else 0
        # return [dpairs[(d + r) % len(dpairs)] for d in range(D)] if D else []   (before the aim drill's maps)
        return [pairs_of[t][(d + r) % len(pairs_of[t])] for d, t in enumerate(drill_types)]
    drill_now = drill_at(start_it)
    drill_r = start_it // args.rotate_every if args.rotate_every else 0   # drill_at's rotation step
    pair_sets = {t: set(v) for t, v in pairs_of.items()}
    env_pairs = [group_pairs[i // G] for i in range(n_reg)] + [drill_now[i // G] for i in range(n_envs - n_reg)]
    replays = run_dir / "replays"
    if args.capture_types:
        captures = capture_group_dirs(env_pairs, group_types, G, [t for t in args.capture_types.split(",") if t],
                                      args.capture_envs or 1, replays)
    else:
        captures = capture_dirs(env_pairs, args.capture_envs, replays)
    vec = GroupVecEnv([run_env(args, slots, w, m, captures[i]) for i, (w, m) in enumerate(env_pairs)])
    eval_vec = None
    if eval_maps and start_it < args.iterations:
        eval_vec, eval_labels = make_heldout_vec(iwads, eval_maps, args, slots,
                                                 replays if args.capture_eval else None)
    metrics_f = open(run_dir / "metrics.jsonl", "a")
    # One row per training rollout, for debugging (rollout.rollout_log_rows).
    rollouts_f = open(run_dir / "rollouts.jsonl", "a")
    env_labels = labels_of(env_pairs, iwads, n_reg)
    if D:
        vec.call(list(range(n_reg, n_envs)), "set_max_tics", (args.drill_tics,))
    # print(f"[train] groups by type: {mix}" + (f"; the drills rotate over "
    #       f"{[env_label(w, m, iwads) for w, m in dpairs]} (aim: {len(apairs)} training maps; proj: {len(ppairs)} open maps), "
    #       f"{args.drill_tics} tics a rollout" if D else ""))   (dpairs went with the combat drill, 2026-11-24)
    print(f"[train] groups by type: {mix}" + (f"; the drills rotate over their maps ("
          + ", ".join(f"{t}: {len(set(pairs_of[t]))}" for t in dict.fromkeys(drill_types)) + " IWAD/map pairs), "
          f"{args.drill_tics} tics a rollout" if D else ""))

    eval_busy = False   # an eval was interrupted: its games still have requests in flight

    def evaluate(it: int):
        nonlocal eval_busy
        eval_busy = True
        out = {"iteration": it, "kind": "eval", **heldout_eval(eval_vec, eval_labels, policy, device, args.eval_type)}
        eval_busy = False
        metrics_f.write(json.dumps(out) + "\n")
        metrics_f.flush()
        print_eval(it, out)
        return out

    # --overlap: the games act with a frozen copy of the policy, refreshed
    # after each update, so the next batch can be played while the GPU
    # trains on the current one.
    actor = policy
    if args.overlap:
        actor = copy.deepcopy(policy)
        actor.requires_grad_(False)

    # Frontier starts: each map's best rollout end state so far.
    frontier = Frontier(args.frontier, env_pairs[:n_reg], patience=args.frontier_patience)
    budget = TicBudget(env_pairs[:n_reg], args.max_tics, args.max_tics_cap, args.tics_growth)
    # The eval drill's frontier (2026-12-18, the user's): its groups go on from where an
    # earlier eval drill rollout on the map got to, as the rotating groups do, kept in
    # slot 3 so every other drill on the game still loads the map start from slot 4.
    # Its envs are the drill envs; a group of another type is None.
    dvec = OffsetVec(vec, n_reg)
    efront = Frontier(args.frontier, [None] * (n_envs - n_reg), tag="eval drill",
                      patience=args.frontier_patience, start_slot=EVAL_FRONTIER_SLOT)
    eval_now: list = [None] * (n_envs - n_reg)       # each drill env's eval drill map, None in another drill
    if n_reg:
        print(f"[train] rollout limit {args.max_tics} tics per map, growing x{args.tics_growth} after a batch "
              f"without progress, up to {budget.cap}")

    miss_now = 1.0                          # the envs' miss scale (their default)

    def play(it: int) -> tuple[list[dict], float]:
        """The batch for update `it`."""
        nonlocal group_pairs, env_pairs, env_labels, drill_now, miss_now, drill_types, group_types, drill_r, eval_now
        t = time.time()
        alloc = None
        if automix is not None:             # --mix auto=N: this batch's drill groups by type
            alloc = automix.allocate()
            new_types = reassign(drill_types, alloc, DRILL_ORDER)   # as few groups as possible change type
            if new_types != drill_types:
                drill_types, group_types = new_types, rot_types + new_types
        k = miss_scale(it, getattr(args, "miss_ramp", 0), getattr(args, "miss_start", 1.0))
        if k != miss_now:                   # the miss ramp (--miss-ramp): every env, from this batch
            vec.call(list(range(n_envs)), "set_miss_scale", (k,))
            miss_now = k
        r = it // args.rotate_every if args.rotate_every else 0
        if r != drill_r:                    # the rotation: every drill group moves on
            new_drill, drill_r = drill_at(it), r
        else:                               # a group whose type changed keeps its map if the new type has it
            new_drill = [drill_now[d] if drill_now[d] in pair_sets[t_] else pairs_of[t_][(d + r) % len(pairs_of[t_])]
                         for d, t_ in enumerate(drill_types)]
        if new_drill != drill_now:          # the drill groups move on to the next drill maps
            for d, (w, m) in enumerate(new_drill):
                idx = list(range(n_reg + d * G, n_reg + (d + 1) * G))
                if (w, m) != drill_now[d]:
                    vec.call(idx, "set_map", (w, m))
            drill_now = new_drill
            env_pairs = env_pairs[:n_reg] + [drill_now[i // G] for i in range(n_envs - n_reg)]
            env_labels = labels_of(env_pairs, iwads, n_reg)
            print(f"[train] drills now on {[env_label(w, m, iwads) for w, m in drill_now]}")
        new = rotation.at(it)
        if new is not None and n_reg:
            pairs = [new[i // G] for i in range(n_reg)]
            moved = move_groups(vec, frontier, budget, env_pairs[:n_reg], pairs)
            group_pairs, env_pairs = new, pairs + env_pairs[n_reg:]
            env_labels = labels_of(env_pairs, iwads, n_reg)
            print(f"[train] rotation {rotation.rotation}: groups now play "
                  f"{[env_label(w, m, iwads) for w, m in group_pairs]} ({len(moved)} envs restart)")
        # The eval drill's groups: their map's frontier installed where a group has just
        # come to it (a new map, or another type before; set_map drops installed saves).
        now = [env_pairs[n_reg + i] if drill_types[i // G] == "eval" else None for i in range(n_envs - n_reg)]
        efront.assign(dvec, now, [i for i, (a, b) in enumerate(zip(eval_now, now)) if b is not None and a != b])
        eval_now = now
        options = frontier.options(sample_group_options(sampler, n_reg_groups, G, slots, args.warmup_max),
                                   G)
        dopts = []
        # for d in range(D):                  # the drills: the map start, every time   (before the eval drill's frontier)
        for d in range(D):                  # the drills: the map start (the eval drill: its frontier, if any)
            seed = int(sampler.integers(256))
            dopts += [{"seed": seed, "group": n_reg_groups + d} for _ in range(G)]
        options += efront.options(dopts, G)
        for i, o in enumerate(options):
            o["type"] = group_types[i // G]
        budget.apply(vec)
        with nvtx("rollout"):
            recs = run_rollouts(vec, actor, device, options)
        if actor is not policy and actor.map_norm_calibrated:
            # The map norm's gains, set from this batch (a resumed run's first, 2026-12-15):
            # the learner takes the actor's, so the update starts from the policy that played.
            policy.map_norm.load_state_dict(actor.map_norm.state_dict())
            policy.map_norm_calib, actor.map_norm_calibrated = False, False
        for i, r in enumerate(recs):
            r["iwad"] = iwad_label(env_pairs[i][0])
            r["frontier"] = bool(options[i].get("frontier"))
        # Before the next reset: every game is still where its rollout ended.
        saved = frontier.update(vec, recs[:n_reg], hold=budget.growing())
        recs[0]["frontier_saved"] = saved
        recs[0]["eval_frontier_saved"] = efront.update(dvec, recs[n_reg:])   # the eval drill's (2026-12-18)
        if rotation.every:
            recs[0]["groups"] = [env_label(w, m, iwads) for w, m in group_pairs]
        if alloc is not None:
            recs[0]["auto_mix"] = alloc
        changed = budget.update(recs[:n_reg], cleared={k for k, v in saved.items() if v is None})
        if changed:
            print(f"[train] rollout limit (tics): {changed}")
        # write_rollout_log(rollouts_f, recs, options, env_labels, frontier, iteration=it)   (before the eval drill's frontier)
        write_rollout_log(rollouts_f, recs, options, env_labels, [(frontier, 0), (efront, n_reg)], iteration=it)
        return recs, time.time() - t

    # Held-out evals: one at the start of the run and one at the end, whose
    # difference is printed per IWAD and map; --eval-every N adds more.
    first_eval = last_eval = None
    upd_thread = None   # --overlap: the update running in the background
    unhealthy = None    # why training stopped (learn.training_health): no save, no upload
    grad_recent: list[float] = []   # healthy updates' grad_norm_max (the relative check)
    cos_hist: dict[str, list[float]] = {}   # reward-term pair -> gradient cosines (the conflict check)
    flagged: set[str] = set()               # pairs the redundancy warning named at the last check
    mix_printed = dict(automix.shares) if automix is not None else None   # --mix auto=N's last printed shares

    def end_of_run_eval(last: dict, done_it: int) -> dict:
        """The eval after done_it updates (unless one just ran) and the
        start-to-end delta."""
        if last["iteration"] != done_it:
            last = evaluate(done_it)
        print_eval_delta(first_eval, last)
        return last

    def timed_update(batch) -> dict:
        """One update, its wall time in upd["update_s"] (NVTX "update")."""
        t = time.perf_counter()
        with nvtx("update"):
            upd = policy_update(policy, optimizer, ref, batch, args, device) if batch is not None else {}
        return {**upd, "update_s": time.perf_counter() - t}

    try:
        if eval_vec is not None:
            first_eval = last_eval = evaluate(start_it)
        ahead = None        # --overlap: the next batch, played during the last update
        for it in range(start_it, args.iterations):
            t0 = time.time()
            if ahead is None:
                (recs, t_roll), lag = play(it), 0
            else:
                (recs, t_roll), lag = ahead, 1
                ahead = None

            with nvtx("batch"):
                scales: list = []
                advs, collapsed = group_advantages([recs[g * G:(g + 1) * G] for g in range(groups)],
                                                   scales=scales,
                                                   chain_gamma=chain_gamma_tic(getattr(args, "chain_horizon", 0.0)))
                term_adv = None
                if args.conflict_every > 0 and it % args.conflict_every == 0:
                    with nvtx("term_advantages"):
                        term_adv = term_advantages([recs[g * G:(g + 1) * G] for g in range(groups)],
                                                   advs, RewardConfig().immediate,
                                                   chain_gamma=chain_gamma_tic(getattr(args, "chain_horizon", 0.0)))
                batch = build_batch(recs, advs, args.gamma_tic)
                if batch is not None and term_adv:
                    batch["term_adv"] = term_adv
            # What a checkpoint for this update must hold: the RNGs as they
            # are before the next batch is drawn and played, so a restart
            # (which discards a batch in flight) replays the same starts.
            rng = rng_state(sampler)
            if args.overlap and it + 1 < args.iterations:
                box: dict = {}

                def run_update():
                    try:
                        box["upd"] = timed_update(batch)
                    except BaseException as e:      # re-raised on the main thread
                        box["err"] = e
                th = upd_thread = threading.Thread(target=run_update, daemon=True)
                th.start()
                ahead = play(it + 1)                # still the pre-update weights
                th.join()
                if "err" in box:
                    raise box["err"]
                upd = box["upd"]
                # The update used only the CPU generator (minibatch order);
                # the rollouts the CUDA one, so keep the update's CPU state.
                rng["torch"] = torch.get_rng_state()
            else:
                upd = timed_update(batch)
                rng = rng_state(sampler)
            if actor is not policy:
                actor.load_state_dict(policy.state_dict())
            t_all = time.time() - t0

            batch = None    # free the batch's frames before the next one is played
            m = train_metrics(recs, groups, collapsed)   # drill rollouts too (marked in rollouts.jsonl)
            if scales:
                m["adv_scale"] = float(np.mean(scales))   # points per unit of advantage (2026-11-21)
            total_steps += m["steps"]
            total_tics += m["tics"]
            # Rollout wall time by phase (rollout.run_rollouts): env steps (the
            # workers and games), policy forward passes, resets, bookkeeping.
            timing = recs[0].get("timing", {})
            m = {"iteration": it, "kind": "train", **m,
                 "total_steps": total_steps, "total_tics": total_tics,
                 "sps": m["steps"] / t_roll, "rollout_s": t_roll, "iter_s": t_all, "lag": lag,
                 **timing, **upd}
            for pair, c in upd.get("term_cos", {}).items():
                cos_hist[pair] = (cos_hist.get(pair, []) + [c])[-max(args.conflict_window, args.redundant_window, 1):]
            unhealthy = training_health(upd, args, grad_recent, cos_hist)
            if upd.get("term_cos"):           # a check this update: redundant pairs (a warning)
                red = redundant_pairs(cos_hist, args)
                if red:
                    m["redundant"] = red
                for pair in sorted(set(red) - flagged):
                    print(f"[train] redundant? {pair.replace('|', ' and ')}: gradient cosine {red[pair]:+.2f} "
                          f"averaged over the last {args.redundant_window} checks (--redundant-cos "
                          f"{args.redundant_cos:g}); consider merging them")
                flagged = set(red)
            if automix is not None:
                automix.observe(recs[n_reg:])
                m["mix"] = recs[0].get("auto_mix")             # the groups this batch played
                m["mix_health"] = {k: round(h, 3) for k, h in automix.health.items()}
                if automix.seen % automix.every == 0 and automix.shares != mix_printed:
                    mix_printed = dict(automix.shares)
                    print("[train] auto mix: groups a batch " + ", ".join(
                        f"{k} {automix.base[k] + v:.1f}" for k, v in automix.shares.items()) + " (health " + ", ".join(
                        f"{k} {h:.2f}" for k, h in automix.health.items()) + ")")
                warn = automix.warning()
                if warn:
                    print(f"[train] {warn}")
            if unhealthy:
                m["stopped"] = unhealthy
            elif upd.get("grad_norm_max") is not None:
                grad_recent = (grad_recent + [upd["grad_norm_max"]])[-GRAD_WINDOW:]
            metrics_f.write(json.dumps(m) + "\n")
            metrics_f.flush()
            print_train(it, m, upd, f" ({m['sps']:.0f}/s) {t_all:.1f}s"
                        + (f" [env {timing['env_s']:.1f}s policy {timing['policy_s']:.1f}s "
                           f"update {upd.get('update_s', 0.0):.1f}s]" if timing else ""))
            if unhealthy:
                # This update's weights are never saved, and nothing more is
                # uploaded (an upload already running, of an earlier
                # checkpoint that passed this check, finishes).
                print(f"[train] stopping: {unhealthy}. Iteration {it} is not saved and nothing is "
                      f"uploaded; the last checkpoint is "
                      + (f"iteration {saved_it}" if saved_it is not None else "from before this run"))
                break

            ckpt_path = run_dir / CKPT_NAME
            save_checkpoint(ckpt_path, {
                "policy": policy.state_dict(), "optimizer": optimizer.state_dict(),
                "iteration": it, "total_steps": total_steps, "total_tics": total_tics,
                "rng": rng, "run_id": run_id, "ref": args.ref, "args": vars(args),
                "obs_size": list(args.obs_size), "obs_depth": args.obs_depth, "obs_map": args.obs_map,
                "obs_frames": args.obs_frames, "obs_offsets": list(args.obs_offsets), "obs_gray": list(args.obs_gray),
                "automix": automix.state_dict() if automix is not None else None,
            })
            saved_it = it
            if hub is not None and args.hub_every > 0 and (it + 1) % args.hub_every == 0:
                if args.onnx and not hub.busy():    # the .onnx of this checkpoint goes up with it
                    try_export_checkpoint(ckpt_path, onnx_warned)
                if not hub.push(ckpt_path, it):
                    print(f"[hub] iteration {hub.it} is still uploading; skipped iteration {it}")

            if eval_vec is not None and args.eval_every > 0 and (it + 1) % args.eval_every == 0:
                last_eval = evaluate(it + 1)
        if eval_vec is not None and saved_it is not None and not unhealthy:
            last_eval = end_of_run_eval(last_eval, saved_it + 1)
    except KeyboardInterrupt:
        # Ctrl-C (or SIGTERM): still the end-of-run eval, of the last saved
        # checkpoint -- the policy in memory may be part-way through an
        # update, so its weights are reloaded from that checkpoint first.
        msg = "[train] interrupted; the last checkpoint is at the previous update boundary"
        if eval_vec is None:
            print(msg)
        elif eval_busy or first_eval is None:
            print(msg + "; no end-of-run eval (interrupted during an eval)")
        elif saved_it is None:
            print(msg + "; no end-of-run eval (no update finished)")
        else:
            print(msg + f"; end-of-run eval of that checkpoint (iteration {saved_it}; Ctrl-C again to skip it)")
            try:
                if upd_thread is not None:
                    upd_thread.join()       # --overlap: let a background update finish first
                ckpt = torch.load(run_dir / CKPT_NAME, map_location=device, weights_only=False)
                load_policy_weights(policy, ckpt["policy"])
                # the checkpoint's own iteration: an interrupt between its
                # write and saved_it's update would leave saved_it behind
                last_eval = end_of_run_eval(last_eval, ckpt["iteration"] + 1)
            except KeyboardInterrupt:
                print("[train] end-of-run eval skipped")
            except Exception as e:          # e.g. the games were stopped too (SIGTERM to the group)
                print(f"[train] end-of-run eval failed: {e!r}")
    finally:
        metrics_f.close()
        rollouts_f.close()
        vec.close()
        if eval_vec is not None:
            eval_vec.close()
        if args.onnx and saved_it is not None and not unhealthy:
            try_export_checkpoint(run_dir / CKPT_NAME, onnx_warned)
        if hub is not None:
            if unhealthy:
                hub.finish(None, None)      # wait for a running upload; start none
            else:
                hub.finish(run_dir / CKPT_NAME if saved_it is not None else None, saved_it)
        done = 0 if saved_it is None else saved_it + 1 - start_it
        print(f"[train] run took {format_duration(time.time() - t_start)} ({done} update{'' if done == 1 else 's'} this run)")
    if unhealthy:
        sys.exit(1)


if __name__ == "__main__":
    main()
