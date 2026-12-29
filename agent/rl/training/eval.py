#!/usr/bin/env python3
"""Evaluate a trained policy, printed to the console. Two modes:

Both modes always run without map monsters or turn-based combat (stage 1, --eval).

Training-style eval (the default). Every training IWAD/map pair (--iwads x
--maps, as train.py resolves them) plays --group-size rollouts with the
training env and rewards: the --max-tics rollout limit, ended early by the
portal and key goals, from training's random group starts (slot, seed and
warm-up, from --seed). When there are more pairs than --groups (default:
the logical cores minus 2), they take turns, --groups pairs at a time, like
training's map rotation. Each game gets a window (no sound; it runs as fast
as it can) unless --headless. Prints one line per pair and an overall line
in the [it] line's terms (return, sectors, exit, death, steps).

Watching it play (--iwad PATH). Launches a normal game on that IWAD file,
with its map monsters (2026-11-18, the policy fights now; --no-monsters:
none, --eval, as before), run as training runs it (--lockstep, the default
since 2026-11-20: -rlenv, one decision a tic, paced to 35 tics a second, no
sound, the gun and its kit as every rollout starts with; the game closes at
the end), or with --no-lockstep under
-rldrive (control and output only: the game runs in real time with its
window and sound, and publishes a decision whenever it is ready for input,
without waiting). At each decision the frame is turned into the same 4-frame
stack the policy was trained on (its --obs-size, from the checkpoint), the policy picks an action, and
the matching driver command is sent. The drive stops when the level's exit
is reached, the player dies, combat starts (turn-based only), or after
--max-decisions; Ctrl-C stops it too. (The policy has no CONSULT since
2026-11-30: the harness, not the policy, calls the VLM.) Then a
summary is printed (drive_summary): the level, why it stopped, decisions
and game time, sectors gained, exit, death, health, keys, distance, and
the policy's action use; with --no-lockstep the game is left running for
you to play on or close, unless --quit-at-end. Every --threat-every game
seconds a [threat] line puts the threat head's guess (threat, monster in
view, its side and distance) beside the game's monster in view and the
damaging floor's distance (2026-12-16).

Nothing is trained, saved or uploaded. The policy: --checkpoint, else
--hub-repo's doom-runner.pt, else the newest local runs/*/doom-runner.pt.

Usage (from agent/rl; ./eval.sh does the setup):
    .venv/bin/python training/eval.py --checkpoint runs/stage1/doom-runner.pt --iwads ../../wad/*/*.WAD
    .venv/bin/python training/eval.py --hub-repo user/name --max-tics 2100 --headless
    .venv/bin/python training/eval.py --iwad ../../wad/UltimateDoom/DOOM.WAD --maps "1 2" --temperature 0.5
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path

import numpy as np
import torch

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # agent/rl: model, drive, env (training/, 2026-12-02)

from model import (Policy, add_env_args, load_weights, THREAT_PREFIX, avatar_args, check_slots, default_groups, env_label,
                   parse_list, resolve_iwads, resolve_maps, run_env)
from hub import add_hub_args, hub_fetch_checkpoint
from env import Engine, EngineConfig, action_name, cleanup_stale  # noqa: E402
from env.env import EnvConfig, has, net  # noqa: E402
from env.vector import GroupVecEnv  # noqa: E402
from rollout import run_rollouts, sample_group_options  # noqa: E402
from drive import DriveConfig, default_checkpoint, drive, load_policy  # noqa: E402  (drive.py, 2026-12-02)
from autowaypoint import AutoWaypoints  # noqa: E402  (drive.py's automatic waypoints until 2026-12-03)

HERE = Path(__file__).resolve().parents[1]     # agent/rl (eval.py in training/, 2026-12-02)


def parse_args():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_env_args(p)
    add_hub_args(p)
    # --maps for both modes (2026-12-19, the user's; watching took --warp before): the training-style
    # eval's levels, default 1 1..1 4, or the one level to watch, default 1 1.
    p.set_defaults(maps=None)
    for a in p._actions:
        if a.dest == "maps":
            a.help = ("levels as -warp args (\"1 3\": E1M3), comma-separated, or 'all': every map the IWADs share "
                      "minus the boss-exit maps; the training-style eval plays each on every IWAD (default "
                      "1 1,1 2,1 3,1 4); watching (--iwad) plays one (default 1 1)")
    p.add_argument("--checkpoint", default=None, help="policy checkpoint (default: --hub-repo's, else the "
                                                      "newest local runs/*/doom-runner.pt)")
    p.add_argument("--seed", type=int, default=None,
                   help="group starts, action sampling and the gun (default: from the clock, printed "
                        "so a run can be repeated; 0 before 2026-11-19)")
    # p.add_argument("--waypoint-mode", choices=("corner", "random"), default="corner",   (before 2026-12-19)
    p.add_argument("--waypoint-mode", choices=("exit", "corner", "random"), default="exit",
                   help="where --waypoints go (2026-11-29): exit (default since 2026-12-19, the eval drill's), "
                        "a route to the level's exit by the walking path, first to a key the player lacks "
                        "that opens the way, else to the nearest unvisited room (WAYPOINTS ROUTE EXIT); "
                        "corner, a route -- the engine's WAYPOINTS "
                        "ROUTE: the turns of the walking path to the nearest unvisited room, at most 384 units "
                        "apart and past a closed door blocking it, only the current one drawn, the nearest one "
                        "still reachable when the player falls off course, a new route once the room is "
                        "visited; random, a random point of a neighbouring sector, as training's untyped "
                        "rollouts (WAYPOINT RANDOM)")
    p.add_argument("--temperature", type=float, default=1.0,
                   help="sample each key on or off at temperature T: 1 as trained (default), lower is more "
                        "decisive, 0 presses each key whose chance is over half")
    p.add_argument("--headless", action=argparse.BooleanOptionalAction, default=False,
                   help="no game windows (and no sound) (default: a window per game; in the training-style "
                        "eval no sound, running as fast as it can, --group-size x --groups at a time)")
    p.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    w = p.add_argument_group("watching it play (--iwad)")
    w.add_argument("--iwad", default=None, metavar="PATH",
                   help="watch the policy play this IWAD file (map monsters on; --no-monsters) instead of the "
                        "training-style eval")
    # w.add_argument("--warp", default="1 1", help="level, as -warp args (default: E1M1)")   (2026-12-19, the user's: --maps for both modes)
    w.add_argument("--monsters", action=argparse.BooleanOptionalAction, default=True,
                   help="the map's monsters (default; 2026-11-18, none before: the policy fights "
                        "now), or none (--no-monsters: --eval)")
    w.add_argument("--on-death", choices=["respawn", "stop"], default="respawn",
                   help="when the player dies: respawn and play on with a new gun (default; "
                        "2026-11-18), or stop driving")
    # --on-consult ignore / skip / stop: removed with the CONSULT key, 2026-11-30.
    w.add_argument("--lockstep", action=argparse.BooleanOptionalAction, default=True,
                   help="run the game as training does (2026-11-20): -rlenv, one decision a tic, each key "
                        "held for that tic, the 4 frames 4 tics in a row, paced to 35 tics a second, no "
                        "sound; --no-lockstep: -rldrive, a real-time game with sound that doesn't wait for "
                        "the policy (keys held until the next action)")
    w.add_argument("--fullscreen", action="store_true",
                   help="launch the game fullscreen (default: a window with --lockstep, the game config's "
                        "setting with --no-lockstep)")
    w.add_argument("--max-decisions", type=int, default=0, help="stop after this many decisions (0: no limit)")
    w.add_argument("--delay", type=float, default=0.0, help="seconds to wait before each action, for watching")
    w.add_argument("--quit-at-end", action="store_true", help="quit the game when the drive ends")
    w.add_argument("--give-gun", action=argparse.BooleanOptionalAction, default=True,
                   help="start with a random gun (or fists) and the strength gear it needs, as every "
                        "training rollout does (GIVEGUN)")
    w.add_argument("--gun-kit", action=argparse.BooleanOptionalAction, default=True,
                   help="with --give-gun, the gear kit training gives with it (GIVEGUN ... KIT, 2026-11-20); "
                        "it empties the player's other equipment slots first")
    w.add_argument("--gun-seed", type=int, default=None,
                   help="the GIVEGUN seed (default: --seed, itself from the clock by default)")
    w.add_argument("--threat-every", type=float, default=1.0, metavar="SECONDS",
                   help="log the threat head's guess beside the game's truth every this many game seconds (0: never)")
    return p.parse_args()


# ---------------------------------------------------------------------------
# The policy
# ---------------------------------------------------------------------------

def find_checkpoint(args) -> Path:
    ckpt = Path(args.checkpoint) if args.checkpoint else None
    if ckpt is None and args.hub_repo:
        ckpt = hub_fetch_checkpoint(args.hub_repo, HERE / "runs" / "hub-play")
        if ckpt is None:
            print("[eval] using the newest local checkpoint instead")
    if ckpt is None:
        ckpt = default_checkpoint()
    if ckpt is None or not ckpt.exists():
        raise SystemExit("no checkpoint: pass --checkpoint or --hub-repo, or train first (./train.sh)")
    return ckpt


# ---------------------------------------------------------------------------
# Training-style eval
# ---------------------------------------------------------------------------

def pair_line(label: str, recs: list[dict], width: int) -> str:
    def mean(k):
        return float(np.mean([r[k] for r in recs]))
    rets = [r["ret"] for r in recs]
    spawned = sum(r.get("items", [0, 0])[0] for r in recs)
    picked = sum(r.get("items", [0, 0])[1] for r in recs)
    return (f"  {label:<{width}}  ret {np.mean(rets):7.2f} ±{np.std(rets):5.2f}  "
            f"sectors {mean('sectors_gained'):5.2f}  exit {mean('exit'):.2f}  "
            f"death {mean('death'):.2f}  steps {mean('len'):6.0f}  tics {mean('rollout_tics'):5.0f}  "
            + (f"items {picked}/{spawned}  " if spawned else "") + f"({len(recs)} rollouts)")


def rollouts(args, ckpt: Path, policy: Policy, device: torch.device) -> None:
    t0 = time.time()
    if not args.headless and (args.noblit or args.nodraw):
        if args.nodraw:   # --noblit is the default, so only --nodraw is worth a line
            print("[eval] windows: --noblit / --nodraw ignored (they would leave the windows black)")
        args.noblit = args.nodraw = False
    if args.stage != 1:
        print(f"[eval] --stage {args.stage} ignored: eval runs stage 1 (--combat of the groups fight)")
        args.stage = 1
    slots = [int(s) for s in args.slots.split(",") if s.strip()]
    iwads = resolve_iwads(args.iwads)
    check_slots(iwads, slots)
    # maps = resolve_maps(args.maps, iwads, args.stage, [])   (before --maps' per-mode default, 2026-12-19)
    maps = resolve_maps(args.maps or "1 1,1 2,1 3,1 4", iwads, args.stage, [])
    pairs = [(w, m) for m in maps for w in iwads]
    groups = args.groups or default_groups(iwads, maps)
    G = args.group_size
    labels = [env_label(w, m, iwads) for w, m in pairs]
    print(f"[eval] {ckpt}: {len(pairs)} IWAD/map pairs x {G} rollouts, {args.max_tics} tics each "
          f"(ended early by the portal goal {args.portal_goal} and keys), {groups} pairs at a time, "
          f"stage {args.stage}, seed {args.seed}, temperature {args.temperature:g}, device {device}, "
          f"{'headless' if args.headless else f'{groups * G} windows at a time'}")
    cleanup_stale()
    sampler = np.random.default_rng(args.seed)
    results: dict[str, list[dict]] = {}
    width = max(len(l) for l in labels + ["all"])
    for start in range(0, len(pairs), groups):
        chunk = pairs[start:start + groups]
        vec = GroupVecEnv([run_env(args, slots, w, m) for w, m in chunk for _ in range(G)])
        try:
            recs = run_rollouts(vec, policy, device,
                                sample_group_options(sampler, len(chunk), G, slots, args.warmup_max),
                                temperature=args.temperature)
        finally:
            vec.close()
        for j, label in enumerate(labels[start:start + groups]):
            results[label] = recs[j * G:(j + 1) * G]
            print(pair_line(label, results[label], width), flush=True)
    every = [r for rs in results.values() for r in rs]
    print(pair_line("all", every, width))
    acts = np.bincount(np.concatenate([np.asarray(r["act"], dtype=np.int64) for r in every]))
    top = top_actions(acts, 6)
    print("[eval] top actions: " + ", ".join(f"{a} {c / acts.sum():.0%}" for c, a in top))
    print(f"[eval] took {time.time() - t0:.0f} s")


# ---------------------------------------------------------------------------
# Watching it play (--iwad)
# ---------------------------------------------------------------------------

def top_actions(counts: np.ndarray, n: int) -> list[tuple[int, str]]:
    """The n most frequent decisions, by name (opposites cancelled): (count, name)."""
    by: dict = {}
    for a, c in enumerate(counts):
        if c:
            by[action_name(a)] = by.get(action_name(a), 0) + int(c)
    return sorted(((c, a) for a, c in by.items()), reverse=True)[:n]


def drive_summary(ckpt, level: str, why: str, n: int, counts: np.ndarray, tics: int,
                  dist: float, first: dict, last: dict, practice: dict | None = None) -> list[str]:
    """The end-of-drive stats: what was reached, how long it took, how far
    the player got, and how the policy used its actions (shares of the
    decisions sent: an action, e.g. FORWARD, counts for every decision that holds
    it)."""
    def share(pred) -> float:
        tot = counts.sum()
        return sum(c for a, c in enumerate(counts) if pred(a)) / tot if tot else 0.0
    # (held_keys over the old table's PRESS strings until 2026-12-28: counts are by decision now, bit i ACTIONS[i])
    sectors = last.get("sectors", 0) - first.get("sectors", 0)
    held = last.get("keys", 0) or 0
    key_names = [c for bit, c in ((1, "blue"), (2, "yellow"), (4, "red")) if held & bit]
    top = top_actions(counts, 5)
    secs = tics / 35.0
    return [
        f"[eval] {ckpt}",
        f"[eval] level {level}: {why}",
        f"[eval]   decisions {n}, game time {secs:.1f} s ({tics} tics)",
        f"[eval]   sectors gained {sectors:+d}"
        + (f" ({sectors / secs * 60:.1f} a minute)" if secs > 0 else "")
        + f", exit {'yes' if why == 'reached the exit' else 'no'}"
        + f", died {'yes' if last.get('dead') else 'no'}",
        f"[eval]   health {first.get('hp', '?')} -> {last.get('hp', '?')}, "
        f"keys {', '.join(key_names) if key_names else 'none'}, "
        f"distance {dist:.0f} units" + (f" ({dist / secs:.0f} a second)" if secs > 0 else ""),
        f"[eval]   forward {share(lambda a: has(a, 'FORWARD')):.0%}  back {share(lambda a: has(a, 'BACK')):.0%}  "
        f"strafe {share(lambda a: has(a, 'STRAFE_LEFT') or has(a, 'STRAFE_RIGHT')):.0%}  "
        f"turn L {share(lambda a: has(a, 'TURN_LEFT')):.0%}  turn R {share(lambda a: has(a, 'TURN_RIGHT')):.0%}  "
        f"fire {share(lambda a: has(a, 'FIRE')):.0%}  "
        f"idle {share(lambda a: net(a) == 0):.0%}  USE {int(sum(c for a, c in enumerate(counts) if has(a, 'USE')))}",
        "[eval]   top actions: " + ", ".join(f"{a} {c / counts.sum():.0%}" for c, a in top),
    ] + ([f"[eval]   practice: monsters seen {practice['seen']}; "
          f"items picked {practice['picked']}/{practice['spawned']}, uniques {practice['uniques']}"] if practice else [])


def threat_line(t: np.ndarray, d: dict, reach: int) -> str:
    """One [threat] line: the threat head's raw outputs t ([threat, in view] logits,
    sin, cos, distance as info["threat"] has them) beside the decision's state d."""
    sig = lambda x: 1.0 / (1.0 + np.exp(-float(x)))
    side = lambda a: f"{'L' if a >= 0 else 'R'}{abs(a):.0f}"
    p_threat, p_view = sig(t[0]), sig(t[1])
    head = f"threat {p_threat:.2f} view {p_view:.2f}"
    if p_view >= 0.5:
        far = float(np.expm1(np.clip(t[4], 0.0, 2.0) * np.log1p(reach)))
        head += f" {side(np.degrees(np.arctan2(t[2], t[3])))} ~{far:.0f}"
    vd, rel = d.get("view_foe_dist", -1), d.get("view_foe_rel")
    if vd is not None and vd >= 0 and rel is not None:
        game = f"in view {side(rel)} {vd:.0f}" + ("" if vd <= reach else f" (past {reach})")
    elif (d.get("foe_dist") or -1) >= 0 and d.get("foe_rel") is not None:
        game = f"none in view, nearest {side((d['foe_rel'] + 180.0) % 360.0 - 180.0)} {d['foe_dist']:.0f}"
    else:
        game = "no monster in sight"
    hd = d.get("hurt_dist")
    if hd is not None and hd >= 0:
        game += f", damaging floor {hd}"     # the threat's floor ramp (2026-12-16)
    return f"[threat] head: {head} | game: {game}"


class ThreatLog:
    """--threat-every: a forward hook keeps the threat head's output of the
    policy's last decision; as DriveConfig.before_action (then, the hook it
    wraps) it logs threat_line every so many game tics."""

    def __init__(self, policy: Policy, every: float, then=None, log=print):
        self.tics = max(1, round(every * 35))
        self.then, self.log, self.out, self.last = then, log, None, None
        self.reach = EnvConfig().threat_dist
        policy.register_forward_hook(self._keep)

    def _keep(self, mod, inp, out):
        with torch.no_grad():
            self.out = mod.threat_head(out[2][:1].float()).cpu().numpy()[0]

    def __call__(self, d: dict, res) -> str | None:
        k = res.tics // self.tics
        if self.out is not None and k != self.last:
            self.last = k
            self.log(threat_line(self.out, d, self.reach))
        return self.then(d, res) if self.then else None


def watch(args, ckpt: Path, policy: Policy, device: torch.device) -> None:
    levels = parse_list(args.maps or "1 1")    # one level, by --maps (2026-12-19; --warp before)
    if len(levels) != 1 or levels[0].lower() == "all":
        raise SystemExit(f"--maps {args.maps!r}: watching (--iwad) plays one level, e.g. --maps \"1 3\"")
    warp = levels[0]
    spawns = []      # the practice monsters and items, as in training (2026-11-17)
    if args.spawn_tics > 0:
        spawns += ["-rlspawn", str(args.spawn_tics)]
    if args.item_tics > 0:
        spawns += ["-rlitems", str(args.item_tics)]
    window = ([] if args.headless else ["-fullscreen"] if args.fullscreen
              else ["-window"] if args.lockstep else [])   # -rlenv: a window, as make_env does
    cfg = EngineConfig(warp=warp, skill=args.skill, drive=not args.lockstep, headless=args.headless,
                       extra_args=([] if args.monsters else ["--eval"]) + spawns + avatar_args() + window,
                       step_timeout=120.0)
    if not Path(args.iwad).is_file():
        raise SystemExit(f"--iwad {args.iwad}: no such file (it takes an IWAD path)")
    cfg.iwad = str(Path(args.iwad).resolve())
    engine = Engine(cfg, tag="play")
    print(f"[watch] {ckpt} driving {Path(cfg.iwad).stem} {warp} "
          f"({'map monsters' if args.monsters else 'no monsters'}), "
          f"actions at temperature {args.temperature:g}")
    d = engine.start()
    hook = AutoWaypoints(args.waypoint_mode, args.seed) if args.waypoints else None
    if args.threat_every > 0:
        if any(k.startswith(THREAT_PREFIX) for k in load_weights(str(ckpt))):
            hook = ThreatLog(policy, args.threat_every, hook, log=lambda s: print(s, flush=True))
        else:
            print(f"[watch] {ckpt} has no threat head (from before 2026-12-16): --threat-every ignored")
    # The drive loop is drive.py's (2026-12-02), shared with the farm.
    res = drive(engine, d, policy, device, DriveConfig(
        temperature=args.temperature, max_decisions=args.max_decisions, lockstep=args.lockstep, delay=args.delay,
        on_death=args.on_death, give_gun=args.give_gun, gun_kit=args.gun_kit,
        gun_seed=args.gun_seed if args.gun_seed is not None else args.seed,
        # waypoints=args.waypoints, waypoint_mode=args.waypoint_mode,   (drive.py's own, until 2026-12-03)
        # before_action=AutoWaypoints(args.waypoint_mode, args.seed) if args.waypoints else None,   (before --threat-every, 2026-12-16)
        before_action=hook,
        seed=args.seed, verbose=True),
        log=lambda s: print(s.replace("[drive]", "[watch]")))
    print(f"[watch] stopped after {res.n} decisions: {res.why}" + (f", {res.deaths} deaths" if res.deaths else "")
          + (f" (waypoints set {res.wp_stats[0]}, reached {res.wp_stats[1]})" if args.waypoints else ""))
    print("\n".join(drive_summary(ckpt, f"{Path(cfg.iwad).stem} {warp}", res.why, res.n, res.counts, res.tics,
                                   res.dist, res.first, res.last,
                                   res.practice if args.spawn_tics > 0 or args.item_tics > 0 else None)))
    if args.quit_at_end or res.why == "game error" or args.lockstep:   # -rlenv waits for commands: no playing on
        engine.close()
    else:
        pid = engine.proc.pid if engine.proc else None
        engine.detach()
        print(f"[watch] game (pid {pid}) left running; play on or close its window")


def main():
    args = parse_args()
    if args.seed is None:
        args.seed = int(time.time()) % 2 ** 31
        print(f"[eval] seed {args.seed} from the clock (--seed {args.seed} repeats it)")
    ckpt = find_checkpoint(args)
    device = torch.device(args.device)
    torch.manual_seed(args.seed)
    policy = load_policy(ckpt, device)
    if args.obs_size is not None and tuple(args.obs_size) != policy.obs_size:
        print(f"[eval] --obs-size ignored: {ckpt} was trained at {policy.obs_size[0]}x{policy.obs_size[1]}")
    args.obs_size = policy.obs_size          # the env frames match the checkpoint
    args.obs_depth = policy.obs_depth
    args.obs_map = policy.obs_map
    args.obs_frames = policy.obs_frames
    args.obs_offsets = policy.obs_offsets
    args.obs_gray = policy.obs_gray
    if args.iwad:
        watch(args, ckpt, policy, device)
    else:
        rollouts(args, ckpt, policy, device)


if __name__ == "__main__":
    main()
