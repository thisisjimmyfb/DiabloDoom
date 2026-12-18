# DiabloDoom RL Environment — Spec

Status: living spec. Source plan: "DiabloDoom Gymnasium Integration Plan" (Claude Doc). History older than a week is trimmed; git has it.

## 1. Goal and scope

Wrap DiabloDoom as a Gymnasium environment that runs headless, many instances at once, faster than real time. A small policy learns to **run levels** (explore and find exits) and fight from the screen alone. An LLM/VLM makes gear decisions and steers with waypoints.

| In scope for the policy | Out of scope for the policy |
|---|---|
| Moving, turning, strafing, firing, using doors and switches | Gear: equip, unequip, salvage (LLM/VLM plus item cascade) |
| Choosing the keys held every game tic (W/S, A/D, turn, fire, USE) | Reading logs, state JSON or map coordinates |
| | Deciding when to hand off to the LLM/VLM (the harness, on a struggle meter; the policy's CONSULT until 2026-11-30) |

Standing rules:
- **Discrete commands only**, no scalar input (no `GOTO x y`).
- **Pixels only** for the policy, plus the engine's depth buffer rendered with the frame (§5.1). Engine state may drive rewards, episode ends, routing and the critic, never the policy's input.

## 2. What the codebase already has

| Piece | Where | Use |
|---|---|---|
| FIFO command driver, one command line per tic | `cmd_drain` / `cmd_dispatch` in `src/diablo/t_turn.c`, called first in `T_Ticker` | Action channel. `;` joins commands into one tic. |
| Turn state machine | `turnctrl.state`: EXPLORE, PLANNING, TARGETING, CONFIRM, PULSE, REACTION, ROUND_END | Routing: EXPLORE → policy; turn-based combat only with `-turnbased` |
| State dump | `T_DumpState` (mode, TP, queue, HP, position, angle) | Basis for the JSON state line |
| Kill, damage, sector tracking | `T_CountKill`, `T_CountDamage`, `T_TrackTick` / `SECTORS` | Reward terms |
| Save slots | `SAVE n` / `LOAD n` | Resets and new start states |
| Headless launch | `SDL_VIDEODRIVER=dummy` in `agent/doom_loop.sh` | Proven on the farm |
| Fixed-tic option | `singletics` in `src/d_loop.c`, `D_RunFrame` in `src/doom/d_main.c` | Fast-forward switch |
| Item pickup choke point | `D_BackpackAdd` / `D_BackpackAddDur` in `src/diablo/d_diablo.c` | `ITEM` events |
| LLM player and logs | `agent/doom_loop.sh`, `SYSTEM_PROMPT.md`, `PROMPT.md` | VLM handoff; logs are item-model training data |

The replay system (`d_replay.c`) records 15-second MP4 video, not inputs. There is no demo-replay determinism test; §10 replaces it.

## 3. Architecture

```
 Python (RTX 5080 box)                         DiabloDoom process × N  (-rlenv)
┌──────────────────────────┐                  ┌───────────────────────────────┐
│ Trainer (GRPO; PPO in P6)│                  │ FIFO driver (cmd_dispatch)    │
│ AsyncVectorEnv           │ ── commands ───▶ │ Game tics                     │
│ DiabloDoomEnv × N        │                  │   (T_Ticker under singletics) │
│ LLM/VLM handoff (CONSULT)│ ◀─ state JSON ── │ State emitter                 │
└──────────────────────────┘ ◀─ frame (shm) ─ └───────────────────────────────┘
```

- **One game per process.** Doom keeps all game state in globals, so `AsyncVectorEnv` scales by adding processes.
- **Two pipes plus shared memory per instance:** a command pipe in, a state pipe out (one JSON line per event), and the frame (and depth) in shared memory.
- **Event-driven steps.** The engine answers only when a decision is due: every tic in EXPLORE, so one `env.step()` is one tic; only a multi-tic driver command (the farm's WALK, GOTO, ...) or a frozen PLANNING step differs.
- **The harness hands off to the LLM/VLM** (2026-11-30), on a struggle meter (stalled progress), sending the engine's `CONSULT`; control returns to the policy back in EXPLORE. (Until then the policy chose CONSULT itself, as a key; it was removed at a fresh start.)
- **In-process library** (`libdiablodoom.so` + pybind11) if profiling shows the pipe round trip dominates.

## 4. Engine changes

The engine source (`src/diablo/d_rlenv.c`, `t_turn.c`) is the full driver reference; this table lists what the env relies on.

| Change | Detail |
|---|---|
| `-rlenv` | Enables the FIFO driver anywhere. Sets `singletics`; skips wipes, ENDOOM and continuous capture; suppresses the on-screen `CMD` echo and the wall-clock idle timer. |
| `SEED n` | Sets `prndindex` (the `P_Random` index, 0–255) right after `LOAD`: savegames don't store it, so without it the RNG position after a load depends on the process's history. `P_Random` also rolls all Diablo loot, affixes and defense checks. |
| `-cmdpipe <path>`, `-statepipe <path>`, `-shm <name>` | Per-instance pipes and the shared-memory frame (320×200 indices + palette + depth). |
| `STATE` command and auto-emit | One JSON line: mode, HP, position, angle, weapon, magazine, counters and the reward-only fields (`path_dist`, `path_rel`, `portal_dist`, `portal_rel`, `wall_dist`, `look_dist`, `wall_use`, `foe_dist`, `foe_rel`, `aim_on`, `aim_ray`, `aim_streak`, `attack_age`, `monstervis`, `hurt_floor`, `hurt_trapped`, ...). Emitted automatically when a decision is due. |
| `PRESS <keys>` | Holds keys for the next tic through the keyboard path: W/S, A/D, L/R, `CTRL` (fire). The policy's input. Between levels (2026-12-09) only `CTRL` counts: fire, pressed and released, skips the intermission's screens, as a player's does -- drive.py's way to the next level's start and its autosave. |
| `WAYPOINT ...` | One point in map units drawn on the automap (2026-12-03, a dark green square in the policy's map input; in the scene as the green menu skull, shown through walls, before -- now in training's replay videos only, `-replaywaypoint`; the farm's with `drive.py --replay-waypoint` / doom_loop's default, `REPLAY_WAYPOINT=0` to turn it off, 2026-12-04) until the player touches it (`waypoint_reached`). `WAYPOINTS ROUTE` (the turns of the walking path to the nearest unvisited room; the drill's and eval's) `WAYPOINT FRONTIER` (down that path, just past the first door) and `WAYPOINT RING <seed> <min> <max> [floor]` (2026-12-05, the aim, proj and melee drills' lure: walkable floor min..max away, else the farthest quarter if at least floor; none clears it) are the env's placements (`WAYPOINT VIEW`, a walkable point in view, the drill's until 2026-11-29: removed 2026-12-03). `WAYPOINT TO x y` (2026-12-08, the farm's: drive.py sends the VLM's `WAYPOINT x y` as this) routes to the point by the walking path (`RL_RouteTo`: corners at most 384 apart with swing points, as `WAYPOINTS ROUTE`, ending on the point), so every leg is a straight walk as in training, up stairs to a ledge rather than under it; a point no walk reaches is clamped to the reachable cell nearest it by xy distance plus floor height difference, and when that is more than a cell (32) off the route ends there and the point is then set as a plain waypoint (a trial waypoint past a wall keeps the policy pressing at it). A `routeto` event (the point, `to`, `moved`, `clamped`); drive.py puts a clamp into the next consult request (`waypoint_moved`). Lost, or the current point no straight walk from the player (`rebuild`), the route is built again from where the player is. |
| Events | `use` (mechanisms set going; `doors`, `closed`), `pickup`, `damage` (`inview`), `hurt` (`kind`), `shot` (`hit`, `proj`; with line attacks `pellets`, `hits`, `miss`, `center`, `center_miss`, 2026-11-28), `proj_end` (`hits`, `fired`, `self`), `waypoint_reached`, `exit`. |
| `GIVEGUN <seed> [KIT] [RANGED\|HITSCAN\|PROJ\|MELEE]` | A random gun (and kit) for the rollout. |
| `DRILL ON AIM [pct] [STILL] [HP <mult>]`, `DRILL ON PROJ [pct] [self] [HP <mult>] [PLAYERHP <mult>]` | The drills' monsters: never attacking, still (`STILL`, 2026-11-27), with mult × HP and the player with mult × max HP (2026-11-28). |
| `MONSTERS HIDE` / `SHOW`, `RESPAWN`, `ITEMS`, `VISIT` / `VISITED` | World setup per rollout. |
| `SPOT HURT <seed> [min] [max] [jitter]`, `PLAYERHP <mult>` | 2026-12-04, the waypoint drill's damaging floors: teleport to the safe side of a damaging floor's edge (a two-sided line with nukage, slime or lava on one side), min..max units out, facing it (the id drill's `SPOT`, a new kind); the player's max HP × mult outside a monster drill, the body filled to it at the start and each respawn (a drill's own `PLAYERHP` wins). |
| Damaging floors on the map | 2026-12-04: every automap -- the policy's map input, `MAPSHOT`, Tab -- fills damaging floors solid orange under the walls (palette 214; gray 167 in the policy's input, the only filled area and apart from every line's gray), once one of their lines is seen, so the policy can tell where the `hurt_floor` penalty is. |
| The player on the policy's map | 2026-12-09: none. The map is centred on the player and turned to its facing, so the player is always the centre, facing up; the arrow before (56 x 48 units) told nothing and covered a waypoint just short of touch. Tab and `MAPSHOT` keep the arrow. |
| The policy's map size | 2026-12-14 (the user's): drawn at the policy's own 128 x 80, 20 map units a pixel (shm v4, header words 36/40 its width and height; `RL_MAP_W`/`RL_MAP_H`/`RL_MAP_UPP`), the waypoint a 3 x 3 square; the env and the driver use it as is. Before, drawn at 320 x 200, 8 units a pixel (the same 2560 x 1600 units) with the 7 x 6 square, and shrunk by the env's area resize: 1-pixel walls averaged to about 40% and broke up, the waypoint a dim 2-3 pixel blob. Tab keeps 7 x 6. |
| Damaging floors in the path grid | 2026-12-04: a damaging cell costs 1024 to stand on (32 cells' walk), damaging rooms are never a route's target, and a corner's straight walk never crosses damage the path kept off -- `WAYPOINTS ROUTE`, `path_dist` and the corner and frontier points go around nukage unless there is no other way. The `hurt_floor` event: every tic the player stands on a damaging floor (landed, the game's own rule). |
| `-rldrive` | Control and output only, for driving a normal, real-time game with the policy (eval.py `--iwad`). `-rlenv` implies it. |
| `STATEHASH` (not yet) | Hash of player, mobj and turn-controller state, for determinism checks. |
| Exit path distance (not yet) | Engine pathfinder distance from the player to the exit. Critic input only. |
| `ITEM` event (not yet) | Emitted from `D_BackpackAddDur`: tier, item index, durability, rolled stats. |

## 5. Environment interface

### 5.1 Observation

- The screen as displayed: the scene, status bar kept.
- Downsampled (area-averaged) to 128×80 grayscale, the current frame alone (2026-12-13, the user's: the policy's GRU remembers, §6), then the map. Until 2026-12-13, 4 frames stacked: the current one and those 4, 16 and 64 decisions back (2026-12-06, `EnvConfig.frame_offsets` / `obs_offsets`: motion over a whole monster step at 4, a monster that just left the screen at 16, the fight ~1.8 s ago at 64; the last 3 decisions from 2026-12-04, the last 4 before), then the map. Gray only for the current frame (2026-12-11, the user's, `EnvConfig.frame_gray` / `obs_gray`; every frame's before): the depth carries the motion, bars and monster at distinct depths. A checkpoint keeps its own (`obs_offsets`, `obs_gray`; none meaning its last `obs_frames`, none of those meaning 4, and every frame's gray); `--obs-offsets` / `--obs-gray` resume one on others, its first conv converted channel by channel (`model.convert_stack_weights`: a frame's gray or depth kept where the new stack has it, else summed onto the new stack's same kind nearest it -- the current frame's for the current, an older one for an older -- the rest from zero, so a still scene acts as before; whole frames onto the nearest older one from 2026-12-06 to 12-11).
- With each frame (2026-11-22, `EnvConfig.depth`) the engine's depth buffer: each pixel's distance along the view direction, rendered with the frame (`-shm` segment version 2), shrunk to 128×80 by taking the nearest depth of each output pixel's area, and coded near-bright on a log2 scale (`env.obs.depth_code`: 254 at 16 map units .. 1 at 4096, 255 the status bar and the player's weapon, 0 the sky). See-through fences write none (2026-12-12, the user's; `rl_depth_skip`): a middle texture at least `RL_FENCE_OPEN` (15%) see-through stays in the gray, and the depth shows what is behind its bars, so a monster behind a fence stands apart in depth as in the open. The waypoint skull carried its own distance where nothing nearer was in front (2026-11-24 to 12-03, while the scene drew it). 2 × 80 × 128, 3 with the map (5 × 80 × 128 stacked until 2026-12-13, 8 until 2026-12-11). For vision: a monster's silhouette stands apart from the background, which texture and Doom's dim lighting hide in grayscale. It is the policy's one input from the engine beyond the screen (the no-oracle exception). A checkpoint records it (`obs_depth`), a resumed run keeps its own, and eval follows the checkpoint.
- Nothing from the state pipe.

### 5.2 Actions

Discrete, 109 actions, one decision every game tic: each action is the keys held for the next tic, the way a keyboard is played. The policy outputs one on/off logit per key (§6) and `model.keys_to_actions` maps the keys to the action sent.

| # | Action | Notes |
|---|---|---|
| 0–53 | `PRESS <keys>` | Every combination of one key or none from each pair: W/S run forward/back, A/D strafe, L/R turn, each without and with `CTRL`, the fire key (index 18·forward + 6·strafe + 2·turn + fire; 0 is `PRESS` alone). `G_BuildTiccmd` adds the keys to the ticcmd, so the player moves exactly as with those keys held (run speed, strafe-running, about 7° a tic turning). |
| 54 | `USE` | Doors and switches, including exits. |
| 55–107 | `PRESS <keys>;USE` | (2026-11-29) Each PRESS action but `PRESS` itself with USE in the same tic, a driver batch. (Index 55 was `CONSULT`, overriding every other key, until 2026-11-30; these were 56–108.) Before, USE overrode the other keys, throwing away the step's movement and shot, and its share crept to about 20% of drill steps. |

Everything else stays with the LLM/VLM or the harness: the engine's multi-tic movement (`WALK`, `TURNL`/`TURNR`, `GOTO`, ...), the turn-based combat commands, gear, read-outs and session control. No per-state action masks (they would leak engine state). In turn-based combat (only with `-turnbased`) every action is dropped and costs a step, until the combat cap ends the rollout.

### 5.3 Rewards

The reward is computed by the env (`env/env.py`, `DiabloDoomEnv.step`) from the engine's state line and events (§4); none of those fields is a policy input. Every step returns the sum of the terms below and, in `info["terms"]`, each term's share (logged per rollout in `rollouts.jsonl`). The magnitudes live in `RewardConfig`. Every term has a row here with its purpose; a new term gets one too. A step is one decision, one game tic. "Rollout" means from the reset to the end; once-per-rollout memory is cleared at each reset. A term is **one-off** (counts on its own step only) or **chained** (summed into the reward-to-go), §7.1.

#### Progress

| Term | Value | Purpose | Rule |
|---|---|---|---|
| `key` | +25 per colour | Keys open the locked doors on the way to the exit. | A key colour first held this rollout (the state line's `keys`). In training a new key also ends the rollout (the key goal). Chained. |
| `mechanism` | +10; −10 a door shut (`mechanism_shut`, 2026-11-29) | Doors, lifts and switches gate progress; don't close doors. | A USE that sets a mechanism going (a sector starts moving, or a switch flips), from the engine's `use` event, once a step. Since 2026-11-30 every use pays, doors included, the same one again too (`mechanism_once` False; the user's call): with doors left out and paid by nothing, the waypoint drill's useful USEs fell from ~2.5 to ~0.6 a rollout while its USE presses fell 60% -- it learned to press USE less, not to press it at doors. Door farming (reopening one as it shuts, ~every 5 s) is the risk to watch. Before: once per mechanism per rollout, never a door (`mechanism_once` True). A USE that sends an opening or open door closing (vanilla reverses it; the `use` event's `shut`) pays `mechanism_shut` instead, once a step: pressing USE freely, the policy opened and closed doors over and over. Chained. |
| `use_miss` | −8 (2026-12-04, the user's call: a USE at nothing almost as bad as shutting a door, −10; walls free since; −4 from 2026-12-01: USE still spreading at −2 -- walls and decorations about half the id scenes, 16 misses a melee rollout; −2 from 2026-11-30, −3 briefly that day; −1 from 2026-11-24: with every door and switch use paying `mechanism`, USE spread to every drill) | Keeps USE for doors and switches. | A USE (alone or with keys) with no `use` event, no switch or closed door in reach (`wall_use`) and no wall within `use_reach` (64, Doom's USERANGE; `wall_dist`) at the step's start: a USE at nothing. A USE against a plain wall is free since 2026-12-04 (the user's call). One-off. |
| `loot` | +5 per item | The Diablo loop: collecting items. | A Diablo item into the backpack, or armor, from the `pickup` event. Chained. |
| `item` | +0.01 per unit | A dense guide to `loot`. | While a practice item lies, each map unit closed toward it; moving away costs the same (`item_approach`). Chained. |
| `health` | +0.75 per HP | Healing worth a detour when hurt; the mirror of the hit penalties. | The HP a health pickup actually gave. Chained. |

The `exit` reward (+100, level completion, chained) was removed 2026-12-14 (the user's call): Freedoom E3M5's waypoint drill start sits by an exit, and 236 of its 240 drill rollouts exited about 36 tics in for +145, the drill's best payoff. The exit stays a metric (`exit_rate`, `eval_exit_rate`) and still ends the rollout.

The `sector` reward (+15 per room) was removed 2026-12-14 (the user's call): in the waypoint drill, the only training group it still paid in (the others start with every sector visited), it paid ~3 rooms (~47) a rollout of wandering with no waypoint reached. Rooms stay a metric: `sectors` in the rollout log, `eval_sectors` in evals, and the portal goal still counts them.

The `door` reward (+10 each time a shut door was opened, 2026-11-24) was removed 2026-11-29: the policy opened doors in the drills without it, and on the USE key it pulled against `use_miss` by construction, so the conflict check stopped the run (cosine −0.50). A door pays nothing itself; the room behind it paid `sector` (until 2026-12-14).

#### Waypoints and direction

| Term | Value | Purpose | Rule |
|---|---|---|---|
| `waypoint` | +5 (later on 2026-11-30; +7.5, half, before that); +15 (2026-11-30; +30 from 2026-11-24: navigation groups taught running forward, which leaked into the proj drill) × max(0.25, cos a), a from the facing to it at arrival (2026-11-24, `waypoint_facing_min`: the drill policy backed into them) | Follow the marker: in production the VLM steers the policy with waypoints. | A waypoint reached (`waypoint_reached`, the engine's touch, as the farm's; 2026-12-08, the env's 96-unit `waypoint_reach` removed); with a monster on screen (`monstervis`) at the step's start or end, −5 instead (`waypoint_foe`, −1 times, 2026-12-01). Chained. |
| `waypoint_look_approach` | +0.015 per unit closed × cos a, −0.015 per unit lost (half since 2026-11-30; ±0.03 from 2026-11-24) | A dense guide to `waypoint`: walk toward it facing it, so it stays on screen. | The distance closed toward the waypoint, times how squarely the player faced it at the step's start: backing in costs, strafing in pays nothing, ground lost costs in full. A jump over 64 units is not walking. With a monster on screen, ground closed costs instead (`waypoint_foe`, −1 times, 2026-12-01); ground lost costs as ever. Chained. |
| `look` | +`T`/2 × max(0, cos a) per tic (`T` = 1/105) | Face the way on, so the frames show where to go. | a is the angle to the walking path to the nearest unvisited room (`path_rel`: the farthest of the next 4 path cells the player can walk to in a straight line), else the nearest unvisited portal (`portal_rel`). Nothing while a waypoint is set. Chained. |
| `time`, `fast` | 0, off | | The clock and its pay-back for moving along the way on; `model.make_env` passes `time=0`. |

Waypoints (`--waypoints`, on by default): the env stands in for the VLM. The waypoint drill follows routes since 2026-11-29 (`drill_waypoint_place` "route": `WAYPOINTS ROUTE`, as eval's below -- the turns of the walking path to the nearest unvisited room, doors included): in view before ("view", `WAYPOINT VIEW`: a path-grid cell the player can walk to and see, 128–384 units away, near the view's centre; removed 2026-12-03), which never led through a closed door, so with no mixed groups nothing sent the policy to doors. With a noisy scripted follower over 15 s drill rollouts on five maps, routes entered 65 rooms and opened 9 doors against 32 and 2 in view; endless. Mixed rollouts (2026-11-25, `mixed_waypoint_place` "frontier", `WAYPOINT FRONTIER`): down the walking path to the nearest unvisited room, just past the first door on it, else 2 cells into the room, else the path's 12th cell; door and room waypoints are reached by touch only, the point just reached is never set again, endless. One left behind (2026-12-05, a teleport or a turn down another branch: it was kept until reached) is placed again from where the player is once it is off the policy's map or `frontier_reset_slack` (256) map units farther than when placed, at most once a second; a new point is a new waypoint, never a reached one (`wp_resets` in rollouts.jsonl). eval.py (2026-11-29, `waypoint_place` "corner", `--waypoint-mode corner`, the default there): a route, the engine's `WAYPOINTS ROUTE` -- the points where the walking path to the nearest unvisited room turns (each the farthest path cell reachable in a straight line from the last, checked every 16 units, at most `waypoint_corner_max` (384) on, past a closed door blocking it), only the current one drawn (2026-12-03: on the map alone, the one ahead no longer drawn) -- and from 2026-11-30 one ahead too (the first point 96 or more units on from the current, else the last: consecutive points are a median 65 units apart, 16% a single 32-unit cell, and the two skulls read as one; the green then sits a median 122 units on, and is off screen where the current is reached 14% of the time against 7% for the immediate next), the current green as ever, the one ahead a darker greenish yellow (dark olive; apart in the grayscale input: bright against dim), since the current has to slide off to the side as it is reached and the policy had nothing on screen until the next appeared; only the current is touched, the state line's `waypoint_next` the next. Swing points (2026-11-30): the policy follows a route looking at its current point, so it reaches each one facing the way it came, and the view is 90 degrees wide; where the way on turns more than 30 degrees from that (from the player's facing for the first point), the turn is walked in steps -- points at most 30 degrees on from the last heading, 56-96 units apart, each a straight walk off rims and lifts, swinging on from the corner or from a point backed off along the way in, ending on the next point, a path cell short of it, past a short jog, or for the last point another cell of the target room. In a probe of routes from 256 random spots on 32 maps, the next point was off screen where the last was reached 28% of the time with corners alone, 5.7% with swing points; a tight bend with no room 30 degrees off keeps its corner. At the once-a-second check (2026-11-30), a built route whose room is no longer the nearest unvisited one -- another more than 64 units nearer by walking -- is built again from where the player is ("retarget": at Ultimate Doom E1M1's start the nearest room is a sector just behind the player, a single point 160 degrees off the facing that a policy walking on never reached), and a later point nearer by walking than the current one takes over ("skip", no `waypoint` for the points passed). The `set` route event lists every point ([x, y, swing]), and each route event carries `swing` for the current one. The engine draws the next on reaching one (touch since 2026-12-08, as the farm's; or within 48 units at about the same floor height before); every second and after any drop of more than 24 units it checks the current point is still reachable by walking, and when it is not (a fall off a ledge) switches to the nearest point that is, by walking distance -- an earlier one, back to the start, if that is the way; the route is done once its room is visited (from 2026-12-08, on the last point, once that is touched: it no longer counts as reached on the room's entry, and a door on the way is opened), and the env asks for the next. Every group, endless; reaching a point (the engine's `waypoint_reached`) pays `waypoint`. With a noisy scripted follower on Ultimate Doom E1M1/E1M2 and Freedoom E1M2/E1M3, 116 of 119 points drawn were reached. The path grid (2026-11-29) charges extra for cells beside a drop of more than 24 units (+96, +32 one cell in) and for lift and moving-platform cells (+160; the grid takes their floors as at load), and a corner's straight line never drops more than 24 or crosses such a cell the path avoids: a sampling policy can't hold the precise line along a rim, and a platform crossed level with the floor rises or sinks under it. This shapes `path_dist` / `path_rel` everywhere, training included. 

#### Movement habits

| Term | Value | Purpose | Rule |
|---|---|---|---|
| `wall_look` | −0.05 per tic | Don't stare at walls: a view of bare wall shows nothing. | Each tic the first line ahead the player can't pass, see-through fences excepted while a monster is in view past them (`look_dist`, 2026-12-10; the monster condition 2026-12-11, after eval walked into bare fences; `wall_dist` still stops at them, so a USE at a fence stays free), is nearer than 48 units, unless a switch or closed door is in reach (`wall_use`). Chained. |
| `orbit` | −0.2 per tic (2026-11-29; −1 at first, 2026-11-28: a fresh per-key policy orbits on about 12% of steps by chance, and the gun drills dropped turning altogether, 0.49 → 0.00 of steps by iteration 160, aiming by strafing alone) | No circle-strafing around a target. | Each tic of a step that strafes one way while turning the other (`env.ORBITS`: A+R, D+L, with or without W/S and CTRL). The aim drill's first per-key run orbited its harmless monsters while backing off, since an orbit holds the crosshair on them for `track`; strafing or turning alone still tracks for free. Chained. |
| `momentum_flip` | −2 | No dithering back and forth. | A step moving 4+ units a tic more than 90° from the last such velocity within 20 tics, any direction (2026-11-24). Never with fists or the chainsaw while a monster is in line of sight (`foe_dist`; 2026-11-28, `momentum_flip_melee` False: stepping in and out is melee, and the charge landed on the switch from the gun drills' backing off to walking in; with none in sight since 2026-12-06, when fists still backed up on 20% of waypoint-drill steps while the charged guns fell to 10-14%). Chained. |
| `fall` | −10 per fall | Avoid drops: more than a step can't be climbed back, so one strands the player off the path, often in a pit or on nukage. | Since 2026-11-29 the state line's `floor` (the floor under the player) dropping more than `fall_step` (24, a step) in one tic: stairs (24 or less at a time) and lifts (8 a tic at most) never cost, a 32-unit ledge does; a multi-tic step or a teleport is not judged. Stairs are left alone on purpose: they can be walked back up. Before (and with an engine without `floor`): an unbroken descent faster than 10 units a tic at some point and at least 64 units in all, so the 25–63 unit drops cost nothing. Chained. |
| `turn` | 0, off (2026-11-27: the drills' monsters never attack, so the combat exemption never applied and following a target cost every tic; replays showed the policy firing as the target crossed the crosshair instead of following it) | | Was −0.1 per tic a turn key was held, outside combat. |
| `turn_waste` | 0, off | | Turning that gets undone over the last 8 tics. One-off. |

#### CONSULT (removed 2026-11-30)

The policy no longer hands off. Until 2026-11-30 a CONSULT key paid on triggers (a unique picked up, cued by the gold avatar border; turn-based combat): +30 for the first CONSULT on a live trigger, −15 spread over a trigger's grace when left unanswered, −15 for a CONSULT with no trigger. The three were zeroed and the key masked that day, then removed at a fresh start: the harness calls the VLM on stalled progress instead.

#### Combat

Every game launches with its map monsters on skill 2. Untyped groups fight them in a share (`--combat`, 0.5; stage 2: all) and the env hides them (`MONSTERS HIDE`) for the rest; typed rollouts set their own world (below). Every rollout starts with a random gun (`GIVEGUN`, the same for the whole group) plus the strength gear it needs and, with `gun_kit`, a kit for it (fists the most armour and strength, an AD gun the most AD, an AP gun the most AP, the BFG the most haste, flat CDR and Energy), never vitality.

| Term | Value | Purpose | Rule |
|---|---|---|---|
| `damage` | +11.25 per a monster's full HP | A dense combat signal: every hit is progress toward the kill. | The engine's `damage` event: the HP the player took off a monster over its max HP (the drill HP multiplier included), paid on the hit's step and kept whatever follows. Chained. |
| `view` | +2.5 per monster in view per full HP of damage | Keep the fight in view. | Each hit pays `view` × its share of the monster's max HP × the living monsters inside the 90° view cone then (`inview`). Chained. |
| `kill` | 0, off | | `damage` alone pays for fighting. |
| `aim` | By pellet (2026-11-28, `aim_per_pellet`): +10 × the share of a shot's pellets that hit, −8 / pellets (−10 until 2026-11-30) for each missed pellet × its near-miss share, ±3 `aim_center` by the facing ray | Fire when the shot will land; misses cost by how far off they were. | Each hitscan or melee shot (the engine's `shot` event with `pellets`) pays +10 × hits / pellets; each missed pellet −10 / pellets times its own share: its distance beside the nearest monster in sight (`miss`) over `aim_off_span` (64), at least `aim_off_near` (0.5; 0.2 until 2026-11-29, when the policy sprayed far monsters at about 33% hits, Ultimate Doom E1M3's 36 shots a rollout), all of it with none in sight or past 45°; plus +3 with the facing ray on a living monster, else −3 × the facing's near-miss share. Credited to the press's step (the shot fires a tic later). A press that fires nothing (cooldown, reload) is free. Why by pellet: by the press's crosshair, held-fire refires that sprayed wide earned the full +10, and a shotgun at range scored as one aimed shot. With fists or the chainsaw, a press whose facing ray finds a monster beyond reach (`aim_ray`) pays 0 (`melee_ray_neutral`, 2026-11-27: swinging on the way in cost −10 a press and the shared policy stopped firing in the gun drills too). A projectile gun's shot with no monster on screen costs `aim_off` (−8), only when a projectile actually leaves the gun (`aim_off_proj_fired`, 2026-11-29: holding fire through a reload is free, as for hitscan); on screen since 2026-12-14 (`aim_off_proj_screen`, the user's: by line of sight in any direction before, plasma and the BFG fired 7–13% of steps with nothing on screen, hitscan 0.5–1.5%). Without pellet events (an older engine), by press: the crosshair (`aim_on`) at each press, ±10, off target scaled by the lateral miss `foe_dist` × sin \|`foe_rel`\| the same way. One-off. |
| `track` | +5 per step that held the target | Follow the target before firing. | A shot that lands pays `track` back to each step before it that kept the crosshair on the same monster (the engine's `aim_streak`, restarted by anything else in the way), each step once: a shot credits only the steps since the last one. Credited back via `info["reward_back"]`. One-off. |
| `proj` | +10 per monster hit (2026-11-30; +6.25 before: the rocket launcher stopped firing), −8 a miss (2026-11-30: −10, symmetric, earlier that day; a fresh policy then stopped firing within 10 updates), −120 instead when it hurt the player (2026-11-23) | Land projectiles: a rocket, plasma bolt or BFG ball has to lead a moving target, so the result itself pays. | When a projectile the player fired is gone (`proj_end`): `proj_hit` per monster it damaged, direct or splash, each once, or `proj_miss` when none, times how far from a monster it ended (2026-12-14, the user's: the engine's `proj_end` `near`, its end point's 3D distance to the nearest living monster's edge, over `proj_miss_span` 128, at least `proj_miss_near` 0.25 of it, at most all; a sky shot ends where it reaches the sky; no `near` or no monster: all of it); `proj_self` in place of both when it hurt the player. Credited back to the step that pulled the trigger (`proj_end`'s `fired` maps to its `shot`; `info["reward_back"]`). One-off. |
| (miss ramp) | ×0.2 at update 0, rising to ×1 at update 100 (2026-11-30, `--miss-ramp`, `--miss-start`) | Let a fresh policy that can't aim yet keep firing. | Scales `aim_off` (missed pellets, off-target presses, a projectile fired at nothing) and `proj_miss`; hits and `aim_center` pay in full. A fresh run without it stopped firing within 10 updates. |
| `range` | +0.015 per unit; fists and chainsaw +0.1 (`range_melee`, 2026-11-27: the still melee drill's monsters stand 10–90 units outside the band, so walking in paid at most 1.35 against `momentum_flip`'s −17 a fist rollout) | Fight at the ready weapon's range. | Each unit the nearest monster in line of sight (`foe_dist`, any direction) moves toward the weapon's band (`env.RANGE_BANDS`: fists and chainsaw 0–64, pistol and chaingun 128–256, shotgun 96–256, SSG 48–128, rocket 192–512, BFG 192–768, plasma 128–512 (2026-12-07, from each gun's drill hits by distance; before: fists and chainsaw 0–80, pistol and chaingun 256–768, shotgun 128–512, SSG 64–256, rocket 192–768, plasma 128–640)); each unit away costs the same. Closing in pays only with that monster within `range_view` (45°) of the facing (2026-11-27: with the melee rate the policy backed into monsters facing away). A jump over 64 units pays nothing. Chained. |
| `hurt_floor` | −10/35 per tic (−10 a second); −10 stepping on, +10 stepping off | Keep off damaging floors. | 2026-12-04: each `hurt_floor` event (a tic standing on nukage, slime or lava); `hit_avoidable` pays only the one tic in 32 the floor deals damage. Stepping on and off (2026-12-06, `hurt_edge`): on the state's `hurt_floor` flag changing (not across a teleport, a death or the exit), so the moves that got the player off share the bonus; the matching cost keeps a dip from paying; `hurt_edges` [on, off] in rollouts.jsonl. Chained. |
| `hit_unavoidable` / `hit_avoidable` | −1 / −15 per hit | Dodge projectiles, melee and hazards; kill hitscanners early. | Each tic with a `hurt` event, whatever the amount: `hitscan` pays `hit_unavoidable`; `proj`, `melee` and `world` (nukage, crushers, barrels) pay `hit_avoidable`. Chained. |
| `death` | −1000 (2026-11-24: 10× the exit) | Survive. | The player dies; a drill respawns and plays on. Chained. |

The train line shows `kills`, the hitscan hit rate, `proj` (monsters hit per projectile) and `fire <seen>/<blind>`; metrics.jsonl has `acc` {gun: hits / shots} and `acc_shots` (2026-11-24), `proj_fired` / `proj_hits`, and each `rollouts.jsonl` row its `gun`.

#### Rollout types

`--mix` gives groups per type (`env.TYPES`). A type sets what the world holds, never how it is scored: **every type has the same reward function**, so an issue a situation causes shows up as an issue of the reward rules, wherever it happens. The drills start at the map start, rotate over their maps every `--rotate-every` batches, and end only on the exit or `--drill-tics` (525, 15 s, since 2026-11-26); a death costs `death` and respawns at once (the engine's `RESPAWN`, the same `GIVEGUN` again). No portal or key goal in the drills. Default `--mix aim=1,proj=1,melee=1,waypoint=1,mixed=4` (2026-11-29).

- **aim** (2026-11-22): one monster ahead at a time (`DRILL ON AIM`: never attacks, still wakes, chases and strafes; the next one 0–5 s after a kill; a stuck one replaced after 10 s without line of sight), a hitscan gun (`GIVEGUN ... HITSCAN`: pistol, shotgun, chaingun or super shotgun), every sector visited from the start so only fighting pays, no waypoints or items. The monster takes the player's full damage with `aim_drill_hp` (10) × its HP (2026-11-28), so it lives long enough to track while the game's damage stays as in production. Every training map (`--maps`), its monster spawning 128–768 units ahead within 40°.
- **proj** (2026-11-23): a rocket launcher, plasma gun or BFG (`GIVEGUN ... PROJ`) and `DRILL ON PROJ`: 5 monsters at once, 384–1280 units away in any direction, in sight, never attacking but chasing. Full damage with `proj_drill_hp` (3) × their HP, and the player's own splash at full (`proj_drill_self` 100) with `proj_drill_player_hp` (10) × max HP (2026-11-28), so a point-blank rocket costs `proj_self`, `hit_avoidable` and real HP without ending the drill. It plays `model.PROJ_MAPS` minus the eval maps: the maps where the drill's monsters can't crowd the player, from a one-off crowd test (at most 0.35 of them within 256 units on average while standing still, at least 4.5 alive). Ultimate Doom E4M2 was dropped 2026-11-27 (18 of a run's 21 deaths, falling onto a damaging floor).
- **Waypoints in the aim, proj and melee drills** (2026-12-05; melee 2026-12-06): `aim_waypoint_share`, `proj_waypoint_share` and `melee_waypoint_share` (0.20 each) of their groups, by seed, also get a waypoint, so a waypoint and enemies on screen meet in training and `waypoint_foe` makes it cost while one is on screen. It is a lure, never meant to be reached: `WAYPOINT RING` puts it on floor the player can walk to (no door, no damaging floor on the way), `drill_wp_ring` (448–736) map units away, inside the policy's map at any facing, or as far as the floor goes if at least `drill_wp_floor` (256), else none (every room is visited, so no route). It hops to a new such point once the player is within `drill_wp_near` (192) or once it is off the policy's map (`DRILL_WP_VIEW`: 1248 units to the side, 776 ahead or behind); a hop that finds no point clears it, and the next is tried a second later. A scripted player walking straight at it never got within 176 units. `rollouts.jsonl` marks these rollouts `drill_wp`.
- **melee** (2026-11-24): the aim drill's world and maps with fists or the chainsaw (`GIVEGUN ... MELEE`) at full damage. Its monsters stand still facing the player 70–140 units out to their near edge (`melee_drill_still`, `DRILL ON AIM ... STILL`, 2026-11-27), just past melee reach to twice it, so closing in is the player's: when they chased, waiting paid as much as walking in and the policy backed off with fists. Its own groups, so melee's closing in doesn't dilute the aim drill's aiming.
- **waypoint**: every map from its start, map monsters hidden, endless waypoints on routes (above) and frequent practice items (`ITEMS 175 50`: about every 5 s, half uniques). Damaging floors (2026-12-04): `drill_hurt_share` (0.3) of its rollouts, by seed, start at a damaging floor's edge (`SPOT HURT`, 48–128 units out, facing it), the route leading around it; every waypoint rollout with `drill_player_hp` (10) × max HP (`PLAYERHP`) so a stumble is survivable and the `hurt_floor` penalty is what it learns from.
- **id** (2026-11-30): telling look-alikes apart with nothing else going on -- the policy shot pillars and, pressing USE freely, opened and shut doors. Every map from its start, map monsters hidden, no waypoints or items, every sector visited, a hitscan gun. A 1-second scene (`id_scene_tics` 35) after another, 15 a rollout: the engine's `SPOT` teleports the player in front of one map object, by `id_mix` (decor 2, door 1, dooropen 1, switch 1, wall 1; mesh 1 on 2026-12-09): a standing decoration, a closed door, a door set opening, a switch, a plain wall (10% of the decorations with the aim drill's harmless monster too, `id_monster` -- the aim drill already pays shooting monsters). Mesh scenes (2026-12-09 only, the user's: the policy kept firing at Freedoom E1M1's grates; moved to the **fence** drill later that day): `SPOT MESH` before a see-through fence, `id_mesh_monster` (0.25) of them with the aim drill's monster frozen behind it, scene kind `meshmonster`, automix's id health counting a mesh scene right with no fire press. Every spot within USE reach (later 2026-11-30: decorations 0-24 units from their edge, lines 20-44 out and at most 24 to the side; 64-256 and 32-96 before, where a USE at an opening door mostly fell short for -1 instead of shutting it, and USE spread to every scene); from there one USE opened 99 of 101 closed doors, shut 89 of 90 opening ones, worked 88 of 97 switches, and did nothing at 120 of 120 walls. No reward of its own; per scene with scripted play on 8 maps: firing at a decoration about -41 (`aim_off`), opening a door with one USE +10, USE on an opening door -10 and spamming it there -49 (`mechanism_shut`), a switch +10, USE at a wall -1 a press (`use_miss`, -2 since later that day, -4 since 2026-12-01; free since 2026-12-04, -8 at nothing, and the wall scene no longer counts toward automix's id health); leaving each alone 0. Door scenes (door, dooropen; later 2026-11-30: the policy backed away from doors and mechanisms instead of going through) last `id_door_tics` (105, 3 s: a door opens at 2 units a tic, about 30 tics before the player fits) and get a waypoint `id_door_past` (64) units past the door's line, straight on from the spot, drawn with the next action and reached by touch only, so going through pays `waypoint` and the approach terms; the next scene clears one left unreached. Never from a side more than 24 units below the door's floor (2026-12-08): no step up into it, so the door's other side instead, a drop through it allowed (Doom E3M6's one door sits 88 up from its north room: half its door scenes could not be passed, 1-12% reached all run). A teleport step charges no fall, turn waste or momentum flip. Scenes come from the rollout's seed, the same for a group; `scenes` in the rollout log counts them by kind [scenes, with a USE, with a fire press], and `shuts` (2026-12-01, every rollout) the steps whose USE shut a door, which `mechanism_shut` pays into the `mechanism` term.
- **maze**: the rotating maps, map monsters hidden, no waypoints.
- **mixed**: the rotating maps, map monsters and waypoints (production).
- Removed: **combat** (2026-11-24, its groups to aim, proj and melee) and **door** (2026-11-24 to 2026-11-29: teleported in front of a closed door, the waypoint behind it; the policy opened doors in the other drills without it; the engine keeps `DOORSPOT`) and **fence** (2026-12-09 to 2026-12-12: scenes in front of a see-through fence (`SPOT MESH`), half with the aim drill's monsters frozen behind it; with Nature's convs and then the fine ones, over ~2500 iterations, the policy fired at monster and empty scenes alike, within a few points; the user's call: fences write no depth instead, §5.1; the engine's `SPOT MESH`, its cages and `DRILL ON AIM ... N` went with it).

maze and mixed rotate over the IWAD/map pairs with the frontier and the tic budget. Held-out eval runs `mixed` since 2026-12-03 (`--eval-type`; `maze` before): the map's monsters and the mixed rollouts' frontier waypoints, its rows adding `eval_waypoints` [set, reached], `eval_death_rate` and `eval_kills`. Eval env i plays seed 6i (2026-12-03, `EVAL_SEED_STRIDE`; seed 0 for all before, so every eval rollout had GIVEGUN's same gun, the plasma rifle): fixed across evals, and the 8 envs cover every gun. Each row of `rollouts.jsonl` carries its `type`.

#### How a rollout ends

| End | Kind | When |
|---|---|---|
| `exit` | terminated | The level is completed (no reward since 2026-12-14; +100 before). |
| `death` | terminated | The player dies (−1000); in a drill it respawns and plays on. |
| `key` | terminated | Training only: a new key colour (+25). |
| `portal` | terminated | Training only, `--portal-goal n` (default 1): n new rooms entered. |
| `time` | truncated | `--max-tics` game tics (default 525, growing per map without progress up to 2100; drills `--drill-tics`); the held-out eval runs `--eval-max-tics` (4200) with no portal or key goal. |
| `combat` | truncated | 20 steps in turn-based combat. |

The return is the plain sum over the rollout. GRPO compares rollouts within a group that started from the same state (§7.1).

#### Design notes

- **Only what the policy can perceive is rewarded as a behaviour.** It sees the current grayscale-and-depth frame and remembers through its GRU (4 stacked frames up to 64 decisions back before 2026-12-13), so a cue must survive that: hence the unique border rather than a status message.
- **Shaping state is reward-only.** `path_dist`, `path_rel`, `portal_dist`, `portal_rel`, `wall_dist`, `look_dist`, `wall_use`, `door_sectors`, `foe_dist`, `foe_rel`, `aim_on`, `aim_ray`, `aim_streak`, `monstervis` and the events are never in the observation.
- **Pairs that oppose by construction** (two outcomes of the same action) are left out of the conflict check (§7.4) rather than tuned apart.
- Magnitudes are tuned from training curves; watch for a term growing in `rollouts.jsonl` without progress following.

### 5.4 Episodes, rollouts and resets

- **Rollout:** up to `max_tics` game tics from one start state, a decision every tic. Ends early on death (outside the drills), exit or a goal. Produces one score R_i.
- **Combat cap:** the world is frozen in PLANNING, so steps there spend no tics. After M policy steps in PLANNING the rollout ends.
- **Reset:** `LOAD n`, then `SEED s` to set `prndindex` (§4). With a 256-entry table a seed is one of 256 start offsets; variety comes mostly from start states and action sampling.
- **Frontier starts:** after each batch, per (IWAD, map), the highest-return rollout that ended alive, in EXPLORE, at 80% of max HP or more (`hp_max`) with no monster in its sector after the player (`hunted`), not trapped on a damaging floor (`hurt_trapped`, 2026-11-25: no non-damaging cell within 24 path-grid steps; a portal goal ended rollouts the tic they stepped into a nukage pit and the next batch started there), short of the exit and with progress (a new sector or key) saves the game where it stopped to slot 5 with its visited sectors (`VISITED`, replayed by `VISIT` after each load). The save is copied into slot 5 of every instance on that map and slots 4 and 5 swap, so the progress is the next batch's start, the same for every member of a group. A batch without progress keeps the start and grows that map's rollout limit (`TicBudget`: ×`--tics-growth` 1.5 up to `--max-tics-cap` 2100); `--frontier-patience` (5) such batches at the full budget clear it. An exit clears the map's frontier. The saves and tic budgets are never written to disk: a new run starts every map from its beginning. `--no-frontier` turns it off.
- **Group reset:** all G instances in a group load the same slot and seed.
- **IWAD:** each instance runs one IWAD for its whole life. Save slots belong to one IWAD.
- **Training stand-ins:** (no CONSULT stand-in since 2026-11-30: `standin_consult` closed a turn-based round with `END` or salvaged a full backpack.) Practice loot (`--item-tics`, default 420) gives the policy items to walk to and pick up.
- **`info`:** tics per step, mode, group id, `reward_now` (the one-off part), `reward_back` (one-off credit for earlier steps). Mode is for logging and rewards only; it never masks actions.

## 6. Policy architecture

```
screen + depth (128×80, the current frame: gray, depth) + map
   → IMPALA CNN (3 stages of 16/32/32) → 512 features (LayerNorm, then ReLU)
   → GRU core, 512 units ──▶ action head: 9 key logits (on/off each), sampled
                                     ├▶ value head (+ HP, exit distance)  [critic, training only]
                                     └▶ gun head: 9 logits, the ready gun  [auxiliary, training only]
```

- **Per-key action head** (2026-11-28; one softmax over every key combination before): one logit per key (`env.KEYS`: W, S, A, D, L, R, CTRL, USE; CONSULT too until 2026-11-30), each sampled on or off; a step's log-probability and entropy are the sums over its keys, the KL to `--ref` the sum of the keys' KLs. `model.keys_to_actions` maps the keys to the `ACTIONS` index the env sends (opposite keys cancel, as held keys do; USE goes with the other keys, 2026-11-29), so the env, its rewards and the logs keep one action index a step (`FIRES`, `TURNS`, `ORBITS`, `USES` count the combined actions too). Why: under the softmax "fire" was 27 separate logits, one per movement combination, so when to fire had to be learned again for every way of moving; a key's logit now carries it whatever the others do. Starting biases (`model.head_prior`): CTRL on `FIRE_PRIOR` (10%) of the time, USE about 1 in 108, the move keys even. A checkpoint from before it resumes with the policy head (and its Adam moments) fresh, the trunk kept; `eval.py` refuses one.
- **Auxiliary gun head** (2026-11-28; `--aux-gun-coef`, 0.1): a linear layer on the GRU's output (the 512 features before 2026-12-13) naming the ready gun (9 classes, weapontype_t), trained by cross-entropy against the state line's `weapon`. Its gradient reaches the trunk, so the features encode which gun is up and the action head can act differently per gun; it is never a policy input (the gun is already on screen: its sprite and the status-bar panel), so the no-oracle rule stands. It has its own Adam parameter group; a checkpoint from before it resumes with the head and its moments fresh.
- **Actions are sampled**, not greedy, which is what makes a GRPO group's rollouts differ. eval.py's `--temperature T` samples each key at sigmoid(logit / T): 1 is the trained policy, toward 0 each key is on when its chance is over half. Training always samples at 1.
- **Value head** (one linear layer on the GRU's detached output (the detached features before 2026-12-13), plus HP and exit distance as privileged inputs) trains from day one. GRPO ignores it; Phase 6 PPO needs it.
- **The trunk** (2026-12-13, the user's; Nature's three convs, 8/4, 4/2, 3/1 at 32/64/64, before): IMPALA's CNN (Espeholt et al. 2018, `model.ImpalaStage`): three stages of a 3×3 conv, a 3×3 max-pool at stride 2 and two residual blocks (ReLU, 3×3 conv, ReLU, 3×3 conv, plus the input), at 16, 32 and 32 channels (`IMPALA_CHANNELS`), then ReLU and a linear layer to the 512 features: 15 convs, 10 × 16 at the end at 128×80 (`impala_out`), 5120 → 512. Why: every pixel is seen at full resolution before anything shrinks, and the pools keep a small monster's strongest response where a stride-4 conv blends it into its patch; residual blocks train stably at that depth; on Procgen it generalizes to unseen levels clearly better than Nature's (Cobbe et al.), and the fence probe (2026-12-11) fit its training maps (AUC 0.998) but not held-out ones (0.60–0.72). From 2026-12-12 new runs had `fine` convs (4/2, 4/2, 3/2, 3/1) with an `--obs-conv` choice, and for part of 2026-12-13 Nature's with 64/128/128 filters (never run); both removed, the user's call.
- **Feature norm** (`feat_norm`, 2026-12-13, the user's): a LayerNorm over the 512 features (the trunk's last layer plus the map encoder) before their ReLU, for new runs. Why: a fresh run (fine convs, iteration 114) had stopped firing, fire's logit about −11.5 on every frame (std 0.35 over an aim rollout), its bias still at the −2.2 it started from: the features had grown ~8× (|h| 10 → 84) and the head used their common part as a bias, which Adam moves far faster than the bias itself, so "fire less" outran learning when to fire. An offline toy (2000 aim-drill frames, REINFORCE on the fire key) collapsed the same way with either convs and either gray (|h| 9 → 180–320 in 100 steps); with the norm, |h| held at ~19 and fire fell ~100× slower, with a better AUC (0.74–0.82 against 0.61–0.66). The entropy floor (`--ent-target`) doesn't guard fire: it counts every key, and the move keys meet it alone. A checkpoint's weights tell whether it has the norm (`checkpoint_feat_norm`); it resumes with its own, and `--init` from one without it starts the norm fresh.
- **Size:** about 4.9 million parameters (with the map): 2.6M the 5120 → 512 layer, 1.6M the GRU, 0.2M the convs (2.5 million before 2026-12-13).
- **GRU core** (2026-12-13, the user's; `model.CORE`, 512): the features go into a GRU whose state is the policy's memory, in place of the frame stack (4 frames up to 64 decisions back before; `DEFAULT_OBS_OFFSETS` (0,) now, the stack machinery kept for `--obs-offsets`). The heads read its output. Acting runs one step (`Policy.forward`, `core_step`: the GRU's equations written out, which the .onnx export holds; state in `h`, out `h_out`); a rollout starts from zeros and carries the state through its respawns; drive.py forgets it at a start, a respawn or a LOAD (`Observer.h`). Training (`learn.build_batch`) cuts each rollout into sequences of `SEQ_LEN` (128) decisions, ~3.7 s, the last one padded, each starting from the state the rollout had there (`h0`, recorded by `run_rollouts`), and `Policy.forward_seq` runs them through `nn.GRU` with backpropagation inside each sequence; `--minibatch` and `--micro-batch` still count steps (whole sequences of them). The state carries on past a sequence while acting, but gradients don't. `--ref` runs each sequence from zeros (its own states aren't recorded). A checkpoint without the IMPALA trunk and the GRU (`model.checkpoint_impala`) doesn't resume, `--init`, `--ref`, drive or export; an .onnx without the state (`core` in its metadata) doesn't drive.
- **Precision** (2026-12-13, the user's; `model.SEQ_BF16`): the update (`forward_seq`) runs the convs (the IMPALA stages and the map encoder's) in bf16 under autocast, their memory traffic most of its cost; their output goes on in fp32, so the 5120 → 512 layer, the norm, the GRU, the heads and the losses are fp32, and the weights, Adam and the checkpoint stay fp32. Acting (rollouts, drive.py) and the .onnx stay fp32, so the recorded log-probs and the update's differ only by the convs' rounding. Since 2026-12-15 (the user's; `model.ACT_BF16`) acting on a GPU (`drive.act`: rollouts, eval, play) runs the convs in bf16 too, as the update does, acting about half the iteration's time; the .onnx export and CPU acting stay fp32.
- **Map encoder** (2026-12-15, the user's; `model.DEFAULT_MAP_FINE`): 3 x 3 convs at stride 2, 16, 32, 32 channels (128 x 80 to 16 x 10), then 5120 → 512, its output added to the trunk's before the norm. Before, 8 x 8 at stride 4 (8 channels), 4 x 4 at stride 2, 3 x 3 (16, 16): its first layer stepped 4 pixels at a time while a waypoint hop sits 5 pixels from the player. About 7.4M multiply-adds an observation (1.3M before; the IMPALA trunk 76M). A checkpoint with the coarse one resumes with the fine one fresh, its output at zero (the policy acts as before with the map's contribution taken out); play and export build a checkpoint's own (`checkpoint_map_fine`).
- **Map norm** (2026-12-15, the user's; `model.DEFAULT_MAP_NORM`): a LayerNorm of its own over the map encoder's 512 outputs before they are added to the trunk's, so the map enters at a scale it learns (the norm's gains and bias, in an Adam group of their own at `MAP_NORM_LR_MULT` x the lr, `lr_mult`: 1 since late 2026-12-15 (one lr for the whole model; the separate group stays so checkpoints resume), 10 at first, under which the KL rose 0.031 -> 0.046 and the clip fraction passed 0.3 in 600 iterations while aim kills fell 0.63 -> 0.40, then 3, under which the gains had settled (0.71 -> 0.76 in 1,300 iterations); a resumed run takes the code's multiplier, not the checkpoint's; `--lr` keeps the ratio) rather than one the trunk's size set (its output ~140 against the map's ~6-17 then: 1-5% 73 updates after the fine encoder started). A run resumed without it sets the gains once, from the first batch it acts on, to the map output's mean spread (`Policy.map_norm_calib`; train.py hands the actor's gains to the learner), so it acts about as before (at iteration 8467: mean KL 0.010 over 750 drill states); a new run starts them at 1, its encoder's last layer small, not zero (a norm of zeros passes gradients x 1/sqrt(eps)). Costs: the norm keeps the map's pattern but not its size, so a near-empty map comes out as large as a full one. Play and export build a checkpoint's own (`checkpoint_map_norm`).

## 7. Training

### 7.1 GRPO (pretraining)

- **Groups:** G = 8 rollouts from the same slot and seed; `--groups` (8) per batch, split over the rollout types by `--mix`.
- **Automatic mix** (`--mix ...,auto=N`, 2026-12-01, `automix.py`): N more drill groups whose type changes every update by each drill's key metric against its own decaying best per environment (2026-12-03: drill map, plus gun in aim / melee / proj; health averaged over environments by rollouts, 16 rollouts to count one; a best decays only while its environment is played) (counted as at least a floor: 1 hit or shot a rollout, 10% reach or in-band share) (aim, melee: hits a rollout; proj: per projectile gun, its shots a rollout and its range (2026-12-04: the share of its projectiles fired with a monster in sight that left from within the gun's `RANGE_BANDS`), the worst gun and key counting; waypoint: reach share; id: the share of right scene actions), over `--auto-mix-window` (20) updates; every drill keeps its `--mix` groups. Need is (1 − health)² past a `--auto-mix-deadzone` (0.25); every `--auto-mix-every` (10) updates the auto groups are shared by need (at most `--auto-mix-cap`, 2, to a drill), else evenly, and paid out each update by accumulated credit. Groups keep their type and map unless they must change. Logged as `mix` / `mix_health`; kept in the checkpoint; a warning when need outruns the auto groups.
- **IWADs:** training runs on every IWAD at once: Freedoom Phase 1 and The Ultimate Doom. Groups go map by map with every IWAD on each map. With more pairs than groups the groups rotate every `--rotate-every` (10) batches; each map keeps its frontier save and tic budget for its next turn. Each session shuffles the pair order with a fresh map seed (`map_seed` in `config.json`; `--map-seed` fixes it). `--maps all` is every map the IWADs share, minus the eval maps and, in stage 1, the boss-exit maps. The held-out eval maps (`--eval-maps`, default `random`) are `--eval-count` (2) maps drawn each session.
- **Advantage** (process): each step's reward r_t is split in two:
  - the **one-off** part n_t: the terms that judge only the action taken on that step (`RewardConfig.immediate`: `turn_waste`, `aim`, `proj`, `track`, `use_miss`). The env reports it per step as `info["reward_now"]` (plus `info["reward_back"]` for earlier steps: `proj`, `track` and pellet `aim` land after the press), and the rollout keeps it as `rew_immediate`.
  - the **chained** part c_t = r_t − n_t: everything else, which comes from a run of decisions, so earlier steps share its credit.

  The rule: a term is one-off when the step's own action fully decides it and no earlier decision set it up; chained when getting there took earlier steps. A new term must be put in one stream or the other: the env counts it as chained unless it is added to `RewardConfig.immediate`.

  ```
  σ   = std of every r_t in the group             (the collapse test)
  μ_c = mean of every c_t in the group
  G_t = Σ_{u ≥ t} γ^(tics from t to u) (c_u − μ_c)   (points; γ = e^(−3 / (35 · --chain-horizon)))
  s   = std of every G_t in the group              (the chained scale, metrics adv_scale)
  A_t = G_t · K / s + n_t                          (K = learn.CHAIN_POINTS = 30)
  ```

  The chained stream is discounted per tic (2026-11-28, `--chain-horizon` 3 s: a reward 3 s on weighs e^−3, 5%; with no decay a rollout's last kill or death moved every step before it). Only the chained stream is scaled, to K points per group std, the balance the reward values were tuned at; the one-off stream stays in points, the same in every group (2026-11-24: until then the std of their sum divided both, and a group with a death in it, std 100–300, shrank a press to almost nothing). Zero-variance groups are dropped ("collapsed"). `--norm-adv` (default on) then divides the batch's advantages by their standard deviation, with no mean shift.
- **Loss:**

  ```
  L = −(1/Σ|o_i|) Σ_i Σ_t min(ρ_i,t·A_i, clip(ρ_i,t, 1−clip_coef, 1+clip_coef)·A_i) + β·KL(π_θ ‖ π_ref)
      + entropy floor + aux_gun_coef · CE(gun head, weapon)
  ρ_i,t = π_θ(a_t|s_t) / π_old(a_t|s_t),   clip_coef = 0.2
  ```

  `--epochs` 3 per batch (2026-11-27: at 4 the clip fraction reached 0.4 and accuracy oscillated). β = 0 by default (no reference policy).
- **Group diversity:** `P_Random` is deterministic, so only action sampling separates rollouts. `--ent-target` (0.35) sets a per-state entropy floor as a share of the highest possible entropy, 9 ln 2 ≈ 6.24 nats (every key a coin flip), so 2.2 nats; states below it pay `--ent-coef` × the shortfall, states above are left alone. Zero-std groups are dropped and the collapsed share logged.
- **Trainer:** a PPO-style clipped-ratio trainer with the GAE replaced by group advantages, one process on one box (`train.py`). With `--overlap` (the games play the next batch while the update runs, one version behind) it is decoupled PPO (2026-12-13, the user's; Hilton et al. 2021): the clip is centred on the weights at the update's start (`learn.proximal_logp`), and the playing-to-those importance weight, capped at `learn.IW_MAX`, scales the policy loss; with no lag it is plain PPO.
- **Data:** the game's own levels across both IWADs, so the runner sees two texture sets and two layouts of each map slot. Possible later: community maps, randomized textures, player speed and turn rate.

### 7.2 Training stages

1. Exploration and combat: the rollout types of §5.3 (`--mix`); untyped groups fight in `--combat` (0.5) of the groups.
2. Every untyped group fights (`--stage 2`).
3. Scripted combat stand-in with an HP-loss penalty: learning which fights to avoid. **Open; details later.**

### 7.3 Phase 6: session fine-tuning with PPO

- The runner plays live sessions with frozen weights and no search, logging every decision: the frame, the action and its probability, the reward, the game build (`VERSION`), and the GRU state at the start of each segment. An hour of play is about 126,000 decisions (one per tic); pool sessions from several farm instances when one is too small.
- A session visits each state once, so there are no groups. PPO's critic scores each step:

  ```
  δ_t = r_t + γ·V(s_{t+1}) − V(s_t)
  A_t = δ_t + (γλ)·δ_{t+1} + (γλ)²·δ_{t+2} + …        γ ≈ 0.999, λ ≈ 0.95
  ```

  At one tic per step γ ≈ 0.999 gives a horizon of about 1,000 tics (≈ 30 s).
- **Critic:** before the first update on a session, fit the value head to that session's returns for a few epochs with the policy frozen. Normalize or clip returns, since CONSULT rewards are spiky. The last step bootstraps from V.
- **Update:** a few PPO epochs with a KL anchor to the shipped version. Data is discarded afterward (on-policy).
- **Eval gate:** run the fine-tuned runner on a fixed eval set. Ship only if it beats the shipped version. Run the same gate on each new game build.

### 7.4 Checkpointing and health

The execution environment can stop at any moment.
- Save at every update boundary: policy and value weights, optimizer state, counters, all RNG states. One file, `doom-runner.pt`, replaced by an atomic write (temp file, `fsync`, `os.replace`); a checkpoint that fails to load stops the run rather than starting it fresh. Older versions live in the Hugging Face repo's commits (`--hub-repo`). Beside it (2026-12-03, `--onnx`) `doom-runner.onnx`: the actor alone (observation in, the keys' logits out; observation settings and iteration in its metadata), written by `export_onnx.py` before each Hub push and at a run's end and uploaded with the checkpoint, so `drive.py` (`--hub-repo`, or `--checkpoint` a `.onnx`) drives on onnxruntime without torch, the Muse VM's `drive` extra.
- Discard rollouts in progress on restart.
- **Reward conflicts:** every `--conflict-every` (10) updates the learner takes each reward term's policy gradient alone (its advantages from that term's rewards only) on `--conflict-samples` (4096) samples and logs the cosine of every pair (`term_cos`; the console shows the lowest). A pair averaging below `--stop-conflict` (−0.5; −1 never) over `--conflict-window` (10 checks) stops training like the health checks. Pairs that oppose by construction are skipped (`learn.CONFLICT_SKIP`): `hit_avoidable` / `hit_unavoidable` (a hit is one kind or the other) and `health` / `hit_avoidable` (2026-11-23: a health pickup follows a hurt). `door` / `use_miss` stopped a run on 2026-11-29 at −0.50 for the same reason (two outcomes of one USE), and `door` was removed. Redundancy: a pair averaging `--redundant-cos` (0.9) or more over `--redundant-window` (30 checks) is logged as a merge candidate (`redundant`); a warning, never a stop.
- **Health checks** before each save: ReLU collapse (`dead_units` ≥ `--stop-dead-units`, 0.5) or an exploding gradient (`grad_norm_max` > `--stop-grad-ratio`, 100, times the median of the last 50 healthy updates once 20 exist; or > `--stop-grad-norm`, off by default; or any non-finite step) stops training with exit code 1: that update is not saved, there is no end-of-run eval, and no further upload starts. The metrics row records the reason as `stopped`.
- On startup, delete stale FIFOs and `/dev/shm` segments and kill orphaned DiabloDoom processes whose owner is gone, so several trainer processes can share one box.

## 8. LLM/VLM handoff and items

- **CONSULT** (the harness's, since 2026-11-30) is the only way decisions reach the VLM (the game cannot hand off on its own); it covers gear and, with `-turnbased`, combat.
- **Items:** `ITEM` events are queued, not episode-ending. Queued items go to the VLM at the next CONSULT.
- **Cascade:** rules first (below level, wrong damage type for the equipped gun, backpack full), then a small item model, then the VLM. `PROMPT.md`'s rule of matching the gun's AD/AP type to the gear is a ready-made tier-1 rule.
- **Strategy input:** the VLM's build choice (glass cannon, tank, AD, AP) becomes a stat-weight vector for the item model and the VLM's prompt.
- **Training data:** farm logs (driver commands, `[INSPECT]` lines, loot events) parsed into `(item, character state, VLM decision)` rows for the item model.
- **Labels by branching:** `SAVE` before an item decision, `LOAD` and play out each choice with the runner driving, and compare outcomes.
- **During training** nothing consults; the VLM answers only in eval and real runs.

## 9. Phases and acceptance

| Phase | Work | Done when |
|---|---|---|
| 0 | `-rlenv`, per-instance pipes, `singletics`, skip wipes/ENDOOM/capture | 8 headless instances answer `VERSION` on their own pipes, faster than 35 tics/s |
| 1 | `STATE` line and auto-emit, frame to shared memory, `DiabloDoomEnv` | `check_env` passes; a random agent runs 10,000 decisions without wedging |
| 2 | Actions, rewards, group resets, GRPO trainer | GRPO raises sectors visited on maps it never trained on |
| 3 | NVTX + `nsys` profiling of the per-tic loop | Time per tic split into the pipe round trip, the forward pass and the update, for 1 vs 8 vs 32 instances |
| 4 (likely) | `libdiablodoom.so` with `dd_create` / `dd_reset` / `dd_step` / `dd_destroy`, pybind11 | Pipe round trip gone from the profile |
| 5 | Item deferral (§8) | Items flow to the VLM at CONSULT; item model trained on farm logs |
| 6 | Session fine-tuning with PPO (§7.3) | A version fine-tuned on one session beats the shipped one on the eval set; one build change passes the eval gate end to end |

## 10. Validation

- **Determinism:** same slot, seed and command list, run twice: final `STATE` lines match byte for byte; `STATEHASH` matches mid-episode. GRPO depends on this.
- **Fast equals real time:** the same command list with and without `-rlenv` ends in the same state. Suspects if not: `T_TickCadence` cooldowns, the replay encoder, anything reading `I_GetTime` or `time(NULL)`.
- **Env contract:** `check_env` passes; shapes and dtypes match the declared spaces; the observation contains nothing from the state pipe.
- **Throughput:** decisions (tics) per second for 1, 8 and 32 instances, and the share of each tic spent in the pipe round trip.
- **Policy checks:** exit rate and time to exit on held-out maps; accuracy by gun in the drills.

## 11. Risks

| Risk | Why it matters | Mitigation |
|---|---|---|
| Hidden wall-clock dependencies | Fast runs diverge from real play | Fast-equals-real-time check; grep for `I_GetTime`, `time(NULL)` |
| Long rollouts in decisions | Up to 2,100 per-tic steps per rollout dilute one advantage over many near-identical steps | Process advantage with one-off terms and the chain horizon; PPO with a critic later |
| Pipe round trip per tic | The pipe and IPC cost is paid 35 times per game second per instance | Measure in Phase 3; Phase 4's in-process library |
| Drill habits leak | A habit one drill rewards (backing off, firing loosely, pressing USE) carries into the others through the shared policy | Per-type stats in `rollouts.jsonl`; reward fixes, never game-rule changes |
| Sparse exit reward | Exits are rare | Dense sector reward; frontier starts |
| `P_Random` is a 256-entry table | Variety comes from start states, not the RNG | Frontier starts across maps |
| GRPO groups collapse | Identical rollouts give zero gradient | Entropy floor; skip zero-std groups; log the collapsed share |
| Pixels-only loops | The policy revisits rooms or spins | GRU memory (planned), waypoints, the look reward |
| HUD churn | Every HUD change shifts the policy's input, world-space overlays included | Eval gate per build |
| CONSULT reward farming | Large rewards get exploited | Removed with the CONSULT key (2026-11-30); before: grace window, first consult per trigger, stand-in clears the trigger, a cost without a trigger |
| CPU-bound on one box | Single-threaded instances want a thread each | Size the instance count from profiling; keep repo, pipes and `/dev/shm` on the Linux filesystem under WSL2 |

## 12. Decisions and open questions

Decided:
- Training runs on the RTX 5080 box, as one process (`train.py`).
- G = 8; every IWAD under `wad/` (Freedoom Phase 1 and The Ultimate Doom).
- The policy fights in real time; turn-based combat stays available with `-turnbased`.
- Drills (aim, proj, melee, waypoint) beside mixed rollouts, one shared reward function.
- CONSULT is an environment signal that drives Muse VM; the harness sends it on a struggle meter (2026-11-30; the policy chose it itself before, its item trigger a unique picked up, cued by the gold avatar border).
- The status bar stays in the policy's view; the depth buffer is its one extra input.
- Policy weaknesses are fixed through rewards and drills, never by changing game rules.
- Phase 6 uses PPO on logged sessions, no live search. The critic gets HP and exit path distance.

Open:
- The GRU core.
- Third stage: fine-tuning with the scripted combat stand-in and an HP-loss penalty.
- Reward magnitudes (§5.3).
