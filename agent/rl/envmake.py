"""The env factory (2026-11-26, moved out of model.py): make_env and what
it needs, with no torch import, so the trainer's game workers (env/vector.py,
one process each) unpickle it without loading torch -- about 0.5 GB a worker
with it, 40 MB without. model.py re-exports these names."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


# ---------------------------------------------------------------------------
# Environment factory (top-level so worker processes can unpickle it)
# ---------------------------------------------------------------------------

DEFAULT_OBS_SIZE = (128, 80)     # (W, H): width, height of each observation frame (--obs-size)
# A depth channel beside each grayscale frame (2026-11-22, EnvConfig.depth):
# 8 input channels for 4 frames. A checkpoint keeps its own (checkpoint_obs_depth).
DEFAULT_OBS_DEPTH = True
# The egocentric automap as one more channel after the stack (2026-12-03,
# EnvConfig.map; an engine with the shm v3 map plane): new runs have it, a
# checkpoint keeps its own (checkpoint_obs_map).
DEFAULT_OBS_MAP = True
# The stack: the screens of the last this many decisions (2026-12-04; 4 before),
# then the map. New runs have it, a checkpoint keeps its own (checkpoint_obs_frames).
# DEFAULT_OBS_FRAMES = 4   (until 2026-12-04)
# DEFAULT_OBS_FRAMES = 3   (until 2026-12-06)
# Spaced (2026-12-06): each frame's decisions back, oldest first -- motion at 4,
# a monster that just left the screen at 16, the fight ~1.8 s ago at 64. A
# checkpoint keeps its own (checkpoint_obs_offsets; the last N before).
# DEFAULT_OBS_OFFSETS = (64, 16, 4, 0)   (until 2026-12-13)
# The current frame alone (2026-12-13, the user's): the policy's GRU remembers
# (model.CORE), not a stack.
DEFAULT_OBS_OFFSETS = (0,)
DEFAULT_OBS_FRAMES = len(DEFAULT_OBS_OFFSETS)
# The frames that keep their gray channel (2026-12-11, the user's; every frame's
# before): depth for all, gray for the current only. A checkpoint keeps its own
# (checkpoint_obs_gray; every frame's before).
DEFAULT_OBS_GRAY = (0,)
# The run's one checkpoint, in --run-dir and in the Hub repo: replaced
# (atomically) after every update. Its iteration is inside it ("iteration").
# Here (2026-12-03, model.py's before) so hub.py and drive.py name it without torch.
CKPT_NAME = "doom-runner.pt"
# Its policy as ONNX (2026-12-03, export_onnx.py): the actor alone, written
# beside it with each Hub push and at a run's end, for drive.py without torch.
ONNX_NAME = "doom-runner.onnx"

def make_env(iwad: str | None, warp: str, stage: int, skill: int, max_tics: int,
             slots_dir: str | None, slots: list[int], capture_dir: str | None = None,
             spawn_tics: int = 0, item_tics: int = 0, nodraw: bool = False, noblit: bool = False,
             portal_goal: int = 0, time_penalty: float = 0.0, key_goal: bool = False,
             waypoints: bool = False, combat: float = 0.5, waypoint_place: str | None = None,
             headless: bool = True, obs_size: tuple[int, int] = DEFAULT_OBS_SIZE,
             obs_depth: bool = DEFAULT_OBS_DEPTH, obs_map: bool = False, obs_frames: int = DEFAULT_OBS_FRAMES,
             obs_offsets: tuple[int, ...] | None = None, obs_gray: tuple[int, ...] | None = None):
    """time_penalty: reward per game second (negative pays, e.g. 1/3
    costs a point every 3 s), with portal_goal n > 0 ending a rollout
    once it reaches n new sectors, and key_goal ending it on a new key."""
    from env import DiabloDoomEnv, EngineConfig, EnvConfig, RewardConfig
    # Stage 1 (SPEC.md §7.2): no map monsters and (2026-11-17) no turn-based
    # combat at all, not even from passive damage: --eval (vanilla's -nomonsters,
    # renamed 2026-11-17), the
    # -rlnocombat of the spec. Stage 2: map monsters on. In both,
    # -rlspawn put practice monsters on screen (off by default since
    # 2026-11-18, --spawn-tics 0).
    # Since 2026-11-18 every game has its map monsters (no --eval): the env
    # hides them in the groups that don't fight (EnvConfig.combat; stage
    # 2: all fight), since --eval is for the whole game and a save made
    # under it holds no monsters.
    extra = []
    if spawn_tics > 0:
        extra += ["-rlspawn", str(spawn_tics)]
    if item_tics > 0:
        extra += ["-rlitems", str(item_tics)]    # practice loot to walk to and pick up
    if noblit:
        # Skip the SDL blit (I_FinishUpdate), which headless nobody sees:
        # most of the game's CPU time. The frame the policy gets and the
        # replays come from the 8-bit buffer, so they are unchanged.
        extra.append("-noblit")
    if nodraw:
        # No rendering at all (D_Display and the blit skipped): faster
        # still, but the frame is never drawn and replays are off.
        extra.append("-nodraw")
    extra += avatar_args()
    # The waypoint skull in the replay video (2026-12-03): training's and its
    # eval's captures; drive.py only with --replay-waypoint (doom_loop's default),
    # a normal game only with -replaywaypoint.
    extra.append("-replaywaypoint")
    if not headless:
        extra.append("-window")      # a window each, never the user config's fullscreen
    engine = EngineConfig(warp=warp, skill=skill, extra_args=extra,
                          savedir_template=slots_dir, capture_dir=capture_dir, headless=headless)
    if iwad:
        engine.iwad = iwad
    return DiabloDoomEnv(EnvConfig(
        engine=engine,
        width=obs_size[0], height=obs_size[1], depth=obs_depth, map=obs_map, frame_stack=obs_frames,
        frame_offsets=tuple(obs_offsets) if obs_offsets is not None else None,
        frame_gray=tuple(obs_gray) if obs_gray is not None else None,
        max_tics=max_tics,
        start_slots=list(slots),
        portal_goal=portal_goal,
        key_goal=key_goal,
        waypoints=waypoints,            # the env stands in for the VLM's WAYPOINT (EnvConfig)
        **({"waypoint_place": waypoint_place} if waypoint_place else {}),   # eval.py's corner (2026-11-29)
        combat=1.0 if stage == 2 else combat,   # the share of groups that fight (EnvConfig)
        # Facing a way on pays up to half the clock (RewardConfig.look); no
        # fast pay since 2026-11-20 (the clock's base rate before): with
        # combat, moving for its own sake shouldn't pay.
        rewards=RewardConfig(time=0.0, fast=0.0,   # time=time_penalty / 35.0 before 2026-11-21 (off for now)
                             look=time_penalty / 35.0 / 2),   # wall_look=-time_penalty / 35 before 2026-11-21 (std now: RewardConfig)
    ))


# The status-bar avatar (AGENTS.md): every game training or eval.py
# launches loads it with -file when it exists (2026-11-16).
AVATAR_PWAD = Path(__file__).resolve().parents[1] / "jolly.wad"


def avatar_args() -> list[str]:
    """-file agent/jolly.wad (absolute: each game runs in its own temp
    directory), or nothing when the file isn't there."""
    return ["-file", str(AVATAR_PWAD)] if AVATAR_PWAD.is_file() else []
