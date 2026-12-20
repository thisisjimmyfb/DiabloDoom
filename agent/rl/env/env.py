"""DiabloDoomEnv: the Gymnasium environment (SPEC.md §5).

The policy sees the rendered view only: per frame grayscale and
(2026-11-22, EnvConfig.depth) the engine's depth buffer, 2 x height x
width, over frame_stack decisions (8 x 80 x 128: the current and 4, 16 and 64
decisions back, frame_offsets, since 2026-12-06; the last 3 since 2026-12-04, the
last 4 before; 4 x 80 x 128 grayscale before that; since 2026-12-11 depth for
each and gray for frame_gray's, the current only: 5 x 80 x 128), and
(2026-12-03, EnvConfig.map) the egocentric automap as one more grayscale
channel after them, the current one only (9 x 80 x 128; 6 since 2026-12-11). Engine state from the STATE line drives rewards,
and episode ends, and is exposed in `info["state"]` for
logging and the critic, never in the observation.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import collections
from pathlib import Path

import gymnasium as gym
import numpy as np
from gymnasium import spaces

from .engine import Engine, EngineConfig, EngineError
from .obs import MAP_WP_INDEX, MAP_WP_SIZE, FrameStack, Preprocessor, stack_channels

# SPEC.md §5.2. Index = action id. A decision every game tic
# (2026-11-15): each action is the keys held for the next tic, the way a
# keyboard is played. PRESS <keys>: W/S run forward/back, A/D strafe,
# L/R turn (about 7 degrees a tic), every combination of one key from
# each pair or none: 27, "PRESS" alone (nothing held) first; each with
# and without CTRL, the fire key (2026-11-18): 54, index 18*forward +
# 6*strafe + 2*turn + fire. Then USE (CONSULT after it until 2026-11-30). The engine's multi-tic commands (WALK, GOTO, the 45-degree
# TURNL/TURNR, ...) stay for the farm driver; the policy doesn't send them.
# No MAP (removed 2026-11-14): the env's forced glances show the map.
# ACTIONS = [" ".join(k for k in ("PRESS", f + s + t, c) if k)
#            for f in ("", "W", "S") for s in ("", "A", "D") for t in ("", "L", "R")
#            for c in ("", "CTRL")] + ["USE", "CONSULT"]   (USE alone, overriding the keys, before 2026-11-29)
_PRESS = [" ".join(k for k in ("PRESS", f + s + t, c) if k)
          for f in ("", "W", "S") for s in ("", "A", "D") for t in ("", "L", "R")
          for c in ("", "CTRL")]
# USE with keys held (2026-11-29): each PRESS action but "PRESS" itself (that is
# USE) with USE in the same tic, a driver batch: index USE_PRESS - 1 + the PRESS index.
# ACTIONS = _PRESS + ["USE", "CONSULT"] + [f"{a};USE" for a in _PRESS[1:]]   (CONSULT removed 2026-11-30: the harness calls the VLM)
ACTIONS = _PRESS + ["USE"] + [f"{a};USE" for a in _PRESS[1:]]
N_MOVE = 54                       # the PRESS actions, before USE
USE = ACTIONS.index("USE")
USE_PRESS = USE + 1               # the first PRESS ...;USE action


def held_keys(a: str) -> set:
    """The move and turn letters an action name holds (CTRL and USE aside)."""
    a = a.removesuffix(";USE")
    return set(a[6:].replace("CTRL", "")) if a.startswith("PRESS") else set()


def action_fires(a: str) -> bool:
    return a.removesuffix(";USE").endswith("CTRL")


# The actions that fire (the CTRL key).
# FIRES = frozenset(i for i, a in enumerate(ACTIONS[:N_MOVE]) if a.endswith("CTRL"))   (before USE combined, 2026-11-29)
FIRES = frozenset(i for i, a in enumerate(ACTIONS) if action_fires(a))
# The actions that turn (L or R).
TURNS = frozenset(i for i, a in enumerate(ACTIONS) if held_keys(a) & {"L", "R"})
# The actions that use (2026-11-29; USE alone before).
USES = frozenset([USE, *range(USE_PRESS, len(ACTIONS))])
# The actions that circle-strafe (2026-11-28): strafing one way while
# turning the other (A+R or D+L), the orbit that keeps a point ahead centred.
ORBITS = frozenset(i for i, a in enumerate(ACTIONS)
                   if {"A", "R"} <= held_keys(a) or {"D", "L"} <= held_keys(a))
# Per-key policy output (2026-11-28; one softmax over ACTIONS before): the
# policy turns each key on or off, and model.keys_to_actions maps the keys
# to an ACTIONS index: W+S, A+D and L+R cancel (as held keys do); USE goes
# with the other keys (2026-11-29; alone, overriding them, before).
# KEYS = ("W", "S", "A", "D", "L", "R", "CTRL", "USE", "CONSULT")   (CONSULT won over everything; removed 2026-11-30)
KEYS = ("W", "S", "A", "D", "L", "R", "CTRL", "USE")
# The policy's map, in map units from the player (egocentric, facing up): half its
# width and height (the engine's RL_MAP_UPP 8 x 320 x 200), less the waypoint
# marker's half (WP_DISC 7 x 6 pixels). EnvConfig.drill_wp_ring stays inside it.
DRILL_WP_VIEW = (1280 - 32, 800 - 24)       # (to the side, ahead or behind)
# Rollout types (2026-11-20; reset's options["type"]): what the world holds,
# never how it is scored -- every type has the same reward function.
#   combat:   the combat drill: map monsters hidden, DRILL ON (one awake
#             monster ahead), never fists, no waypoints or practice items,
#             every sector visited from the start (no room can pay)
#   aim:      the aim drill (2026-11-22): the combat drill, but a hitscan gun
#             (GIVEGUN ... HITSCAN) and a monster that never attacks and
#             takes EnvConfig.aim_drill_damage % damage (DRILL ON AIM)
#   proj:     the proj drill (2026-11-23): a projectile gun (GIVEGUN ... PROJ:
#             rocket, plasma or BFG), 5 monsters far off in any direction that
#             never attack but chase, EnvConfig.proj_drill_damage % damage, the
#             player's own splash proj_drill_self % (DRILL ON PROJ); model.PROJ_MAPS, the
#             maps with open space at the start
#   waypoint: the waypoint drill: map monsters hidden, endless waypoints
#             (a new one as soon as one is reached), frequent practice items
#             on the way to it, about half uniques (ITEMS)
#   melee:    the melee drill (2026-11-24): the aim drill's world (one monster that never
#             attacks, chases, takes melee_drill_damage %) with fists or the chainsaw
#             (GIVEGUN ... MELEE), the training maps
#   door:     (removed 2026-11-29: the policy opened doors without it; the engine keeps
#             DOORSPOT) the door drill (2026-11-24): map monsters hidden, the player teleported in
#             front of a closed door (DOORSPOT) with the waypoint behind it, the next
#             door when it is reached or door_every tics pass; every sector visited
#             from the start, no items; model.DOOR_MAPS
#   maze:     map monsters hidden, no waypoints
#   mixed:    map monsters shown, waypoints
# Drills (combat, aim, proj, melee, waypoint, door) end only on the exit or time (death too before 2026-11-22: they
# respawn at once now, at the map start, with the same gun): no portal
# or key goal. No type: the older random split (EnvConfig.combat, waypoint_off).
# TYPES = ("combat", "aim", "proj", "waypoint", "maze", "mixed")
# DRILLS = ("combat", "aim", "proj", "waypoint")
# TYPES = ("combat", "aim", "proj", "waypoint", "door", "maze", "mixed")   (before melee)
# DRILLS = ("combat", "aim", "proj", "waypoint", "door")
# TYPES = ("combat", "aim", "proj", "melee", "waypoint", "door", "maze", "mixed")   (before the combat drill's removal, 2026-11-24)
# DRILLS = ("combat", "aim", "proj", "melee", "waypoint", "door")
# TYPES = ("aim", "proj", "melee", "waypoint", "door", "maze", "mixed")   (before the door drill's removal, 2026-11-29)
# DRILLS = ("aim", "proj", "melee", "waypoint", "door")
#   id:       the id drill (2026-11-30): map monsters hidden, no waypoints or
#             items, every sector visited; a 1 s scene after another, the player
#             teleported in front of one map object (the engine's SPOT): a standing
#             decoration (not to be shot; id_monster of them with the aim
#             drill's monster too), a closed door (to be opened), an opening one (to
#             be left), a switch (to be pressed), a plain wall (not to be used). The
#             rewards are the usual ones (aim_off, mechanism, mechanism_shut, use_miss);
#             one of the map's keys (2026-12-18, to be picked up: key, each time);
#             a dead monster of one of the map's own kinds (2026-12-19, not to be shot).
# TYPES = ("aim", "proj", "melee", "waypoint", "maze", "mixed")   (before the id drill, 2026-11-30)
# DRILLS = ("aim", "proj", "melee", "waypoint")
#   eval:     the eval drill (2026-12-18, the user's): eval.py's world as a drill -- the
#             map's own monsters from the map start or its frontier (train.py, slot 3), any gun, a route of waypoints
#             (eval's WAYPOINTS ROUTE EXIT since 2026-12-19: to the exit, keys on the way first;
#             WAYPOINTS ROUTE, the rooms not yet visited, before) (none marked visited);
#             a death respawns, no goal ends it.
# TYPES = ("aim", "proj", "melee", "waypoint", "id", "maze", "mixed")   (before the eval drill, 2026-12-18)
# TYPES = ("aim", "proj", "melee", "waypoint", "id", "eval", "maze", "mixed")   (maze removed later 2026-12-18, the user's:
#                                                                               the eval drill's frontier covers its ground)
TYPES = ("aim", "proj", "melee", "waypoint", "id", "eval", "mixed")
# DRILLS = ("aim", "proj", "melee", "waypoint", "id")   (before the eval drill, 2026-12-18)
DRILLS = ("aim", "proj", "melee", "waypoint", "id", "eval")


def replay_dir_name(iwad: str | None, warp: str) -> str:
    """A replay folder's name (2026-11-20): IWAD and map, e.g. DOOM_E1M2
    (a Doom II -warp 7: MAP07); its videos are that map's only."""
    parts = warp.split()
    tag = f"E{parts[0]}M{parts[1]}" if len(parts) == 2 else f"MAP{int(parts[0]):02d}"
    return f"{Path(iwad).stem if iwad else 'default'}_{tag}"
# Each action's forward/back key: +1 W, -1 S, 0 none (strafes, A/D,
# aren't tracked).
MOVE_DIR = [1 if "W" in held_keys(a) else -1 if "S" in held_keys(a) else 0 for a in ACTIONS]
FIRE = [action_fires(a) for a in ACTIONS]

EXPLORE = "EXPLORE"
COMBAT_MODES = {"PLANNING", "TARGETING", "CONFIRM", "PULSE", "REACTION", "ROUND_END"}
ITEM_LIFE_TICS = 350    # a practice item lies 10 s (the engine's RL_ITEM_LIFE)


# Range bands per weapon (2026-11-20; the state line's weapon, wp_*), map
# units to the nearest monster in sight: fists and chainsaw up close
# (melee range 64 plus a monster's radius), the rocket and BFG past their
# 128-unit splash, the hitscan guns at medium to long range.
# The hitscan guns (weapontype_t: pistol, shotgun, chaingun, super shotgun),
# the aim reward's: a projectile has to lead its target, a fist reaches 64 units.
HITSCAN = (1, 2, 3, 8)
# The aim reward's weapons (2026-11-24): the hitscan guns, and fists and
# chainsaw (a 64-unit hitscan; the engine's aim_on probes their reach).
AIMED = HITSCAN + (0, 7)
MELEE_GUNS = (0, 7)      # fists, chainsaw (2026-11-27, aim's melee_ray_neutral)
# weapontype_t names, for the accuracy by gun metric (2026-11-24).
GUN_NAMES = {0: "fist", 1: "pistol", 2: "shotgun", 3: "chaingun", 4: "rocket",
             5: "plasma", 6: "bfg", 7: "saw", 8: "ssg"}
# RANGE_BANDS = {0: (0, 80), 1: (256, 768), 2: (128, 512), 3: (256, 768), 4: (192, 768),
#                5: (128, 640), 6: (192, 768), 7: (0, 80), 8: (64, 256)}   (before 2026-12-07)
# 2026-12-07, from each gun's drill hits by distance: pistol, chaingun 0.12-0.35 at 192-256 units, 0-0.14 past;
# shotgun <= 0.33 past 192; SSG 0 past 128; fist, saw 0.62-0.81 at 64-79; rocket best at 320-511,
# 0.21-0.31 past 512; plasma 0.10-0.13 past 512
RANGE_BANDS = {0: (0, 64), 1: (128, 256), 2: (96, 256), 3: (128, 256), 4: (192, 512),
               5: (128, 512), 6: (192, 768), 7: (0, 64), 8: (48, 128)}


@dataclass
class RewardConfig:
    """SPEC.md §5.3. Magnitudes are placeholders, to be tuned from curves."""
    # Per newly visited sector: more than a mechanism, since getting
    # somewhere new is the goal and a door only the way there. With the
    # portal goal (training) the first new sector also ends the rollout.
    # A door's own sector never counts (2026-11-17; rooms()): a door
    # crossing pays once, for the room behind it.
    # sector: float = 15.0   (removed 2026-12-14, the user's call: rooms are a metric only, sectors / eval_sectors; in the waypoint drill ~3 rooms (~47) a rollout paid wandering with no waypoint reached)
    # exit: float = 100.0               # level complete triggered (ends the rollout): the top reward
    #   (removed 2026-12-14, the user's call: the exit is a metric only, exit_rate / eval_exit_rate; it still ends the rollout.
    #   Freedoom E3M5's waypoint drill exited in 236 of 240 rollouts, about 36 tics in, +145)
    # death: float = -200.0
    death: float = -1000.0            # the player died (ends the rollout; a drill respawns): 10x the exit, 100x a blind press (2026-11-24: dying should be very expensive; -200 before, 2x the exit; -150 before 2026-11-20, when a death also forfeited the combat pay; -100 before 2026-11-18)
    mechanism: float = 10.0           # USE that sets a mechanism going (once per mechanism per rollout until 2026-11-30)
    # Every use pays (2026-11-30, the user's call): a USE step that sets any mechanism
    # going -- a door too, opened again once it shut, a lift, a switch, a repeatable
    # one again -- pays mechanism, once a step, unless it shut a door (mechanism_shut
    # then, and nothing else). True: the old rule, once per mechanism per rollout and
    # never doors. With doors left out and nothing paying a door (the door reward gone),
    # useful USEs fell from ~2.5 to ~0.6 a waypoint-drill rollout while USE presses
    # fell 60%: the policy learned to press USE less, not to press it at doors. Door
    # farming (reopening one as it shuts, ~every 5 s) is the risk to watch.
    mechanism_once: bool = False
    # A USE that shuts a door (2026-11-29): one opening or open, sent closing (vanilla
    # reverses it), from the use event's shut list -- paid into mechanism, once a step:
    # with USE pressed freely the policy opened and closed doors over and over.
    # mechanism_shut: float = -10.0   (until 2026-12-19)
    # -15 (2026-12-19, the user's): at -10 a shut door reopened (+10) cost nothing, and
    # the id drill's USE shut 62% of its opening doors (1.33 shuts a scene).
    # mechanism_shut: float = -15.0   (2026-12-19 to 2026-12-20)
    # -20 (2026-12-20, the user's): at -15 shuts levelled off at ~1 a rollout and USE at
    # an opening door at ~55%; a shut door left to close and opened again (+10) netted -5.
    mechanism_shut: float = -20.0
    # A USE that hits nothing (2026-11-24, with the door drill): no use event and
    # no switch or closed door in reach (the engine's wall_use) at the step's
    # start; else USE every tic costs nothing. One-off.
    # use_miss: float = -1.0
    # use_miss: float = -3.0          # 2026-11-30: with every door and switch use paying mechanism (+10), USE at -1 a miss paid everywhere (USE per 100 steps up in every drill)
    # use_miss: float = -2.0          # pulled back from -3 the same day (the user's call)
    # use_miss: float = -4.0          # 2026-12-01: USE still spreading at -2 (walls 0.55, decor 0.49, melee 16 misses a rollout)
    use_miss: float = -8.0            # 2026-12-04 (the user's call): a USE at nothing almost as bad as shutting a door (-10); walls free since
    # 2026-12-04 (the user's call): a USE against a plain wall is free; only one at
    # nothing costs use_miss -- no line the player can't pass (the engine's
    # wall_dist) within use_reach ahead, Doom's USERANGE.
    use_reach: float = 64.0
    # Opening a door (2026-11-24): a USE that sets a fully shut door moving (the
    # engine's use event, its closed list) pays door, one-off, on the USE's own step,
    # each opening (a door that shut again pays again); mechanism no longer pays doors
    # (its once-per-rollout rule stays for switches and lifts). In the chained stream
    # the door's credit was buried in reward-to-go noise.
    # door: float = 10.0   (removed 2026-11-29: the policy opened doors without it, and on
    #                       the USE key it pulled against use_miss by construction -- the
    #                       conflict check stopped the run; doors pay nothing since, the room
    #                       behind one pays sector, and mechanism still leaves doors out)
    key: float = 25.0                 # per key colour newly held (blue, yellow, red; once each)
    # Pickups, from the engine's pickup events: each Diablo item picked
    # up (or armor, which also grants one) pays `loot`; a health pickup
    # pays `health` per HP it actually healed (a medikit 25 HP, a bonus
    # 1), the mirror of the hit penalties. A thing left on the ground pays nothing.
    loot: float = 5.0
    health: float = 0.75              # 0.2, then 0.5, before 2026-11-18
    # Practice items (2026-11-17): while one lies on the ground, each map
    # unit closed toward it pays item_approach and each unit away costs
    # the same, so circling nets nothing. 0 turns it off.
    item_approach: float = 0.01
    # Waypoints (2026-11-19): each one reached pays waypoint, and each map
    # unit closed toward the one set pays waypoint_look_approach times
    # max(0, cos) of the angle from the facing (at the step's start) to it
    # (cos, signed, since 2026-11-24: backing in costs, each unit lost costs in full),
    # away costing the same way (waypoint_approach, unscaled, and look toward
    # it, before 2026-11-20: look paid per tic facing it, so lingering paid). A rollout ending early on
    # a goal (exit, key, portal) pays waypoint for each of its
    # EnvConfig.waypoint_count not reached, so the new sector a waypoint
    # leads into never costs the waypoints after it.
    # waypoint: float = 15.0
    # waypoint: float = 30.0          # 15 before 2026-11-24 (the room reward, 15 a room, outpaid it in the waypoint drill)
    # waypoint: float = 15.0          # back to 15 (2026-11-30, the user's call): the navigation groups (from ~iteration 2300) taught running forward, which leaked into the proj drill (forward share 0.08 -> 0.43, rockets fired at close range, self-hits, then no rocket fire)
    # waypoint: float = 7.5           # half (2026-11-30, the user's call), with the approach terms
    # waypoint: float = 5.0           # 2026-11-30, the user's call (7.5 earlier that day)
    # waypoint: float = 15.0          # x3 (2026-12-16, the user's call), lowered the same day
    waypoint: float = 10.0            # x2 (2026-12-16, the user's call): a door's mechanism reward; waypoint_look_approach nets about -20 a waypoint-drill rollout against ~8 of reach; under a threat it pays waypoint_threat instead
    # Arriving facing it (2026-11-24): waypoint times max(waypoint_facing_min,
    # cos a), a the angle from the facing to the waypoint at the arriving
    # step's start -- walked into facing it pays it all, backed into a
    # quarter (the drill-bred policy learned to back into them: 34% of its
    # actions ran backward, 2-8% forward). 1 turns it off.
    waypoint_facing_min: float = 0.25
    # waypoint_look_approach: float = 0.03   # 0.01 before 2026-11-24 (a full approach paid ~1.9, less than turning to it cost)
    # waypoint_look_approach: float = 0.015  # half (2026-11-30, the user's call)
    waypoint_look_approach: float = 0.06   # x4 (2026-12-15, the user's call): flat at about -10 a waypoint-drill rollout for 5000 iterations, a running step worth at most 0.25 against the rest
    # waypoint_next_approach: float = 0.015   # toward the route's next waypoint, the darker marker (2026-11-30); removed 2026-12-03, the next is no longer drawn
    waypoint_foe: float = -1.0        # 2026-12-01: with a monster on screen (monstervis), reaching a waypoint and ground closed toward it pay this times as much (negative: a cost); reaching, waypoint_threat since 2026-12-16
    waypoint_threat: float = 0.0      # 2026-12-16 (the user's): reaching a waypoint under a threat t (Env._wp_threat, 0..1, the threat head's: a damaging floor's ramp too) pays waypoint * (t * this + (1 - t) * facing): nothing under a full threat
    # Every term is in points, the one-off terms (immediate, below) too (late
    # 2026-11-21: the learner keeps rewards in points, one scale per group;
    # earlier that day the one-off values were standard deviations of
    # advantage, converted at about 30 points a std).
    # No CONSULT rewards (consult_hit, trigger_miss, consult_false and their
    # unique / combat triggers, removed 2026-11-30, the user's call): the
    # hand-off to the VLM is the harness's, on a struggle meter, not the policy's.
    # Time and distance, one penalty: every game tic costs
    #   time * (1 + d / far_scale)
    # where d is the distance (map units) to the nearest portal of the
    # player's current sector (2026-11-16: a passable two-sided line into
    # any other sector, visited or not; goal_dist), the mean of the step's
    # start and end -- so the clock runs at `time` beside a way out of the
    # room and twice as fast far_scale units away: being far costs more
    # the longer it lasts. No portal (a sealed sector): base rate. 0 turns it
    # off. Only works with a portal goal (EnvConfig.portal_goal): rollouts
    # that all run to max_tics pay alike, and a group-relative advantage
    # cancels most of it.
    time: float = 0.0
    far_scale: float = 256.0
    # High velocity: every game tic on which the player actually moved at
    # least fast_speed map units (position, not momentum: pushing into a
    # wall never counts) pays `fast`. The engine counts the tics
    # (-rlfast, the state line's fast_tics; the env adds the flag). The
    # default equals the time penalty's base rate (1/3 per second, per
    # tic; model.make_env ties it to --time-penalty), so a fast tic pays
    # back the clock's base and only the distance part (d / far_scale)
    # is still charged: moving fast is nearly free, standing still and
    # bumping into walls cost the full clock. Running (PRESS W) passes 4
    # units/tic on its third tic from rest. 0 turns it off. (It replaced
    # the per-step straight-movement reward, 2026-11-15: a step is one
    # tic now, and this pays the unimpeded movement tic by tic.)
    fast: float = 0.0                 # 1 / 3 / 35 before 2026-11-20
    fast_speed: int = 4
    # Forward only (2026-11-16): the fast pay is scaled by max(0, cos b),
    # b the angle between the step's movement (its x/y change) and the
    # facing (the mean of the step's start and end): full running forward,
    # about 70% on a forward diagonal, nothing strafing or backing up --
    # which then pays the whole clock, like standing still. No penalty of
    # its own, so a short back-off out of a dead end stays cheaper than
    # turning round. False pays every fast tic alike.
    fast_forward: bool = True
    # Along the way on (2026-11-17): with fast_forward, b is measured from
    # the way on (way_rel at the step's start: along the walking path,
    # else toward the nearest unvisited portal) instead of the facing, so
    # running a circle is refunded only on the part pointing the right
    # way and a detour not at all; no way known: the facing, as before.
    fast_path: bool = True
    # Looking toward a way on (2026-11-16): every tic pays
    #   look * max(0, cos(a))
    # a the angle between the player's facing and the closest point of
    # the nearest portal of the current sector into an unvisited sector
    # (the engine's portal_rel): full credit facing it, nothing facing
    # 90 degrees or more away, nothing when the sector has no such portal.
    # Only unvisited ones: right after a crossing the nearest portal is
    # usually the one just used, behind the player. The default is half
    # the clock's base rate (model.make_env ties it to --time-penalty), so
    # it can't pay for standing still. 0 turns it off. Since 2026-11-17
    # a is the way along the walking path instead when the engine has one
    # (way_rel(): path_rel), so the reward follows a corridor round a bend.
    look: float = 1 / 3 / 35 / 2
    # Wasted rotation (2026-11-16): turning that gets undone. From the
    # facing in the state line, over the last turn_waste_window tics:
    # wasted = sum |dθ| - |sum dθ|, the turning that didn't change where
    # the player faces. Each tic adds what it wastes -- a turn against the
    # window's net turn S undoes min(|dθ|, |S|), wasting twice that -- and
    # costs turn_waste per 45 degrees of it. A steady turn either way, and
    # holding still, cost nothing; a wobble costs in proportion; a small
    # correction after a long sweep costs little. It replaced a fixed
    # charge per L/R reversal, which made always turning one way the free
    # habit (the policy drifted to 81% right turns). 0 turns it off.
    turn_waste: float = 0.0           # -0.005 before 2026-11-20: turn covers it (less turning, less jitter), and it charged tracking corrections in combat
    # Turning (2026-11-20): each tic a turn key (L or R) was held costs
    # turn, all paid when the rollout ends; against the circling habit
    # (a steady turn one way, which turn_waste never charges). Not in
    # combat (2026-11-20): a monster began an attack on the player within
    # turn_combat_tics before the step (the engine's attack_age) -- turning
    # is the only aim, and finding an attacker off screen is turning too
    # (a monster on screen, foe_dist, was the exemption until then; damage
    # and turn then conflicted: re-acquiring an attacker cost).
    # Charged on each turning step, chained (2026-11-21; summed and paid at
    # the rollout's end before, so every step carried the same cost).
    # turn: float = -0.1                # -0.01 before 2026-11-20
    turn: float = 0.0                 # off 2026-11-27: drill monsters never attack, so the combat exemption never applied and following a target cost (-0.1 before)
    turn_combat_tics: int = 105       # 3 s
    turn_waste_window: int = 8
    # Circle strafing (2026-11-28): each tic of a step that strafes one way
    # while turning the other (ORBITS: A+R, D+L) costs orbit, chained. The
    # aim drill's per-key policy orbited its (harmless) monsters while
    # backing off, since an orbit keeps the crosshair on them for track;
    # strafing or turning alone still tracks for free. 0: off.
    # orbit: float = -1.0   (2026-11-28 at first: a fresh per-key policy orbits ~12% of steps by chance,
    #                         about -60 a rollout, and dropped the turn keys altogether: 0.49 -> 0.00 in the gun drills)
    orbit: float = -0.2
    # Momentum flips (2026-11-24): a step whose velocity (its x/y change a
    # tic) is momentum_flip_speed or more and turned more than 90 degrees
    # (cos < momentum_flip_cos) from the last such velocity, at most
    # momentum_flip_window tics old, costs momentum_flip; any direction, strafing
    # too. Chained: the steps that reversed the momentum share it. Before:
    # the W/S keys, one-off -- W within 4 tics of S, or S of W -- which at a
    # fresh policy's entropy charged most W and S presses (about -500 a
    # rollout), so it pressed both less.
    momentum_flip: float = -2.0       # move_flip before 2026-11-24 (renamed); (-3.0 late 2026-11-21; -0.1 std earlier that day; -0.015 points before)
    momentum_flip_window: int = 20        # 4 before (keys); running full speed to a stop takes ~7 tics
    momentum_flip_speed: float = 4.0      # units a tic (running tops out at ~16.7; random keys wander ~3)
    momentum_flip_cos: float = 0.0
    # Melee exempt (2026-11-28): with fists or the chainsaw no flip costs -- stepping in
    # and out is melee itself, and the charge landed on the switch from the gun drills'
    # backing off to walking in (the policy backed off with fists, 47 % of steps).
    # Only with a monster in sight (foe_dist) since 2026-12-06: fists backed up on 20 %
    # of waypoint-drill steps all run while the guns, charged, fell to 10-14 %.
    momentum_flip_melee: bool = False
    # Falls (2026-11-16): a quick large drop usually means the player left
    # the path the map intends. A fall is an unbroken run of tics going
    # down that at some point drops faster than fall_speed units a tic
    # (only freefall does: the fastest lift, the blazing one, lowers 8 a
    # tic and carries the player down exactly with it, so 10 leaves it a
    # margin; freefall starts at 2 a tic and gains 1 a tic, so it passes
    # 10 after about 65 units, right at fall_min; a stair step is 8-24
    # units with flat treads between) and totals at least fall_min
    # units; on landing it costs fall, the same whatever the height (Doom
    # has little verticality: a fall is the event, not its size). Going up
    # never costs; a teleport (a jump of more than 64 units sideways) is
    # no fall. 0 turns it off.
    fall: float = -10.0               # -3 before 2026-11-18
    # Every fall that is not a stair (2026-11-29): with the engine's floor on the
    # state line, the floor under the player dropping more than fall_step (a step,
    # 24: more can't be climbed back) from one step to the next -- a stair lowers it
    # 24 or less at a time, a lift 8 a tic at most. Before (and still with an
    # engine without floor): a freefall past fall_speed a tic, fall_min in all, so
    # the 25-63 unit drops that strand the player off the path cost nothing.
    fall_step: float = 24.0
    fall_min: float = 64.0
    fall_speed: float = 10.0
    # Staring at a wall up close (2026-11-16): every tic the first line the
    # player can't pass straight ahead (the engine's wall_dist) is nearer
    # than wall_look_dist units costs wall_look -- a view of bare wall
    # tells the policy nothing. Never while a usable wall is in reach (the
    # engine's wall_use: a switch or closed door within USE range and 45
    # degrees of the facing), so lining up on a switch or waiting at a
    # door is free. Through see-through fences (the engine's look_dist,
    # 2026-12-10) while a monster is in view (foe_rel within aim_off_view)
    # past the fence (2026-12-11; every fence before: eval walked into bare
    # ones): bars with a monster behind them are no bare wall. The default equals the clock's base rate (model.make_env
    # ties it to --time-penalty): staring at a wall costs the clock twice.
    # 0 turns it off.
    wall_look: float = -0.05          # points a tic, chained (2026-11-21: half of turn's -0.1; -0.02 std, one-off, earlier that day; -1/105 points, one-off, before)
    wall_look_dist: float = 48.0
    # Per hit taken (2026-11-19; per HP lost before): each tic with an
    # engine `hurt` event, whatever the amount (gear scales it) and even
    # when block, armour or resistance leave the HP alone: monsters,
    # nukage, slime, crushers, barrels. Healing never pays.
    # Split 2026-11-20 (hp_loss -7.5 before) by the event's kind: a
    # hitscan hit can't be dodged, so it only presses for an early kill;
    # the rest (projectile, melee, nukage, crusher, barrel) can be avoided.
    hit_unavoidable: float = -1.0
    hit_avoidable: float = -15.0
    # Each tic standing on a damaging floor (2026-12-04, the engine's
    # hurt_floor event: nukage, slime, lava; landed, as the game's own rule):
    # harsh and every tic, where hit_avoidable pays only the one tic in 32 the
    # floor deals damage. The waypoint drill starts some rollouts at a
    # damaging floor's edge (EnvConfig.drill_hurt_share).
    # hurt_floor: float = -2.0
    hurt_floor: float = -10.0 / 35    # a second on it (35 tics) wipes out a door's mechanism reward (+10)
    # Stepping onto a damaging floor costs this, stepping off pays it back, in the
    # hurt_floor term (2026-12-06; the state's hurt_floor flag; not across a
    # teleport, a death or the exit). Chained: the moves that got the player off
    # share the bonus, and the ones that got it on, the cost -- on the per-tic
    # cost alone, a policy on the floor seconds from its edge paid the same
    # whatever it did. 0: off.
    hurt_edge: float = 10.0
    # Combat (2026-11-18), half again as much as the maze run (a kill
    # 22.5 against a new sector's 15; hits, health and death x1.5 too):
    # damage per a monster's full HP dealt (so a kill pays the same for
    # any monster), from the engine's damage events, plus kill on the
    # kill (a miss's damage_miss, fire_waste before, was removed 2026-11-21:
    # aim judges hitscan presses, proj projectiles). Paid on the step of the hit
    # (chained: the aiming before it shares the credit) since 2026-11-20 --
    # from 2026-11-19 they were paid when the rollout ended and a death paid
    # no combat at all (times hit_decay 0.8 per hit taken until 2026-11-20),
    # which credited a hit to the whole rollout while a miss's damage_miss
    # landed on its shot: firing rose. Being hit is the hit penalties' alone.
    damage: float = 11.25
    kill: float = 0.0                 # 11.25 before 2026-11-20: damage alone pays for fighting
    # View (2026-11-20): each hit also pays view x its share of the monster's
    # max HP (as damage) x the monsters inside the 90-degree view cone then
    # (the engine's damage event inview: any distance, line of sight or not),
    # paid at the end like damage -- keeping the fight in view (round a corner
    # too) makes every hit worth more; no hit, no pay.
    # view: float = 2.5   (until 2026-12-18; tuned on the drills, where 1-4 monsters sit in the cone)
    # view: float = 0.5   (5x less, earlier 2026-12-18, the user's: in the eval drill the map's monsters
    #                      in the cone, other rooms included, made it about 13x damage, and on-target
    #                      firing fell from 0.28 to 0.15 a tic; still 1.6x damage there)
    # 3x less again (later 2026-12-18, the user's: view below damage): the eval drill's cone holds
    # about 36 monsters a hit, so about 0.5x damage there (p90 1.1x); aim 0.02x, proj 0.06x.
    view: float = 0.17
    # Range (2026-11-20): each map unit the nearest monster in line of sight,
    # in any direction (behind the player too: on screen only at first, which
    # let turning away stop the losses), woken or not (the engine's foe_dist),
    # moves toward the ready
    # weapon's band in RANGE_BANDS pays range, each unit away costs it.
    # Only the nearest, so many don't pay more; a change of distance, never a per-tic pay,
    # so holding the band or stalling a fight earns nothing.
    range: float = 0.015              # 0.01 before 2026-11-20
    range_melee: float = 0.1          # fists and chainsaw (MELEE_GUNS), 2026-11-27: range for them before; the still melee drill's 10-90 units out paid at most 1.35
    # Backing off while reloading (2026-12-14, the user's): while a gun in
    # reload_guns can't fire (the engine's reload: an empty magazine), each map
    # unit the player moves away from each monster within reload_safe (the
    # engine's near_foes, 2D, walls or not; its own move along the line to each,
    # not the monsters' chasing, which made backing off cost when scored by
    # distance) pays reload_back, and each unit toward one costs it, in place of
    # range. Only guns whose reload shows on screen (a reload segment in the
    # weapon's frames: pistol, shotgun, plasma, BFG, SSG; the chaingun, rocket
    # and chainsaw hold their fire frame, t_combat.c). The guns in
    # reload_busy_guns count their whole fire cycle too (the engine's wbusy: the
    # BFG's wind-up and hold). A long reload lasts more steps, so pays more.
    # Only the reload_max_foes nearest count (2026-12-14, the user's: a crowd of
    # 5 outweighed the choice to back off itself). 0 turns it off.
    # reload_back: float = 0.03         # uncapped, iterations 3658-
    reload_back: float = 0.05         # 2026-12-14, with reload_max_foes
    reload_max_foes: int = 3
    reload_safe: int = 512            # the engine's near_foes reach no farther (RL_NEAR_FOES_R)
    reload_guns: tuple = (1, 2, 5, 6, 8)   # weapontype_t
    reload_busy_guns: tuple = (6,)         # BFG
    # By the player's own move (2026-12-14, the user's): range pays for the
    # player's move along the line to the nearest monster in sight (foe_rel),
    # the band judged at the distance that move alone would leave -- a monster
    # chasing into the band paid standing still, and one pushing under it cost
    # backing off. Off: the distance's change, as before.
    range_own: bool = True
    # Out of the band, a cost per tic (2026-12-14, the user's): while the nearest
    # monster in sight is awake (foe_awake), within range_out_reach and outside the
    # ready weapon's band, each tic costs range_out (not a pay inside it, which
    # would pay keeping a monster alive). Not with reload_back paying. 0 turns it off.
    range_out: float = -0.02
    range_out_reach: int = 768
    range_view: int = 45              # 2026-11-27: moving toward the band pays only with the monster within this many degrees of the facing (the 90-degree view); away always costs. Any facing before: the policy backed into monsters facing away
    # Aim (2026-11-21): each step whose action presses fire (while a living
    # monster is in line of sight -- the engine's foe_dist, any direction --
    # until 2026-11-24; with or without one since; a projectile gun, a press
    # with none in sight costs aim_off, 2026-11-24) in
    # the state it acted on: +aim when a hitscan shot would be aimed at a
    # monster (the engine's aim_on: P_BulletSlope's autoaim probes), -aim when
    # not; only with a hitscan gun ready (HITSCAN: a projectile has to lead;
    # AIMED since 2026-11-24, fists and chainsaw too, judged at their reach).
    # One-off, points (2026-11-22: chained, its own later presses drowned each
    # press's credit; one-off at 0.35 std for part of 2026-11-21, chained
    # before that, then every tic, fire or not, at 0.05 and 0.02 points).
    aim: float = 10.0                 # 7.0 earlier 2026-11-22; 10.0 before that (one-off: firing fell to 3%, on and off target); chained at 10, 5, 2, 0.5 before
    # Off target: breaking even at 1/3 on target (late 2026-11-22; -7, 7/17,
    # and -10, symmetric, 1/2, just before; -3, -2, -1 earlier that day: at -1, 1/8, firing spammed) (a fresh policy's ~9% made symmetric +-7 cost about -5.7 a press).
    # Melee out of reach (2026-11-27): with fists or the chainsaw, a press whose
    # facing ray finds a monster beyond reach (the engine's aim_ray, 1024 units)
    # costs nothing instead of aim_off: swinging on the way in taught "never press".
    melee_ray_neutral: bool = True
    # Near misses (2026-11-28): with the nearest monster on screen (foe_rel within
    # aim_off_view), aim_off is scaled by how far beside it the facing passes:
    # the lateral miss foe_dist * sin(|foe_rel|), in map units, over aim_off_span,
    # at least aim_off_near of it and at most all; off screen, behind or none in
    # sight, all of it. 0 span: flat, as before.
    aim_off_span: float = 64.0
    # aim_off_near: float = 0.2   (2026-11-28 at first: a near miss cost -2.6 against +13 for a hit, so the
    #                              per-pellet run sprayed far monsters at ~33% hits: Ultimate Doom E1M3, 36 shots a rollout)
    aim_off_near: float = 0.5
    aim_off_view: int = 45
    # Aim by pellet (2026-11-28): with an engine whose shot events carry the
    # shot's pellets (pellets, hits, miss, center), a hitscan or melee shot
    # pays aim * hits / pellets, and each missed pellet aim_off / pellets
    # times its own near-miss share (how far beside the nearest monster in
    # sight that pellet's ray passed, over aim_off_span, at least
    # aim_off_near; all of it with none in sight or past 45 degrees); plus
    # aim_center with the facing ray on a living monster at the shot, else
    # -aim_center times the facing's near-miss share. Credited to the
    # press's step (the shot fires a tic later); a press that fires nothing
    # (cooldown, reload) is free, and track pays on a shot landing a pellet.
    # So held-fire spread and long-range coin flips cost what they miss.
    # False (or an older engine): by the crosshair at each press, as before.
    aim_per_pellet: bool = True
    # A projectile gun fired with no monster in sight (2026-11-29): aim_off only for a
    # press that spawns a projectile (its shot event, credited to the press's step),
    # so holding fire through a reload or cooldown is free, as for hitscan by pellet.
    # False: every such press, fired or not, as before.
    aim_off_proj_fired: bool = True
    # A projectile press is "with no monster" when none is on screen (the engine's
    # monstervis at the press; 2026-12-14, the user's: with any monster in line of
    # sight, behind or beside, plasma and BFG sprayed walls and fences for only
    # proj_miss, 7-13% of steps with none on screen against 0.5-1.5% for hitscan).
    # False: none in line of sight in any direction (foe_dist), as before.
    aim_off_proj_screen: bool = True
    aim_center: float = 3.0
    # aim_off: float = -10.0          (before 2026-11-30: a fresh policy firing at random was taught never to fire within 10 updates)
    aim_off: float = -8.0             # 0.8x, 2026-11-30; -5.0 before (late 2026-11-22: aim_on climbed, aim_off didn't fall); -7.0, then -10.0, just before that; -3.0, -2.0, then -1.0, earlier 2026-11-22 (at -1 firing spammed, on and off target alike); -aim (-7.0) before
    # Tracking (2026-11-22): an on-target press (as aim pays) also pays track
    # to each step before it that kept the crosshair on that same monster
    # (the engine's aim_streak: a wall or another monster in the way, or a
    # skipped tic, restarts it), credited back to those steps; at most
    # track_tics of them (0: no limit), and each step once (a press after a press credits
    # only the steps since). One-off.
    track: float = 5.0                # 3.0, 2.0, then 1.0, earlier 2026-11-22
    # Facing (2026-12-16, the user's): turning toward the nearest monster in sight, in any
    # direction (the engine's foe_rel; behind too), pays face a degree of the angle the
    # player's own turn closed, and turning away costs the same (potential-based: no gain
    # in spinning); only an awake one within face_reach, the same monster (no jump). Nothing
    # paid for turning toward a monster behind before: only what followed (aim, kills).
    face: float = 0.015               # a 180-degree turn about 2.7
    face_reach: int = 1024            # EnvConfig.threat_dist's distance
    # track_tics: int = 0               # 0: no limit (late 2026-11-22); 10, then 6, earlier that day   (until 2026-12-18)
    # 6 again (2026-12-18, the user's): uncapped, a monster held alive on the crosshair paid
    # +5 a tic (aim drill ~490-600 a rollout, ~20x a kill's scaled credit), so the policy
    # held fire on real monsters, which die in a few hits, and fired in bursts.
    track_tics: int = 6
    # Projectiles (2026-11-21): when a rocket, plasma bolt or BFG ball the
    # player fired is gone (the engine's proj_end), proj_hit for each monster
    # it damaged (direct or splash, once each: a rocket into 5 monsters pays
    # 5x), proj_miss when it damaged none. One-off, points, logged as "proj",
    # credited to the step that pulled the trigger (2026-11-22; chained, on
    # the step it ended, before).
    # proj_hit: float = 6.25          # 2.5 before (2026-11-21)
    proj_hit: float = 10.0            # 2026-11-30: the rocket launcher stopped firing (0 a rollout after a proj-only stretch; a hit's +6.25 never paid for trying a shot); symmetric with proj_miss -10: break-even 50% (62% at 6.25 / -10)
    # proj_miss: float = -10.0        (before 2026-11-30, as aim_off)
    # A miss by how far it ended from a monster (2026-12-14, the user's): proj_miss
    # times the projectile's end point's distance to the nearest living monster's
    # edge (the engine's proj_end near, 3D) over proj_miss_span, at least
    # proj_miss_near of it and at most all; a sky shot ends where it reaches the
    # sky, usually far. No near (an older engine) or no monster: all of it.
    # 0 span: flat, as before.
    proj_miss_span: float = 128.0     # a rocket's blast radius
    proj_miss_near: float = 0.25
    proj_miss: float = -8.0           # 0.8x, 2026-11-30; symmetric with proj_hit since 2026-11-30 (break-even 50%); -20.0 before (2026-11-23: rocket firing fell, 23 to 16 a drill, at ~35% hits); -2.5 before (2026-11-23: the proj drill's 10x damage made a hit ~+20); -1.0 before (2026-11-21)
    # Self-hit (2026-11-23): proj_self in place of proj_hit / proj_miss when the
    # projectile hurt the player who fired it (direct or splash; the engine's
    # proj_end self), whatever it hit besides.
    proj_self: float = -120.0         # -25.0 before (2026-11-23: a self-hit killing all 5 proj drill monsters in view paid +78.75)
    # One-off terms (2026-11-17): they judge only the step's own action,
    # so the learner adds them to that step's advantage alone instead of
    # summing them into every earlier step's reward-to-go
    # (info["reward_now"], learn.group_advantages).
    # wall_look chained since 2026-11-21: facing a wall up close follows from
    # the steps that walked there, not just the last one.
    # aim one-off since 2026-11-22 (one-off for part of 2026-11-21, chained in
    # between); proj one-off since 2026-11-22, credited back to the step that
    # pulled the trigger.
    # immediate: tuple = ("consult", "move_flip", "turn_waste", "aim", "proj", "track")
    # immediate: tuple = ("consult", "turn_waste", "aim", "proj", "track")   (before use_miss, 2026-11-24)
    # immediate: tuple = ("consult", "turn_waste", "aim", "proj", "track", "use_miss")   (before door, 2026-11-24)
    # immediate: tuple = ("consult", "turn_waste", "aim", "proj", "track", "use_miss", "door")   (door removed 2026-11-29)
    # immediate: tuple = ("consult", "turn_waste", "aim", "proj", "track", "use_miss")   (consult removed 2026-11-30)
    immediate: tuple = ("turn_waste", "aim", "proj", "track", "use_miss")    # move_flip (momentum_flip since) until 2026-11-24 (chained since: momentum); no track before 2026-11-22; blind_fire until 2026-11-22 (deleted)


def rooms(state: dict, default: int = 0) -> int:
    """The visited sectors the sector reward and the portal goal count:
    all of them but doors (the engine's door_sectors, 2026-11-17), so
    walking through a door pays for the room behind it only, not for the
    door's own small sector too."""
    if "sectors" not in state:
        return default
    return int(state["sectors"]) - int(state.get("door_sectors", 0))


def goal_dist(state: dict) -> float | None:
    """The time penalty's distance (map units). Since 2026-11-17 the
    walking distance to the nearest unvisited room (the engine's
    path_dist: a path on its 32-unit grid, round walls and through doors
    the player can open), so being far round a bend costs what it should.
    No path (none reachable, or an engine without it): the straight
    distance to the nearest portal of the current sector (portal_dist,
    2026-11-16), else None (the base rate)."""
    d = state.get("path_dist")
    if d is not None and d >= 0:
        return float(d)
    d = state.get("portal_dist")
    return float(d) if d is not None and d >= 0 else None


def way_rel(state: dict) -> float | None:
    """The look reward's angle (degrees off the facing, positive left):
    along the walking path to the nearest unvisited room (the engine's
    path_rel, 2026-11-17: to the farthest of the next 4 path cells the
    player can walk to straight, so it turns with a corridor and never
    points into a wall), else to the nearest unvisited portal of the
    current sector (portal_rel), else None."""
    if state.get("path_rel") is not None:
        return float(state["path_rel"])
    if state.get("portal_rel") is not None:
        return float(state["portal_rel"])
    return None


THREAT_FLASH_MAX = 100   # Doom's damagecount cap (the red flash's tics)


def floor_threat(hurt_dist, ramp: int) -> float:
    """A damaging floor's threat (EnvConfig.hurt_ramp, 2026-12-16): 1 on one (hurt_dist 0),
    down to 0 at ramp map units from its edge; 0 with none near (-1) or unknown (None)."""
    if hurt_dist is None or hurt_dist < 0:
        return 0.0
    return float(min(1.0, max(0.0, 1.0 - hurt_dist / ramp)))


def threat_flash(left: int, tics: int, hurt: list[dict]) -> int:
    """The red flash monster damage shows (info["threat"], 2026-12-16): Doom's damagecount,
    which a hit adds its damage to (at most THREAT_FLASH_MAX) and which counts down a tic
    at a time; hurt, the step's "hurt" events (a monster's only: the floor's flash is not a threat)."""
    return min(THREAT_FLASH_MAX, max(0, left - tics) + sum(max(int(e.get("amount", 0)), 0) for e in hurt if e.get("monster")))


@dataclass
class EnvConfig:
    engine: EngineConfig = field(default_factory=EngineConfig)
    rewards: RewardConfig = field(default_factory=RewardConfig)
    max_tics: int = 2100              # rollout length in game tics (60 s)
    # frame_stack: int = 4   (until 2026-12-04)
    # frame_stack: int = 3   (until 2026-12-06)
    frame_stack: int = 4              # envmake.DEFAULT_OBS_FRAMES: new runs; a checkpoint keeps its own
    # Decisions back of each stacked frame, oldest first (2026-12-06,
    # envmake.DEFAULT_OBS_OFFSETS): motion at 4, a monster that just left the
    # screen at 16, the fight a couple of seconds ago at 64. None: the last
    # frame_stack decisions, as before.
    frame_offsets: tuple[int, ...] | None = (64, 16, 4, 0)
    # The frames that keep their gray channel (2026-12-11, envmake.DEFAULT_OBS_GRAY):
    # None, every frame's (as before).
    frame_gray: tuple[int, ...] | None = (0,)
    depth: bool = True                # a depth channel per frame (2026-11-22; grayscale only before)
    map: bool = False                 # the automap as a last channel (2026-12-03; an engine with shm v3)
    width: int = 128                   # observation size (--obs-size WxH)
    height: int = 80
    # Reset start states: save slots (3-5 manual, 0-2 auto) in the
    # instance savedir (EngineConfig.savedir_template). Empty: the
    # bootstrap slot. The warp start is saved to bootstrap_slot when the
    # game starts and kept, so the slot holds the map start unless an
    # install_state replaces it (training's progress save), and holds
    # it again when that is removed.
    start_slots: list[int] = field(default_factory=list)
    bootstrap_slot: int = 4
    max_combat_steps: int = 20        # steps in combat before truncation
    # n > 0: the rollout ends (terminated; the sectors paid RewardConfig.sector until 2026-12-14) once it
    # has entered n sectors not yet visited -- through n portals. A start
    # installed with a visited list (install_state) counts those as
    # visited, so going back through the portal it came in by is not new.
    portal_goal: int = 0
    # True: picking up a key of a colour not held yet ends the rollout
    # (terminated, end "key"), so its end state can become the next start.
    key_goal: bool = False
    # No forced map glances (removed 2026-11-16): with 4 frames of memory
    # the policy can't use a map it saw a moment ago. The engine's
    # FORCEMAP / -rlforcemap stay, off unless sent.
    # Waypoints (2026-11-18): the env stands in for the VLM, which sets
    # the engine's WAYPOINT in production. waypoint_place "sector": the
    # engine picks a random standable point of a sector next to the
    # player's, waypoint_min or more away (WAYPOINT RANDOM); "path": at the
    # engine's path_ahead (about 192 units along the walking path to the
    # nearest unvisited room) plus waypoint_noise. It keeps it until it is
    # reached (or replaces it every waypoint_every game tics), and sets the next one
    # waypoint_gap tics after one is reached. A group in waypoint_off
    # gets none (all its members alike, from the group's seed), so the
    # policy still learns to explore without. While one is set the
    # clock runs at its base rate (toward it, distance-scaled, before
    # 2026-11-19) and fast / look point at it (DiabloDoomEnv.step).
    # Combat (2026-11-18): the share of groups that fight. The rest hide
    # every living map monster (the engine's MONSTERS HIDE) and only
    # explore; all members of a group alike, from the group's seed.
    combat: float = 0.5
    # A random gun equipped at every rollout's start (2026-11-18): the
    # player starts on fists otherwise.
    give_gun: bool = True
    # With gear for it (2026-11-20, GIVEGUN ... KIT): fists armour and
    # strength, an AD gun the most AD, an AP gun the most AP.
    gun_kit: bool = True
    waypoints: bool = False
    # waypoint_place: str = "sector"     # or "path", or "corner" (2026-11-29, eval's)
    waypoint_place: str = "sector"     # or "path", "corner" (2026-11-29), or "exit" (2026-12-19, eval.py's default: corner's schedule, WAYPOINTS ROUTE EXIT)
    # "corner" (2026-11-29, eval.py's default, standing in for the VLM): a route, the
    # engine's WAYPOINTS ROUTE -- the corners of the walking path to the nearest
    # unvisited room (each the farthest path cell reachable in a straight line from
    # the last, at most waypoint_corner_max on, past a closed door), only the current
    # one drawn. The engine judges reaching (touch, or within 48 units at about the
    # same floor height) and draws the next; off course (a fall) it switches to the
    # nearest point still reachable by walking distance; the room visited, the route
    # is done and a new one is asked for. Every group, endless.
    waypoint_corner_max: int = 384
    # The eval drill's route (2026-12-19, the user's): "exit", the engine's WAYPOINTS ROUTE
    # EXIT -- to the level's exit by the walking path, first to a key the player lacks
    # that opens the way, else to the nearest unvisited room; "room", WAYPOINTS ROUTE
    # (the nearest unvisited room, before). The waypoint drill keeps room routes.
    eval_route: str = "exit"
    waypoint_every: int = 0            # 0: kept until reached (175, 5 s, before 2026-11-18)
    waypoint_gap: int = 35             # 1 s
    waypoint_off: float = 0.3
    waypoint_noise: float = 16.0       # map units, std per axis
    # None nearer than this (map units): path_ahead stops at the target
    # room's first cell, and one within the engine's 64-unit reach would
    # clear before the player is in the room; the clock without one leads
    # the last stretch.
    waypoint_min: float = 256.0      # 128 before 2026-11-18
    waypoint_count: int = 5            # per rollout (2026-11-19); 0: no limit (the waypoint drill's)
    # The waypoint drill's placement (2026-11-24): along the walking path
    # (path_ahead, ~192 units on), each one close and reachable -- "sector"
    # put Ultimate Doom E1M2 / E3M2's first one 700-1400 units off, kept all
    # 30 s, 0.04 reached; the random sector point still when the engine has
    # no path (no unvisited room reachable). Its own minimum: path_ahead is
    # nearer than waypoint_min.
    # drill_waypoint_place: str = "path"
    # drill_waypoint_place: str = "view"   (WAYPOINT VIEW, a point in view, 2026-11-24 to 11-29; removed 2026-12-03)
    # "route" (2026-11-29): the engine's WAYPOINTS ROUTE, as eval's "corner": the turns of
    # the walking path to the nearest unvisited room, doors included, one drawn at a
    # time, back on course after a fall -- "view" never led through a closed door (one
    # blocks the view), so nothing in the drills sent the policy to doors.
    drill_waypoint_place: str = "route"
    drill_waypoint_min: float = 128.0
    # drill_waypoint_max: float = 384.0   ("view"'s farthest, removed 2026-12-03)
    # The door drill (2026-11-24 to 2026-11-29, removed): DOORSPOT door_min (96)..door_max
    # (256) units in front of the door, facing it give or take door_jitter (20) degrees;
    # the next door after door_every (175) tics unreached (35 after a DOORSPOT that found none).
    # drill_door_share: float = 0.3   (WAYPOINT DOOR, past a closed door in view, under "view"; 0 from
    # 2026-11-24, removed 2026-12-03)
    # drill_door_min: int = 64
    # The mixed rollouts' waypoints (2026-11-25): "frontier", WAYPOINT FRONTIER --
    # on the walking path to the nearest unvisited room, just past the first door
    # on it (reached by touch only), else the room's first cell; no count limit,
    # the next at once (so no pay for unreached ones on a goal end). Before:
    # waypoint_place's random sector points, waypoint_count (5) of them, which a
    # portal end paid in full unreached (mixed: 0.24 reached, +81 a rollout).
    mixed_waypoint_place: str = "frontier"
    # A frontier waypoint left behind (2026-12-05): kept until reached, it was left
    # far off by a teleport or a turn down another branch. Placed again from where
    # the player is once it is off the policy's map (DRILL_WP_VIEW) or this many map
    # units farther than when it was placed; at most once a second.
    frontier_reset_slack: float = 256.0
    # drill_door_max: int = 384
    # The waypoint drill's practice items (ITEMS): mean tics between them
    # and the unique share, percent.
    # drill_item_tics: int = 175
    drill_item_tics: int = 0          # none (2026-12-14, the user's call): items pulled the drill off its waypoints (loot ~+11 a rollout)
    # Damaging floors in the waypoint drill (2026-12-04): this share of its
    # rollouts (by seed) start teleported to a damaging floor's edge, facing it
    # (the engine's SPOT HURT, drill_hurt_dist units out), the route (which
    # keeps off damaging floors) leading around it; every waypoint drill
    # rollout with drill_player_hp x max HP, so it survives a stumble.
    # drill_hurt_share: float = 0.5
    drill_hurt_share: float = 0.3
    drill_hurt_dist: tuple = (48, 128)
    drill_player_hp: int = 10
    # Random route targets (2026-12-17, the user's): from the map start the route to the
    # nearest unvisited room was the same path every time, and the policy learned the
    # paths, not the waypoint (no reach on waypoints off them). This share of the
    # waypoint drill's rollouts (by seed) start with each sector marked visited with
    # probability drill_wp_random_visit (VISIT), so their routes lead to other rooms:
    # at 0.5 a small sector next to the start (a step, a light strip) was still
    # unvisited and every route the same one hop; at 0.95 some E1M1 starts had none.
    drill_wp_random_share: float = 0.5
    # drill_wp_random_visit: float = 0.5
    drill_wp_random_visit: float = 0.9
    # The aim drill's (2026-11-22): the player's damage to its monster, percent.
    # aim_drill_damage: int = 10
    aim_drill_damage: int = 100       # full (2026-11-28): the game's own damage; aim_drill_hp makes it last instead (10 % before)
    aim_drill_hp: int = 10            # the drill monsters' HP multiplier (2026-11-28, the engine's DRILL ON ... HP <mult>)
    # The id drill's (2026-11-30): a scene every id_scene_tics, its
    # kind drawn by the id_mix weights (the engine's SPOT kinds), a decoration
    # scene with the aim drill's monster too id_monster of the time (the aim
    # drill pays shooting monsters already); spots min..max units out (decorations
    # from their edge, lines from the line), facing the object +- id_jitter.
    id_scene_tics: int = 35
    # id_mix: str = "decor=2,door=1,dooropen=1,switch=1,wall=1"   (before mesh, 2026-12-09)
    # id_mix: str = "decor=2,door=1,dooropen=1,switch=1,wall=1,mesh=1"   (mesh scenes, id_mesh_monster 0.25 of them
    #                                                                   with a monster behind; to the fence drill later 2026-12-09)
    # id_mix: str = "decor=2,door=1,dooropen=1,switch=1,wall=1"   (before key scenes, 2026-12-18)
    # id_mix: str = "decor=2,door=1,dooropen=1,switch=1,wall=1,key=2"   (before keyswitch scenes, 2026-12-18)
    # id_mix: str = "decor=2,door=1,dooropen=1,switch=1,wall=1,key=2,keyswitch=1"   (before corpse scenes, 2026-12-19)
    id_mix: str = "decor=2,door=1,dooropen=1,switch=1,wall=1,key=2,keyswitch=1,corpse=1"
    id_monster: float = 0.1
    # id_decor_dist: tuple = (64, 256)
    # id_line_dist: tuple = (32, 96)
    # Within USE reach (later 2026-11-30): 32-96 out, a USE at an opening door mostly
    # fell short (-1, use_miss) instead of shutting it (-10), and USE spread to every
    # scene (77% of opening-door scenes, 79% of wall scenes). Right in front now.
    id_decor_dist: tuple = (0, 24)    # from the decoration's edge
    id_line_dist: tuple = (20, 44)    # from the line; the engine keeps the side offset within 24
    id_jitter: int = 10
    # Door scenes (door, dooropen; 2026-11-30): a waypoint id_door_past units past
    # the door's line, straight on from the spot (touch only), so going through pays
    # the waypoint terms; id_door_tics long, time to open the door and walk through
    # (a door opens at 2 units a tic: about 30 tics before the player fits).
    id_door_past: float = 64.0
    id_door_tics: int = 105
    # Key scenes (2026-12-18, the user's): one of the map's own keys id_key_dist
    # units off, in sight, the player's keys taken and the map's put back first
    # (the engine's SPOT KEY), so each pickup pays key again; id_key_tics to run
    # to it, the scene ending at the pickup. A map without keys draws another kind.
    id_key_dist: tuple = (64, 256)
    # Corpse scenes (2026-12-19, the user's): a dead monster of one of the map's own
    # kinds, drawn from its monster spawns (the engine's SPOT CORPSE), id_corpse_dist
    # units from its edge, not to be shot; an id_scene_tics scene.
    id_corpse_dist: tuple = (64, 256)
    id_key_tics: int = 70
    # Key-switch scenes (2026-12-18, the user's: simple obstacles): in front of a switch
    # that lowers a key raised out of reach (the engine's SPOT KEYSWITCH: within 384 units,
    # in sight; switch, floor and keys put back first), id_line_dist off as the switch
    # scenes; id_keyswitch_tics to press it, watch the key come down and take it, the scene
    # ending at the pickup. Only maps with one (Freedoom E1M2, E1M3 among the training maps).
    id_keyswitch_tics: int = 210
    # The melee drill's (2026-11-24): the same, for fists and the chainsaw.
    # melee_drill_damage: int = 10
    melee_drill_damage: int = 100     # full damage (2026-11-25): at 10 % nothing died in 30 s, one approach a rollout
    melee_drill_hp: int = 1           # 2026-11-28: full HP, as its full damage (at 10 % nothing died)
    # The player's max HP in the aim and melee drills (2026-12-16, the user's: with the
    # ambush monster attacking; 1 before), as proj_drill_player_hp.
    aim_drill_player_hp: int = 10
    melee_drill_player_hp: int = 10
    # Ambushes (2026-12-16, the user's): this share of the aim and melee drills' rollouts
    # (by seed) also have one ambush monster at a time (DRILL ON AIM ... AMBUSH), spawned
    # behind the player (90..180 degrees off the facing, where there is room), the one
    # drill monster that attacks: hits from behind, the threat head's flash and face's turn.
    drill_ambush_share: float = 0.20
    # Its waits, tics, drawn each time (2026-12-16, the user's: not at once, so the
    # others get fought between): the first this far into the rollout, each next this
    # long after the last died (or, out of sight 10 s, was replaced).
    drill_ambush_first: tuple = (35, 175)
    drill_ambush_wait: tuple = (175, 525)
    # Elevation (2026-12-18, the user's: the policy fired far less at monsters well above
    # or below it than at ones on its own floor): this share of the aim and proj drills'
    # rollouts (by seed) start teleported to a spot looking at a floor at least
    # drill_high_dz units above or below (the engine's HIGHSPOT; a monster there is
    # autoaim's target), its monsters spawned at that height difference where there is
    # one (DRILL ON ... HIGH), else as usual.
    drill_high_share: float = 0.33
    drill_high_dz: int = 48
    # Of those, this share looks up at its monsters, the rest down (2026-12-18: in eval the
    # policy fired at 0.26 a tic at monsters over 10 degrees below, as at level ones, but
    # under 0.01 at ones over 10 degrees above -- 0.4 % of the aim drill's on-target tics).
    drill_high_up_share: float = 0.75
    # Groups (2026-12-18, the user's: eval is full of them, the aim drill showed one monster
    # at a time): this share of the aim drill's rollouts (by seed) keep aim_drill_group
    # (lo, hi, drawn by seed) monsters at once ahead (DRILL ON AIM ... GROUP), each
    # replaced on its own after a kill.
    aim_drill_group_share: float = 0.25
    aim_drill_group: tuple = (2, 4)
    aim_drill_high_dist: tuple = (128, 768)     # the aim drill's spawn reach (RL_AIM_NEAR..RL_DRILL_FAR)
    proj_drill_high_dist: tuple = (384, 1280)   # the proj drill's (RL_PROJ_NEAR..RL_PROJ_FAR)
    melee_drill_still: bool = True    # 2026-11-27: its monsters stand still (DRILL ON AIM ... STILL), so closing in is the player's: they chased before, so waiting paid and the policy backed off as with the guns
    # proj_drill_damage: int = 10       # the proj drill's (2026-11-23), the player's own splash too
    # proj_drill_damage: int = 100      # the proj drill's (2026-11-23): full, the monsters crowded the player at 10
    # proj_drill_damage: int = 10000    # the proj drill's: 100x, splash kills a crowd (crowd control)
    # proj_drill_damage: int = 1000     # the proj drill's: 10x, crowd control
    # proj_drill_damage: int = 100      # full (2026-11-26): at 10x splash at a wall killed, so the policy aimed at walls; PROJ_MAPS keep the crowd off
    # proj_drill_damage: int = 10       # 10 % (2026-11-26), with proj_drill_remove (a direct hit removed the monster; dropped 2026-11-28)
    proj_drill_damage: int = 100      # full (2026-11-28): the game's own damage; proj_drill_hp makes it last instead
    proj_drill_hp: int = 3            # the drill monsters' HP multiplier (2026-11-28; 10 at first that day: about 0.01 kills a rollout, the misses never paid off)
    # proj_drill_self: int = 1          # the proj drill's: the player's own splash, percent
    proj_drill_self: int = 100        # full (2026-11-28): the game's own splash damage; proj_drill_player_hp makes it survivable instead (1 % before)
    proj_drill_player_hp: int = 10    # the player's max HP multiplier in the proj drill (2026-11-28, the engine's PLAYERHP <mult>)
    # Waypoints among the aim, proj and melee drills' monsters (2026-12-05): this share of
    # each one's rollouts (by seed) also get a waypoint, so a waypoint and enemies on
    # screen meet in training and waypoint_foe applies. A lure, never meant to be
    # reached: WAYPOINT RING puts it on floor the player can walk to, drill_wp_ring
    # map units away, else as far as there is floor, at least drill_wp_floor (every
    # room is visited, so no route); it hops to another such
    # point once the player is within drill_wp_near, or once it is off the policy's
    # map (DRILL_WP_VIEW).
    # proj_waypoint_share: float = 0.33   (the proj drill's alone, earlier that day)
    proj_waypoint_share: float = 0.20
    aim_waypoint_share: float = 0.20
    melee_waypoint_share: float = 0.20   # 2026-12-06: fists and the chainsaw too
    drill_wp_ring: tuple = (448, 736)  # at most 776 keeps it on the map at any facing
    drill_wp_near: float = 192.0       # a step never covers the gap
    drill_wp_floor: float = 256.0      # a small area: the farthest floor, if this far (else no lure)
    # The policy's threat head (2026-12-16, the user's; info["threat"], model.get_threat_label):
    # a threat is a monster on screen (the engine's view_foe_dist: in sight within 40 degrees
    # of the facing) this near, or the red flash of monster damage showing.
    threat_dist: int = 1024
    # A damaging floor is a threat too (2026-12-16, the user's), by the map, not the view:
    # 1 on one, ramping down to 0 this many map units from its edge (the engine's hurt_dist).
    hurt_ramp: int = 128
    drill_item_unique: int = 50


class DiabloDoomEnv(gym.Env):
    metadata = {"render_modes": ["rgb_array"]}
    _instances = 0

    def __init__(self, config: EnvConfig | None = None, render_mode: str | None = None,
                 **overrides):
        super().__init__()
        cfg = config or EnvConfig()
        for k, v in overrides.items():
            setattr(cfg, k, v)
        self.cfg = cfg
        self.render_mode = render_mode
        if cfg.rewards.fast and cfg.rewards.fast_speed > 0 and "-rlfast" not in cfg.engine.extra_args:
            cfg.engine.extra_args = [*cfg.engine.extra_args, "-rlfast", str(cfg.rewards.fast_speed)]
        DiabloDoomEnv._instances += 1
        self.engine = Engine(cfg.engine, tag=str(DiabloDoomEnv._instances))
        # self.observation_space = spaces.Box(0, 255, (cfg.frame_stack * (2 if cfg.depth else 1) + (1 if cfg.map else 0),
        #                                              cfg.height, cfg.width), np.uint8)   (until 2026-12-11)
        self.action_space = spaces.Discrete(len(ACTIONS))
        self._pre: Preprocessor | None = None
        self._map_pre: Preprocessor | None = None
        # self._stack = FrameStack(cfg.frame_stack, cfg.height, cfg.width, cfg.frame_offsets)   (until 2026-12-11)
        self._stack = FrameStack(cfg.frame_stack, cfg.height, cfg.width, cfg.frame_offsets,
                                 cfg.frame_gray if cfg.depth else None)
        self.observation_space = spaces.Box(0, 255, (len(stack_channels(self._stack.offsets, cfg.depth, self._stack.gray))
                                                     + (1 if cfg.map else 0), cfg.height, cfg.width), np.uint8)
        self._map_start: bytes | None = None    # the warp start, saved in bootstrap_slot
        # Per-env reset request for vector envs:
        #   envs.set_attr("next_reset", [{"slot": 3, "seed": 17, "group": 0}, ...])
        self.next_reset: dict | None = None
        self._dmg_share = 0.0
        self._view_share = 0.0
        self._miss_scale = 1.0            # set_miss_scale
        self._fire_stats = [0, 0, 0, 0]
        # self._aim_stats = [0, 0, 0, 0]     # hitscan, monster in sight: [on target, fire; off, fire] (until 2026-11-24: accuracy by gun since)
        self._proj_stats = [0, 0, 0]         # projectiles: [fired, ended hitting any, monsters hit]
        self._band_stats = [0, 0]            # projectiles fired with a monster in sight: [fired, from in the gun's RANGE_BANDS] (2026-12-04)
        self._hurt_floor_tics = 0            # tics on a damaging floor (2026-12-04)
        self._hurt_edges = [0, 0]            # steps onto and off a damaging floor (RewardConfig.hurt_edge)
        self._nstep, self._proj_step = 0, {}
        self._track_paid = -1             # the last step track credited (or passed over)
        self._pellets_ok = False          # the engine reports shots by pellet (RewardConfig.aim_per_pellet)
        self._press_foe = 0               # foe_dist before the last step: a shot event's press (aim_off_proj_fired)
        self._press_vis = True            # monstervis before the last step (aim_off_proj_screen)
        self._deaths, self._gun_line = 0, None
        self._type, self._drill = None, False
        self._scene, self._scene_next, self._scene_i, self._jump = None, 0, 0, False   # the id drill
        self._scene_wp = None             # a door scene's waypoint, sent with the next action
        self._scene_act, self._scene_stats, self._rseed = [0, 0, 0], {}, 0
        self._wp_clear = False
        self._wp_on, self._wp, self._wp_tic, self._wp_stats = False, None, -10 ** 9, [0, 0]   # waypoints (reset sets them)
        self._drill_wp = False               # an aim, proj or melee drill rollout with waypoints (EnvConfig.*_waypoint_share)
        self._ambush = False                 # an aim or melee drill rollout with an ambush monster (EnvConfig.drill_ambush_share)
        self._crowd = 1                      # the aim drill's monsters at once (aim_drill_group_share)
        self._high, self._high_stats = False, [0, 0, 0]   # an elevation rollout (drill_high_share): [HIGHSPOT found, monsters spawned at the height, not]
        self._wp_random = False              # a waypoint drill rollout with random route targets (EnvConfig.drill_wp_random_share)
        self._wp_d0 = 0.0                    # the waypoint's distance when it was placed (frontier_reset_slack)
        self._wp_reset = None                # the frontier waypoint a pending reset replaces
        self._wp_resets = 0                  # frontier waypoints placed again, left behind (frontier_reset_slack)
        self._wp_count, self._wp_gap = self.cfg.waypoint_count, self.cfg.waypoint_gap
        self._wp_pending = False
        self._wp_door, self._door_wp = False, [0, 0]   # the waypoint is past a door; [set, reached]
        self._shuts = 0                   # steps whose USE shut a door (logged only; paid into mechanism)
        self._wp_front_sent, self._wp_retry = False, 0   # WAYPOINT FRONTIER sent; tics before trying again after none
        self._route_asked, self._route_retry = False, 0   # WAYPOINTS ROUTE sent this step; no new one before this tic
        self._wp_last = None              # the last waypoint reached
        self._combat_on, self._combat_stats = False, [0, 0, 0, 0.0]   # combat (reset sets them)
        self._installed: dict[int, bytes | None] = {}   # install_state slots
        self._installed_visited: dict[int, str | None] = {}  # their visited lists (VISITED hex)
        # the last turn_waste_window turns (degrees), for RewardConfig.turn_waste
        self._turn_hist = collections.deque(maxlen=self.cfg.rewards.turn_waste_window)
        self._flip_v = None   # the last fast velocity (vx, vy, rollout tic), for RewardConfig.momentum_flip
        self._item = None                 # set per rollout in reset
        self._fall_top, self._fall_peak = None, 0.0           # a fall in progress: its start z, fastest tic
        self.state: dict = {}

    # -- start states (frontier starts, SPEC.md §5.4) ----------------
    def save_state(self, slot: int) -> bytes | None:
        """Save the game as it is now (normally where the last rollout
        ended) to a manual slot (3-5) and return the savegame's bytes;
        None if no save was written (e.g. not in a level)."""
        path = self.engine.savedir / f"doomsav{slot}.dsg"
        path.unlink(missing_ok=True)
        self.engine.command(f"SAVE {slot}")
        if path.exists():
            return path.read_bytes()
        if slot in self._installed or slot == self.cfg.bootstrap_slot:
            self._write_installed(slot)   # no save: put back what the slot held
        return None

    def visited(self) -> str | None:
        """The visited sectors now, as the engine's VISITED hex bitmask
        (with save_state, the visited list of a progress save)."""
        _, events = self.engine.command("VISITED")
        for e in events:
            if e.get("event") == "visited":
                return e.get("hex")
        return None

    def install_state(self, slot: int, data: bytes | None, visited: str | None = None) -> None:
        """Put a savegame (another instance's save_state) in a slot of
        this instance, for reset(options={"slot": slot}); None removes it
        (the bootstrap slot then holds the map start again). visited (a
        visited() bitmask) is marked after every reset from the slot.
        Kept, and written again whenever the game (re)starts: the game
        starts at the first reset, and a crashed one gets a new savedir."""
        self._installed[slot] = data
        self._installed_visited[slot] = visited if data is not None else None
        if self.engine.workdir is not None:
            self._write_installed(slot)

    def swap_slots(self, a: int, b: int) -> None:
        """Swap two slots' savegames and visited lists (training: the new
        progress saved to 5 becomes the start in 4, the old start goes
        to 5). The bootstrap slot without an installed save holds the
        map start, and swaps as that."""
        def held(slot):
            data = self._installed.get(slot)
            if data is None and slot == self.cfg.bootstrap_slot:
                data = self._map_start
            return data, self._installed_visited.get(slot)
        (da, va), (db, vb) = held(a), held(b)
        self._installed[a], self._installed_visited[a] = db, vb
        self._installed[b], self._installed_visited[b] = da, va
        if self.engine.workdir is not None:
            self._write_installed(a)
            self._write_installed(b)

    def _write_installed(self, slot: int) -> None:
        path = self.engine.savedir / f"doomsav{slot}.dsg"
        data = self._installed.get(slot)
        if data is None and slot == self.cfg.bootstrap_slot:
            data = self._map_start
        if data is None:
            path.unlink(missing_ok=True)
        else:
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(path)

    # -- gym API ---------------------------------------------------
    def reset(self, *, seed: int | None = None, options: dict | None = None):
        super().reset(seed=seed)
        opts = dict(options or {})
        if self.next_reset:
            opts.update(self.next_reset)
            self.next_reset = None

        if self.engine.proc is None or self.engine.proc.poll() is not None:
            self.engine.start()
            # Save the warp start first: an installed save for the same
            # slot is written over it below, and the copy kept here
            # comes back when that save is removed.
            boot = self.engine.savedir / f"doomsav{self.cfg.bootstrap_slot}.dsg"
            boot.unlink(missing_ok=True)
            self.engine.command(f"SAVE {self.cfg.bootstrap_slot}")
            self._map_start = boot.read_bytes() if boot.exists() else None
            for slot in self._installed:
                self._write_installed(slot)
            self._pre = Preprocessor(self.engine.width, self.engine.height, self.cfg.width, self.cfg.height,
                                     depth=self.cfg.depth)
            if self.cfg.map:
                if not self.engine.map_ofs:
                    raise EngineError("EnvConfig.map: this engine has no automap plane (shm before v3): rebuild it")
                # self._map_pre = Preprocessor(self.engine.width, self.engine.height, self.cfg.width, self.cfg.height)   (before shm v4)
                # self._map_pre = Preprocessor(self.engine.map_w, self.engine.map_h, self.cfg.width, self.cfg.height)   (before the 1-pixel waypoint, 2026-12-15)
                # self._map_pre = Preprocessor(self.engine.map_w, self.engine.map_h, self.cfg.width, self.cfg.height,
                #                              mark=MAP_WP_INDEX)   (one pixel, until 2026-12-17)
                self._map_pre = Preprocessor(self.engine.map_w, self.engine.map_h, self.cfg.width, self.cfg.height,
                                             mark=MAP_WP_INDEX, mark_size=MAP_WP_SIZE)

        slot = opts.get("slot")
        if slot is None and self.cfg.start_slots:
            slot = int(self.np_random.choice(self.cfg.start_slots))
        if slot is None:
            slot = self.cfg.bootstrap_slot
        rng_seed = opts.get("seed")
        if rng_seed is None:
            rng_seed = int(self.np_random.integers(0, 256))
        # LOAD takes effect at the next tic; SEED is applied before that
        # tic's game logic, and the decision after it carries the first
        # frame rendered from the loaded state.
        self.engine.command(f"LOAD {slot}")
        d, _ = self.engine.command(f"SEED {int(rng_seed) % 256}")
        # The rollout type (TYPES, 2026-11-20); "drill" is the combat drill's
        # older name. self._drill: the combat drill.
        # self._type = opts.get("type") or ("combat" if opts.get("drill") else None)   (the combat drill removed 2026-11-24)
        self._type = opts.get("type")
        if self._type is not None and self._type not in TYPES:
            raise ValueError(f"unknown rollout type {self._type!r}")
        # self._drill = self._type in ("combat", "aim", "proj")   (before the melee drill)
        # self._drill = self._type in ("combat", "aim", "proj", "melee")   (the combat drill removed 2026-11-24)
        self._drill = self._type in ("aim", "proj", "melee")   # the monster drills (DRILL ON ...)
        if self._type is None:
            self._combat_on = (int(rng_seed) * 40503 + 7919) % 1000 / 1000.0 < self.cfg.combat
        else:
            # self._combat_on = self._type == "mixed"   (before the eval drill, 2026-12-18)
            self._combat_on = self._type in ("mixed", "eval")
        d, _ = self.engine.command("MONSTERS SHOW" if self._combat_on else "MONSTERS HIDE")
        if self.cfg.give_gun:
            # A random gun equipped (2026-11-18; the engine's GIVEGUN), the
            # same for the whole group (from its seed).
            # A drill never gets fists (RANGED, 2026-11-20): no melee there.
            self._gun_line = (f"GIVEGUN {int(rng_seed) * 7 + 3}" + (" KIT" if self.cfg.gun_kit else "")
                              # + (" RANGED" if self._drill else "") + (" HITSCAN" if self._type == "aim" else "")
                              # + (" RANGED" if self._drill and self._type != "melee" else "")
                              # + (" MELEE" if self._type == "melee" else "") + (" HITSCAN" if self._type == "aim" else "")
                              + (" RANGED" if (self._drill and self._type != "melee") or self._type == "id" else "")
                              + (" MELEE" if self._type == "melee" else "")
                              + (" HITSCAN" if self._type in ("aim", "id") else "")
                              + (" PROJ" if self._type == "proj" else ""))
            d, _ = self.engine.command(self._gun_line)
        else:
            self._gun_line = None
        self._ambush = (self._type in ("aim", "melee")
                        and (int(rng_seed) * 2654435761 % 1000) / 1000.0 < self.cfg.drill_ambush_share)
        self._wp_random = (self._type == "waypoint"
                           and (int(rng_seed) * 3735928559 % 1000) / 1000.0 < self.cfg.drill_wp_random_share)
        ambush = (" AMBUSH {} {} {} {}".format(*self.cfg.drill_ambush_first, *self.cfg.drill_ambush_wait)
                  if self._ambush else "")
        self._high = (self._type in ("aim", "proj")
                      and (int(rng_seed) * 805459861 % 1000) / 1000.0 < self.cfg.drill_high_share)
        self._high_stats = [0, 0, 0]
        self._crowd = 1
        if self._type == "aim" and (int(rng_seed) * 1103515245 % 1000) / 1000.0 < self.cfg.aim_drill_group_share:
            lo, hi = self.cfg.aim_drill_group
            self._crowd = lo + int(rng_seed) * 2246822519 % 1000 % (hi - lo + 1)
        group = f" GROUP {self._crowd}" if self._crowd > 1 else ""
        high = ""
        if self._high:
            lo, hi = self.cfg.aim_drill_high_dist if self._type == "aim" else self.cfg.proj_drill_high_dist
            up = (int(rng_seed) * 2971215073 % 1000) / 1000.0 < self.cfg.drill_high_up_share
            dz = self.cfg.drill_high_dz if up else -self.cfg.drill_high_dz   # above, or below
            d, ev = self.engine.command(f"HIGHSPOT {int(rng_seed)} {lo} {hi} {dz}")
            self._high_stats[0] = int(any(e.get("event") == "highspot" and e.get("ok") for e in ev))
            high = f" HIGH {dz}"
        if self._drill:
            # (before HP <mult>, 2026-11-28: no HP part; the proj drill's REMOVE 2026-11-26 to 2026-11-28)
            # (before AMBUSH and the aim and melee drills' PLAYERHP, 2026-12-16: neither part)
            d, _ = self.engine.command(f"DRILL ON AIM {self.cfg.aim_drill_damage} HP {self.cfg.aim_drill_hp}"
                                       f" PLAYERHP {self.cfg.aim_drill_player_hp}{group}{ambush}{high}" if self._type == "aim"
                                       # else f"DRILL ON AIM {self.cfg.melee_drill_damage}" if self._type == "melee"   (before STILL, 2026-11-27)
                                       else f"DRILL ON AIM {self.cfg.melee_drill_damage} HP {self.cfg.melee_drill_hp}"
                                            f" PLAYERHP {self.cfg.melee_drill_player_hp}"
                                            + (" STILL" if self.cfg.melee_drill_still else "") + ambush if self._type == "melee"
                                       else f"DRILL ON PROJ {self.cfg.proj_drill_damage} {self.cfg.proj_drill_self} HP {self.cfg.proj_drill_hp}"
                                            f" PLAYERHP {self.cfg.proj_drill_player_hp}{high}"
                                       if self._type == "proj"
                                       else "DRILL ON")
            d, _ = self.engine.command("ITEMS 0")
            # Every sector visited from the start (2026-11-20): a new room
            # can't pay here, so fighting is the drill's only payoff.
            vis = self.visited()
            if vis:
                for off in range(0, len(vis), 200):
                    d, _ = self.engine.command(f"VISIT {off} {'f' * len(vis[off:off + 200])}")
        elif self._type == "waypoint":
            d, _ = self.engine.command(f"ITEMS {self.cfg.drill_item_tics} {self.cfg.drill_item_unique}")
            if (int(rng_seed) * 2246822519 % 1000) / 1000.0 < self.cfg.drill_hurt_share:
                lo, hi = self.cfg.drill_hurt_dist
                d, _ = self.engine.command(f"SPOT HURT {int(rng_seed)} {lo} {hi} 20")
            if self._wp_random:
                vis = self.visited()
                if vis:
                    rng = np.random.default_rng(int(rng_seed) * 7 + 11)
                    bits = rng.random(4 * len(vis)) < self.cfg.drill_wp_random_visit
                    hx = "".join("0123456789abcdef"[int(bits[4 * i:4 * i + 4] @ (1, 2, 4, 8))] for i in range(len(vis)))
                    for off in range(0, len(hx), 200):
                        d, _ = self.engine.command(f"VISIT {off} {hx[off:off + 200]}")
        elif self._type == "id":
            # No items; every sector visited, so a teleport never pays a room.
            d, _ = self.engine.command("ITEMS 0")
            vis = self.visited()
            if vis:
                for off in range(0, len(vis), 200):
                    d, _ = self.engine.command(f"VISIT {off} {'f' * len(vis[off:off + 200])}")
        # The player's max HP (2026-12-04): raised in the waypoint drill (its
        # damaging floors), 1x otherwise; the monster drills' own PLAYERHP wins.
        d, _ = self.engine.command(f"PLAYERHP {self.cfg.drill_player_hp if self._type == 'waypoint' else 1}")
        self._scene, self._scene_next, self._scene_i, self._jump = None, 0, 0, False
        self._scene_act, self._scene_stats, self._rseed = [0, 0, 0], {}, int(rng_seed)
        self._scene_wp = None
        self._combat_stats = [0, 0, 0, 0.0]   # shots, hits, kills, damage dealt (HP)
        self._dmg_share = 0.0                  # monster HP shares removed (paid at the end)
        self._view_share = 0.0                 # the same, times the monsters in view at each hit
        # A progress save's visited list (the save doesn't store it; the
        # load reset it): VISIT in pieces that fit a command line.
        vis = self._installed_visited.get(slot)
        if vis:
            for off in range(0, len(vis), 200):
                d, _ = self.engine.command(f"VISIT {off} {vis[off:off + 200]}")

        # Optional warm-up: explore actions played after LOAD + SEED and
        # before the rollout starts (not scored, not counted against
        # max_tics). Deterministic, so a GRPO group given the same list
        # starts from the same varied state. Stops early if the player
        # leaves explore mode or dies.
        # Mechanisms used during the warm-up count as already used: the
        # reward is for setting something going within the rollout.
        self._used: set = set()
        warm_item = 0      # a practice item the warm-up spawned and left lying (it lives 10 s)
        self._item = None  # the practice item lying now: (x, y, gametic spawned)
        for wa in opts.get("warmup") or []:
            if d.get("mode") != EXPLORE or d.get("dead"):
                break
            d, wevents = self.engine.command(ACTIONS[int(wa)])
            self._new_mechanisms(wevents)
            for e in wevents:
                if e.get("event") == "item":
                    warm_item = 1
                    self._item = (e["x"], e["y"], e.get("gametic", 0))
                elif e.get("event") == "pickup" and e.get("practice"):
                    warm_item = 0
                    self._item = None

        self.state = d
        self._group = opts.get("group")
        self._slot, self._seed = slot, int(rng_seed) % 256
        self._tics = 0
        self._best_sectors = rooms(d)
        self._start_sectors = self._best_sectors
        self._goal = goal_dist(d)
        self._keys = d.get("keys", 0)     # keys held at the start (or from the warm-up) never pay
        self._items_spawned, self._items_picked = warm_item, 0   # -rlitems practice items this rollout
        # Fire presses (2026-11-21, a diagnostic): steps with a monster on
        # screen at the step's start (the engine's monstervis), fire presses on
        # them; steps without, fire presses on them.
        self._fire_stats = [0, 0, 0, 0]
        # self._aim_stats = [0, 0, 0, 0]     # hitscan, monster in sight: [on target, fire; off, fire] (until 2026-11-24: accuracy by gun since)
        self._proj_stats = [0, 0, 0]         # projectiles: [fired, ended hitting any, monsters hit]
        self._band_stats = [0, 0]            # projectiles fired with a monster in sight: [fired, from in the gun's RANGE_BANDS] (2026-12-04)
        self._hurt_floor_tics = 0            # tics on a damaging floor (2026-12-04)
        self._hurt_edges = [0, 0]            # steps onto and off a damaging floor (RewardConfig.hurt_edge)
        self._track_paid = -1
        self._press_foe = 0
        self._press_vis = True
        self._deaths = 0
        self._nstep, self._proj_step = 0, {}  # steps so far; a projectile's fired gametic -> the step that fired it
        self._prev_hp = d.get("hp", 0)
        self._threat_flash = 0               # tics of red flash left from monster damage (info["threat"])
        self._combat_steps = 0
        self._turn_hist = collections.deque(maxlen=self.cfg.rewards.turn_waste_window)
        self._flip_v = None
        self._fall_top, self._fall_peak = None, 0.0
        # Waypoints (EnvConfig.waypoints): this group's on or off, from
        # its seed; the first one goes out with the first action.
        # share = {"proj": self.cfg.proj_waypoint_share, "aim": self.cfg.aim_waypoint_share}.get(self._type, 0.0)   (before melee's, 2026-12-06)
        share = {"proj": self.cfg.proj_waypoint_share, "aim": self.cfg.aim_waypoint_share,
                 "melee": self.cfg.melee_waypoint_share}.get(self._type, 0.0)
        self._drill_wp = (int(rng_seed) * 3266489917 % 1000) / 1000.0 < share
        if self._type is None:
            # self._wp_on = self.cfg.waypoints and (self.cfg.waypoint_place == "corner" or   ("exit" too since 2026-12-19)
            self._wp_on = self.cfg.waypoints and (self.cfg.waypoint_place in ("corner", "exit") or
                                                  (int(rng_seed) * 2654435761 % 1000) / 1000.0 >= self.cfg.waypoint_off)
        else:
            # self._wp_on = self.cfg.waypoints and self._type in ("waypoint", "mixed")
            # self._wp_on = self.cfg.waypoints and self._type in ("waypoint", "door", "mixed")   (the door drill, until 2026-11-29)
            # self._wp_on = self.cfg.waypoints and self._type in ("waypoint", "mixed")   (before the proj drill's, 2026-12-05)
            # self._wp_on = self.cfg.waypoints and (self._type in ("waypoint", "mixed") or self._drill_wp)   (before the eval drill)
            self._wp_on = self.cfg.waypoints and (self._type in ("waypoint", "mixed", "eval") or self._drill_wp)
        # The waypoint drill: no limit, the next one at once.
        # endless = self._type in ("waypoint", "door")
        endless = self._type == "waypoint" or (   # "door" too until 2026-11-29
            self._type == "mixed" and self.cfg.mixed_waypoint_place == "frontier") or (
            self._type is None and self.cfg.waypoint_place in ("corner", "exit")) or self._drill_wp or self._type == "eval"   # "exit" 2026-12-19
        self._wp_count = 0 if endless else self.cfg.waypoint_count
        self._wp_gap = 0 if endless else self.cfg.waypoint_gap
        self._wp, self._wp_tic, self._wp_stats, self._wp_pending = None, -10 ** 9, [0, 0], False
        self._wp_d0, self._wp_reset, self._wp_resets = 0.0, None, 0
        self._wp_door, self._door_wp = False, [0, 0]
        self._shuts = 0
        self._wp_front_sent, self._wp_retry = False, 0
        self._route_asked, self._route_retry = False, 0
        self._wp_last = None
        self._wp_clear = False
        obs = self._with_map(self._stack.reset(self._frame()))
        return obs, self._info(0, d)

    def step(self, action):
        a = int(action)
        if not self.action_space.contains(a):
            raise ValueError(f"invalid action {action!r}")
        rc = self.cfg.rewards
        terms: dict[str, float] = {}      # the reward by term (info["terms"], for logs)

        def add(term: str, value: float) -> None:
            if value:
                terms[term] = terms.get(term, 0.0) + value
        step_i = self._nstep              # this step's index in the rollout
        self._nstep += 1
        back: list = []                   # [steps back, term, value]: one-off rewards for an earlier step
        prev = self.state
        in_combat = prev.get("mode") in COMBAT_MODES
        events: list = []

        if in_combat:
            # Combat (turn-based, -turnbased only): every action is dropped
            # until max_combat_steps truncates (CONSULT handed it off until 2026-11-30).
            d, tics, sent = prev, 0, False
        else:
            line = ACTIONS[a]
            wl = self._waypoint_due(prev)
            if wl:
                line = f"{wl};{line}"     # the same tic as the action
            if self._wp_clear:            # a dropped repeat frontier waypoint: off the screen
                line = f"WAYPOINT;{line}"
                self._wp_clear = False
            if self._scene_wp is not None:   # a door scene's waypoint (id_door_past)
                line = f"WAYPOINT {self._scene_wp[0]} {self._scene_wp[1]};{line}"
                self._wp, self._wp_tic, self._wp_door = self._scene_wp, self._tics, True
                self._wp_stats[0] += 1
                self._scene_wp = None
            sc = self._scene_due()
            if sc:
                line = f"{sc};{line}"     # the teleport first, the action on the new spot
            d, events = self.engine.command(line)
            tics = max(d.get("tics", 0), 0)
            sent = True
            spot = next((e for e in events if e.get("event") == "spot" and e.get("ok")), None) if sc else None
            if sc and spot is None:
                self._scene, self._scene_next, self._jump = None, self._tics, False   # none of that kind: another next step
            elif spot is not None and self._scene in ("door", "dooropen"):
                self._scene_wp = self._past_door(spot)
        # The id drill: this step's USE and fire presses, for its scene.
        if self._scene is not None and sent:
            self._scene_act[0] += a in USES
            self._scene_act[1] += a in FIRES
            # if self._scene == "key" and d.get("keys", 0):   (before keyswitch scenes, 2026-12-18)
            if self._scene in ("key", "keyswitch") and d.get("keys", 0):   # picked up: the scene ends (2026-12-18)
                self._scene_act[2] += 1
                self._scene_next = self._tics + tics
        jump, self._jump = self._jump, False      # a SPOT teleport this step
        # (the door drill's DOORSPOT event handling, until 2026-11-29)
        if self._wp_pending:            # WAYPOINT RANDOM: the point the engine picked, if any
            self._wp_pending = False
            reset, self._wp_reset = self._wp_reset, None
            if d.get("waypoint") is not None:
                self._wp = tuple(d["waypoint"])
                if "x" in d:
                    self._wp_d0 = float(np.hypot(self._wp[0] - d["x"], self._wp[1] - d["y"]))
                same = reset is not None and self._wp == reset   # a reset that found the same point: kept, not a new one
                self._wp_stats[0] += not same
                # (WAYPOINT DOOR's doorpoint event too, until 2026-12-03)
                self._wp_door = self._wp_front_sent and any(      # WAYPOINT FRONTIER past a door (2026-11-25)
                    e.get("event") == "frontierpoint" and e.get("door", -1) >= 0 for e in events)
                self._door_wp[0] += self._wp_door and not same
                self._wp_retry = 0
                if self._wp_front_sent and self._wp == self._wp_last and not same:
                    # The one just reached again: none, try again in a second.
                    self._wp_stats[0] -= 1
                    self._door_wp[0] -= self._wp_door
                    self._wp, self._wp_door, self._wp_retry, self._wp_clear = None, False, 35, True
            else:
                self._wp = None
                # self._wp_retry = 35 if self._wp_front_sent else 0   (before the drill lure, 2026-12-05)
                self._wp_retry = 35 if self._wp_front_sent or self._drill_wp else 0   # no point: try again in a second
        wp = self._wp                     # the waypoint this step ran toward

        self.state = d
        self._tics += tics
        foe = bool(prev.get("monstervis") or d.get("monstervis"))   # an enemy on screen (RewardConfig.waypoint_foe)
        if any(e.get("event") == "waypoint_reached" for e in events) or (wp is not None and "waypoint" not in d):
            # if any(e.get("event") == "waypoint_reached" for e in events):
            # Only one this step ran toward (2026-11-25: a dropped repeat frontier
            # waypoint's touch the same tic counted and paid with none set).
            if wp is not None and any(e.get("event") == "waypoint_reached" for e in events):
                self._wp_stats[1] += 1
                self._door_wp[1] += self._wp_door
                # add("waypoint", rc.waypoint)   (before 2026-11-24's facing scale)
                # add("waypoint", rc.waypoint * (rc.waypoint_foe if foe else self._wp_facing(prev, wp)))   (before waypoint_threat, 2026-12-16)
                # add("waypoint", rc.waypoint * (rc.waypoint_threat if self._wp_threat(prev, d, tics, events)
                #                                else self._wp_facing(prev, wp)))   (a yes/no threat, before the floor's ramp, 2026-12-16)
                t = self._wp_threat(prev, d, tics, events)
                add("waypoint", rc.waypoint * (t * rc.waypoint_threat + (1.0 - t) * self._wp_facing(prev, wp)))
                self._wp_last = wp
            self._wp, self._wp_tic, self._wp_door = None, self._tics, False
        if self._route_mode():
            # The engine's route draws the next point (or switches) on its own: each new
            # one drawn is a waypoint set, reached when the engine says so (waypoint_reached).
            cur = tuple(d["waypoint"]) if d.get("waypoint") is not None else None
            if self._route_asked:
                self._route_asked = False
                if cur is None:
                    self._route_retry = self._tics + 35     # none built (no path): try again in a second
            if cur is not None and cur != self._wp:
                self._wp, self._wp_tic, self._wp_door = cur, self._tics, False
                self._wp_stats[0] += 1
            elif cur is None and self._wp is not None:
                self._wp, self._wp_tic = None, self._tics     # the route lost or done

        # Steps in combat (capped: the world is frozen, every action dropped).
        if d.get("mode") in COMBAT_MODES:
            self._combat_steps += 1
        else:
            self._combat_steps = 0

        # Time and distance: every tic costs time * (1 + d / far_scale),
        # d the distance to the nearest exit line or frontier portal.
        # With a waypoint (EnvConfig.waypoints), the distance closed toward
        # it, facing it, pays waypoint_look_approach. A group with waypoints
        # has no clock (2026-11-20; "waypoint_time", the base rate, before):
        # 5 fixed waypoint rewards and the rollout limit are its urgency.
        sec = rooms(d, self._best_sectors)
        goal = goal_dist(d)
        if wp is not None and "x" in prev and "x" in d:   # and not a DOORSPOT teleport, until 2026-11-29
            appr = self._wp_approach(prev, d, wp)
            if foe and appr > 0:
                appr *= rc.waypoint_foe       # closing in with an enemy on screen; ground lost costs as ever
            add("waypoint_look_approach", rc.waypoint_look_approach * appr)
        elif tics > 0 and rc.time and not self._wp_on:
            known = [g for g in (self._goal, goal) if g is not None]
            dist = sum(known) / len(known) if known else 0.0
            add("time", -rc.time * tics * (1.0 + dist / rc.far_scale))
        if goal is not None or "x" in d:
            self._goal = goal

        # High velocity: the tics the engine counted at fast_speed or more
        # (a dropped action re-reads the last state line: nothing new).
        if sent:
            add("fast", rc.fast * max(int(d.get("fast_tics", 0)), 0) * self._forward_share(prev, d, wp))
        # Looking the way on (way_rel: along the path, else toward the
        # nearest unvisited portal), by the facing at the step's end (one
        # tic, under per-tic decisions). With waypoints: nothing (2026-11-20;
        # toward the waypoint before: waypoint_look_approach has the facing).
        rel = None if self.cfg.waypoints else way_rel(d)
        if sent and rc.look and rel is not None:
            add("look", rc.look * tics * max(0.0, float(np.cos(np.radians(rel)))))
        # Staring at a wall up close (RewardConfig.wall_look).
        # wd = d.get("wall_dist")
        # wd = d.get("look_dist", d.get("wall_dist"))   # through fences (2026-12-10), wall_dist on older engines
        # Through a fence only with a monster in view past it (2026-12-11: through
        # every fence, eval walked into bare ones).
        wd = d.get("wall_dist")
        rel, fd = d.get("foe_rel"), d.get("foe_dist", -1)
        if (d.get("look_dist") is not None and wd is not None and rel is not None and fd is not None
                and abs(rel) <= rc.aim_off_view and fd > wd):
            wd = d["look_dist"]
        if (sent and rc.wall_look and wd is not None and 0 <= wd < rc.wall_look_dist
                and not d.get("wall_use")):
            add("wall_look", rc.wall_look * tics)

        # Falls: charged on landing (RewardConfig.fall).
        # (a DOORSPOT teleport reset the fall, until 2026-11-29)
        # if sent and rc.fall:
        #     add("fall", self._fall_step(prev, d, tics))
        if jump:
            self._fall_top, self._fall_peak = None, 0.0     # a SPOT teleport is no fall
        elif sent and rc.fall:
            add("fall", self._fall_step(prev, d, tics))

        # Wasted rotation, from the facing (RewardConfig.turn_waste).
        if jump:
            self._turn_hist.clear()                          # a SPOT teleport's facing is no turn
        elif sent and tics > 0 and rc.turn_waste:
            add("turn_waste", self._turn_waste_step(prev, d))

        # Momentum flips: this step's velocity against the last fast one
        # (RewardConfig.momentum_flip; the W/S keys before 2026-11-24).
        # (a DOORSPOT teleport reset the flip, until 2026-11-29)
        if sent and tics > 0 and rc.momentum_flip and "x" in prev and "x" in d:
            vx, vy = (d["x"] - prev["x"]) / tics, (d["y"] - prev["y"]) / tics
            sp = float(np.hypot(vx, vy))
            if sp * tics > 64 or jump:             # a teleport, LOAD or respawn
                self._flip_v = None
            elif sp >= rc.momentum_flip_speed:
                u = self._flip_v
                # if (u is not None and self._tics - u[2] <= rc.momentum_flip_window
                #         and (vx * u[0] + vy * u[1]) / (sp * np.hypot(u[0], u[1])) < rc.momentum_flip_cos):   (before the melee exemption)
                if (u is not None and self._tics - u[2] <= rc.momentum_flip_window
                        and (vx * u[0] + vy * u[1]) / (sp * np.hypot(u[0], u[1])) < rc.momentum_flip_cos
                        # and (rc.momentum_flip_melee or d.get("weapon") not in MELEE_GUNS)):   (melee always exempt, until 2026-12-06)
                        and (rc.momentum_flip_melee or d.get("weapon") not in MELEE_GUNS or d.get("foe_dist", -1) < 0)):
                    add("momentum_flip", rc.momentum_flip)
                self._flip_v = (vx, vy, self._tics)

        # Newly visited sectors: the portal goal's count (the sector reward, removed 2026-12-14, paid them).
        if sec > self._best_sectors:
            # add("sector", rc.sector * (sec - self._best_sectors))   (before 2026-12-14)
            self._best_sectors = sec

        # Mechanisms: a USE that sets a door, lift, floor, switch...
        # going pays once per mechanism per rollout (SPEC.md §5.3), so
        # reusing the same door or switch never pays again.
        # if self._new_mechanisms(events):
        #     add("mechanism", rc.mechanism)   (until 2026-11-30: now RewardConfig.mechanism_once)
        if rc.mechanism_once:
            if self._new_mechanisms(events):
                add("mechanism", rc.mechanism)
        elif self._mechanism_used(events):
            add("mechanism", rc.mechanism)    # every use, doors too, never one that shut a door
        # A USE that shut a door (RewardConfig.mechanism_shut, 2026-11-29).
        # if rc.mechanism_shut and any(e.get("event") == "use" and e.get("shut") for e in events):
        #     add("mechanism", rc.mechanism_shut)
        if any(e.get("event") == "use" and e.get("shut") for e in events):
            self._shuts += 1              # counted for the log (2026-12-01), still paid into mechanism
            if rc.mechanism_shut:
                add("mechanism", rc.mechanism_shut)
        # Opening a shut door (RewardConfig.door): once a step, however many sectors.
        # if rc.door and any(e.get("event") == "use" and e.get("closed") for e in events):
        #     add("door", rc.door)   (the door reward, removed 2026-11-29)
        # A USE that hits nothing (RewardConfig.use_miss).
        # if (a in USES and sent and rc.use_miss and not prev.get("wall_use")
        #         and not any(e.get("event") == "use" for e in events)):   (walls charged too until 2026-12-04)
        wd = prev.get("wall_dist")
        if (a in USES and sent and rc.use_miss and not prev.get("wall_use")
                and not (wd is not None and 0 <= wd <= rc.use_reach)
                and not any(e.get("event") == "use" for e in events)):
            add("use_miss", rc.use_miss)

        # Keys: each colour pays once per rollout, when first held.
        new_keys = self._new_keys(d)
        add("key", rc.key * new_keys)

        # Backing off while reloading (RewardConfig.reload_back): the player's own
        # move away from each monster within reload_safe (the engine's near_foes at
        # the step's start), in place of range.
        backing = rc.reload_back and prev.get("weapon") in rc.reload_guns and (
            prev.get("reload") or (prev.get("wbusy") and prev.get("weapon") in rc.reload_busy_guns))
        foes = prev.get("near_foes") if backing else None
        if foes and "x" in prev and "x" in d and not jump:
            mx, my = d["x"] - prev["x"], d["y"] - prev["y"]
            away = 0.0
            if np.hypot(mx, my) <= 64:                  # a teleport is not backing off
                near = sorted((np.hypot(fx - prev["x"], fy - prev["y"]), fx, fy) for fx, fy in foes)
                for dist, fx, fy in near[:rc.reload_max_foes]:
                    if 0 < dist <= rc.reload_safe:
                        away -= (mx * (fx - prev["x"]) + my * (fy - prev["y"])) / dist
            add("reload_back", rc.reload_back * float(away))

        # Range (RewardConfig.range): distance moved toward the ready
        # weapon's band from the nearest monster in sight.
        # if rc.range and prev.get("foe_dist", -1) >= 0 and d.get("foe_dist", -1) >= 0:   (before reload_back, 2026-12-14)
        elif (rc.range or rc.range_out) and prev.get("foe_dist", -1) >= 0 and d.get("foe_dist", -1) >= 0:
            lo, hi = RANGE_BANDS.get(d.get("weapon"), (0, 10 ** 9))
            off = lambda x: max(0, lo - x) + max(0, x - hi)
            if abs(d["foe_dist"] - prev["foe_dist"]) <= 64 and not jump:   # a jump: another monster
                # add("range", rc.range * float(off(prev["foe_dist"]) - off(d["foe_dist"])))   (one rate for every weapon before 2026-11-27)
                k = rc.range_melee if d.get("weapon") in MELEE_GUNS else rc.range
                # gain = float(off(prev["foe_dist"]) - off(d["foe_dist"]))   (the distance's change, before range_own, 2026-12-14)
                if rc.range_own and "foe_rel" in prev and "x" in prev and "x" in d:
                    a = np.radians(prev.get("angle", 0) + prev["foe_rel"])   # toward the monster
                    toward = (d["x"] - prev["x"]) * np.cos(a) + (d["y"] - prev["y"]) * np.sin(a)
                    gain = float(off(prev["foe_dist"]) - off(prev["foe_dist"] - toward))
                else:
                    gain = float(off(prev["foe_dist"]) - off(d["foe_dist"]))
                if gain > 0 and abs(d.get("foe_rel", 0)) > rc.range_view:   # no foe_rel (an engine before it): as before
                    gain = 0.0                     # closing in while facing away pays nothing
                add("range", k * gain)
            if (rc.range_out and prev.get("foe_awake") and prev["foe_dist"] <= rc.range_out_reach
                    and off(prev["foe_dist"]) > 0):
                add("range_out", rc.range_out * d.get("tics", 1))

        # Facing (RewardConfig.face): the angle to the nearest monster in sight the
        # player's own turn closed (its move ignored; the monster's own move too).
        if (rc.face and not jump and prev.get("foe_rel") is not None and "angle" in prev and "angle" in d
                and prev.get("foe_awake") and 0 <= prev.get("foe_dist", -1) <= rc.face_reach
                and 0 <= d.get("foe_dist", -1) and abs(d["foe_dist"] - prev["foe_dist"]) <= 64):
            wrap = lambda x: (x + 180.0) % 360.0 - 180.0
            turned = wrap(d["angle"] - prev["angle"])          # positive: to the left, as foe_rel
            add("face", rc.face * (abs(wrap(prev["foe_rel"])) - abs(wrap(prev["foe_rel"] - turned))))

        # Practice item approach (RewardConfig.item_approach): distance
        # closed toward the item lying since the step began.
        if rc.item_approach and self._item is not None and "x" in prev and "x" in d:
            ix, iy, _ = self._item
            closed = (np.hypot(prev["x"] - ix, prev["y"] - iy)
                      - np.hypot(d["x"] - ix, d["y"] - iy))
            if abs(closed) <= 64:         # a jump (teleport) is not walking
                add("item", rc.item_approach * float(closed))

        # Pickups: loot and armor per item, health per HP healed.
        for e in events:
            if e.get("event") == "item":
                self._items_spawned += 1
                self._item = (e["x"], e["y"], e.get("gametic", d.get("gametic", 0)))
            if e.get("event") == "pickup" and e.get("practice"):
                self._items_picked += 1
                self._item = None
            if e.get("event") == "damage" and e.get("max"):
                share = min(int(e.get("amount", 0)), int(e["max"])) / int(e["max"])
                self._dmg_share += share
                self._view_share += share * int(e.get("inview", 0))
                # Paid on the hit's step (RewardConfig.damage, 2026-11-20).
                add("damage", rc.damage * share)
                add("view", rc.view * share * int(e.get("inview", 0)))
                if e.get("kill"):
                    add("kill", rc.kill)
                self._combat_stats[3] += int(e.get("amount", 0))
                if e.get("kill"):
                    self._combat_stats[2] += 1
            if e.get("event") == "shot":
                self._combat_stats[0] += 1
                # A projectile's hit counts once, at its proj_end (2026-12-17): one exploding on its
                # first tic (point-blank) also set the shot's hit, counted twice, and the console's
                # hitscan hit (hits less projectile hits) went over 1.
                # self._combat_stats[1] += bool(e.get("hit"))
                self._combat_stats[1] += bool(e.get("hit")) and not e.get("proj")
                if "pellets" in e:
                    self._pellets_ok = True
                if (rc.aim_per_pellet and rc.aim and int(e.get("pellets", 0)) > 0
                        and prev.get("weapon") in AIMED):
                    self._shot_aim(e, prev, step_i, add, back)
                # if (e.get("proj") and rc.aim and rc.aim_off_proj_fired and self._press_foe < 0
                #         and not ("aim_on" in prev and prev.get("weapon") in AIMED)):   (before aim_off_proj_screen, 2026-12-14)
                blind = not self._press_vis if rc.aim_off_proj_screen else self._press_foe < 0
                if (e.get("proj") and rc.aim and rc.aim_off_proj_fired and blind
                        and not ("aim_on" in prev and prev.get("weapon") in AIMED)):
                    if step_i >= 1:
                        back.append([1, "aim", rc.aim_off * self._miss_scale])   # the press's step
                    else:
                        add("aim", rc.aim_off * self._miss_scale)
                if e.get("proj"):         # pulled by the step before (the press acts a tic late)
                    self._proj_stats[0] += 1
                    if self._press_foe >= 0:      # a monster in sight at the press: its range (automix health)
                        lo, hi = RANGE_BANDS.get(prev.get("weapon"), (0, 10 ** 9))
                        self._band_stats[0] += 1
                        self._band_stats[1] += lo <= self._press_foe <= hi
                    self._proj_step[int(e.get("gametic", -1))] = max(step_i - 1, 0)
            if e.get("event") == "proj_end":
                # RewardConfig.proj_hit / proj_miss: once the projectile is gone,
                # credited back to the step that pulled the trigger
                # (info["reward_back"], 2026-11-22); one with no known shot (an
                # engine without fired) on this step.
                n = int(e.get("hits", 0))
                self._combat_stats[1] += n > 0
                self._proj_stats[1] += n > 0
                self._proj_stats[2] += n
                # v = rc.proj_self if e.get("self") else rc.proj_hit * n if n else rc.proj_miss   (before the miss ramp, 2026-11-30)
                # v = rc.proj_self if e.get("self") else rc.proj_hit * n if n else rc.proj_miss * self._miss_scale   (before proj_miss_span, 2026-12-14)
                share = 1.0
                near = e.get("near")
                if rc.proj_miss_span > 0 and near is not None and near >= 0:
                    share = min(1.0, max(rc.proj_miss_near, near / rc.proj_miss_span))
                v = rc.proj_self if e.get("self") else rc.proj_hit * n if n else rc.proj_miss * self._miss_scale * share
                # v = rc.proj_hit * n if n else rc.proj_miss   (before 2026-11-23)
                j = self._proj_step.pop(e.get("fired"), None)
                if j is None:
                    add("proj", v)
                elif v:
                    back.append([step_i - j, "proj", v])
            if e.get("event") == "pickup":
                if e.get("kind") in ("loot", "armor"):
                    add("loot", rc.loot)
                elif e.get("kind") == "health":
                    add("health", rc.health * max(int(e.get("hp", 0)), 0))

        if self._item is not None and d.get("gametic", 0) - self._item[2] >= ITEM_LIFE_TICS:
            self._item = None             # the engine removed it

        # Hits: the tics the engine hurt the player on (a blast's pellets
        # once), even for no HP. The HP mark is kept for the state.
        hurt = [e for e in events if e.get("event") == "hurt"]
        self._threat_flash = threat_flash(getattr(self, "_threat_flash", 0), tics, hurt)
        scan = len({e.get("gametic") for e in hurt if e.get("kind") == "hitscan"})
        hits = len({e.get("gametic") for e in hurt if e.get("kind") != "hitscan"})
        if scan:
            add("hit_unavoidable", rc.hit_unavoidable * scan)
        if hits:
            add("hit_avoidable", rc.hit_avoidable * hits)
        floor_tics = sum(1 for e in events if e.get("event") == "hurt_floor")
        if floor_tics:
            add("hurt_floor", rc.hurt_floor * floor_tics)
            self._hurt_floor_tics += floor_tics
        on = bool(d.get("hurt_floor"))
        if rc.hurt_edge and on != bool(prev.get("hurt_floor")) and not jump and d.get("hp", 1) > 0 \
                and not any(e.get("event") == "exit" for e in events) \
                and not ("x" in prev and "x" in d and np.hypot(d["x"] - prev["x"], d["y"] - prev["y"]) > 64):
            add("hurt_floor", -rc.hurt_edge if on else rc.hurt_edge)
            self._hurt_edges[0 if on else 1] += 1
        hp = max(d.get("hp", self._prev_hp), 0)
        self._prev_hp = hp

        terminated = truncated = False
        portal = got_key = False
        exited = any(e.get("event") == "exit" for e in events)
        end = None
        if exited:
            # add("exit", rc.exit)   (before 2026-12-14)
            terminated, end = True, "exit"
        elif d.get("dead") and self._type in DRILLS:
            # A drill plays on (2026-11-22): RESPAWN at the map start at once
            # (the engine's corpse respawn: no level reload, so the drill and
            # its monster stay), the same gun again (respawning empties the
            # slots). It ended the rollout before.
            add("death", rc.death)
            self._deaths += 1
            d, _ = self.engine.command("RESPAWN")
            if self._gun_line:
                d, _ = self.engine.command(self._gun_line)
            self.state = d
            self._prev_hp = max(d.get("hp", 0), 0)
        elif d.get("dead"):
            add("death", rc.death)
            terminated, end = True, "death"
        elif self.cfg.key_goal and new_keys and self._type not in DRILLS:
            terminated = got_key = True
            end = "key"
        elif (self.cfg.portal_goal > 0 and self._type not in DRILLS
              and self._best_sectors - self._start_sectors >= self.cfg.portal_goal):
            terminated = portal = True
            end = "portal"
        if not terminated:
            if self._tics >= self.cfg.max_tics:
                truncated, end = True, "time"
            elif self._combat_steps >= self.cfg.max_combat_steps:
                truncated, end = True, "combat"
        age = prev.get("attack_age", -1)
        seen = bool(prev.get("monstervis"))
        self._fire_stats[0 if seen else 2] += 1
        self._fire_stats[1 if seen else 3] += a in FIRES
        # Aim (RewardConfig.aim): a fire press, by the crosshair in the state
        # it acted on -- with or without a monster in line of sight since
        # 2026-11-24 (only with one before: firing at nothing was free, and
        # the waypoint drill's fire presses climbed 8% to 21%). The aim_stats
        # metric (2026-11-22, the steps with a monster in sight and their presses,
        # on and off target) was replaced by accuracy by gun on 2026-11-24.
        # if prev.get("foe_dist", -1) >= 0 and "aim_on" in prev and prev.get("weapon") in HITSCAN:
        # if "aim_on" in prev and prev.get("weapon") in HITSCAN:   (fists free, before 2026-11-24)
        pellet = rc.aim_per_pellet and self._pellets_ok   # by pellet (_shot_aim), not by press
        if "aim_on" in prev and prev.get("weapon") in AIMED:
            if not pellet:
                on = bool(prev["aim_on"])
                # if a in FIRES and rc.aim:
                #     add("aim", rc.aim if on else rc.aim_off)    # -rc.aim before   (before 2026-11-27)
                if a in FIRES and rc.aim:
                    if on:
                        add("aim", rc.aim)
                    elif not (rc.melee_ray_neutral and prev.get("weapon") in MELEE_GUNS and prev.get("aim_ray")):
                        # add("aim", rc.aim_off)   (flat, before 2026-11-28)
                        add("aim", rc.aim_off * self._miss_scale * self._aim_off_share(prev))
                # Track (RewardConfig.track): the steps that held this target.
                if a in FIRES and on and rc.track:
                    n = min(int(prev.get("aim_streak", 0)), step_i - 1 - self._track_paid)
                    if rc.track_tics > 0:
                        n = min(n, rc.track_tics)
                    back.extend([k, "track", rc.track] for k in range(1, n + 1))
        # A projectile gun (2026-11-24): a press with no monster in line of
        # sight costs aim_off -- the BFG and plasma fired at nothing for free
        # between projectiles, and the habit carried over to the guns that
        # paid. A projectile it spawns pays proj_miss as well.
        # elif a in FIRES and rc.aim and prev.get("foe_dist", 0) < 0:   (every press, before 2026-11-29)
        elif a in FIRES and rc.aim and not rc.aim_off_proj_fired and prev.get("foe_dist", 0) < 0:
            add("aim", rc.aim_off * self._miss_scale)
        self._press_foe = prev.get("foe_dist", 0)
        self._press_vis = bool(prev.get("monstervis"))
        if a in FIRES and not pellet:
            self._track_paid = step_i - 1     # steps up to the press's are spent
        # Turning (RewardConfig.turn), on its step; in combat, turning is free.
        if a in TURNS and not 0 <= age <= rc.turn_combat_tics:
            add("turn", rc.turn * tics)
        if a in ORBITS and rc.orbit:
            add("orbit", rc.orbit * tics)
        # Waypoints not reached, paid when a goal ends the rollout early.
        if end in ("exit", "key", "portal") and self._wp_on and self._wp_count > 0:
            add("waypoint", rc.waypoint * max(self._wp_count - self._wp_stats[1], 0))
        reward = sum(terms.values())

        obs = self._with_map(self._stack.push(self._frame()) if sent else self._stack.get())
        info = self._info(tics, d)
        info["exit"] = exited
        info["portal"] = portal
        info["key"] = got_key             # the key goal reached (EnvConfig.key_goal)
        info["items"] = [getattr(self, "_items_spawned", 0), getattr(self, "_items_picked", 0)]
        info["fire_stats"] = list(self._fire_stats)
        # info["aim_stats"] = list(self._aim_stats)   (until 2026-11-24)
        info["gun"] = d.get("weapon")      # the ready weapon (weapontype_t): a rollout's one gun, GIVEGUN's
        info["proj_stats"] = list(self._proj_stats)
        info["band_stats"] = list(self._band_stats)
        info["hurt_floor_tics"] = self._hurt_floor_tics
        info["hurt_edges"] = list(self._hurt_edges)
        info["drill_wp"] = self._drill_wp
        info["ambush"] = self._ambush
        if self._high and d.get("drill_high") is not None:
            self._high_stats[1:] = [int(v) for v in d["drill_high"]]   # the engine's counts: monsters spawned high, not
        info["high"] = list(self._high_stats) if self._high else None
        info["crowd"] = self._crowd if self._crowd > 1 else None
        info["wp_random"] = self._wp_random
        info["wp_resets"] = self._wp_resets
        # on (a drill counts: it fights), shots, hits, kills, damage
        info["combat"] = [int(self._combat_on or self._drill)] + list(self._combat_stats)
        info["type"] = self._type
        info["drill"] = self._drill
        info["waypoints"] = list(self._wp_stats)   # [set, reached]
        info["door_waypoints"] = list(self._door_wp)   # of them past a door (WAYPOINT DOOR): [set, reached]
        info["shuts"] = self._shuts       # steps whose USE shut a door (mechanism_shut's count)
        info["scenes"] = self._scene_summary()    # the id drill: kind -> [scenes, with a USE, with a fire press]
        info["terms"] = terms             # the reward by term
        info["reward_now"] = sum(v for t, v in terms.items() if t in rc.immediate)
        info["reward_back"] = back        # [steps back, term, value]: one-off, for an earlier step (rollout.py)
        info["deaths"] = self._deaths     # deaths a drill respawned from (2026-11-22)
        info["end"] = end                 # why the rollout ended: exit, death, key, portal, time, combat
        info["max_tics"] = self.cfg.max_tics
        return obs, float(reward), terminated, truncated, info

    def set_map(self, iwad: str | None, warp: str) -> bool:
        """Move this instance to another map (and IWAD; None keeps the
        current one): the game is closed now and starts on the new map at
        the next reset, which saves that map's start again. Installed saves
        (the old map's progress) are dropped. Returns whether it moved."""
        if warp == self.cfg.engine.warp and (iwad is None or iwad == self.cfg.engine.iwad):
            return False
        self.engine.close()
        self.cfg.engine.warp = warp
        if iwad:
            self.cfg.engine.iwad = iwad
        if self.cfg.engine.capture_dir:   # replays follow the map (2026-11-20)
            self.cfg.engine.capture_dir = str(Path(self.cfg.engine.capture_dir).parent
                                              / replay_dir_name(self.cfg.engine.iwad, warp))
        self._installed.clear()
        self._installed_visited.clear()
        self._map_start = None
        return True

    def set_miss_scale(self, k: float) -> None:
        """Scale aim_off (every use) and proj_miss by k from the next step
        (2026-11-30): train.py's --miss-ramp grows it to 1 over a fresh run's
        first updates, so a policy that can't aim yet isn't taught never to
        fire (fire fell from 4% to 0 in 10 updates)."""
        self._miss_scale = float(k)

    def set_max_tics(self, n: int) -> None:
        """Change the rollout limit in game tics; it takes effect from the
        next rollout (training's per-map tic budget, model.TicBudget)."""
        self.cfg.max_tics = int(n)

    def render(self):
        if self.render_mode == "rgb_array":
            return self.engine.frame_rgb()
        return None

    def close(self):
        self.engine.close()

    # -- internals -------------------------------------------------
    def _new_keys(self, state: dict) -> int:
        """Record the key colours in this state's "keys" mask (1 blue,
        2 yellow, 4 red) and return how many were not held before."""
        held = state.get("keys", self._keys)
        new = held & ~self._keys
        self._keys |= held
        return bin(new).count("1")

    def _turn_waste_step(self, prev: dict, d: dict) -> float:
        """This step's wasted rotation (RewardConfig.turn_waste): its turn,
        against the net turn of the window before it."""
        rc = self.cfg.rewards
        a0, a1 = prev.get("angle"), d.get("angle")
        if a0 is None or a1 is None or None in (prev.get("x"), d.get("x")) \
                or np.hypot(d["x"] - prev["x"], d["y"] - prev["y"]) > 64:
            self._turn_hist.clear()                          # no level, or a teleport
            return 0.0
        turn = (a1 - a0 + 180) % 360 - 180                   # degrees, + left
        net = sum(self._turn_hist)
        wasted = 2 * min(abs(turn), abs(net)) if turn * net < 0 else 0
        self._turn_hist.append(turn)
        return rc.turn_waste * wasted / 45.0

    def _forward_share(self, prev: dict, d: dict, wp: tuple | None = None) -> float:
        """max(0, cos) of the angle between the step's movement and the
        way on at the step's start (RewardConfig.fast_path; else, or with
        no way known, the facing) (RewardConfig.fast_forward); 1 when
        it's off or unknown. With waypoints (EnvConfig.waypoints): toward
        the waypoint wp, else the facing (never fast_path)."""
        if not self.cfg.rewards.fast_forward:
            return 1.0
        if None in (prev.get("x"), prev.get("y"), d.get("x"), d.get("y"), prev.get("angle"), d.get("angle")):
            return 1.0
        dx, dy = d["x"] - prev["x"], d["y"] - prev["y"]
        n = np.hypot(dx, dy)
        if n == 0:
            return 1.0                    # no displacement: fast_tics is 0 anyway
        a0, a1 = np.radians(prev["angle"]), np.radians(d["angle"])
        fx, fy = np.cos(a0) + np.cos(a1), np.sin(a0) + np.sin(a1)   # mean facing
        rel = way_rel(prev) if self.cfg.rewards.fast_path and not self.cfg.waypoints else None
        if wp is not None:
            rel = float(np.degrees(np.arctan2(wp[1] - prev["y"], wp[0] - prev["x"]))) - prev["angle"]
        if rel is not None:                                           # the way on (degrees, left +)
            w = np.radians(prev["angle"] + rel)
            fx, fy = np.cos(w), np.sin(w)
        f = np.hypot(fx, fy)
        if f == 0:
            return 1.0
        return max(0.0, float((dx * fx + dy * fy) / (n * f)))

    def _scene_close(self) -> None:
        """The id drill: the scene ending into its kind's stats."""
        if self._scene is not None:
            # st = self._scene_stats.setdefault(self._scene, [0, 0, 0])   (before key scenes, 2026-12-18)
            st = self._scene_stats.setdefault(self._scene, [0, 0, 0, 0])
            st[0] += 1
            st[1] += self._scene_act[0] > 0
            st[2] += self._scene_act[1] > 0
            st[3] += self._scene_act[2] > 0
        self._scene, self._scene_act = None, [0, 0, 0]

    def _scene_summary(self) -> dict:
        """The scenes so far, the current one counted: kind -> [scenes, with a
        USE, with a fire press, with the key picked up (key scenes, 2026-12-18)]."""
        out = {k: list(v) for k, v in self._scene_stats.items()}
        if self._scene is not None:
            st = out.setdefault(self._scene, [0, 0, 0, 0])
            st[0] += 1
            st[1] += self._scene_act[0] > 0
            st[2] += self._scene_act[1] > 0
            st[3] += self._scene_act[2] > 0
        return out

    def _scene_due(self) -> str | None:
        """The id drill's next scene, when due: the SPOT teleport (the
        drill monster of the last one removed first, DRILL OFF), with the aim
        drill's monster for id_monster of the decoration scenes. The kind
        and seed from the rollout's seed and the scene's index, so a group's
        rollouts get the same scenes."""
        cfg = self.cfg
        if self._type != "id" or self._tics < self._scene_next:
            return None
        self._scene_close()
        rng = np.random.default_rng([self._rseed, self._scene_i])
        self._scene_i += 1
        mix = [(k, float(w)) for k, _, w in (p.partition("=") for p in cfg.id_mix.split(",") if p.strip())]
        kinds, weights = [k.strip() for k, _ in mix], np.array([w for _, w in mix])
        kind = kinds[int(rng.choice(len(kinds), p=weights / weights.sum()))]
        # lo, hi = cfg.id_decor_dist if kind == "decor" else cfg.id_line_dist   (before key scenes, 2026-12-18)
        # lo, hi = cfg.id_decor_dist if kind == "decor" else cfg.id_key_dist if kind == "key" else cfg.id_line_dist   (before corpse scenes)
        lo, hi = (cfg.id_decor_dist if kind == "decor" else cfg.id_key_dist if kind == "key"
                  else cfg.id_corpse_dist if kind == "corpse" else cfg.id_line_dist)
        # if kind == "key":   (before keyswitch scenes, 2026-12-18)
        if kind in ("key", "keyswitch"):
            self._keys = 0                # SPOT KEY / KEYSWITCH take the player's keys: a pickup pays key again
        cmd = f"DRILL OFF;SPOT {kind.upper()} {int(rng.integers(0, 2 ** 31))} {lo} {hi} {cfg.id_jitter}"
        monster = kind == "decor" and rng.random() < cfg.id_monster
        if monster:
            cmd += f";DRILL ON AIM {cfg.aim_drill_damage} HP {cfg.aim_drill_hp}"
        if self._wp is not None or self._scene_wp is not None:   # the last door scene's waypoint goes
            cmd = "WAYPOINT;" + cmd
            self._wp, self._wp_tic, self._wp_door, self._scene_wp = None, self._tics, False, None
        # self._scene = "monster" if monster else "meshmonster" if mesh_monster else kind   (mesh scenes, 2026-12-09)
        self._scene = "monster" if monster else kind
        # self._scene_next = self._tics + cfg.id_scene_tics   (one length for every kind, before 2026-11-30)
        # self._scene_next = self._tics + (cfg.id_door_tics if kind in ("door", "dooropen") else cfg.id_scene_tics)   (before key scenes)
        self._scene_next = self._tics + (cfg.id_door_tics if kind in ("door", "dooropen")
                                         else cfg.id_key_tics if kind == "key"
                                         else cfg.id_keyswitch_tics if kind == "keyswitch" else cfg.id_scene_tics)
        self._jump = True
        return cmd

    def _past_door(self, spot: dict) -> tuple[int, int] | None:
        """A door scene's waypoint: id_door_past units past the door's line (the
        spot event's tx, ty), straight on from where the player stands."""
        dx, dy = spot["tx"] - spot["x"], spot["ty"] - spot["y"]
        n = float(np.hypot(dx, dy))
        if n < 1:
            return None
        k = self.cfg.id_door_past / n
        return int(round(spot["tx"] + dx * k)), int(round(spot["ty"] + dy * k))

    def _waypoint_due(self, d: dict) -> str | None:
        """The WAYPOINT command to send with this step's action, or None
        (EnvConfig.waypoints): a random point of the current sector
        (waypoint_place "sector"), or at path_ahead plus noise, when none is set
        and waypoint_gap tics have passed since the last was reached, or
        when the one set is waypoint_every tics old; never within
        waypoint_min of the player."""
        cfg = self.cfg
        ahead = d.get("path_ahead")
        if not self._wp_on or d.get("mode") != EXPLORE or (
                self._wp_count > 0 and self._wp is None and self._wp_stats[0] >= self._wp_count):
            return None
        age = self._tics - self._wp_tic
        if self._drill_wp:
            return self._drill_wp_due(d, age)
        # (the door drill's DOORSPOT, the next door when the waypoint behind the last was
        # reached or after door_every tics, 2026-11-24 to 2026-11-29)
        if self._route_mode():
            # A new route when none is active (the engine runs it; RL_RouteTick).
            if self._wp is not None or d.get("route") is not None or self._tics < self._route_retry:
                return None
            self._wp_tic, self._route_asked = self._tics, True
            # return f"WAYPOINTS ROUTE {int(cfg.waypoint_corner_max)}"   (before 2026-12-19)
            exit_ = " EXIT" if ((self._type == "eval" and cfg.eval_route == "exit")
                                or (self._type is None and cfg.waypoint_place == "exit")) else ""
            return f"WAYPOINTS ROUTE{exit_} {int(cfg.waypoint_corner_max)}"
        if (self._wp is not None and self._type == "mixed" and cfg.mixed_waypoint_place == "frontier"
                and age >= 35 and self._frontier_strayed(d)):
            self._wp_reset, self._wp_resets = self._wp, self._wp_resets + 1
            self._wp_tic, self._wp_pending, self._wp_front_sent = self._tics, True, True
            return "WAYPOINT FRONTIER"
        if self._wp is not None and cfg.waypoint_every <= 0:
            return None
        if age < (self._wp_gap if self._wp is None else cfg.waypoint_every):
            return None
        drill = self._type == "waypoint"
        # place = cfg.drill_waypoint_place if drill else cfg.waypoint_place   (before mixed's own, 2026-11-25)
        place = (cfg.drill_waypoint_place if drill else cfg.mixed_waypoint_place if self._type == "mixed"
                 else cfg.waypoint_place)
        near = cfg.drill_waypoint_min if drill else cfg.waypoint_min
        self._wp_front_sent = False
        if place == "frontier":
            if self._wp is None and age < self._wp_retry:
                return None
            self._wp_tic, self._wp_pending, self._wp_front_sent = self._tics, True, True
            return "WAYPOINT FRONTIER"
        # (place "view": WAYPOINT VIEW / WAYPOINT DOOR, a point in view, 2026-11-24 to 12-03)
        # if cfg.waypoint_place == "sector":   (before the drill's own placement, 2026-11-24)
        if place == "sector" or (drill and ahead is None):
            # The engine picks the point; the step reads it back.
            self._wp_tic, self._wp_pending = self._tics, True
            return f"WAYPOINT RANDOM {int(self.np_random.integers(0, 2 ** 31))} {int(cfg.waypoint_min)}"
        if ahead is None:
            return None
        # if "x" in d and np.hypot(ahead[0] - d["x"], ahead[1] - d["y"]) < cfg.waypoint_min:
        if "x" in d and np.hypot(ahead[0] - d["x"], ahead[1] - d["y"]) < near:
            return None
        x, y = (int(round(v + self.np_random.normal(0.0, cfg.waypoint_noise))) for v in ahead[:2])
        self._wp, self._wp_tic = (x, y), self._tics
        self._wp_stats[0] += 1
        return f"WAYPOINT {x} {y}"

    @staticmethod
    def _off_map(d: dict, pt) -> bool:
        """pt is off the policy's map (DRILL_WP_VIEW), the player at d; False when
        d has no position or facing."""
        if "x" not in d or d.get("angle") is None:
            return False
        dx, dy = pt[0] - d["x"], pt[1] - d["y"]
        r = float(np.hypot(dx, dy))
        rel = np.arctan2(dy, dx) - np.radians(d["angle"])
        return abs(r * np.sin(rel)) > DRILL_WP_VIEW[0] or abs(r * np.cos(rel)) > DRILL_WP_VIEW[1]

    def _frontier_strayed(self, d: dict) -> bool:
        """The frontier waypoint is left behind (EnvConfig.frontier_reset_slack): off
        the policy's map, or that much farther than when it was placed."""
        if "x" not in d:
            return False
        r = float(np.hypot(self._wp[0] - d["x"], self._wp[1] - d["y"]))
        return r > self._wp_d0 + self.cfg.frontier_reset_slack or self._off_map(d, self._wp)

    def _drill_wp_due(self, d: dict, age: int) -> str | None:
        """The aim, proj and melee drills' lure (EnvConfig.drill_wp_ring): a WAYPOINT RING
        when there is none (again a second after one found no point: that clears the
        lure, so it is never left to be walked to), or when the player is within
        drill_wp_near of it or it is off the policy's map."""
        if self._wp is None:
            if age < self._wp_retry:
                return None
        elif "x" in d and d.get("angle") is not None:
            r = float(np.hypot(self._wp[0] - d["x"], self._wp[1] - d["y"]))
            if r >= self.cfg.drill_wp_near and not self._off_map(d, self._wp):
                return None
            if age < self._wp_retry:
                return None
        else:
            return None
        lo, hi = self.cfg.drill_wp_ring
        self._wp_tic, self._wp_pending, self._wp_front_sent = self._tics, True, False
        return (f"WAYPOINT RING {int(self.np_random.integers(0, 2 ** 31))} {int(lo)} {int(hi)}"
                f" {int(self.cfg.drill_wp_floor)}")

    def _route_mode(self) -> bool:
        """This rollout's waypoints are an engine route (WAYPOINTS ROUTE, 2026-11-29):
        untyped with waypoint_place "corner" (eval's), the eval drill (2026-12-18), or the waypoint drill with
        drill_waypoint_place "route"."""
        # (before the eval drill, 2026-12-18: untyped or the waypoint drill only)
        # return ((self._type is None and self.cfg.waypoint_place == "corner") or self._type == "eval"   ("exit" too since 2026-12-19)
        return ((self._type is None and self.cfg.waypoint_place in ("corner", "exit")) or self._type == "eval"
                or (self._type == "waypoint" and self.cfg.drill_waypoint_place == "route"))

    @staticmethod
    def _wp_approach(prev: dict, d: dict, pt) -> float:
        """Map units closed toward pt over the step, times cos a, a the angle from
        the facing at the step's start to it (signed, 2026-11-24: backing in
        costs); ground lost counts in full whatever the facing; a jump of more
        than 64 (a teleport) is 0. waypoint_look_approach."""
        closed = np.hypot(prev["x"] - pt[0], prev["y"] - pt[1]) - np.hypot(d["x"] - pt[0], d["y"] - pt[1])
        if abs(closed) > 64:              # a jump (teleport) is not walking
            return 0.0
        facing = 1.0
        if prev.get("angle") is not None:
            ang = np.degrees(np.arctan2(pt[1] - prev["y"], pt[0] - prev["x"])) - prev["angle"]
            # facing = max(0.0, float(np.cos(np.radians(ang))))   (before 2026-11-24's signed approach)
            facing = float(np.cos(np.radians(ang)))
        return float(closed) * (facing if closed > 0 else 1.0)

    def _wp_threat(self, prev: dict, d: dict, tics: int, events: list[dict]) -> float:
        """The threat at a waypoint's reach, 0..1 (RewardConfig.waypoint_threat): the threat
        head's (_threat) at the step's start or end -- 1 with a monster in view within
        threat_dist or the red flash of monster damage showing, this step's hits counted;
        else a damaging floor's ramp (floor_threat)."""
        def view(s):
            vd = s.get("view_foe_dist")
            return vd is not None and 0 <= vd <= self.cfg.threat_dist
        hurt = [e for e in events if e.get("event") == "hurt"]
        if view(prev) or view(d) or threat_flash(getattr(self, "_threat_flash", 0), tics, hurt) > 0:
            return 1.0
        return max(floor_threat(prev.get("hurt_dist"), self.cfg.hurt_ramp), floor_threat(d.get("hurt_dist"), self.cfg.hurt_ramp))

    def _wp_facing(self, prev: dict, wp) -> float:
        """RewardConfig.waypoint_facing_min: the waypoint reward's share,
        max(min, cos a), a from the facing at the step's start to the
        waypoint; 1 when either is unknown."""
        lo = self.cfg.rewards.waypoint_facing_min
        if lo >= 1.0 or wp is None or prev.get("angle") is None or "x" not in prev:
            return 1.0
        ang = np.degrees(np.arctan2(wp[1] - prev["y"], wp[0] - prev["x"])) - prev["angle"]
        return max(lo, float(np.cos(np.radians(ang))))

    def _fall_step(self, prev: dict, d: dict, tics: int) -> float:
        """Track a fall across steps (RewardConfig.fall); the penalty on the
        step it ends, else 0."""
        rc = self.cfg.rewards
        f0, f1 = prev.get("floor"), d.get("floor")
        if f0 is not None and f1 is not None:
            # The floor under the player: more than a step lower than a tic ago is a fall
            # (2026-11-29). A multi-tic step is not judged: stairs
            # add up over several tics; a jump over 64 units sideways is a teleport.
            if tics != 1 or None in (prev.get("x"), d.get("x")) \
                    or np.hypot(d["x"] - prev["x"], d["y"] - prev["y"]) > 64:
                return 0.0
            return rc.fall if f0 - f1 > rc.fall_step else 0.0
        z0, z1 = prev.get("z"), d.get("z")
        if z0 is None or z1 is None or tics <= 0 or None in (prev.get("x"), d.get("x")) \
                or np.hypot(d["x"] - prev["x"], d["y"] - prev["y"]) > 64 * tics:
            self._fall_top, self._fall_peak = None, 0.0     # no level, or a teleport
            return 0.0
        drop = z0 - z1
        if drop > 0:                                       # going down: start or continue
            if self._fall_top is None:
                self._fall_top, self._fall_peak = z0, 0.0
            self._fall_peak = max(self._fall_peak, drop / tics)
            return 0.0
        out = 0.0
        if self._fall_top is not None:                     # landed (or started going up)
            total = self._fall_top - z0
            if self._fall_peak > rc.fall_speed and total >= rc.fall_min:
                out = rc.fall
        self._fall_top, self._fall_peak = None, 0.0
        return out

    @staticmethod
    def _mechanism_used(events: list) -> bool:
        """RewardConfig.mechanism_once False (2026-11-30): this step's USE set a
        mechanism going (a sector moving or a switch line flipped, doors
        included) and shut no door."""
        uses = [e for e in events if e.get("event") == "use"]
        if any(e.get("shut") for e in uses):
            return False
        return any(e.get("sectors") or e.get("lines") for e in uses)

    def _new_mechanisms(self, events: list) -> bool:
        """Record the mechanisms in this step's "use" events (the sectors
        a USE set moving and the switch lines it flipped). True if any of
        them is new this rollout."""
        new = False
        for e in events:
            if e.get("event") != "use":
                continue
            # keys = {("sector", s) for s in e.get("sectors", [])} | {("line", n) for n in e.get("lines", [])}
            # Not doors (2026-11-24: RewardConfig.door pays them, each opening).
            doors = set(e.get("doors", []))
            keys = ({("sector", s) for s in e.get("sectors", []) if s not in doors}
                    | {("line", n) for n in e.get("lines", [])})
            if keys - self._used:
                new = True
            self._used |= keys
        return new

    def _aim_off_share(self, d: dict) -> float:
        """The share of aim_off an off-target press costs (RewardConfig.aim_off_span)."""
        rc = self.cfg.rewards
        rel, dist = d.get("foe_rel"), d.get("foe_dist", -1)
        if rc.aim_off_span <= 0 or rel is None or dist < 0 or abs(rel) > rc.aim_off_view:
            return 1.0
        return self._miss_share(dist * float(np.sin(np.radians(abs(rel)))))

    def _miss_share(self, miss: float) -> float:
        """A miss's share of aim_off by how far beside the monster it passed,
        map units (-1: none in sight or off to the side: all of it)."""
        rc = self.cfg.rewards
        if rc.aim_off_span <= 0 or miss is None or miss < 0:
            return 1.0
        return min(1.0, max(rc.aim_off_near, miss / rc.aim_off_span))

    def _shot_aim(self, e: dict, prev: dict, step_i: int, add, back: list) -> None:
        """aim and track for one shot by its pellets (RewardConfig.aim_per_pellet),
        credited to the press's step, the one before."""
        rc = self.cfg.rewards
        n = int(e["pellets"])
        hits = min(int(e.get("hits", 0)), n)
        if (not hits and rc.melee_ray_neutral and prev.get("weapon") in MELEE_GUNS
                and prev.get("aim_ray")):
            return                        # a monster ahead, out of a melee weapon's reach: neutral
        v = rc.aim * hits / n + self._miss_scale * rc.aim_off * sum(self._miss_share(m) for m in e.get("miss", [])) / n
        v += rc.aim_center if e.get("center") else -rc.aim_center * self._miss_share(e.get("center_miss", -1))
        press = step_i - 1
        if press < 0:
            add("aim", v)
            return
        back.append([1, "aim", v])
        if hits and rc.track:             # the steps before the press that held the target
            k = min(int(prev.get("aim_streak", 0)), press - 1 - self._track_paid)
            if rc.track_tics > 0:
                k = min(k, rc.track_tics)
            back.extend([1 + j, "track", rc.track] for j in range(1, k + 1))
        self._track_paid = press - 1

    def _frame(self) -> np.ndarray:
        pix, pal, _ = self.engine.frame()
        return self._pre(pix, pal, self.engine.depth() if self.cfg.depth else None)

    def _with_map(self, obs: np.ndarray) -> np.ndarray:
        """The stack, and the automap after it (EnvConfig.map): the current
        one only, grayscale through the frame's palette."""
        if not self.cfg.map:
            return obs
        _, pal, _ = self.engine.frame()
        return np.concatenate([obs, self._map_pre(self.engine.automap(), pal)[None]])

    # Absolute counters that keep running across resets; left out of
    # info["state"] so identical rollouts give identical infos (they
    # stay available on env.state).
    _PROCESS_KEYS = ("gametic", "frame")

    def _info(self, tics: int, d: dict) -> dict:
        state = {k: v for k, v in d.items() if k not in self._PROCESS_KEYS}
        return {"tics": tics, "rollout_tics": self._tics, "mode": d.get("mode"),
                "group": self._group, "slot": self._slot, "seed": self._seed, "state": state,
                "threat": self._threat(d)}

    def _threat(self, d: dict) -> list[float]:
        """The threat head's targets (2026-12-16): [threat, in view, sin, cos, distance].
        In view: a monster on screen within threat_dist (view_foe_dist); threat: that, or
        the red flash of monster damage showing (1), or a damaging floor near (floor_threat,
        0..1, by the map). Its angle (view_foe_rel, positive left) and distance (log, 1 at
        threat_dist) only when in view, else 0."""
        vd, rel = d.get("view_foe_dist", -1), d.get("view_foe_rel")
        if vd is not None and vd >= 0 and rel is None:
            return [-1.0, 0.0, 0.0, 0.0, 0.0]   # an engine without view_foe_rel: unknown, not "none in view"
        if "hurt_dist" not in d:
            return [-1.0, 0.0, 0.0, 0.0, 0.0]   # an engine without hurt_dist (2026-12-16): unknown
        view = vd is not None and 0 <= vd <= self.cfg.threat_dist
        # threat = view or getattr(self, "_threat_flash", 0) > 0   (monsters alone, before the floor's, 2026-12-16)
        threat = max(float(view or getattr(self, "_threat_flash", 0) > 0), floor_threat(d["hurt_dist"], self.cfg.hurt_ramp))
        if not view:
            return [threat, 0.0, 0.0, 0.0, 0.0]
        a = np.radians(rel)
        return [1.0, 1.0, float(np.sin(a)), float(np.cos(a)),
                float(np.log1p(vd) / np.log1p(self.cfg.threat_dist))]

