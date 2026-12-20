# DiabloDoom RL environment

Gymnasium wrapper around DiabloDoom running under `-rlenv`. Design:
[`SPEC.md`](SPEC.md). Engine side: `src/diablo/d_rlenv.c`.

## Setup

```sh
scripts/build.sh                                  # from the repo root
cd agent/rl
uv venv .venv && uv pip install --python .venv/bin/python -e .
```

Extras (2026-12-03, `pyproject.toml`): `train` (torch), `export` (onnx and
onnxscript: training writes the policy as `doom-runner.onnx`), `drive`
(onnxruntime and huggingface_hub's `hf`: `drive.py` with a `.onnx` policy and
no torch, the Muse VM's) and `test`. A Muse VM driving a policy needs only:

```sh
uv venv .venv && uv pip install --python .venv/bin/python -e '.[drive]'
.venv/bin/python drive.py --iwad ../../wad/FreedoomPhase1/FREEDOOM1.WAD --hub-repo thisisjimmy/DoomRunner
```

Each run of fire presses logs a `[fire]` line as it starts (the gun, whether a
monster is on screen, the nearest monster in sight with its side and distance,
the last attack on the player, the fire probability) and one as it ends (its
presses, how many with a monster on screen); `--no-log-fire` turns them off
(2026-12-17).

The env finds the game at `build/src/chocolate-doom` and the IWAD at
`wad/FreedoomPhase1/FREEDOOM1.WAD` by default (`EngineConfig.game`,
`EngineConfig.iwad`).

Layout (2026-12-02): `drive.py` (driving a game with the policy: the farm's
driver, and the acting that rollouts share), `model.py`, `envmake.py` and the
`env/` package here; the training and eval code in `training/` (`train.py`,
`learn.py`, `rollout.py`, `eval.py`, `automix.py`, `autowaypoint.py`, `hub.py`). Run everything
from this directory: `.venv/bin/python training/train.py`, `./train.sh`.

## Use

```python
import gymnasium as gym
from env import EnvConfig, EngineConfig  # registers DiabloDoom-v0

game = gym.make("DiabloDoom-v0", config=EnvConfig(
    engine=EngineConfig(warp="1 1", skill=2),
))
obs, info = game.reset(options={"slot": 5, "seed": 17, "group": 0})
obs, reward, terminated, truncated, info = game.step(9)   # PRESS W: run forward for one tic
```

- **Observation:** `uint8 (8, 80, 128)`, the last 4 decision frames, each
  [grayscale, depth] (2026-11-22): grayscale area-resampled from the 320x200
  screen (status bar kept), depth the engine's depth buffer, the nearest of
  each output pixel's area, log-coded near-bright (`env.obs.depth_code`).
  Needs an engine with `-shm` version 2; a checkpoint records it
  (`obs_depth`), and a resumed run keeps its own.
- **Actions:** `Discrete(108)` (109 with CONSULT, until 2026-11-30), one decision every game tic, see
  `env.ACTIONS`: `PRESS <keys>`, the keys held for the next tic, in every
  combination of one key or none from each pair (W/S run forward/back, A/D
  strafe, L/R turn about 7° a tic; `PRESS` alone holds nothing), each without
  and with `CTRL`, the fire key; then `USE`; then (2026-11-29)
  each `PRESS` action with `;USE`, held keys and USE in the same tic. The
  policy picks keys, not actions (the per-key head, 2026-11-28): an on/off for
  each of `env.KEYS` (W, S, A, D, L, R, CTRL, USE), and
  `model.keys_to_actions` maps them to the action sent: W+S, A+D and L+R
  cancel as held keys do, USE goes with the
  other keys (until 2026-11-29 it overrode them, throwing away the step's
  movement and shot, and its share crept to about 20% of drill steps). So a
  lesson about one key, such as when to fire, holds whatever the others do.
  The engine's multi-tic commands (`WALK`, `GOTO`, the 45° `TURNL`/`TURNR`,
  ...) stay for the farm driver; training never shows the automap. In turn-based
  combat (`-turnbased` only) every action is dropped: no command is sent, no
  game time passes, and `max_combat_steps` truncates the rollout.
- **No CONSULT** (removed 2026-11-30, at a fresh start): the policy no longer
  decides when to hand off. It was a 9th key and action, answered by a
  `consult_handler` (`standin_consult` in training), with rewards on its
  triggers (a unique picked up, turn-based combat); the rewards were zeroed and
  the key masked earlier that day, then removed. The hand-off to the VLM is the
  harness's, on a struggle meter (stalled progress). The engine's `CONSULT`
  driver command stays for the farm.
- **Rewards:** `RewardConfig` (SPEC.md §5.3).
  - *Goals.* `exit` (ends the rollout; 100, the top reward, before 2026-12-14,
    now a metric only, `exit_rate` / `eval_exit_rate`), `key` (25, each
    key colour the first time it is held; a new key also ends a training
    rollout, the key goal), `sector` (15 per new sector; removed 2026-12-14, rooms are a
    metric only, `sectors` / `eval_sectors`),
    `mechanism` (10 for each USE that sets a door, lift or switch going, the
    same one again too, since 2026-11-30; once per mechanism per rollout and
    never doors before, `mechanism_once`). The portal goal (`--portal-goal`, default 1) ends a rollout
    once it enters a sector not yet visited. `--max-tics` is 525 (15 s), per
    map a starting budget: after a batch where no rollout on a map gets
    through a portal (or to the exit), that map's limit grows x`--tics-growth`
    (1.5) up to `--max-tics-cap` (2100); any progress puts it back to 525
    (`TicBudget`, not saved).
  - *Way-finding.* The `time` clock is off (`make_env` passes 0). `look` pays
    facing the walking path to the nearest unvisited room (`path_rel`; the
    nearest unvisited portal without one). The engine builds a 32-unit grid
    of where the player can stand and step (the `GOTO` pathfinder's rules)
    per level load, doors passable when the player can open them, and the
    state line carries `path_dist` / `path_rel`. Staring at a wall closer than
    48 units costs `wall_look` (-0.05 a tic) unless a switch or door is in
    reach. A drop off a ledge -- the floor under the player more than a step (24)
    lower in one tic, 2026-11-29; stairs and lifts never -- costs `fall` (-10).
  - *Waypoints* (`--waypoints`, on by default): the env stands in for the
    VLM, which sets the engine's `WAYPOINT` in production. The waypoint drill
    follows routes (`WAYPOINTS ROUTE`, as eval's below, 2026-11-29; in view,
    `WAYPOINT VIEW`, before, `drill_waypoint_place` "view", removed 2026-12-03); mixed
    rollouts down the walking path to the nearest unvisited room, just past
    the first door on it (`WAYPOINT FRONTIER`, 2026-11-25, endless). `eval.py`
    (2026-11-29, `--waypoint-mode corner`, the default until 2026-12-19; `random` the old
    neighbouring-sector point): a route (`WAYPOINTS ROUTE`) -- the turns of the
    walking path to the nearest unvisited room, at most 384 units apart, past a
    closed door blocking it, the current one drawn on the map as a dark green
    square (2026-12-03; in the scene as a green skull, and one ahead a darker
    greenish yellow, before); where the way turns
    more than 30 degrees from the way it came, swing points (2026-11-30) take the
    turn in steps of at most 30, so the next point is on screen where the last is
    reached. The engine draws the
    next on reaching one (touch, or within 48 units at the same floor height),
    switches to the nearest point still reachable by walking distance when the
    player falls off course, skips ahead to a later point nearer by walking,
    builds the route again when another room has become nearer (2026-11-30), and ends the route once its room is visited; a new
    one follows, for every group. Since 2026-12-19 (the user's) `eval.py`'s
    default, `--waypoint-mode exit`, and the eval drill (`eval_route` "exit")
    route to the level's exit instead (`WAYPOINTS ROUTE EXIT`): there when the
    player can walk to it, else first to a key it lacks that opens the way,
    else to the nearest unvisited room as above; picking the key up plans the
    route again. Reaching one pays `waypoint` (10 since 2026-12-16, as a door's mechanism; 5 from 2026-11-30; 15, then 7.5, earlier that day), nothing under a threat (a monster in view within 1024 or the red flash of monster damage; near a damaging floor, less, down to nothing on it over `hurt_ramp`, 128 units; `waypoint_threat` 0, 2026-12-16; it cost -5 with a monster on screen before); with a monster on screen ground closed toward it costs instead (`waypoint_foe` -1, 2026-12-01); each unit closed toward the current one, facing it, pays `waypoint_look_approach` (0.06 since 2026-12-15; 0.015 before) (toward the next one drawn, `waypoint_next_approach`, 0.015, 2026-11-30 to 12-03); the log counts `waypoints` [set, reached] (the
    console's `wp` is reached / set). `eval.py` sets them too
    (`--no-waypoints` for neither), through `training/autowaypoint.py`
    (2026-12-03): automatic waypoints are training's alone. The farm's
    `drive.py` sets none (its `--waypoints` engine routes, on by default until
    2026-12-03, came from the engine's whole map); there the VLM's waypoints,
    sent at a consult, are the policy's only guide.
  - *Movement.* Reversing momentum costs `momentum_flip` (-2, chained): a
    step moving 4+ units a tic more than 90° from the last such velocity
    within 20 tics (2026-11-24), never with fists or the chainsaw
    (2026-11-28). Circle-strafing costs `orbit` (-0.2 a tic, chained;
    2026-11-28 at -1, which made the gun drills stop turning altogether): a
    step strafing one way while turning the other (A+R or D+L, `env.ORBITS`),
    what the first per-key aim run used to hold its harmless monsters in the
    crosshair while backing off. `turn`, `turn_waste` and `fast` are off.
  - *USE.* A USE at nothing (no use event, no switch or closed door in reach)
    costs `use_miss` (-4, one-off; -2 from 2026-11-30, -1 before). A USE that sends an opening or open door
    closing (the engine's `use` event `shut`) costs `mechanism_shut` (-20 since 2026-12-20, the user's: at -15
    shuts levelled off at about one a rollout; -15 from 2026-12-19: at -10 a shut door reopened for +10
    cost nothing; -10 from 2026-11-29; paid into `mechanism`): the policy kept opening and closing doors. The `door` reward (+10 each time a shut
    door was opened, 2026-11-24) was removed 2026-11-29: the policy opened
    doors without it, and on the USE key it pulled against `use_miss` until
    the conflict check stopped the run. A USE within 35 tics of the last one that ran is silently ignored
    (the engine's `P_UseLines`, 2026-12-20, the user's; every player, not in demos or netgames):
    presses can't be spammed, so a door just opened isn't shut by the next press.
  - *Combat.* Every game has its map monsters; a share of untyped groups
    fight them (`--combat`, 0.5; stage 2: all) and the env hides them
    (`MONSTERS HIDE`) for the rest. Every rollout starts with a random gun
    (`GIVEGUN`) plus the strength gear it needs and, with `gun_kit`, a kit
    for it. `damage` (11.25 per a monster's full HP taken off it) and `view`
    (0.17 x each hit's share x the monsters in the view cone then; 2.5 until
    2026-12-18, cut 15x so it stays below `damage` in the eval drill's crowded
    cones), paid on
    the hit's step; every hit taken costs `hit_unavoidable` (-1, hitscan) or
    `hit_avoidable` (-15, anything else); a death costs `death` (-1000,
    2026-11-24). Pickups: `loot` (5) per item or armor, `health` (0.75) per
    HP healed. `proj` (one-off, credited back to the step that pulled the
    trigger via `info["reward_back"]`): when a player projectile is gone (the
    engine's `proj_end`), +10 per monster it damaged, -8 when none (+6.25 per monster before 2026-11-30; -10 when none earlier that day).
  - *Aim* (2026-11-28, `aim_per_pellet`): each hitscan or melee shot pays
    +10 x the share of its pellets that hit and -8 / pellets (-10 until 2026-11-30) for each
    missed pellet, scaled by how far beside the nearest monster that pellet
    passed (the engine's `shot` fields `pellets`, `hits`, `miss`; at least
    `aim_off_near` 0.5 of it, 0.2 until 2026-11-29, when spraying far
    monsters at ~33% hits still paid), and +-3 (`aim_center`) by the facing
    ray, credited to the press's step. Presses that fire nothing are free. A
    melee press with a monster ahead but out of reach is free
    (`melee_ray_neutral`, 2026-11-27). A projectile gun pays `aim_off` (-8; -10 until 2026-11-30)
    for a shot with no monster on screen (`aim_off_proj_screen`, 2026-12-14;
    none in line of sight in any direction before, so plasma and the BFG sprayed
    walls and fences while any monster was in sight), only when it actually fires
    (`aim_off_proj_fired`, 2026-11-29). A projectile's `proj_miss` (-8) is scaled
    by how far from a monster it ended (`proj_miss_span` 128, at least
    `proj_miss_near` 0.25 of it; 2026-12-14): a near miss costs a quarter, a
    shot into a wall or the sky far from any monster all of it. `track` (+5 a step, one-off) pays
    each step before a shot that lands that kept the crosshair on the same
    monster (the engine's `aim_streak`), credited back to those steps, at
    most `track_tics` (6) of them a shot (2026-12-18: uncapped, a monster
    held alive on the crosshair paid +5 a tic, and the policy held fire).
  - *The miss ramp* (2026-11-30, `train.py --miss-ramp` 100, `--miss-start`
    0.2): `aim_off` and `proj_miss` are paid at 0.2 of their value at update
    0, rising in a straight line to full at update 100
    (`DiabloDoomEnv.set_miss_scale`); hits and `aim_center` pay in full
    throughout. A fresh policy firing at random 4% of the time paid about
    -100 a rollout in misses and was taught never to fire within 10 updates.
    Counted from update 0, so a resumed run past 100 is at full;
    `--miss-ramp 0` turns it off.
  - *Range* (`range`, +0.015 per unit toward the ready weapon's band, +0.1
    with fists or the chainsaw, 2026-11-27): closing in pays only with the
    monster within 45° of the facing (`range_view`, 2026-11-27).
    Since 2026-12-14 by the player's own move along the line to the monster
    (`range_own`), not the distance's change. *Out of range* (`range_out`,
    −0.02 per tic, 2026-12-14): the nearest awake monster within 768 units
    outside the gun's band.
  - *Facing* (`face`, +0.015 per degree, 2026-12-16): turning toward the
    nearest awake monster in sight within 1024 units, behind included, pays by
    the degrees the turn closed; turning away costs the same.
  - *Reload back-off* (`reload_back`, +0.05 per unit per monster, the 3
    nearest, 2026-12-14; 0.03 uncapped from iteration 3658):
    in place of `range` while a gun whose reload shows (pistol, shotgun, plasma,
    BFG, SSG) reloads, or the BFG is in its fire cycle: each unit the player
    moves away from each monster within `reload_safe` (512; the engine's
    `near_foes`) pays; each unit toward one costs.
  - The train line shows `kills`, the hit rate and `fire <seen>/<blind>`
    (fire presses with a monster on screen / with none); metrics.jsonl has
    `acc` {gun: hits / shots} and `acc_shots` (2026-11-24), and each
    `rollouts.jsonl` row its `gun`.
- **info:** `tics` for this step, `rollout_tics`, `mode`, `group`, `slot`,
  `seed`, `exit`, `reward_back`, and `state` (the engine's STATE line, for
  logging and the critic; never part of the observation).
- **Resets:** `LOAD slot` then `SEED seed`. Slots come from
  `EnvConfig.start_slots` and are copied from `EngineConfig.savedir_template`.
  With neither, the warp start is saved to `bootstrap_slot` (4) when the
  game starts and reloaded later; an `install_state` save (training's
  progress) replaces it in that slot, and removing that save puts the map
  start back. For GRPO groups with a vector env, set each env's next reset
  with `envs.set_attr("next_reset", [{"slot": s, "seed": k, "group": g}, ...])`.
- **Episode end:** exit reached or death (terminated); `max_tics` (2100)
  game tics or `max_combat_steps` steps in combat (truncated).

Each instance runs in its own temp working directory with its own
`-savedir`, FIFOs and `/dev/shm` segment, all removed on `close()`.
`env.cleanup_stale()` clears leftovers from crashed runs.

## Training (`train.py`)

GRPO pretraining of the level runner (SPEC.md §6, §7.1, §7.4).

```sh
uv pip install --python .venv/bin/python torch --index-url https://download.pytorch.org/whl/cu128
.venv/bin/python training/train.py --run-dir runs/stage1          # stage 1
.venv/bin/python training/train.py --run-dir runs/stage1          # same command resumes
.venv/bin/python training/train.py --stage 2 --run-dir runs/stage2 --init runs/stage1/doom-runner.pt
```

- **Length:** each run of `train.py` (and `./train.sh`) trains `--more`
  (100) updates past the newest checkpoint, so rerunning the same command
  keeps going 100 at a time. `--iterations N` instead sets the run's
  total: it stops at update N, and does nothing if the run already has N.
- **Policy:** an IMPALA CNN and a 512-unit GRU (2026-12-13; SPEC.md §6) on the current frame and the map; a Nature CNN before, on the 6 x 80 x 128 stack ([gray, depth] for 3
  frames, 2026-12-04; 4 before, which older checkpoints keep), plus the map; 9 key logits, each sampled on or off (2026-11-28; one softmax over
  the 56 actions before); a value head on detached features plus HP and exit
  distance; and an auxiliary gun head (2026-11-28) on the same features: 9
  logits naming the ready gun, trained by cross-entropy against the state
  line's `weapon` at `--aux-gun-coef` (0.1; 0 off) so the trunk encodes which
  gun is up. Training only: the policy still acts on the frames alone, and
  `gun` in the train line is the head's batch accuracy. A checkpoint from
  before the per-key or gun head loads with those heads fresh (their Adam
  moments too), the trunk kept. Parameters: about 4.9 million with the map (`model.Policy`; SPEC.md §6). The value head trains but never shapes the policy
  during GRPO.
- **Observation size:** `--obs-size WxH` (default 128x80) sets the frame
  the policy sees, e.g. `160x100` or `320x200`; one number is the width,
  with the height that keeps the 320x200 aspect. It applies to a new run
  and is saved in the checkpoint: a resumed run keeps its own size, and
  `eval.py` reads it from the checkpoint. On the GPU each `--minibatch`
  (4096) runs in `--micro-batch` pieces (2048) whose gradients add up to the
  minibatch's before its one optimizer step.
- **Batch:** `--groups` x `--group-size` (8) instances; `--groups` defaults
  to 8 (2026-11-26) and `--mix` gives the shares, scaled to `--groups` by
  largest remainder (at least 1 a type) when its counts add up to something
  else. The game workers don't import torch (2026-11-26): `envmake.py` holds
  the env factory and `GroupVecEnv` hides the main script from spawn, 26 MB
  a worker instead of about 0.5 GB.
  **Map rotation:** with more IWAD/map pairs than groups, the groups take
  turns: every `--rotate-every` (10) batches they move on to the next block
  of pairs, wrapping around (`--rotate-every 0`: no rotation). A moved
  instance's game restarts on its new map; each map keeps its progress save
  and tic budget while it waits. A resume picks up its rotation from the
  iteration. Each session shuffles the pair order from a fresh map seed,
  printed on the `[train] run` line and saved in `config.json` as
  `map_seed`; `--map-seed N` repeats a session's choices. `--maps all`
  trains every map the IWADs share, minus `--eval-maps` and, in stage 1, the
  boss-exit maps. Save slots are IWAD-specific, so `--slots` needs a single
  IWAD. All members of a group start from the same slot and seed, so only
  action sampling separates them.
- **Rollout types** (`--mix`: groups per type):
  - `aim` (2026-11-22), the aim drill: one monster ahead at a time, every
    sector visited, a hitscan gun (pistol, shotgun, chaingun or super
    shotgun), a monster that never attacks, with the player's full damage and
    `EnvConfig.aim_drill_hp` (10) x its HP (2026-11-28), so it lives long
    enough to track; every training map (`--maps`).
  - `proj` (2026-11-23), the proj drill: a rocket launcher, plasma gun or
    BFG, 5 monsters 384-1280 units off in any direction that never attack but
    chase, full damage with `proj_drill_hp` (3) x their HP, and the player's
    own splash at full (`proj_drill_self` 100) with `proj_drill_player_hp`
    (10) x max HP (2026-11-28); `model.PROJ_MAPS`, the maps where its
    monsters can't crowd the player (Ultimate Doom E4M2 dropped 2026-11-27).
  - `melee` (2026-11-24), the melee drill: the aim drill's world and maps
    with fists or the chainsaw at full damage; its monsters stand still 70-140
    units out, facing the player (`melee_drill_still`, 2026-11-27), so
    closing in is the player's.
  - Ambushes (2026-12-16): `drill_ambush_share` (0.20) of the aim and melee
    drills' rollouts also have one ambush monster at a time, spawned 90-180
    degrees behind the player 320-768 units out where there is room (else
    tried again a second later), the one drill monster that attacks (and
    walks under STILL): the first `drill_ambush_first` (35-175) tics in, each
    next `drill_ambush_wait` (175-525) tics after the last one died, so the
    others get fought between. The aim and melee drills give the player
    `aim_drill_player_hp` / `melee_drill_player_hp` (10) x max HP for it (1x
    before). `rollouts.jsonl` marks these rollouts `ambush`.
  - Groups (2026-12-18): `aim_drill_group_share` (0.25) of the aim drill's
    rollouts keep 2-4 monsters at once (`aim_drill_group`, by seed; `DRILL ON
    AIM ... GROUP <n>`), each replaced on its own after a kill.
    `rollouts.jsonl`'s `crowd`: the count.
  - Elevation (2026-12-18): `drill_high_share` (0.33) of the aim and proj
    drills' rollouts start teleported to a spot looking at a floor at least
    `drill_high_dz` (48) units above (`drill_high_up_share`, 0.75) or below,
    their monsters spawned at that height where autoaim reaches them: the
    policy all but never fired at monsters above it. `rollouts.jsonl`'s
    `high`: [spot found, monsters at the height, not].
  - `waypoint`, the waypoint drill: the flat maps (`model.WAYPOINT_MAPS`,
    2026-12-16: 11 maps with little floor off the main level and few ledges,
    pits or trenches, nine with damaging floor; every map before), endless waypoints -- since
    2026-11-29 engine routes along the walking path to the next room, doors
    included, as eval's (in view before, which never led through a closed door)
    -- and no practice items since 2026-12-14 (frequent, half uniques, before).
    Half its rollouts (`drill_wp_random_share`, 2026-12-17) start with 90% of
    the sectors marked visited (`drill_wp_random_visit`), so their routes lead
    to random rooms: from the start alone the policy learned the paths, not
    the waypoint. `rollouts.jsonl` marks these rollouts `wp_random`.
  - `eval`, the eval drill (2026-12-18): eval.py's world as a drill -- the
    training maps from their start with their own monsters, any gun, a route
    of waypoints to unvisited rooms; a death respawns. Automix health: route
    waypoints reached and the HP left at the end (a death scores 0).
    Frontier starts (2026-12-18): each map's best rollout that made progress
    is the next start there, as the mixed groups', kept in save slot 3.
  - `id`, the id drill (2026-11-30): every map, monsters
    hidden, no waypoints or items, every sector visited; a 1-second scene after
    another (`id_scene_tics`), the player teleported in front of one
    map object (the engine's `SPOT`) by `id_mix`: a standing decoration
    (not to be shot; 10% with the aim drill's monster too), a closed door (to
    be opened), an opening one (to be left), a switch (to be pressed), a plain
    wall (not to be used). No reward of its own: `aim_off`, `mechanism`,
    `mechanism_shut` and `use_miss` already price each. Door scenes (closed and
    opening; 2026-11-30, the policy backed away from doors) last 3 s
    (`id_door_tics` 105) and put a waypoint 64 units past the door's line,
    straight on from the spot (`id_door_past`, touch only), so going through
    pays `waypoint` and the approach terms. A group's rollouts get
    the same scenes; the log's `scenes` counts them by kind [scenes, with a USE,
    with a fire press, with the key taken], and `shuts` (every rollout) the steps whose USE shut a
    door (paid into `mechanism`). Key scenes (2026-12-18): one of the map's own
    keys 64-256 units off, 2 s to take it. Key-switch scenes (2026-12-18): in
    front of a switch that lowers a key raised out of reach right beside it
    (within 384 units), 6 s to press it and take the key; switch, floor and
    keys are put back every scene. Among the training maps only Freedoom E1M2
    has such keys.
  - `mixed` (rotating maps, monsters and waypoints).
  - Removed: `maze` (2026-12-18: rotating maps, monsters hidden, no
    waypoints), `combat` (2026-11-24) and `door` (2026-11-29: the policy opened
    doors without it).

  Every type has the same reward function; the drills rotate over their maps
  every `--rotate-every` batches, start at the map start and end only on
  the exit or `--drill-tics` (525, 15 s, since 2026-11-26), a death
  respawning at once with the same gun. Each `rollouts.jsonl` row carries
  its `type`. Default `--mix aim=1,proj=1,melee=1,waypoint=1,mixed=4`
  (2026-11-29: no maze); `--mix waypoint=8` trains the waypoint drill alone.
  See SPEC.md §5.3.
- **Automatic mix** (`--mix ...,auto=N`, 2026-12-01, `automix.py`): N more
  drill groups whose type changes update by update; every drill keeps the
  groups `--mix` gives it, so `--mix aim=1,proj=1,melee=1,waypoint=1,auto=3,mixed=1`
  is 4 fixed drill groups, 3 moving between them and 1 mixed. Each drill has
  a key metric, averaged over `--auto-mix-window` (20) updates: aim and melee
  hits a rollout, proj each projectile gun's shots a rollout (the worst gun
  counts), waypoint the share of waypoints reached, id the share of right
  scene actions. Health is that against the drill's own best per environment
  (2026-12-03: the drill map, and the gun in aim, melee and proj; one drill-wide
  best before, so a hard map after an easy one read as a collapse), averaged
  over the environments by rollouts; an environment needs 16 rollouts in the
  window to count. A best decays 0.5% an update while its environment is
  played, and never counts below a floor -- 1 hit or shot a rollout,
  10% reach -- so a value near zero reads as collapsed; a drill more than `--auto-mix-deadzone` (0.25) under its
  best is in need, need squared. Every `--auto-mix-every` (10) updates the
  auto groups are shared by need, a drill taking at most `--auto-mix-cap` (2)
  of them, the rest evenly; each update every drill gains its share as credit
  and the auto groups go to the most credit, so fractional shares are met over
  updates. Only groups whose type changes move, keeping their map when the new
  type has it. The metrics row logs `mix` (the groups played) and
  `mix_health`; the checkpoint keeps the state for a resumed run. A warning
  when more drills stay in need than there are auto groups: more data won't
  fix drills that pull against each other.
- **Advantage:** per-step rewards in points, less the group's
  mean step reward, summed from each step on, except the one-off terms
  (`RewardConfig.immediate`: turn_waste, aim, proj, track,
  use_miss), which count on their own step only, since they judge just that
  action. Each group's chained stream is discounted per tic (2026-11-28,
  `--chain-horizon` 3 s: a reward 3 s after a step credits it e^-3, 5%; 0 for
  none), then divided by its std over the group (metrics `adv_scale`) and
  multiplied by `learn.CHAIN_POINTS` (30), which balances groups of different
  lengths and swings, while the one-off stream stays in points, unscaled
  (2026-11-24). Zero-variance groups are dropped and reported as
  `collapsed_share`.
- **Loss:** clipped ratio (`--clip` 0.2), `--epochs` 3 (2026-11-27: at 4 the
  clip fraction reached 0.4 and accuracy oscillated), an entropy floor per
  state: only states with entropy under `--ent-target` (0.35) x their highest
  possible entropy (every key a coin flip, 9 ln 2 = 6.2 nats, so 2.2 nats; a
  step's entropy is the sum of its keys') pay `--ent-coef` 0.1 x the
  shortfall, and an optional KL to a reference policy (`--ref`, `--beta`).
- **Frontier starts:** a rollout stops at `--max-tics` (or at the portal or
  key goal), so on its own training would only ever see the start of each
  map. Every group loads its start from slot 4 (the map start until there is
  progress). After every batch, each map's highest-return rollout that ended
  alive, exploring, at 80% of max HP or more, with no monster in its sector
  after the player, short of the exit and with progress (a new sector or
  key) saves the game where it stopped to slot 5 along with its visited
  sectors (`VISITED`, replayed with `VISIT` after each load, since saves
  don't store them). The save is copied into slot 5 of every instance on
  that map, then slots 4 and 5 swap: the progress is the next batch's start.
  A batch without progress keeps the current start; `--frontier-patience`
  (5) of them in a row at the full tic budget clear it, back to the map
  start. The saves live only in the running trainer and its games, never on
  disk. A rollout that reaches the exit clears that map's frontier. `front`
  in the training line is the share of rollouts that started from a
  frontier. `--no-frontier` turns it off. `--slots` can't include 4 or 5.
- **Stages:** every game has its map monsters: `--stage 1` fights them in
  `--combat` (0.5) of the untyped groups and hides them in the rest,
  `--stage 2` fights them in all. `eval.py --iwad` has them too
  (`--no-monsters`: none). Practice monsters (`--spawn-tics`) are off by
  default. Practice items (`--item-tics`, default 420; 0 turns them
  off): one random Diablo loot item at a time on the straight line to an
  on-screen portal of the current sector, 64-256 units away, removed after
  10 s. While it lies, each unit walked toward it pays `item_approach`
  (0.01) and each unit away costs it. The train line's `items` is the share
  picked up (`items_spawned` / `items_picked` in metrics.jsonl).
- **Eval:** at the start and at the end of each run, and every
  `--eval-every N` iterations as well when N > 0 (default 0); the end prints
  the change per IWAD and map (`[eval delta]`). A run stopped with Ctrl-C (or
  SIGTERM) still evals the last saved checkpoint at the end; a second Ctrl-C
  skips it. `--eval-type mixed` (the default, 2026-12-03) plays the map's
  monsters and the mixed rollouts' waypoints (the eval line adds waypoints
  reached / set, deaths and kills); `--eval-type maze`, every eval before,
  hid the monsters and set no waypoints (removed with the maze type, 2026-12-18). `--eval-maps ''` turns evals off. The default `--eval-maps
  random` draws `--eval-count` (2) held-out maps fresh each session (from the
  map seed); a comma-separated list fixes them instead. Each eval plays
  `--eval-episodes` rollouts on each eval map from a fixed start, scored with
  the training rewards but no portal or key goal and `--eval-max-tics`
  (4200), so sectors compare across versions.
- **Overlap:** `--overlap` (on by default since 2026-12-17; `--no-overlap` turns it off) runs each update on the GPU while the games play
  the next batch with the weights from before the update, so batches are one
  version old (`lag` 1 in `metrics.jsonl`). The update is then decoupled PPO
  (2026-12-13; the clipped ratio alone before, which clipped twice as much):
  the clip is centred on the weights at the update's start (one extra no-grad
  pass over the batch), and the playing-to-current importance weight, capped
  at `learn.IW_MAX` (2), scales the policy loss; `lag_kl` is how far apart
  the two policies are. Both `lag_kl` and the update's `approx_kl` are exact
  (2026-12-19, the user's): the rollouts keep every step's key logits, and
  each step's KL is the sum of its 8 keys' Bernoulli KLs (`model.key_kl`),
  not a sampled estimate, where one rare action's ratio could make it read
  114 for a single update.
- **Health checks:** every update is checked before it's saved, and an
  unhealthy one stops training with exit code 1: that update isn't saved,
  there's no end-of-run eval, and nothing more is uploaded. The metrics row
  says why (`stopped`). The checks: ReLU collapse, when at least
  `--stop-dead-units` (0.5) of the trunk's last-layer units never fire on
  the whole batch (`dead_units`; the train line's `dead`); an exploding
  gradient, when `grad_norm_max` passes `--stop-grad-ratio` (100) times the
  median of the last 50 healthy updates, or `--stop-grad-norm` if set, or
  any optimizer step has a non-finite loss or gradient; and a reward
  conflict, when two reward terms' gradients average a cosine below
  `--stop-conflict` (-0.5) over the last checks (pairs that trade off by
  construction are merged or skipped, `learn.CONFLICT_MERGE` /
  `CONFLICT_SKIP`). 0 turns a threshold off (-1 for `--stop-conflict`).
- **Advantage scale:** `--norm-adv` (on; `--no-norm-adv` turns it off)
  divides each batch's advantages by their standard deviation, with no mean
  shift, so signs and proportions stay. The metrics rows' `adv_std` is the
  spread before scaling.
- **Checkpoints:** one file, `runs/<name>/doom-runner.pt`, replaced after
  every update. It holds weights, optimizer, the iteration and other
  counters, and every RNG state. Writes are atomic; a checkpoint that can't
  be loaded stops the run rather than starting it fresh. Older versions live
  in the Hub repo's commits. SIGTERM exits cleanly; rollouts in progress are
  discarded.
- **Logs:** `runs/<name>/metrics.jsonl` (train and eval lines) and
  `config.json`, plus `runs/<name>/rollouts.jsonl` for debugging: one line
  per training rollout giving the env index, group and map, the start (`map`
  or `frontier`, slot, seed), why it ended (`end`: exit, death, key, portal,
  time, combat), its tics against that map's `max_tics`, the return split by
  reward term (`terms`), sectors gained, HP, position and sector at the start
  and end, goal distances, action counts, and what the frontier did for its
  map. `wall_start`/`wall_end` are spelled like the replay file names, so a
  cut in a replay finds its rollout: `grep '"env": 8,' rollouts.jsonl`.
- **Hugging Face Hub (`--hub-repo`):** `./train.sh` (not `--smoke`) passes
  `--hub-repo thisisjimmy/DoomRunner`; `--no-hub` turns it off, another
  `--hub-repo user/name` replaces it. `--no-hub-download` skips the pull, and
  `--no-hub-upload` skips the pushes. Before training, the repo's
  `doom-runner.pt` is downloaded into the run directory, so training resumes
  from it, unless the run directory's checkpoint is at that iteration or a
  newer one. While training, the newest checkpoint is uploaded as
  `doom-runner.pt` every `--hub-every` (200) updates and at the end, in the
  background, one upload at a time, so the repo's commit history ("iteration
  N") is the checkpoint history. Only the checkpoint goes up, with its
  policy as `doom-runner.onnx` (2026-12-03, `--onnx`, on by default:
  `export_onnx.py`, written before each push and at the end; the actor alone,
  observation in, the keys' logits out, its observation settings and
  iteration in the file's metadata; skipped with a warning without the
  `export` extra, and one older than the checkpoint is never uploaded with
  it); metrics and logs stay local. `export_onnx.py <checkpoint> [out]`
  converts any checkpoint by hand. `drive.py --hub-repo user/name` drives the
  repo's `.onnx` with onnxruntime, no torch (`--hub-dir`, default
  `runs/hub-drive`; `hf download` skips a current copy), and `--checkpoint`
  takes a `.onnx` too; the farm's `POLICY_HUB` passes it. Uses the `hf` CLI (`hf auth login` once, with a write
  token); its output goes to `<run-dir>/hub_upload.log`. An upload that
  prints no progress for 5 minutes, or runs over 30, is killed (logged as
  `killed`): during training the next save retries, and at the end the
  newest checkpoint gets up to 3 tries. A repo that can't be read stops the
  run before training, rather than starting fresh and overwriting the repo's
  checkpoint.
- **Replays:** off by default. `./train.sh --capture` turns them on: the
  first `--capture-envs` training envs of each IWAD (train.sh sets 1;
  `train.py`'s own default is 0) launch with `--continuous-capture` and record
  into `runs/<name>/replays/<IWAD>_<map>/` (e.g. `FREEDOOM1_E1M1/`; an env
  moving to another map records into that map's folder), and `train.py
  --capture-eval` records the held-out eval envs into `replays/eval<i>/`.
  Those first envs are the first groups (aim, proj, ...), so `--capture-types
  waypoint,id` (2026-12-03) records instead the first `--capture-envs` envs
  (1 when 0) of the first group of each listed type, into
  `replays/<type>/<IWAD>_<map>/`; that group keeps its type through
  `--mix auto=N`.
  Each file is 15 s of game time at 35 fps, named
  `diablodoom_YYYYMMDD_HHMMSS_mmm.mp4` by the wall-clock time it was queued.
  Segments run across episode resets (a reset shows as a cut). Capture
  doesn't change the game. A captured env produces roughly 5 game-minutes of
  footage per real minute, so watch disk use on long runs.
- **No blit (`--noblit`, the default):** the games launch with `-noblit`,
  which skips the SDL blit nobody sees in a headless game: about 4x more
  decisions per second for one env. The frame the policy sees and the replays
  come from the game's 8-bit buffer, so they are byte-identical.
  `--no-noblit` blits. `--nodraw` (benchmarks only) skips rendering as well,
  so the policy is blind and replay capture is off.

## Evaluating (`eval.sh`)

Both modes take the policy from the same places: `--checkpoint` if given,
else the Hugging Face repo's `doom-runner.pt` (`--hub-repo`, default
`thisisjimmy/DoomRunner`, downloaded into `runs/hub-play/` with the `hf` CLI
on PATH; a public repo needs no login), else, when that can't be
downloaded, the newest local `runs/*/doom-runner.pt`. `--no-hub` skips the
repo. A checkpoint from before the per-key head (56 outputs) is refused.

### Training-style eval (the default)

`eval.py` plays every training IWAD/map pair (every IWAD under `wad/` unless
`--iwads`; `--maps`, default `1 1`..`1 4`) `--group-size` times (8), each
game in its own window (no sound, `-window`, running as fast as it can;
`--headless` turns the windows off), with training's env, rewards and
rollout rules: the `--max-tics` limit (525), ended early by the portal and
key goals, from training's random group starts (`--seed`: from the clock by
default, printed so a run can be repeated). With more pairs than `--groups`
(the cores minus 2) they take turns, like training's map rotation. Nothing
is trained, saved or uploaded.

```sh
./eval.sh                                     # the Hub checkpoint, every IWAD, maps 1 1..1 4, 525 tics
./eval.sh --no-hub --max-tics 2100 --maps all
./eval.sh --headless                          # no game windows
./eval.sh --group-size 2 --groups 2           # 4 windows at a time instead of 64
```

It prints one line per pair and an overall one, in the `[it]` line's terms,
then the most used actions.

### Watching it play (`--iwad`)

`--iwad <path>` launches the game locally on that IWAD file, in a window
with sound, with the policy driving it. The game runs with `-rldrive` (real
time, normal play), and `eval.py` turns each decision's frame into the same
frame stack the policy trained on (its `--obs-size` and frame count, from the checkpoint).
Waypoints follow `--waypoint-mode` (corner by default: a route of the walking
path's turns to the next room, one drawn at a time, back on course after a
fall); the summary counts those set and reached. `--temperature T` samples each key at temperature T: 1 as trained, lower is
more decisive, 0 presses each key whose chance is over half.

```sh
./eval.sh --iwad ../../wad/UltimateDoom/DOOM.WAD          # Ultimate Doom E1M1
./eval.sh --iwad ../../wad/FreedoomPhase1/FREEDOOM1.WAD --checkpoint runs/stage1/doom-runner.pt --maps "1 2"
./eval.sh --iwad ../../wad/UltimateDoom/DOOM.WAD --temperature 0.5 --delay 0.3   # more decisive actions, slowed down
```

The drive stops at the exit, after `--max-decisions`, or on Ctrl-C. On death
it respawns (`RESPAWN`) with a new random gun and plays on (`--on-death stop`
stops instead), and the summary counts the deaths. The game window then
stays open for you; `--quit-at-end` closes it. (`--on-consult` went with the
CONSULT key, 2026-11-30.)
Each decision prints the action, the mode, the position and the sectors
gained, and the end of the drive prints its stats:

```
[eval] runs/stage1/doom-runner.pt
[eval] level FREEDOOM1 1 1: max decisions
[eval]   decisions 400, game time 23.3 s (815 tics)
[eval]   sectors gained +5 (12.9 a minute), exit no, died no
[eval]   health 100 -> 100, keys none, distance 3054 units (131 a second)
[eval]   forward 36%  back 26%  strafe 72%  turn L 31%  turn R 39%  fire 4%  idle 2%  USE 0
[eval]   top actions: PRESS DR 8%, PRESS WA 7%, PRESS AR 6%, PRESS WAR 5%, PRESS WAL 5%
```

Differences from training: `-rldrive` keeps normal play's on-screen `CMD`
echo, and explore strafes do what they do in a normal game (queue a combat
move) instead of `-rlenv`'s sideways step.

## Tests

The tests use pytest (the `test` extra; `./test.sh` installs it when
missing). Tests that launch the game are marked `game`.

GitHub Actions (`.github/workflows/training-tests.yml`) runs
`pytest -m "not game"` on every push and pull request to `master` that
touches `agent/rl/`, on CPU torch with no game build: the `game`
tests need an IWAD, and IWADs aren't in the repository. Run the full suite
locally before pushing.

```sh
./test.sh                          # everything, game runs included
./test.sh -m "not game"            # only the tests that need no game (~10 s)
./test.sh tests/test_learn.py      # one file
./test.sh -k resume -s             # by name, showing the tests' own output
```

`test.sh` passes its arguments to pytest; `.venv/bin/python -m pytest` from
this directory works the same. One file per module, plus shared fixtures
(fake rollouts) in `tests/conftest.py`:

- `test_env.py`: the reward terms on a faked engine; game: gymnasium's
  `check_env`, a 10,000-decision random agent that never wedges,
  determinism, `AsyncVectorEnv` throughput, command batches and explore
  strafes.
- `test_model.py`: IWAD/group allocation, map rotation and moving groups,
  `--maps all`, progress saves (frontier), tic budgets, checkpoints, RNG
  restore and `--obs-size`.
- `test_hub.py`: the Hub pull and push, stuck uploads and `eval.py`'s
  download (with a fake `hf`); a push carries a current `.onnx`, never a stale one.
- `test_onnx.py`: the numpy acting matches torch's; the exported actor gives
  PyTorch's logits and drives the same (skipped without the export and drive
  extras).
- `test_rollout.py`: group starts, warm-up actions and the key-to-action
  mapping.
- `test_learn.py`: advantages (chain decay too), value targets, the update
  and the auxiliary gun head.
- `test_autowaypoint.py`: training's automatic waypoints for a driven game
  (routes, random points, their waits).
- `test_eval.py`: `eval.py` refuses a checkpoint with the wrong outputs;
  game: `--iwad` drives a headless game, sets waypoints and prints its stats;
  the training-style eval prints a line per map and an overall one.
- `test_train.py` (game): resume, an interrupted run's eval, map rotation,
  two IWADs, replay capture, overlap, frontier starts and the health stop.

## Not yet in the engine

`-rlnocombat`, exit path distance, `ITEM` events, `STATEHASH`, and rendering
only at decisions. See SPEC.md §4.
