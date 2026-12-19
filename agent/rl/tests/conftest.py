"""Shared pytest fixtures: fake rollouts for the trainer
tests (no game needed), and a one-time cleanup of game instances left by
a crashed run."""

from __future__ import annotations


import numpy as np
import pytest

from env import ACTIONS, KEYS, cleanup_stale
from env.obs import FrameStack
from model import CORE, SEQ_LEN, DEFAULT_OBS_DEPTH, DEFAULT_OBS_FRAMES, DEFAULT_OBS_GRAY, DEFAULT_OBS_OFFSETS, DEFAULT_OBS_SIZE, N_PRIV


@pytest.fixture(scope="session", autouse=True)
def _clean_stale_instances():
    """Temp dirs, /dev/shm segments and games whose owner process is gone."""
    cleanup_stale()


@pytest.fixture
def rng() -> np.random.Generator:
    return np.random.default_rng(0)


@pytest.fixture
def make_rollout(rng):
    """make_rollout(n_steps, iwad="FREEDOOM1") -> a rollout record as
    rollout.run_rollouts makes it, with observations from the env's own
    FrameStack: a mix of pushed frames and dropped actions (no new frame)."""
    def make(n_steps: int, iwad: str = "FREEDOOM1") -> dict:
        w, h = DEFAULT_OBS_SIZE                          # the size a bare Policy() takes
        # st = FrameStack(DEFAULT_OBS_FRAMES, h, w)   (the last N decisions, every frame's gray, until 2026-12-11)
        st = FrameStack(DEFAULT_OBS_FRAMES, h, w, DEFAULT_OBS_OFFSETS, DEFAULT_OBS_GRAY if DEFAULT_OBS_DEPTH else None)
        shape = (2, h, w) if DEFAULT_OBS_DEPTH else (h, w)       # [gray, depth] a frame (2026-11-22)
        obs = [st.reset(rng.integers(0, 256, shape, dtype=np.uint8))]
        for _ in range(n_steps - 1):
            if rng.random() < 0.2:
                obs.append(st.get())                     # action dropped: same stack
            else:
                obs.append(st.push(rng.integers(0, 256, shape, dtype=np.uint8)))
        rew = rng.normal(size=n_steps).tolist()
        return {"obs": obs, "priv": [rng.random(N_PRIV).astype(np.float32) for _ in range(n_steps)],
                "act": rng.integers(0, len(ACTIONS), n_steps).tolist(),
                "keys": rng.integers(0, 2 ** len(KEYS), n_steps).tolist(),
                "logp": (-rng.random(n_steps)).tolist(), "rew": rew,
                "logits": [rng.normal(0, 1, len(KEYS)).astype(np.float32) for _ in range(n_steps)],   # 2026-12-19
                # the GRU's state at each SEQ_LEN-th step (2026-12-13), as run_rollouts keeps it
                "h0": [rng.normal(0, 0.3, CORE).astype(np.float32) for _ in range(0, n_steps, SEQ_LEN)],
                "tics": rng.integers(1, 40, n_steps).tolist(), "len": n_steps, "ret": float(sum(rew)),
                "rollout_tics": 500, "sectors_gained": int(rng.integers(0, 9)),
                "exit": bool(rng.random() < 0.3), "death": False, "terminated": True, "iwad": iwad}
    return make
