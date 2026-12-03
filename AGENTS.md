# AGENTS.md — DiabloDoom

> Working agreement for agentic contributors (human or AI) on this repo.
> The turn-based mode design lives in `DIABLODOOM.md` — read it before touching
> anything turn-related. This file is about how to work here, not what to
> build. History older than a week is trimmed; git has it.

## What this is

DiabloDoom is a fork of **Chocolate Doom 3.1.1** (GPL) with a Diablo-style
loot and equipment system layered on top: tiered drops on every kill,
a grid backpack + paperdoll character screen, item icons, a stat screen,
and save/load persistence. Combat is real-time Doom by default: turn-based
combat (discrete Tempo turns, numbered targets, preview-confirm, no aiming)
is kept but off, and the launch flag `-turnbased` turns it back on
(`t_turnbased`). The weapon kits -- AD/AP damage, AS attack speed, CD
cooldown/reload, magazines -- apply in both: real-time fire goes through the
same `P_FireDiabloWeapon`, its hitscan hits taking Diablo damage too. Without
`-turnbased` the game stays in explore mode, monsters are never frozen (only
`-rlspawn` practice monsters are), Right Ctrl is the plain fire key, the
driver's `ATTACK` does nothing in explore, and enemy health bars fade 10 s
after the player's last attack.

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

## Status-bar face: the playing agent's avatar

The engine does not read the agent's `.webp` avatar (a single static frame
can't give expressions). Instead:

- **Reference image:** the generating agent works from a front-facing head
  image of the user's avatar (default example: Jolly, the default Muse
  avatar). The repo carries only the built PWAD, not the reference image.
- **Agent instructions:** `agent/MUSE.md` tells a Muse how to generate the
  face-state asset set from a reference image and wire it into the Doomguy
  status-bar face system (42 lumps: STFST look frames, STFST pain frames,
  STFGOD god mode, STFDEAD dead) at 35x31, as PLAYPAL-quantized patches
  packed into a PWAD loaded with `-file`. The shipped default is
  `agent/jolly.wad`; first-time setup copies it to the gitignored `avatar/`
  slot and launches with `-file avatar/jolly.wad`. A hi-res RGB overlay is
  future engine work (see MUSE.md).
- **Fallback:** no generated assets present → the vanilla Doomguy face.

## VM automation driver

On Muse VMs (`D_OnMuseVM()` — `JARVIS_FQDN` contains `metaaivm.com`),
`T_Ticker()` polls `/tmp/doom_cmd.txt` every tick, executes one command line
per tic, then deletes the file. Commands joined with `;` on one line all run
in the same tic, in order (`PRESS W; PRESS A; USE` runs, strafes and uses on
one tic; several PRESS commands in a line add their keys up); separate lines
run one per tic. Every executed command is shown as an on-screen status
message (`CMD <command>`, 4 s) so screenshots and replays show what the agent
sent. The farm driver is `agent/doom_loop.sh`; it reads its instructions from
`agent/SYSTEM_PROMPT.md` (agent rules) and `agent/PROMPT.md` (strategy).

**Movement and play**
- `WALK` (persistent: keeps walking until an enemy, *reachable* loot -- once
  per item -- or blocked); `WALK <angle>` turns by that relative angle first
  (-90..+90 degrees, negative left) and walks a fixed 64 units.
- `GOTO <x> <y>`: absolute map coordinates, grid-BFS pathfind, Z-aware (a
  cell step up of more than 24 units doesn't exist to the pathfinder),
  target clamped to the nearest walkable cell (floor division, so negative
  coordinates land right); re-centres onto the current cell when stalled.
  `COLLECT` rides on GOTO with loot positions as destinations.
- `USE` (the door/switch ahead; explore), `TURNL`/`TURNR` (45°), `ATTACK`,
  `UNDO`, `END` (turn mode), `KEYS`, `SECTORS` (visited-sector progress).
- `WAIT`: holds every later queued command for one fixed 2-second beat
  while the world keeps ticking (stacks, capped at 10 s), so a door crossing
  can be one batch: `USE`, `WAIT`, `GOTO`.
- `PRESS <keys>` holds keys for the next tic through the keyboard path
  (`G_BuildTiccmd` adds `T_DriverPress()` to the ticcmd): W/S run, A/D
  strafe, L/R turn at the run turn rate (about 7° a tic), `CTRL` the fire key
  (the ready weapon, fists when none); any combination, `PRESS` alone holds
  nothing. Explore only; it cancels a running WALK/GOTO, every gameplay line
  starts by releasing the keys, and under `-rldrive` they stay held until
  the next line. Never logged or echoed. This is the RL policy's input.

**Map and waypoint**
- `MAP [tics]`: open the automap like Tab for <tics> (default 18, clamped
  1..350), then it closes by itself; explore only.
- `MAPSHOT`: draws the automap and saves `doomshots/mapshot_<ts>_<gametic>.png`
  within one tic, then closes it, so the published frame never shows the
  map. The `mapshot` event carries the file, the player's position and
  facing, and the map view. Every automap is egocentric (2026-12-03: Tab's,
  MAPSHOT's, the policy's; north up before): turned `rot` degrees
  counterclockwise about the player (`cx`, `cy`) so its facing points up, the
  player a small filled triangle (7x6 pixels at any zoom; `AM_drawFilledArrow`,
  the line arrow before; a netgame keeps the line arrows). A 320x200 frame
  pixel (px, py) (scale the PNG to 320x200 first) gives u = x0 + px * upp - cx,
  v = y0 + (h - py) * upp - cy, and with r = -rot the map point is
  (cx + u cos r - v sin r, cy + u sin r + v cos r). The shot is zoomed to fit
  the player's sector (lines within 1024 units, at least 256 units each way,
  the same reach every way since it turns) and shows the waypoint as a dark
  green square.
- `WAYPOINT <x> <y>` / `WAYPOINT` (`src/diablo/d_waypoint.c`): set / clear one
  point in map units, shown only on the automap (2026-12-03; Tab's, MAPSHOT's,
  the policy's): a dark green filled square, 7x6 pixels at any zoom (square on screen; a
  circle, 8x7 then 6x5, the same day: too faint in the policy's 128x80)
  (`DC_WP_CORE`, gray 101, apart from the map's walls; a 7x7 bright green
  square with a black edge before), nothing while off the map. The scene's
  menu skull (`M_SKULL1`/`2` on the green ramp, blinking, standing on the
  floor, shown through walls; the current point only) is drawn in the replay
  video alone (`D_WaypointDrawTo` on the replay's copy of each frame, in
  `D_ReplayTick`): never on the screen, the policy's frame or its depth.
  Touched as a pickup is (the player's box and a 20-radius thing overlap,
  its floor within the player's height), it is cleared with a
  `waypoint_reached` event. The state line carries `waypoint` [x, y] while
  one is set; a level load clears it. The VLM sets it in production, the
  training env in training. `WAYPOINT` and `MAPSHOT` show their `CMD` echo
  under `-rlenv` too. Placements:
  - `WAYPOINT RANDOM <seed> [min]`: a random standable point of a sector next
    to the player's that it can walk into (doors it can open), min or more
    units away (else any 96 or more).
  - `WAYPOINT VIEW <seed> [min] [max]` (2026-11-24, `RL_ViewPoint`, the
    waypoint drill's): a random path-grid cell the player can walk to and see,
    min..max units away (default 0..512), its floor within the vertical view,
    within the narrowest of 10, 20 or 40 degrees of the facing that has one,
    the walk at most 1.5x the straight line.
  - `WAYPOINT DOOR <seed> [min] [max] [vmin] [vmax]` (2026-11-24,
    `RL_DoorPoint`): past a closed door in view the player can walk to and
    open, else as `WAYPOINT VIEW`; a `doorpoint` event.
  - `WAYPOINT CORNER [max]` (2026-11-29, `RL_CornerPoint`, eval's): on the
    walking path to the nearest unvisited room, the next point where it turns
    -- the farthest path cell the player can walk to in a straight line,
    checked every 16 units (`RL_ReachSafe`) -- at most max units away (default
    384; 0 no cap). A corner within 64 units is one the player is at: the next
    one on from it. A closed door blocking every straight walk: the first cell
    past it. The target room's first cell is pushed up to 2 cells into the room,
    or through a sliver, or to the room's farthest cell within 4 steps, so it is
    never within touch (48 units) of the player where it is set. A
    `cornerpoint` event (`door` its sector or -1). Eval uses the route below.
- **Routes** (2026-11-29, `RL_RouteTick`): a series of waypoints, only the
  current one drawn (on the map; 2026-11-30 to 12-03 the scene also drew a
  darker greenish-yellow skull one ahead). The state line carries
  `waypoint_next` [x, y], the first point 96 or more units on from the
  current, else the last; never drawn, never touched.
  - `WAYPOINTS x y x y ...` sets one (up to 64 points; the VLM's, in
    production); `WAYPOINTS ROUTE [max]` builds one, eval's: `WAYPOINT CORNER`'s
    corners one after another along the whole walking path to the nearest
    unvisited room, each at most max (384) on from the last; `WAYPOINTS` alone
    clears it, and any single `WAYPOINT` command replaces it.
  - Swing points (2026-11-30, `RL_RouteTurns` / `RL_RouteSwing`): a built
    route that turns more than 30 degrees from the way it came (from the
    player's facing for its first point) takes the turn in steps of at most
    30 -- points 56-96 units apart, each a safe straight walk, from the corner
    or a point backed up to 224 units along the way in, ending on the next
    point, a path cell short of it, past a short jog, or for the last point
    another cell of the target room -- so the policy, looking at its current
    point, sees the next where it reaches it. Up to 128 points (64 before).
  - The current point is reached by touch, or within 48 units across with its
    floor within 24 of the player's (`waypoint_reached`), and the next is drawn
    at once.
  - Off course: every second, and after any drop of more than 24 units, a
    forward walk of the path grid from the player checks the current point is
    still reachable; when it is not (a fall off a ledge), the nearest point
    reachable by walking distance takes over, an earlier one too (back to the
    start if that is the way up); none reachable, the route is dropped.
  - The nearest next point (2026-11-30): at the same once-a-second check, a
    built route whose room is no longer the nearest unvisited one (another more
    than 64 units nearer by walking) is built again from where the player is
    (`retarget`; Ultimate Doom E1M1's start route points at a room just behind
    the player), and a later point nearer by walking than the current one takes
    over (`skip`; the points between are not reached).
  - A built route is done once its room is visited, however the player got
    there (on its last point that counts as reaching it).
  - `route` events: `why` set, next, switch, skip, retarget, lost, done (none:
    nothing built),
    with `i` / `n` and `swing` (the current point is a swing point); `set` lists
    every point, `points` [[x, y, swing], ...]; the state line carries `route`
    [index, count].
  - `WAYPOINT FRONTIER` (2026-11-25, `RL_FrontierPoint`, the mixed
    rollouts'): down the walking path to the nearest unvisited room, just past
    the first door on it, else 2 cells into the room, else the path's 12th
    cell; a `frontierpoint` event (`door` its sector or -1, `far` 1 for the
    12th cell).
- `FORCEMAP <every> [tics]` (`-rlenv`; also `-rlforcemap`, which works under
  `-rldrive` too): after every <every> gameplay commands the next explore
  decision point opens the automap for <tics> (default 1) and publishes
  that frame (`forced_map`); 0 turns it off. Training doesn't use it.

**Session, capture and saves**
- `SAVE n` / `LOAD n` drive the save slots (0 = the autosave pair,
  progress_auto1.dat + doomsav0.dsg; 3–5 = plain Doom savegames). `QUIT`
  flushes the log and shuts the game down cleanly, skipping ENDOOM; it never
  saves, so the farm sends `SAVE` then `QUIT` (SIGKILL discards the buffered
  log).
- `SCREENSHOT`: from the game's own framebuffer, no tearing; files land as
  `diablodoom_<ts>_NN.png` under `/tmp/doomshots/doomshots/` (that nested dir
  must exist; the game only creates `/tmp/doomshots`).
- `CAPTURE` / `REPLAY`: 15 s MP4 under `/tmp/doomshots/`, encoded on a
  worker thread. `--continuous-capture` queues every full 15-second buffer
  as its own timestamped segment (the farm launches this way); a driver LOAD
  restarts the capture so no segment straddles a load cut.

### RL environment mode (`-rlenv`)

Design in `agent/rl/SPEC.md`, code in `src/diablo/d_rlenv.c`. It
enables the same driver anywhere, on a per-instance `-cmdpipe <path>`, with
JSON event lines on `-statepipe <path>` and the frame in a `-shm <name>`
segment. It runs `singletics` (as fast as possible) and turns off wipes,
ENDOOM, the CMD echo, the idle Zug Zug timer, config save, saving on QUIT
and autosaves. Give each instance its own working directory and `-savedir`.

- **Capture:** off unless the instance runs `--continuous-capture`
  (optionally `-capturedir <path>`): segments timed by gametic (so they play
  back at 35 fps), named `diablodoom_YYYYMMDD_HHMMSS_mmm.mp4`, video-only
  (veryfast, CRF 28), never restarted by a driver LOAD; the game waits for
  the encoder rather than dropping frames, and QUIT flushes the partial last
  segment.
- **Stepping:** decision-driven. When the driver is idle and the game is
  waiting for input (explore: every tic, unless a multi-tic command -- WAIT,
  a 45° turn, SURVEY, WALK, GOTO, COLLECT -- still runs; planning, dead, or
  between levels), the engine publishes the frame, sends one `decision` line
  and blocks on the pipe until the next command. `STATE` sends a state line
  on demand; `SEED n` sets `prndindex` (send it after `LOAD`; saves don't
  store it).
- **Frame and depth:** `-shm` segment version 2: 320x200 palette indices, the
  palette, then the depth buffer, 320x200 uint16 map units along the view
  direction (65535 sky, 0 status bar and the player's weapon;
  `RL_DepthBegin` / `RL_DepthCol` / `RL_DepthSpan`, filled by the renderer's
  wall, plane and sprite drawing; `RL_DepthPixel`, 2026-11-24 to 12-03: the
  scene's waypoint skull wrote its own distance, depth-tested). The depth buffer is a policy input beside
  the grayscale frame (2026-11-22, the user's call): rendered with the
  frame, it shows what is on screen, not hidden state. Version 3
  (2026-12-03): then the automap, 320x200 palette indices drawn offscreen
  every published frame whether or not Tab's map is open
  (`AM_DrawOffscreen`: the seen walls, the waypoint, the player's small
  triangle at the centre pointing up; egocentric like every automap, 8 map
  units a pixel, header words 28 / 32 its offset and scale), for the policy's
  map input; only what Tab shows, no oracle.
- **State line fields** -- reward shaping only, never a policy input, so the
  no-oracle ruling for the farm agent stands:
  - progress: `sector` (current index), `keys` (1 blue, 2 yellow, 4 red),
    `automap`, `door_sectors` (visited sectors that are doors), `exit_dist`,
    `frontier_dist`;
  - way-finding: `portal_dist` (nearest passable opening of the current
    sector), `portal_rel` (angle, positive left, to its nearest portal into an
    unvisited sector; doors and lifts first), `path_dist` / `path_rel` (the
    walking distance and direction to the nearest unvisited room on a 32-unit
    grid built per level load by the GOTO pathfinder's rules, doors passable
    when the player can open them; 2026-11-29, a cost for standing next to a
    drop of more than 24 units -- +96 beside it, +32 one cell in -- and +160 on
    a lift or moving-platform sector (lift specials and the perpetual platforms
    53 / 87), so paths keep off rims and ride a platform only to change level),
    `path_ahead` [x, y] (6 cells along that
    path, or the room's first cell when nearer);
  - walls: `wall_dist` (distance along the facing to the first line the
    player can't pass, -1 beyond 128), `wall_use` (a switch or closed door it
    can open within USE range ahead), `wall_line`;
  - safety: `floor` (2026-11-29: the floor under the player's body, `floorz`;
    a drop of more than 24 in one tic is a fall off a ledge, the env's `fall`),
    `hp_max`, `hunted` (a living monster in the player's sector
    targets the player), `hurt_floor` (2026-11-25: the sector has a damaging
    floor), `hurt_trapped` (on one with no way off within 24 path-grid
    steps, `RL_HurtTrapped`);
  - combat: `foe_dist` (nearest living monster in line of sight, any
    direction, woken or not; -1 none), `foe_rel` (2026-11-27: its angle from
    the facing, -180..180, positive left), `attack_age` (tics since a monster
    began an attack on the player, `A_FaceTarget`; -1 none), `aim_on` (the
    facing ray would hit a living monster at the weapon's reach: 1024 units
    for guns, `MELEERANGE` / +1 for fists and chainsaw; 2026-11-27 the facing
    probe alone for every weapon), `aim_ray` (2026-11-27: the facing ray finds
    a living monster within 1024 units, any weapon), `aim_streak` (consecutive
    tics the probe found the same monster), `monstervis` (a living monster on
    screen while exploring); practice and hidden monsters never count;
  - CONSULT: `backpack_full`, `bp_count`;
  - `fast_tics` with `-rlfast <units>`: explore tics since the last decision
    on which the player moved at least <units> (position, not momentum).
- **Events:**
  - `exit`; `use` (a player USE set a mechanism going: the sectors and switch
    lines; `doors`, those sectors that are doors, and `closed`, those fully
    shut when it began; 2026-11-29 `shut`, doors it sent closing that were
    opening or open -- vanilla reverses such a door -- the env's
    `mechanism_shut`; sent for a shut alone too);
  - `pickup` (`kind` loot, armor, health, key or other; `hp`; `practice`; a
    Diablo item's `tier`, 0 normal .. 4 unique); `item` (a practice item
    spawned, with its position);
  - `damage` (a player hit on a monster: `amount`, `max` HP -- the drill HP
    multiplier included -- `kill`, `inview`: the living monsters inside the
    90° view cone then);
  - `hurt` (a hit on the player: `amount` before god mode, block, dodge,
    resistance and armour, so sent even when no HP is lost; `monster`;
    `kind` `proj`, `hitscan`, `melee` or `world`);
  - `shot` (each shot: `hit`, it hurt a monster at once; `proj`, rocket,
    plasma or BFG; 2026-11-28, a shot that made line attacks -- bullets,
    pellets, a punch or saw bite, recorded by `P_LineAttack` between
    `RL_PelletBegin` / `RL_PelletEnd` -- also `pellets`, `hits` (those that
    hurt a countable monster or lost soul, never a barrel or corpse), `miss`
    (each missed pellet's distance, map units, beside the nearest living
    monster in sight at that monster's range, -1 with none or past 45
    degrees), `center` (the facing ray on a living monster at the weapon's
    reach) and `center_miss` (the facing's distance as `miss`));
  - `proj_end` (a player projectile removed: `hits`, the monsters it damaged,
    direct or splash, each once; `type`; `fired`, the gametic of its `shot`;
    `self`, 1 when it hurt the player who fired it);
  - `waypoint_reached`, `mapshot`, `doorspot`, `doorpoint`, `frontierpoint`, `cornerpoint`, `route`,
    `openspace`, `drilldist`.
- **World setup:**
  - `MONSTERS HIDE` / `SHOW`: every living map monster out of the world
    (`MF_RLHIDDEN`: unlinked, not thinking, never a target; a loaded save
    brings them back) or back.
  - `GIVEGUN <seed>` (also `-rldrive`): a random normal-tier gun at full
    durability in place of the weapon slot's item, or fists, evenly among the
    eight (no chainsaw), plus the strength pieces it needs (Immortal King's
    Soul Cage +8; for the BFG Mara's Kaleidoscope +8 too). `KIT` first empties
    every other slot, then fills each with the best piece of any tier, never
    vitality: fists the most armour and strength, an AD gun the most AD, an AP
    gun the most AP (a flat point counted as 5%), the BFG the most haste,
    flat CDR and Energy, AP after. `RANGED` never picks fists; `HITSCAN` only
    the pistol, shotgun, chaingun or super shotgun; `PROJ` the rocket
    launcher, plasma gun or BFG; `MELEE` fists or the chainsaw, half each.
  - `DRILL ON` / `DRILL OFF` (`RL_Drill`): one awake monster (zombieman,
    shotgun guy, imp or demon) 320-768 units ahead within 20° of the facing,
    in sight, targeting the player; the next one 0-5 s after a kill, and one
    with no line of sight to the player for 10 s is replaced at once; a LOAD
    ends the drill; `DRILL OFF` also removes its live monsters (2026-11-30).
    The env's aim, proj and melee drills build on it:
    - `DRILL ON AIM [pct]` (`RL_DrillAim`): the monster never attacks
      (`RL_NoAttack`: `A_Chase` skips its melee and missile checks; registered
      before its see state is set, so its first chase can't attack either),
      takes pct % (default 10) of the player's damage, spawned 128-768 units
      ahead within 40°.
    - `... STILL` (2026-11-27, `RL_DrillStill`, the melee drill's): its
      monsters never walk (`A_Chase` returns at once, turning them to face the
      player), spawned 70-140 units out to their near edge, so the player has
      to close in; momentum still moves them.
    - `DRILL ON PROJ [pct] [self]` (`RL_DrillProj`): five such monsters
      (`RL_PROJ_N`), 384-1280 units away in any direction, in sight, each slot
      replaced like the drill's one; pct % damage (default 1000), self % of
      the player's damage to itself (default 1, `RL_DrillSelfDamage`).
    - `... HP <mult>` (2026-11-28, `RL_DrillHpSet` / `RL_DrillHpMult`): the
      drill's monsters spawn with mult x their HP (1-100), so the player's
      damage can stay the game's own; `damage` events' `max` and health bars
      count that HP. `... PLAYERHP <mult>` (2026-11-28, `RL_DrillPlayerHpSet`
      / `RL_PlayerHpMult`): the player's max HP (`D_MaxHealth`) is mult x
      while the drill runs, each player body filled to it once.
  - `DOORSPOT <seed> [min] [max] [jitter]` (2026-11-24, `RL_DoorSpot`):
    teleports the player in front of a random closed door it can open,
    facing it, the waypoint past it (`doorspot` event, `line` -1 none found).
    The env's door drill used it until 2026-11-29.
  - `SPOT <kind> <seed> [min] [max] [jitter]` (2026-11-30, `RL_Spot`, the
    id drill's): teleports the player min..max units in front of one
    random map object of a kind, facing it +- jitter degrees, momentum zeroed,
    on a standable spot off damaging floors with a straight walk to it (no step
    up or drop over 24): `DECOR` a standing decoration (solid, not shootable,
    not a monster, pickup or hidden: pillars, columns, lamps, trees; in sight;
    distances from its edge), `DOOR` a closed door the player can open,
    `DOOROPEN` a repeatable one (DR) set opening as a USE would, `SWITCH` a
    usable switch (a special and a switch texture; no door or exit), `WALL` a
    plain one-sided wall at least 64 long. A `spot` event: `kind`, `ok`,
    `line` or `thing` (its type), the spot, the object (`tx`, `ty`), `dist`,
    `n` candidates.
  - `ITEMS <period> [unique %]` (`RL_Items`): practice items for this rollout
    (mean tics between them, 0 none; uniques that share), placed on the way
    to the waypoint when it is on screen, else to a portal; a LOAD ends it.
  - `VISITED` / `VISIT <offset> <hex>`: read / mark the visited sectors as a
    hex bitmask, one digit per 4 sectors (training carries a progress save's
    visited list across its LOAD).
  - `RESPAWN`: a dead player respawns at the map start, no level reload.
  - `OPENSPACE [samples]` and `DRILLDIST`: one-off map scans (`openspace`:
    `ok` of `n` random points 384-1280 units away where a demon could stand
    in sight; `drilldist`: each live drill monster's distance) used to pick
    `model.PROJ_MAPS`.
- **Practice spawns:** `-rlspawn <tics>` (`-rlenv` and `-rldrive`) spawns one
  practice monster at a time on screen while exploring (in sight, 128-384
  units ahead, within 30°, facing away and deaf, `MF_RLPRACTICE`, a private
  RNG seeded by `SEED`). They never trigger combat (one that would acquire
  the player is removed instead) and are removed 5 s after spawning or when
  a save holding one is loaded. `-rlitems <tics>` does the same for one
  random Diablo loot item at a time on the line to an on-screen portal of the
  current sector (within 40° of the facing, 64-256 units, in sight, a floor
  within 24 units of the player's; never with a full backpack), removed after
  10 s.
- **CONSULT** (the hand-off; the harness's since 2026-11-30, when the policy's
  CONSULT key was removed) removes every practice monster, in sight or not,
  and never a map monster; every CONSULT shows `CMD CONSULT` as the status
  message, so a watcher sees the hand-off.
- **Loot border:** a magic or better pickup draws a thin border around the
  status-bar face (the avatar) in its tier's item colour for 3.5 s, fading
  over the last half second -- blue magic, yellow rare, green set, gold
  unique -- in normal play too (`ST_DrawLootBorder`, `st_loottics`; colours
  from `src/diablo/d_colors.c`). A unique's was the env's CONSULT trigger
  until 2026-11-30, since the border survives the policy's small grayscale frame.

### Policy drive mode (`-rldrive`)

Only the control and output half of `-rlenv`, for driving a normal game with
the trained policy: the driver on `-cmdpipe` (between levels too), the JSON
lines on `-statepipe`, the frame in `-shm`, and decision points published
without blocking (one `decision` line when the game becomes ready for input,
then nothing until the next command or until the game changes kind while
idle). Everything else is normal play: real-time 35 tics/s, the window,
sound, wipes, ENDOOM, the on-screen `CMD` echo, the idle timer and config
save. `-rlenv` implies it.

## Repo map

- `src/diablo/` — the whole Diablo system: the item/equipment backend, character screen, turn engine, progress saves, replay capture and the RL driver. Vanilla Doom files with Diablo hooks stay in `src/doom/`.
- `src/diablo/d_diablo.c/.h` — item database, drop tables, player item state.
- `src/diablo/d_diablo_ui.c/.h` — character screen (paperdoll, backpack,
  tooltips, drag-and-drop, POWERS panel below the backpack listing active
  MECH_* special mechanics from equipped gear; stat boosts stay in STATS).
- `src/diablo/d_diablo_icons.c/.h` — item icon art.
- `src/diablo/d_waypoint.c/.h` — the WAYPOINT marker: its reached check (the menu-skull scene marker, no longer drawn; the automap draws the waypoint).
- `src/diablo/d_colors.c/.h` — the Diablo colour scheme: every named UI/HUD colour and the item tier colours, as RGB matched to PLAYPAL (`D_Color`, `D_TierColor`, `D_TierColorDark`); add new colours there, not as RGB in the drawing code.
- `src/diablo/d_pistol_sprite.c/.h` — the pistol's embedded patch (48x18, real transparency; the pistol has no WAD pickup sprite), generated by `assets/make_pistol_sprite.py`; drawn via `D_ItemBuiltinPatch` through the same patch path as WAD pickup sprites.
- `src/diablo/d_rlenv.c/.h` — `-rlenv` / `-rldrive`: pipes, shared memory, the state line, events, drills.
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
  current magazine counter — see `ST_drawTurnMana`.
- `src/doom/p_inter.c` — pickup/drop, including Diablo loot drops.
- `DIABLODOOM.md` — user-facing doc for the loot/equipment system; update it when behavior changes.

## Standing rules

1. **Explore mode / turn-based combat mode split** -- only with `-turnbased`
   (see the top of this file); the rest of this rule describes that mode.
   The fork is NOT always turn-based. Explore mode is free real-time
   movement (WASD + arrows via the normal Doom input path, `P_Ticker`);
   enemies are frozen (`P_MobjThinker` skips non-player `MF_COUNTKILL`).
   Turn-based combat triggers when an enemy AI **acquires the player as its
   target via line of sight** (`T_ExploreDetect()`, throttled to every 7
   explore tics): sight within the monster's front 180-degree arc, or an
   already-acquired monster regaining LOS. **Hearing the player alerts but
   never starts combat**: a monster that hears takes the player as target and
   wakes, but combat waits for the LOS path, so a fight never starts through
   a wall. The player merely seeing an enemy only drives the HUD markers.
   Leaving combat clears every monster's target and stale sector noise. No
   visible combatants at round end returns to explore mode. Barrels never
   trigger combat but stay in the Tab target list. Passive damage is a
   separate planning entry: a health drop in explore mode enters mini-combat
   planning with no attack queued, no autosave and no spotter message; it
   pauses (does not cancel) a running GOTO/WALK.
   `--eval` (vanilla's `-nomonsters`; the `eval_mode` variable) means no map
   monsters and turns turn-based combat off entirely (no passive-damage
   planning, no explore mini-combat, `T_EnterCombat` returns at once), and
   never autosaves (explicit driver `SAVE`s still work).
   **Enemy health bars:** attacking a monster records it in a 32-entry
   most-recently-attacked window -- a monster shot at but missed too (its
   bar shows at full HP); barrels never get a bar. The lowest 4 by absolute
   HP get a world-space bar above the head in both modes (`T_RecordHealthBar`
   / `T_DrawHealthBars` in `t_turn.c`, drawn from `HU_Drawer`). Window entries
   are validated against the thinker list before use: a freed mobj pointer
   must never be dereferenced on health alone. Each hit's damage number
   floats up and fades over ~1 s above the bar (`T_SpawnFloatText` /
   `T_DrawFloatText`). The bar scales with distance (full size at 256 map
   units, clamped 0.5×–1.5×, `T_DepthScale`); the number stays fixed-size.
2. **No scalar input, ever** (the user's words: *"We shouldn't have actions
   that require scalar input because that will be too difficult to aim."*).
   Turn-mode actions are discrete: directions and actor IDs only. No aiming,
   no crosshair math, no ground targeting. Manual view turning is allowed as
   free view control (arrow keys rotate 45 degrees, 0 TP).
3. **Ammo is per-weapon magazines; ammo is infinite.** Every weapon with a
   magazine requires ammo to fire (`T_KitCanFire`, deny `NO AMMO`); costs are
   validated when an attack is queued (`NEED n AMMO (HAVE m).`) and applied
   when it executes (`T_KitSpendAmmo`). Ranged attacks cost 0 TP (ammo is the
   limiter); melee (fists, chainsaw) costs TP per attack.
   - Capacities/costs: pistol 10/1, shotgun 12/2, chaingun 10/1, chainsaw
     6/1, rocket 20/10, SSG 8/8, BFG 20/20, plasma 125/20 (a normal magazine:
     about 6 shots, then the reload; the `ammo_inverted` kit field and its
     code stay, unused). Energy adds +1 capacity per point (`T_KitMaxAmmo`).
   - A magazine refills to full at once when its reload finishes, and the
     reload happens only when it is empty (`T_KitRefillAmmo`, when the reload
     animation reaches the ready state, or at once on the emptying shot for
     0-cooldown weapons). Guns with no reload segment (chaingun, rocket,
     chainsaw) hold the chain on the fire state for the cooldown on the
     emptying shot. The magazine counter (`t_ammo`) is shared between turn
     and explore mode and resets to full on a weapon change
     (`T_KitOnWeaponChange`).
   - The reload animation's duration IS the weapon's cooldown in tics (the
     kit's `cooldown` field): tune the field to tune the reload. The chain is
     split at the fire state: attack frames scale with the AS stat (the kit's
     tp_cost, by tp_cost / 4; 4 is vanilla speed), reload frames with the
     cooldown. The reload segment plays only on the emptying shot; a normal
     shot goes straight from the fire state to the ready state, replicating
     the skipped ReFire's refire bookkeeping. The shotgun's pump is its
     reload. Ladder (tics): chainsaw 9, chaingun 9, pistol 9, rocket 21,
     plasma 20, shotgun 34, BFG 20, SSG 52.
   - Aim turning (turn mode): a queued attack turns the facing toward its
     target at an AS-dependent rate (`T_AimTurnRate`: ANG90 in 10 tics at
     tp_cost 4) and fires only when aligned.
   - Death exits combat: the turn controller calls `T_EnterExplore()` at the
     end of the progress and enemy phases, so a death never wedges the game
     in PLANNING at hp 0.
   - Dexterity tightens the spread: the shotgun cone, the chaingun's refire
     cone and the pistol's refire spread scale by `100 / (100 + 2*Dex)`
     (effective Dex = 10 + gear). The pistol's first shot and the SSG's own
     spread are untouched.
   - Turn-mode cadence: firing sets a weapon's cooldown counter (12 tics a
     round, rounded up), ticking down 1 round per 10 s in `T_TickCadence`,
     frozen during planning. Haste is a cooldown-reduction percent (cap 50%,
     then flat CDR, min 1 tic). During planning the HUD AMMO readout previews
     the deduction queued attacks will cause.
   - No raw ammo exists in the world: map-placed ammo is replaced by a random
     Diablo item at spawn, and monster drops are only `P_DropDiabloLoot`
     (70%). "Ammo" survives as the passive FOCUS paperdoll slot (Piercing
     Rounds, Incendiary Shells, …), stat bonuses for the equipped weapon.
4. **Screenshots use fresh timestamped filenames** — the client caches
   repeated names.
5. **One logical change per commit**, pushed to `master` on
   `github.com/thisisjimmyfb/DiabloDoom` only after it builds clean and is
   smoke-tested in-game.
6. **IP contingency is a backup plan only.** Do not rename items or the
   repo unless the user asks or a cease-and-desist arrives.
7. **Custom resources must degrade gracefully without their PWAD** (the
   user's rule). Any resource that does not exist in vanilla Doom (a custom
   sound slot, sprite, patch, flat, or any other lump) must be checked with
   `W_CheckNumForName` before use, and skipped or fallen back to a vanilla
   resource when absent. Never call `W_GetNumForName`, `S_StartSound`, or any
   other must-exist lookup on a possibly-absent custom lump: at startup a
   missing lump only precaches as -1, but at play time the lookup `I_Error`s
   out of the game.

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
engine architecture, persistence schema, Threads publishing — is in
**`DIABLODOOM.md`**. Before changing turn-mode behavior, read its turn-based
section end to end. Its "Decisions to lock before implementation" table and
the Phases 0–3 prototype gates were for the initial implementation, which has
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

Turn-based combat mode (queued actions, FIFO; with `-turnbased`, triggered by
an enemy AI acquiring the player): W/S step forward/back, A/D strafe (1 TP,
never change facing) · left/right arrows turn view 45° (free, immediate,
never queued) · SPACE use (free) · Hold CTRL to target (arrows navigate,
camera snaps to target, release to fire; 0 TP ranged, TP by attack speed
melee; in explore mode Ctrl starts mini-combat targeting for voluntary
attacks on barrels/props/enemies) · Enter/T end turn (unfreeze into the
progress phase: the queue drains FIFO in real time while the game runs — no
enemy phase — then a fixed 18-tic settle, back to planning or explore; Enter
still confirms the attack in CONFIRM state; T with an empty queue still runs
a brief progress/settle phase) · Backspace undo last queued action (free,
refunds TP) · C inventory (free, always available in rounds) · Tab / [ / ] /
1-9 target selection (free) · G auto-loot nearest (turn mode only) · Esc
cancel. Automap: Tab toggles the map in explore mode; it hides the moment
turn-based combat starts. Planning actions enqueue and reserve TP; dying
clears the queue and ends the progress phase. There is no WAIT and no
HEADSHOT; crits come from gear, not dexterity.
