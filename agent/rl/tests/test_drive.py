"""Tests for drive.py (2026-12-02): acting."""

from __future__ import annotations

import numpy as np
import torch

from drive import act, pick_keys
from model import N_PRIV, Policy


def test_act_batch():
    """act: keys, their log-prob and an action for each observation of a
    batch; at temperature 0 the same keys every time."""
    policy = Policy().eval()
    w, h = policy.obs_size
    obs = np.random.default_rng(0).integers(0, 256, (3, 8, h, w), dtype=np.uint8)
    priv = np.zeros((3, N_PRIV), dtype=np.float32)
    keys, lp, a = act(policy, obs, priv, torch.device("cpu"), 0)
    assert keys.shape == (3, policy.policy_head.out_features) and lp.shape == (3,) and a.shape == (3,)
    again, _, _ = act(policy, obs, priv, torch.device("cpu"), 0)
    assert torch.equal(keys, again)
    assert torch.equal(pick_keys(torch.tensor([[1.0, -1.0]]), 0), torch.tensor([[1.0, 0.0]]))
