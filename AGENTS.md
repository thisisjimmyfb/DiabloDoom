# AGENTS.md — DiabloDoom

> Working agreement for agentic contributors (human or AI) on this repo.
> The turn-based mode design lives in `DIABLODOOM.md` — read it before touching
> anything turn-related. This file is about how to work here, not what to
> build.

## What this is

DiabloDoom is a fork of **Chocolate Doom 3.1.1** (GPL) with a Diablo-style
loot and equipment system layered on top: tiered drops on every kill,
a grid backpack + paperdoll character screen, item icons, a stat screen,
and save/load persistence. Since 2026-11-18 combat is real-time Doom
by default: turn-based combat (discrete Tempo turns, numbered targets,
preview-confirm, no aiming) is kept but off, and the launch flag
`-turnbased` turns it back on (`t_turnbased`). The weapon kits -- AD/AP
damage, AS attack speed, CD cooldown/reload, magazines -- apply in both:
real-time fire goes through the same `P_FireDiabloWeapon`, its hitscan
hits taking Diablo damage too. Without it the game stays in explore mode,
monsters are never frozen (only `-rlspawn` practice monsters are), Right
Ctrl is the plain fire key, the driver's `ATTACK` does nothing in
explore, and enemy health bars fade 10 s after the player's last attack.

## Build & run

```sh
# from repo root
scripts/build.sh                      # cmake build into ./build (Debug by default)
scripts/build.sh --release            # optimized Release build
./build/src/chocolate-doom -iwad <path-to-iwad>
```

Test rig: Xvfb on `:96` (currently 1280x800). Capture the game window by
title with `~/workspace/doom/wshot.py` — with `window_width 1280` /
`window_height 800` in chocolate-doom.cfg the game window is 1066x800
(aspect-corrected). Do **not** use the old `xshot.py` root capture: it grabs a fixed
640x400 region and will crop the status bar out of frame.

## Status-bar face: the playing agent's avatar (reference image + generated assets)

SUPERSEDED 2026-10-23: the earlier design (decode the agent's .webp
at startup via vendored libwebp) is DEAD — the user killed it. The
.webp is a single static frame; it cannot generate expressions on
its own, and no expression variants exist in the avatar asset (its
animated variants are activity states — idle, working, making
something, milestone — not faces). So the engine does NOT read
.webp files. Instead:

- **Reference image:** the generating agent works from a
  front-facing head image of the user's avatar (default example:
  Jolly's face, the default Muse avatar). The repo does not
  currently carry the Jolly reference image itself — the shipped
  artifact is the built PWAD below.
- **Agent instructions:** `agent/MUSE.md` tells a Muse how to
  generate the face-state asset set from a reference image and wire
  it into the Doomguy status-bar face system (42 lumps: STFST look
  frames, STFST pain frames, STFGOD god mode, STFDEAD dead) — at
  35x31, the full face window, as PLAYPAL-quantized patches packed
  into a PWAD loaded with `-file`. The hi-res RGB overlay is
  future engine work, not a present mechanism (see MUSE.md). The
  shipped default is `agent/jolly.wad` (Jolly, smoke-tested in-game); first-time
  setup copies it to the gitignored `avatar/` slot and launches
  with `-file avatar/jolly.wad`.
- **Fallback:** no generated assets present → the vanilla Doomguy
  face, unchanged.

Expression work done 2026-10-23 (previews, not shipped assets):
Jolly at 24x29 in all six states (normal / look left / look right /
pain / god / dead), god and dead made exactly mirror-symmetric,
mouths drawn at final resolution (thin features get lost in the
downscale otherwise). Files: `~/workspace/jolly_expressions_24x29.png`,
`~/workspace/jolly_dead_24x29.png`. The 42-lump Jolly PWAD built
from these previews shipped 2026-10-28 (`agent/jolly.wad`,
guide `agent/MUSE.md`).

## VM automation driver

On Muse VMs (`D_OnMuseVM()` — `JARVIS_FQDN` contains `metaaivm.com`),
`T_Ticker()` polls `/tmp/doom_cmd.txt` every tick, executes one command per
line, then deletes the file. Commands include: `WALK` (persistent — keeps
walking until enemy, *reachable* loot (once per item: later walks ignore
an item WALK already stopped for, until it's gone), or blocked;
`WALK <angle>` turns by that relative angle first (-90..+90 degrees;
negative turns left, positive turns right) and walks forward a small
fixed distance (64 units) instead), `USE`
(use the door/switch in front of the player; explore mode), `WAIT`
(hold every later queued command — diagnostics included — for one
fixed 2-second beat while the world keeps ticking; stacks, capped at
10 s; exists so a door crossing can be one batch: `USE`, `WAIT`,
`GOTO`, with no vision round-trip inside the door's open window), `GOTO <x> <y>`
(absolute map coordinates — grid-BFS pathfind, Z-aware: a cell step up of more
than 24 units doesn't exist to the pathfinder, matching the engine's
own step limit, so targets on a drastically different height are
unreachable by construction; target clamped to nearest walkable
cell; grid conversion is floor division, so negative coordinates
register in the right cell; GOTO walks re-centre onto
the current cell when stalled off-centre across a face line, and
COLLECT rides on GOTO — it filters loot positions and hands them
over as destinations), `KEYS`, `SECTORS`
(visited-sector progress), `TURNL`/`TURNR`, `ATTACK`, `UNDO`, `END`, `COLLECT`,
`MAP [tics]` (open the automap like Tab for <tics> game tics -- default 18,
0.5 s; clamped to 1..350 -- then it closes by itself; MAP while open
closes it; explore mode only, 2026-11-14),
`MAPSHOT` (2026-11-18: draws the automap and saves it as
`doomshots/mapshot_<ts>_<gametic>.png` within one tic, then closes it, so
the screen and the published frame never show the map; the `mapshot`
event carries the file, the player's position and facing, and the map
view: a 320x200 frame pixel (px, py) is the map point
(x0 + px * upp, y0 + (h - py) * upp) -- the PNG itself is scaled up, so
scale its pixels to 320x200 first; the shot is zoomed to fit the player's
sector -- its lines within 1024 units, with a margin, at least 256 units
each way -- and shows the waypoint as a green square), `WAYPOINT <x> <y>` / `WAYPOINT`
(2026-11-18: set / clear one point in map units, `src/diablo/d_waypoint.c`;
it is drawn as the menu skull (`M_SKULL1`/`M_SKULL2`, the IWAD's own,
blinking as in the menu), recoloured green by brightness onto the
palette's green ramp (112-127), at 1 map unit a pixel (2 before
2026-11-19; about a pickup's size; 6 px wide at least) standing on the floor (before: flat white, then green, then a
pillar textured with the status bar, then the respawn fog `IFOG` --
the automap square is green too) that shows through walls,
and nothing while out of view (no edge arrow since
2026-11-18); touched as a pickup is (2026-11-19: the player's box and a
20-radius thing's overlap, its floor within the player's height; within 64
units before) it is cleared with a `waypoint_reached` event; the state line carries
`waypoint` [x, y] while one is set; a level load clears it; the VLM sets
it in production, the training env in training, with `WAYPOINT RANDOM <seed>
[min]` (and, 2026-11-24, `WAYPOINT VIEW <seed> [min] [max]`, the waypoint drill's: a random path-grid cell the player can walk to (doors it can open) and see, min..max units away (default 0..512), its floor within the vertical view, within the narrowest of 10, 20 or 40 degrees of the facing that has one, the walk at most 1.5x the straight line, `RL_ViewPoint`): a random standable point of a sector next to the player's (its
own sector before), one it can walk into from its part of its sector,
through doors it can open, door and small sectors (stair steps) leading
on to the sector behind them, min or more units away (else any 96 or
more); `WAYPOINT` and `MAPSHOT`
show their `CMD` echo under `-rlenv` too, so training sees what
production shows),
`FORCEMAP <every> [tics]` (`-rlenv` only, 2026-11-14; also the launch flag
`-rlforcemap <every> [tics]`, which works under `-rldrive` too: after every
<every> gameplay commands -- WALK, turns, strafes, USE, CONSULT; LOAD resets
the count -- the next explore decision point opens the automap for <tics>
(default 1) and publishes that frame, the state line marking it
`forced_map`; 0 turns it off),
`VISITED`/`VISIT <offset> <hex>` (`-rlenv` only, 2026-11-14: read / mark
the visited sectors as a hex bitmask, one digit per 4 sectors; training
carries a progress save's visited list across its LOAD), `SCREENSHOT`, `CAPTURE`/`REPLAY` (15 s MP4; the encode runs on a
worker thread since 2026-10-19, so the game never stalls waiting for
x264). Launching with `--continuous-capture` turns on continuous capture:
every full 15-second buffer is queued for encode automatically and
saved as its own timestamped segment MP4, so a whole session lands
on disk without any CAPTURE command (the farm launches this way). A
driver-command LOAD restarts the capture: the in-progress segment is
dropped, so no segment ever straddles a load cut (2026-10-24) — only
driver loads need this, because a driver load shows no UI, so the cut
looks abrupt in the video; menu loads show the menu. `SAVE n`/`LOAD n` drive the save slots (0 = the autosave pair,
progress_auto1.dat + doomsav0.dsg; 3–5 = plain Doom savegames, mirroring
the load menu), and `QUIT` flushes the log and shuts the game down
cleanly from inside. QUIT never saves (2026-11-13: the save was split
out into SAVE): the farm sends `SAVE` then `QUIT` instead of killing the
process (SIGKILL discards the buffered log), and the driver's one command
per tic lands the save before the quit. QUIT skips the ENDOOM
exit screen, which otherwise waits forever for a keypress nobody sends.
Every executed driver command is also shown as an on-screen status message (`CMD <command>`, vanilla message pipeline, 4 s) so screenshots and replay segments show what the agent sent, not just the log. Screenshots come from the game's own framebuffer
(`SCREENSHOT` driver command), so no tearing — files land
timestamped as `diablodoom_<ts>_NN.png` under `/tmp/doomshots/doomshots/`
(that nested dir must exist; the game only creates `/tmp/doomshots`).
Replay MP4s land under `/tmp/doomshots/`. The farm driver is
`agent/doom_loop.sh`; it reads its instructions from
`agent/SYSTEM_PROMPT.md` (agent rules) and `agent/PROMPT.md`
(strategy).

RL environment mode (`-rlenv`, 2026-11-12; design in
`agent/training/SPEC.md`, code in `src/diablo/d_rlenv.c`): enables the
same driver anywhere, on a per-instance `-cmdpipe <path>`, with JSON
event lines on `-statepipe <path>` and the frame (320x200 indices +
palette) in a `-shm <name>` segment. It runs `singletics` (as fast as
possible) and turns off wipes, ENDOOM, the CMD echo, the idle Zug Zug
timer, config save, and saving on QUIT. Replay capture is off unless
the instance runs `--continuous-capture` (optionally with `-capturedir
<path>`): then segments are timed by game time (gametic, so a paused or
uncapped clock still plays back at 35 fps), named
`diablodoom_YYYYMMDD_HHMMSS_mmm.mp4`, encoded video-only (veryfast, CRF
28), never restarted by a driver LOAD (segments run across episode
resets), the game waits for the encoder rather than dropping frames,
and QUIT flushes the partial last segment. Stepping is
decision-driven: when the driver is idle and the game is waiting for
input (explore: every tic since 2026-11-15, unless a multi-tic command
-- WAIT, a 45-degree turn, SURVEY, WALK, GOTO, COLLECT -- still runs;
planning, dead, or between levels), the engine publishes the frame, sends one `decision` line, and
blocks on the pipe until the next command. `STATE` sends a state line
on demand; `SEED n` sets `prndindex` (send it after `LOAD`; saves don't
store it); level completion sends an `exit` event, and a player USE that
sets a mechanism going (a sector starts moving, or a switch flips) sends a
`use` event listing those sectors and switch lines (the env pays its
mechanism reward once per mechanism; 2026-11-24 `doors`, those sectors that are doors, and `closed`, those
of them fully shut when it began: the env's per-opening door reward). `DOORSPOT <seed> [min] [max] [jitter]`
(`-rlenv`, 2026-11-24, `RL_DoorSpot`, the door drill): teleports the player in front of a random closed door
it can open, facing it, the waypoint past it, with a `doorspot` event (`line` -1: none found); `WAYPOINT DOOR
<seed> [min] [max] [vmin] [vmax]` (2026-11-24, `RL_DoorPoint`): the waypoint past a closed door in view the
player can walk to and open, no teleport, else as `WAYPOINT VIEW`, with a `doorpoint` event; `WAYPOINT
FRONTIER` (2026-11-25, `RL_FrontierPoint`, the mixed rollouts'): down the walking path to the nearest unvisited
room, just past the first door on it, else 2 cells into the room, else the path's 12th cell, with a
`frontierpoint` event (`door` its sector or -1, `far` 1 for the 12th cell). Pickups (2026-11-14): each thing the player
picks up sends a `pickup` event (`kind` loot, armor, health, key or
other; `hp` the health it gave) for the env's loot and health rewards. Approach (2026-11-14): the state
line carries `exit_dist` and `frontier_dist` (and, since 2026-11-14, `sector`, the
player's current sector index, for the training rollout log), map units to the nearest
exit line and to the nearest passable opening into an unvisited sector
(-1 when none), and since 2026-11-16 `portal_dist`, to the nearest
passable opening of the player's current sector into any other sector
(the env's distance penalty uses this one), and `portal_rel`, the angle
(degrees, positive left) from the facing to the nearest portal of the
current sector into an unvisited sector, left out when it has none (the
env's look reward; since 2026-11-17 both prefer the portals through a
door or onto a lift -- door and lift sectors found from the line
specials that move them -- falling back to all portals, and the line
carries `door_sectors`, the visited sectors that are doors, so the
env pays a door crossing once; and, `-rlenv` in explore, `path_dist` /
`path_rel`, the walking distance and direction to the nearest unvisited
room on a 32-unit grid built per level load by the GOTO pathfinder's
rules, doors passable when the player can open them -- the env's time
penalty and look reward use them first; since 2026-11-18 also
`path_ahead` [x, y], the cell 6 cells (192 units) along that path, or
the target room's first cell when nearer: where the training env puts
its WAYPOINT), and `wall_dist` / `wall_use`, the distance along the
facing to the first line the player can't pass (-1 beyond 128) and
whether a switch (pressed one-shots too, 2026-11-17) or closed door (a
locked one only with its key, a remote door's face too; 2026-11-17) is
within USE range ahead (the env's wall_look penalty; its use_miss
exemption until 2026-11-18), and (2026-11-17) `wall_line`, the index of the line
`wall_dist` measures (the env's `use_wall` reward until 2026-11-18; unused since), and (2026-11-19)
`hp_max` and `hunted` (a living monster in the player's sector targets the player), the
frontier save checks (and, 2026-11-25, `hurt_floor`: the player's sector has a damaging floor, and `hurt_trapped`: on one with no way off it within 24 path-grid steps, `RL_HurtTrapped`), and (2026-11-20) `foe_dist`, the distance to the nearest
living monster in line of sight, any direction (within the 90-degree view at
first), woken or not (-1 none), the env's range reward, and (2026-11-27) `foe_rel`, that monster's angle from the facing (degrees, -180..180, positive left; left out when none: the env's range pays closing in only facing it), and (2026-11-20) `attack_age`, tics since
a monster last began an attack on the player (`A_FaceTarget`, the first action of every
attack state; practice and hidden monsters don't count; -1 none since the level or save
loaded), the env's combat test for its turn penalty, and (2026-11-21) `aim_on`, a hitscan shot
now would be aimed at a living monster (`P_BulletSlope`'s three autoaim probes, 1024 units;
2026-11-23: the facing probe alone with the pistol or chaingun, whose single bullet flies along
the facing -- the side probes, 1<<26 either side, only set a spread shot's slope; 2026-11-24: with fists or the chainsaw
the facing probe at their reach, `MELEERANGE` / +1, as `A_Punch` / `A_Saw` trace; 2026-11-27: the facing probe alone for every weapon, the shotguns too -- the centre ray must hit the monster, no tolerance either side; practice and
hidden monsters don't count), the env's aim reward, and (2026-11-27) `aim_ray`, the facing ray finds a living monster within 1024 units, any weapon, in reach or not (the env's melee aim: out of reach is neutral), and (2026-11-22) `aim_streak`, the consecutive tics
those probes found the same living monster (anything else in the way, a skipped tic or a level load restarts it; 0 off
target), the env's track reward -- reward shaping only, never
a policy input, so the 2026-10-21 no-oracle ruling for the farm agent
stands. One exception (2026-11-22, the user's call): the depth buffer (`-shm` segment
version 2: 320x200 uint16 map units along the view direction after the palette, 65535
sky, 0 status bar and the player's weapon; `RL_DepthBegin` / `RL_DepthCol` /
`RL_DepthSpan`, filled by the renderer's wall, plane and sprite drawing while `-shm` is on; 2026-11-24 `RL_DepthPixel`: the waypoint skull writes its own distance into its pixels, depth-tested -- only where nearer than what the renderer drew, so its colour shows through walls but its depth doesn't)
is a policy input beside the grayscale frame, for vision: rendered with the frame, it
shows what is on screen, not hidden state.
Automap (2026-11-14): it also carries `automap` (the map is on screen).
Training's forced map glances, which used it and the engine's
`FORCEMAP`, were removed 2026-11-16 (the policy's 4 frames of memory
can't hold a glance); `FORCEMAP` / `-rlforcemap` stay, off unless sent.
Keys (2026-11-14): it also carries `keys`, the key colours held (1 blue,
2 yellow, 4 red; card or skull), for the env's once-per-colour key reward.
Fast movement (2026-11-15): `-rlfast <units>` (`-rlenv` only) makes the
state line carry `fast_tics`, the explore tics since the last decision on
which the player actually moved at least <units> map units since the tic
before (position, not momentum, so pushing into a wall never counts; a
jump over 64 units -- a teleport or LOAD -- is not movement), for the
env's velocity reward; the env adds the flag itself.
Per-tic input (2026-11-15): `PRESS <keys>` holds keys for the next tic
through the keyboard path (`G_BuildTiccmd` adds `T_DriverPress()` to
the ticcmd): W/S run forward/back, A/D strafe, L/R turn at the run turn
rate (about 7 degrees a tic), `CTRL` the fire key (2026-11-18: the ready
weapon, fists when none, as held Ctrl; `PRESS W CTRL`), any combination,
`PRESS` alone holds nothing. Explore only; it cancels a running WALK/GOTO (only a running
one: cancelling a GOTO zeroes momentum), every gameplay command line
starts by releasing the keys, and under `-rldrive` they stay held until
the next line. PRESS is never logged or echoed (it comes every tic). This
is the policy's input; the multi-tic commands stay for the farm driver.
Command batches (2026-11-15): commands joined with `;` on one line all
run in the same tic, in order, with no gate between them (`PRESS W;
PRESS A; USE` runs, strafes and uses on one tic; several PRESS commands
in a line add their keys up). Separate lines still run one per tic, so
a `USE` / `WAIT` / `GOTO` batch keeps its spacing. A line counts once
toward FORCEMAP's command count (by its first command).
CONSULT (2026-11-13): the state line carries `monstervis` (a living
monster on screen while exploring), `backpack_full` and `bp_count`, the
CONSULT triggers; `-rlspawn <tics>` (`-rlenv`, and `-rldrive` since
2026-11-17 so eval.py --iwad shows them)
spawns practice monsters on screen while exploring (in sight, 128-384 units ahead, within 30
degrees of the view; one at a time, facing away and deaf, flagged
`MF_RLPRACTICE`; a private RNG seeded by `SEED`). They never trigger
combat (2026-11-14): one that would acquire the player is removed
instead, they never count as combatants, and each is removed 5 s after
spawning or when a save holding one is loaded,
because map monsters almost always acquire the player the moment they are
seen; and the `CONSULT` driver command (the training stand-in's hand-off)
removes every practice monster, in sight or not (2026-11-17), and never
a map monster (since 2026-11-18 under `-rlenv` too, where it killed those
in sight before: the policy fights them).
Combat in training (2026-11-18): `MONSTERS HIDE` / `MONSTERS SHOW`
(`-rlenv` only) takes every living map monster out of the world
(`MF_RLHIDDEN`: unlinked, not thinking, never a target; a loaded save
brings them back) or puts them back, for the env's groups that only
explore; a player hit on a monster sends a `damage` event (`amount`
taken off, `max` HP, `kill`; 2026-11-20 `inview`, the living monsters inside the
90-degree view cone then, any distance, line of sight or not -- the env's view reward), a hit on the player a `hurt` event
(2026-11-19: `amount` before god mode, block, dodge, resistance and
armour, so sent even when no HP is lost; `monster`; 2026-11-20 `kind`: `proj`,
`hitscan`, `melee` or `world`), each shot a `shot` event (`hit`: it hurt a
monster at once; `proj`: rocket, plasma or BFG, whose hit comes later; 2026-11-28, a shot that made line attacks -- bullets,
pellets, a punch or saw bite, recorded by `P_LineAttack` between `RL_PelletBegin` / `RL_PelletEnd` -- also `pellets`, `hits`
(those that hurt a countable monster or lost soul, never a barrel or corpse), `miss` (each missed pellet's distance, map units,
beside the nearest living monster in sight at that monster's range, -1 with none or past 45 degrees), `center` (the facing ray on
a living monster at the weapon's reach, `aim_on` at the shot) and `center_miss` (the facing's distance as `miss`): the env's aim by pellet), a `proj_end` event when a projectile the player
fired is removed (2026-11-21: `hits`, the monsters it damaged, direct or splash, each once; `type`;
2026-11-22 `fired`, the gametic it was spawned on, its `shot` event's; 2026-11-23 `self`, 1 when it hurt the player who fired it, direct or splash;
the env's proj reward),
and `-rlenv` never autosaves (training games have map monsters now).
`GIVEGUN <seed>` (`-rlenv`, and `-rldrive` for `eval.py --iwad`) equips a random normal-tier gun at full
durability in place of the weapon slot's item (dropped, not stashed),
or fists (the slot emptied), evenly among the eight (no chainsaw); strength comes only from
gear, so when the gun needs more, the strength pieces with the most
strength go on too, any tier, one a slot (Immortal King's Soul Cage +8,
and for the BFG Mara's Kaleidoscope +8 as well); `GIVEGUN <seed> KIT`
(2026-11-20) first empties every other slot, then fills each free one with
the best piece of any tier, never one with vitality (max HP stays 100):
fists the most armour in helm, armour and shield and the most strength
elsewhere, an AD gun the most AD, an AP gun the most AP (a flat point
counted as 5%), the BFG (2026-11-23) the most haste, flat cooldown reduction and Energy (its reload), AP after; `GIVEGUN <seed> ... RANGED` (2026-11-20) never picks fists (the
combat drill's: no melee there); `GIVEGUN <seed> ... HITSCAN` (2026-11-22) picks only the
pistol, shotgun, chaingun or super shotgun (the aim drill's); the env sends it (with KIT, `EnvConfig.gun_kit`) at
every rollout's start. `DRILL ON` / `DRILL OFF` (`-rlenv`, 2026-11-20,
`RL_Drill`): the training env's combat drill (plain `DRILL ON`; the env dropped that drill 2026-11-24, the engine keeps it -- the aim, proj and melee drills build on it) keeps one awake monster (zombieman,
shotgun guy, imp or demon) 320-768 units ahead (192-768 at first, then 192-512) within
20 degrees of the facing, in sight, targeting the player; the next one 0-175 tics (0-5 s) after
a kill (0-70 before, late 2026-11-22; at once at first), and one with no line of sight to the player for 10 s (stuck) is
replaced at once (2026-11-21; off screen for 1 s, then 3 s, before: turning away made it vanish); a normal monster, not a practice one; a
LOAD ends the drill. `DRILL ON AIM [pct]` (2026-11-22, `RL_DrillAim`): the aim drill, the same
drill but its monster never attacks (`RL_NoAttack`: `A_Chase` skips its melee and missile
checks) and takes pct % (default 10, at least 1) of the player's damage (`RL_DrillDamage`, after the
Diablo damage in `P_DamageMobj`), spawned 128-768 units ahead within 40 degrees (any map's
start room); `DRILL ON` / `OFF` and a LOAD turn it off (2026-11-23: a drill monster is registered
before its see state is set, so its first `A_Chase` can't attack either). `DRILL ON AIM [pct] STILL` (2026-11-27, `RL_DrillStill`, the melee drill's): its monsters never walk -- `A_Chase` returns at once, turning them to face the player -- spawned 70-140 units out (64-128 at first) to their near edge (just past melee reach to twice it; the aim drill's 128-768 before), so the player has to close in; momentum still moves them (a punch knocks one back). `DRILL ON PROJ [pct] [self] [REMOVE]` (2026-11-23,
`RL_DrillProj`): the proj drill, the aim drill's monsters (pct default 1000, 10x; up to 10000) five at a time (`RL_PROJ_N`; ten, `RL_DRILL_MAX`, at first), 384-1280 units
away in any direction, in sight, each slot replaced like the drill's one; the player's damage to itself is
self % (default 1; pct % at first) (`RL_DrillSelfDamage`); (`REMOVE`, a projectile's direct hit removing its monster, 2026-11-26 to 2026-11-28, is gone). `DRILL ON AIM ... HP <mult>` /
`DRILL ON PROJ ... HP <mult>` (2026-11-28, `RL_DrillHpSet` / `RL_DrillHpMult`): the drill's monsters spawn with mult x their HP
(1-100), so the player's damage can stay the game's own (pct 100) while they still last; their `damage` events' `max` and their
health bars count that HP. `... PLAYERHP <mult>` (2026-11-28, `RL_DrillPlayerHpSet` / `RL_PlayerHpMult`, the proj drill's): the
player's max HP (`D_MaxHealth`) is mult x while the drill runs, each player body (the start, every respawn) filled to it once,
so the player's own splash can stay full (self 100). `GIVEGUN <seed> ... PROJ` (2026-11-23) picks only the rocket launcher,
plasma gun or BFG; `GIVEGUN <seed> ... MELEE` (2026-11-24) fists or the chainsaw, half each (the melee drill's;
the only way GIVEGUN hands out the chainsaw). `OPENSPACE [samples]` (`-rlenv`, 2026-11-23, `RL_OpenSpace`): an `openspace` event,
`ok` of `n` random points 384-1280 units from the player, any direction, where a demon could stand in
sight; `DRILLDIST` (`-rlenv`, 2026-11-23, `RL_DrillDist`): a `drilldist` event, each live drill monster's distance
to the player -- the proj drill's maps (`model.PROJ_MAPS`) were picked with them, by a one-off scan
(OPENSPACE at first; the crowd test since: monsters that can't walk up to the player). `ITEMS <period> [unique %]` (`-rlenv`, 2026-11-20, `RL_Items`):
practice items for this rollout in place of `-rlitems` (mean tics between them, 0 none;
uniques that share, the other tiers splitting the rest), placed on the way to the waypoint
when it is on screen (else to a portal, as before); a LOAD ends it. Every CONSULT shows `CMD CONSULT` (`CONSULT` before 2026-11-18) as the status message
(under `-rlenv` too since 2026-11-17, when the env forwards every policy
CONSULT), so a watcher sees the policy asked for the hand-off. Practice items (`-rlitems <tics>`,
`-rlenv` or `-rldrive`, 2026-11-17): the same way, one random Diablo loot item at
a time on the line to an on-screen portal of the current sector
(unvisited portals first, then visited ones; within 40 degrees of the facing, 64-256 units, in
sight, a floor within 24 units of the player's; never with a full
backpack), flagged `MF_RLPRACTICE`, sent as
an `item` event with its position, removed 10 s after spawning or when a
save holding one is loaded; its `pickup` event carries `"practice":true`
(every pickup event carries the field; a Diablo item's also `"tier"`, 0
normal .. 4 unique). A magic or better pickup draws a thin border around the status-bar
face (the avatar) in its tier's item colour for 3.5 s, fading out over the last half second -- blue magic,
yellow rare, green set, gold unique -- in normal play too (2026-11-18,
`ST_DrawLootBorder`, `st_loottics`; the colours are the shared scheme
in `src/diablo/d_colors.c`; a held 3.5 s screen flash from 2026-11-17).
A unique's is the env's
CONSULT trigger in place of the full backpack, since the border survives
the policy's small grayscale frame and a status message doesn't. Give each instance
its own working directory and `-savedir` (the turn profile and
autosaves are written there).

Policy drive mode (`-rldrive`, 2026-11-13): only the control and output
half of `-rlenv`, for driving a normal game with the trained policy.
It turns on the driver anywhere on `-cmdpipe` (between levels too), the
JSON lines on `-statepipe`, the frame in `-shm`, and the decision points,
which are published but never block: one `decision` line when the game
becomes ready for input, then nothing until the next command or until the
game changes kind while idle (combat starts, the player dies, the level
ends). Everything else is normal play: real-time 35 tics/s, the window,
sound, wipes, ENDOOM, the on-screen `CMD` echo, the idle timer and config
save. `-rlenv` implies it (`rldrive` is true under both).

## Repo map

- `src/diablo/` — the whole Diablo system, moved out of `src/doom/` 2026-10-23: the item/equipment backend, character screen, turn engine, progress saves, and replay capture. Vanilla Doom files with Diablo hooks stay in `src/doom/`.
- `src/diablo/d_diablo.c/.h` — item database, drop tables, player item state.
- `src/diablo/d_diablo_ui.c/.h` — character screen (paperdoll, backpack,
  tooltips, drag-and-drop, POWERS panel below the backpack listing active
  MECH_* special mechanics from equipped gear; stat boosts stay in STATS).
- `src/diablo/d_diablo_icons.c/.h` — item icon art.
- `src/diablo/d_waypoint.c/.h` — the WAYPOINT marker (2026-11-18): the menu-skull marker drawn from `HU_Drawer`, and its reached check.
- `src/diablo/d_colors.c/.h` — the Diablo colour scheme (2026-11-18): every named UI/HUD colour and the item tier colours, as RGB matched to PLAYPAL (`D_Color`, `D_TierColor`, `D_TierColorDark`); add new colours there, not as RGB in the drawing code.
- `src/diablo/d_pistol_sprite.c/.h` — the pistol's embedded patch (48x18, real transparency; the pistol has no WAD pickup sprite), generated by `assets/make_pistol_sprite.py`; drawn via `D_ItemBuiltinPatch` through the same patch path as WAD pickup sprites.
- `src/doom/st_stuff.c` — status bar. The classic 2–7 arms boxes were
  replaced with the equipped Diablo weapon panel (icon + damage range,
  `FISTS` when empty). See `ST_drawDiabloWeapon`. The panel background
  (STARMS) is scaled into the panel box (ST_WEPW x ST_HEIGHT) from the
  loaded WAD's lump size — never drawn at native width, since STARMS
  width varies by IWAD (Freedoom 38, Ultimate 40) and a native draw
  overflows into the face box. The ARMOR readout
  shows the total remaining durability of the equipped defense pieces
  (`D_EquippedDurabilitySum`), not vanilla armorpoints. In turn mode the right-side
  ammo counts are replaced by a LoL-style AD/AP stat block (gold sword icon
  + damage range, teal sparkle + ability power, cooldown below) — see
  `ST_drawTurnKits`. The left-side AMMO readout shows the ready weapon's
  current magazine counter (plasma's included — it counts up as the
  gun fires; the kit panel has no heat-capacity entry for plasma) —
  see `ST_drawTurnMana`.
- `src/doom/p_inter.c` — pickup/drop, including Diablo loot drops.
- `DIABLODOOM.md` — user-facing doc for the loot/equipment system (Phases 1–2
  era; update it when behavior changes).

## Standing rules

1. **Explore mode / turn based combat mode split** -- only with `-turnbased`
   since 2026-11-18 (see the top of this file); the rest of this rule
   describes that mode. The fork is NOT always turn-based.
   explore mode is free real-time movement (WASD + arrows via the normal
   Doom input path, `P_Ticker`); enemies are frozen (`P_MobjThinker`
   skips non-player `MF_COUNTKILL`). turn based combat mode triggers when an enemy AI
   **acquires the player as its target via line of sight** (`T_ExploreDetect()`, throttled
   to every 7 explore tics): sight within the monster's front 180-degree
   arc, or an already-acquired monster regaining LOS. **Hearing the player
   alerts but never starts combat** (2026-10-19): a monster that hears
   (sector `soundtarget`, vanilla `A_Look` hearing) takes the player as target and
   wakes, but combat waits for the LOS path — so a fight never starts through a wall
   with no visible target. The player merely seeing an enemy only drives the HUD
   markers. Leaving combat clears every monster's target and stale
   sector noise, so the next encounter starts clean. No visible combatants at round
   end returns to explore mode. Barrels never trigger combat but stay in the Tab
   target list.
   Passive damage is a separate planning entry (2026-10-29): a health
   drop in explore mode enters mini-combat planning with no attack
   queued, no autosave, and no spotter message, damage-first after
   `P_Ticker()`; it pauses (does not cancel) a running GOTO/WALK,
   and cannot fire during planning or the progress phase.
   `--eval` (vanilla's `-nomonsters`, renamed 2026-11-17: no map
   monsters; the `eval_mode` variable, vanilla's `nomonsters`) turns turn-based combat off entirely (2026-11-17):
   no passive-damage planning (damage is just damage), no explore
   mini-combat (Ctrl / the driver's `ATTACK` do nothing in explore),
   and `T_EnterCombat` returns at once. It also never autosaves
   (2026-11-17, `D_AutoSaveGame`): no loot-pickup or level autosave;
   explicit driver `SAVE`s still work. Training's stage 1 and
   `eval.py` run this way.
   Enemy health bars (2026-11-11): attacking a monster records it in a
   32-entry most-recently-attacked window — including a monster shot
   at but missed (its bar shows at full HP); barrels are never
   recorded and never get a bar. The lowest 4 by absolute HP
   get a world-space bar above the head in both modes, fading 10 s
   after combat ends (`T_RecordHealthBar` / `T_DrawHealthBars` in
   `t_turn.c`, drawn from `HU_Drawer`). Window entries are validated
   against the thinker list before use — a freed mobj pointer must
   never be dereferenced on health alone. Floating hit damage text
   (2026-11-11): when the player damages a monster, the damage number
   floats up and fades over ~1 s above its health bar
   (`T_SpawnFloatText` / `T_DrawFloatText` in `t_turn.c`, spawned from
   `T_DiabloDamageCallback`); each hit shows its own number, only for
   monsters the player damaged, and it disappears when the monster dies.
   Depth scaling (2026-11-11): the bar shrinks with distance from the
   camera (full size at 256 map units, clamped 0.5×–1.5×;
   `T_DepthScale` in `t_turn.c`), and its gap above the head scales
   with it; the damage number's position scales with the bar but the
   number itself stays fixed-size so it remains readable.
2. **No scalar input, ever** (the user's words: *"We shouldn't have actions
   that require scalar input because that will be too difficult to aim."*).
   Turn-mode actions are discrete: directions and actor IDs only. No
   aiming, no crosshair math, no ground targeting. Manual view turning
   is allowed as free view control (arrow keys rotate 45 degrees, 0 TP)
   — it does not break the no-aiming contract because targeting is still
   numbered selection only.
3. **Phase 0 needs the user's explicit approval.** Do not start implementing
   turn-based mode until he says go.
4. **Ammo is per-weapon magazines; ammo is infinite (2026-11-07).**
   Every weapon with a magazine requires ammo to fire (`T_KitCanFire`,
   deny `NO AMMO`; inverted magazines deny `AMMO FULL`); costs validated
   when the attack is queued (`NEED n AMMO (HAVE m).`), applied when it
   executes (`T_KitSpendAmmo`).
   Ranged attacks cost 0 TP -- ammo is the limiter, so a round
   can dump the whole magazine. Melee (fists, chainsaw) costs TP per attack.
   Capacities/costs: pistol 10/1, shotgun 12/2, chaingun 10/1, chainsaw 6/1,
   rocket 20/10, SSG 8/8, BFG 20/20, plasma 125/20 (a normal magazine
   since 2026-11-18: about 6 shots, then the 20-tic reload). Plasma's
   magazine was **inverted** from 2026-10-22 until then (the
   `ammo_inverted` kit field and its code stay, unused): its ammo
   counter represented heat — capacity 125, starts
   at 0, each shot adds 20, it fires while the count is below capacity,
   and the count drains at the replenish rate. There is no separate heat
   state anywhere: one counter, one gate, one spend, one rate system,
   with the direction declared in the kit def (`ammo_inverted`).
   There is no per-round ammo grant (removed 2026-10-22), and no
   over-time trickle (removed 2026-11-07): a normal magazine refills
   to full at once when its reload finishes — and the reload happens
   only when the magazine is empty (2026-11-07). The magazine counter
   (`t_ammo`) is shared between turn and explore mode, and resets to
   full when changing weapons (2026-11-07, `T_KitOnWeaponChange`): a
   weapon is always full when switched to. Energy scales the
   capacity (base +1 per point of gear Energy, `T_KitMaxAmmo`), so
   Energy sets how many shots fit before the reload: `T_KitRefillAmmo`
   is called when the reload animation reaches the ready state
   (`P_MovePsprites` / `A_WeaponReady`), or immediately on the
   emptying shot for 0-cooldown weapons (whose reload animation is
   skipped). Guns with no reload segment at all (chaingun, rocket,
   chainsaw -- only a 0-tic ReFire after the fire state) hold the
   chain on the fire state for the cooldown on the emptying shot
   (2026-11-08), so the magazine refills only after the cooldown
   finishes, never before it. The reload animation's duration IS the weapon's cooldown
   in tics (2026-11-07: the kit's `cooldown` field is the number of
   tics, so the cooldown is the reload-speed knob -- tune the field
   to tune the reload). Attack/reload split (2026-11-07, weapon by
   weapon): the chain is split at the fire state -- attack frames
   (atkstate through the fire state) scale with the AS stat (AS is
   its own stat in the stats panel, the kit's tp_cost, by tp_cost /
   4 -- tp_cost 4 is vanilla speed), reload frames (after the fire
   state) scale with the cooldown, so a reload shot's reload
   segment lasts exactly the cooldown. Option A (2026-11-08): the
   reload segment plays only on the emptying shot -- on a normal
   shot the chain goes straight from the fire state to the weapon's
   readystate. The skipped ReFire state is what increments the
   refire counter (pistol/chaingun spread keys off it), so the
   skip replicates its bookkeeping (button held counts the next
   shot as a refire, otherwise the counter resets).
   Shotgun exception (2026-11-07 rescind): the pump IS the reload,
   so it scales with cd -- under option A it plays (and scales)
   only on the emptying shot, like every reload segment.
   Aim turning (2026-11-07): a queued attack turns the facing toward
   its target at an AS-dependent rate (`T_AimTurnRate`: ANG90 in 10
   tics at tp_cost 4, scaled by 4/tp_cost) instead of snapping, and
   fires only when aligned. The turn adds real time (turn time +
   attack interval). Untargeted attacks and the continuous-fire tick
   fire in the current facing (no turn).
   Current ladder (tics, 2026-11-07, vanilla reload-segment totals
   -- the cooldown IS the reload-segment duration, so on the
   emptying shot attack + reload equals the old chain total at
   base stats): chainsaw 9,
   chaingun 9, pistol 9, rocket 21, plasma 20, shotgun 34, BFG 20,
   SSG 52.
   Rocket charges are gone (2026-11-07): no charge gate; the
   magazine is the limiter (ammo_max 10, ammo_cost 10 = 1 shot
   per magazine).
   Death exits combat (2026-11-07): when the player dies, the turn
   controller calls T_EnterExplore() at the end of the progress phase
   and at the end of the enemy phase, so a death mid-pulse never
   leaves the game wedged in PLANNING at hp 0 with no respawn path.
   Dexterity tightens the spread (2026-11-07, option B): the shotgun
   cone (all 7 pellets), the chaingun cone (refire shots), and the
   pistol's refire spread scale by `100 / (100 + 2*Dex)` (effective
   Dex = 10 + gear), so the spread is quartered -- the sniper point
   -- at Dex 150. The pistol's first shot is accurate (no spread)
   and the SSG's own inline spread are untouched.
   Inverted magazines (plasma) still drain in `T_TickCadence`'s
   per-weapon loop on every unfrozen game tic, and rocket charges
   regen there too, each loading one attack's worth of ammo. Firing sets
   a weapon's cooldown counter (unified, 2026-11-01); the counter
   gates the plasma heat drain while it runs, but never blocks a
   shot. During planning the HUD AMMO readout previews
   the deduction queued attacks will cause (display-only; the spend happens
   on execute), so players can see when further attacks would be no-ops.
   Ammo pickups convert to Diablo loot: map-placed ammo is replaced
   by a random Diablo item drop at spawn (kill-drop rarity table).
   Monster drops are exclusively the Diablo mechanic
   (`P_DropDiabloLoot`, 70%) -- the vanilla drop switch is deleted,
   so a kill never spawns a raw ammo or weapon drop. No raw ammo
   pickup ever exists in the world; Mana Potions no longer appear in the drop
   pool. Weapon cadence is wall-clock,
   not round-bound: firing sets a weapon's cooldown counter to its
   effective cooldown converted to rounds (12 tics per round, rounded
   up), and cooldowns tick down 1 round per 10 s (BFG = 30 s, SSG =
   20 s, plasma = 10 s), rocket charges regen 1 per 3 s (max 3), plasma's inverted
   counter drains at its replenish rate (~43 per 10 s) continuously — all via `T_TickCadence` every game tic, except
   during the planning phase, where the cadence (like the magazine
   trickle) is frozen: nothing replenishes while the player plans. Haste is a
   cooldown-reduction percent (cap 50%, then flat CDR, min 1 tic). The HUD AMMO readout shows the
   ready weapon's magazine counter. \"Ammo\" also survives
   as the passive, non-consumable FOCUS paperdoll slot: equippable focus
   items (Piercing Rounds, Incendiary Shells, …) that passively grant stat
   bonuses to the equipped weapon.
5. **Screenshots use fresh timestamped filenames** — the client caches
   repeated names.
5. **One logical change per commit**, pushed to `master` on
   `github.com/thisisjimmyfb/DiabloDoom` only after it builds clean and is
   smoke-tested in-game.
6. **IP contingency is a backup plan only.** Do not rename items or the
   repo unless the user asks or a cease-and-desist arrives.
7. **Custom resources must degrade gracefully without their PWAD.**
   Any resource that does not exist in vanilla Doom (a custom sound
   slot, sprite, patch, flat, or any other lump) must be checked with
   `W_CheckNumForName` before use, and skipped or fallen back to a
   vanilla resource when absent. Never call `W_GetNumForName`,
   `S_StartSound`, or any other must-exist lookup on a possibly-absent
   custom lump: at startup a missing lump only precaches as -1, but at
   play time the lookup `I_Error`s out of the game. This applies to
   every custom resource, not just sounds. (Rule from the user,
   2026-11-04, after the DSZUGZUG turn-end sound shipped unguarded.)

## Combat affixes (magic tier)

Prefixes (flat) and suffixes (%) for AD/AP/haste/plasma-capacity/leech. See DIABLODOOM.md
"Combat affix families" for the full table.

- Suffixes: of Slaying (+15% AD), of the Magus (+15% AP), of Haste (+20%),
  of the Furnace (+30 plasma max ammo)
- Prefixes: Soldier's (+flat AD), Wizard's (+flat AP), Quick (−1 round),
  Vampiric (+lifesteal, all 8 guns)
- Also on rings/amulets/gloves/focus (e.g. Ring of Slaying, Cooling Rounds)
- Difficulty tiers: Nightmare and Hell drop stronger variants
  (`diff_tier` field; `D_DifficultyTier()` from gameskill + `d_loop`)
- Chainsaw: 30% inherent leech. SSG: natural 1-tile knockback.

## Essence (salvage / repair)

Diablo 3-style crafting loop on junk loot — see DIABLODOOM.md "Essence:
salvage and repair". Per-player currency `diablo_essence` on
`player_t`, persisted in savegames; the count shows in the inventory
header ("Essence: N" next to BACKPACK — SOUL_CAGE icon art is planned,
text display for now).

- **S**: salvage the held (or keyboard-selected backpack) item →
  Essence. Normal 1, Magic 3, Rare 8, Set 15, Unique 25.
- **R**: repair the held (or keyboard-selected) item to full
  durability for Essence, pro-rated by tier and missing durability
  (full-repair base: Normal 2, Magic 4, Rare 8, Set 12, Unique 20).
  (Use-held-consumable/cancel is Backspace or right-click.)

## NG+ loop

Beating MAP30 warps to MAP01 keeping gear. `d_loop` increments;
enemies get +50% HP / +25% damage per loop; +10% magic find per loop.
See DIABLODOOM.md "NG+ loop".

## Turn-based work

The full design — pillars, Tempo economy, weapon kits, selection combat,
engine architecture, persistence schema, Threads publishing, phased build
sequence with gates, and pre-implementation decisions — is in **`DIABLODOOM.md`** (the former SPEC.md, merged 2026-11-03).

Before changing turn-mode behavior:

- Read `DIABLODOOM.md`'s turn-based section end to end.
- The "Decisions to lock before implementation" table and the Phases 0–3
  prototype gates below were for the initial implementation, which has
  shipped; they are historical, not pending gates.

Key invariants from the spec: a central turn controller owns time, input,
and resolution (no scattered `if (turn_based)` checks); the standalone
character profile owns identity/progression while Doom saves own map/turn
state; the game exports immutable snapshots and never blocks on the
network.

## Controls (current, keyboard-first)

Diablo inventory: C character screen · Tab backpack/paperdoll ·
Enter/Space pick up/place · E equip · S salvage item into Essence ·
R repair item (Essence cost) · Backspace use held consumable / cancel
hold · Q unequip all · Esc close.

turn based combat mode (queued actions, FIFO — combat only, triggered by an enemy
AI acquiring the player): W/S step forward/back, A/D strafe
(1 TP, never change facing) · left/right arrows turn view 45° (free,
immediate, never queued) · SPACE use (free) ·
Hold CTRL to target (arrows navigate, camera snaps to target, release to fire; 0 TP ranged, TP by attack speed melee; in explore mode Ctrl starts mini-combat targeting for voluntary attacks on barrels/props/enemies) · Enter/T end turn (unfreeze into the progress phase: the queue drains FIFO in real time while the game runs — no enemy phase — then a fixed 18-tic settle, back to planning or explore; Enter still confirms the attack in CONFIRM state; T with an empty queue still runs a brief progress/settle phase) · Backspace undo last queued action
(free, refunds TP) · C inventory
(free, always available in rounds) · Tab / [
/ ] / 1-9 target selection (free) · G auto-loot nearest (turn mode only;
disabled in explore) · Esc cancel. Automap: Tab toggles the map in
explore mode; it hides the moment turn-based combat starts
(2026-10-31, inverted from the old behavior). Planning actions
enqueue and reserve TP; dying clears the queue and ends the progress
phase. There is no WAIT and no
HEADSHOT; crits come from gear, not dexterity.
