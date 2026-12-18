"""The .onnx policy (2026-12-03): export_onnx.py's actor and drive.py's
torch-free acting (OnnxPolicy, pick_keys_np, keys_to_actions_np). The export
tests need the export and drive extras and skip without them. No game instances."""

from __future__ import annotations

import itertools

import types

import numpy as np
import pytest
import torch

from drive import OnnxPolicy, decide, keys_to_actions_np, open_policy, pick_keys_np
from model import KEYS, N_KEYS, Policy, keys_to_actions, save_checkpoint


def test_keys_to_actions_np():
    """Every key combination maps to the same action as model.keys_to_actions."""
    keys = np.array(list(itertools.product([0, 1], repeat=N_KEYS)), dtype=np.float32)
    assert keys_to_actions_np(keys).tolist() == keys_to_actions(torch.as_tensor(keys)).tolist()


def test_pick_keys_np():
    """Temperature 0 (or less): each key on when its logit is positive; at 1,
    each key on about sigmoid(logit) of the time."""
    rng = np.random.default_rng(0)
    logits = np.array([[2.0, -2.0] + [0.0] * (N_KEYS - 2)], dtype=np.float32)
    assert pick_keys_np(logits, 0, rng)[0, :2].tolist() == [1.0, 0.0]
    many = pick_keys_np(np.repeat(logits, 20000, 0), 1.0, rng).mean(0)
    assert many[:3] == pytest.approx(1 / (1 + np.exp(-logits[0, :3])), abs=0.02)


def _policy() -> Policy:
    torch.manual_seed(0)
    policy = Policy(map=True).eval()
    with torch.no_grad():                 # the map encoder starts at zero: give it weights, so it counts
        for q in policy.map_enc.parameters():
            q.normal_(0, 0.05)
    return policy


def _obs(policy: Policy, n: int) -> np.ndarray:
    w, h = policy.obs_size
    return np.random.default_rng(1).integers(0, 256, (n, policy.obs_channels, h, w), dtype=np.uint8)


def test_export_matches_torch(tmp_path):
    """The exported actor gives PyTorch's logits for any batch size, with the
    observation settings and keys in its metadata; it drives the same as the
    Policy at temperature 0."""
    pytest.importorskip("onnx")
    pytest.importorskip("onnxscript")
    pytest.importorskip("onnxruntime")
    from export_onnx import export_policy
    policy = _policy()
    path = export_policy(policy, tmp_path / "p.onnx", iteration=12, run_id="r")
    onnx_p = OnnxPolicy(path)
    assert (onnx_p.obs_size, onnx_p.obs_depth, onnx_p.obs_map, onnx_p.obs_offsets, onnx_p.iteration) == \
           (policy.obs_size, policy.obs_depth, policy.obs_map, policy.obs_offsets, 12)
    for n in (1, 3):
        obs = _obs(policy, n)
        state = np.random.default_rng(2).normal(0, 0.5, (n, onnx_p.core)).astype(np.float32)
        with torch.no_grad():
            want, want_h = (t.numpy() for t in policy.actor_logits(torch.as_tensor(obs), torch.as_tensor(state)))
        got, got_h = onnx_p.logits(obs, state)
        assert got == pytest.approx(want, abs=1e-4) and got_h == pytest.approx(want_h, abs=1e-4)
    obs = _obs(policy, 1)[0]
    rng = np.random.default_rng(0)
    a, b = types.SimpleNamespace(h=None), types.SimpleNamespace(h=None)
    for _ in range(3):        # the GRU's state carried from one decision to the next, the same
        assert decide(onnx_p, obs, {}, None, 0, rng, a) == decide(policy, obs, {}, torch.device("cpu"), 0, rng, b)
    assert a.h == pytest.approx(b.h.numpy(), abs=1e-4)


def test_export_checkpoint(tmp_path):
    """A checkpoint file exports beside itself (ONNX_NAME), carrying its iteration;
    open_policy takes either file."""
    pytest.importorskip("onnx")
    pytest.importorskip("onnxscript")
    pytest.importorskip("onnxruntime")
    from export_onnx import export_checkpoint
    from model import ONNX_NAME
    policy = _policy()
    ckpt = tmp_path / "doom-runner.pt"
    save_checkpoint(ckpt, {"policy": policy.state_dict(), "iteration": 5, "obs_size": list(policy.obs_size),
                           "obs_depth": True, "obs_map": True, "obs_frames": policy.obs_frames,
                           "obs_offsets": list(policy.obs_offsets), "obs_gray": list(policy.obs_gray)})
    out = export_checkpoint(ckpt)
    assert out == tmp_path / ONNX_NAME
    got = open_policy(out, None)
    assert isinstance(got, OnnxPolicy) and got.iteration == 5 and got.obs_offsets == policy.obs_offsets
    assert isinstance(open_policy(ckpt, torch.device("cpu")), Policy)


def test_onnx_keys_checked(tmp_path):
    """A .onnx whose keys aren't this game's is refused."""
    pytest.importorskip("onnx")
    pytest.importorskip("onnxscript")
    pytest.importorskip("onnxruntime")
    import onnx
    from export_onnx import export_policy
    path = export_policy(_policy(), tmp_path / "p.onnx")
    m = onnx.load(str(path))
    for p in m.metadata_props:
        if p.key == "keys":
            p.value = '["W"]'
    onnx.save(m, str(path))
    with pytest.raises(SystemExit, match="keys"):
        OnnxPolicy(path)
    assert len(KEYS) == N_KEYS
