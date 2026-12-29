#!/usr/bin/env python3
"""The policy as ONNX (2026-12-03): the actor alone -- the observation stack
in, the keys' logits out (no value or gun head) -- for drive.py on a machine
without torch (the Muse VM: onnxruntime only).

train.py writes it beside the checkpoint (ONNX_NAME) with each Hub push and
at a run's end, so the Hub repo holds a matching pair. Writing needs the
`export` extra (onnx, onnxscript); without them it is skipped with a warning.
The observation settings ride in the file's metadata (META_*), so drive.py
builds the same stack without the checkpoint.

Usage (from agent/rl), any checkpoint:
    .venv/bin/python export_onnx.py runs/stage1/doom-runner.pt [out.onnx]
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import torch
import torch.nn as nn

from model import (ACTIONS, CORE, ONNX_NAME, Policy, checkpoint_feat_norm, checkpoint_map_fine, checkpoint_map_norm, checkpoint_impala, checkpoint_obs_depth, checkpoint_obs_gray, checkpoint_obs_map, checkpoint_obs_offsets,
                   checkpoint_obs_size, load_policy_weights)

# FRAMES = 4   # the stack (env.obs.FrameStack, drive.Observer); policy.obs_frames since 2026-12-04


class Actor(nn.Module):
    """Policy.actor_logits as a module of its own: what the export traces
    (obs and the GRU's state in, the logits and the next state out)."""

    def __init__(self, policy: Policy):
        super().__init__()
        self.policy = policy

    def forward(self, obs: torch.Tensor, h: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        return self.policy.actor_logits(obs, h)


def onnx_meta(policy: Policy, iteration: int | None = None, run_id: str | None = None) -> dict[str, str]:
    """The metadata drive.OnnxPolicy reads back (strings, as ONNX keeps them)."""
    meta = {"actions": json.dumps(list(ACTIONS)), "obs_size": json.dumps(list(policy.obs_size)),
            "obs_depth": str(int(policy.obs_depth)), "obs_map": str(int(policy.obs_map)), "frames": str(policy.obs_frames),
            "offsets": json.dumps(list(policy.obs_offsets)), "gray": json.dumps(list(policy.obs_gray)),
            "core": str(CORE)}
    if iteration is not None:
        meta["iteration"] = str(int(iteration))
    if run_id is not None:
        meta["run_id"] = str(run_id)
    return meta


def export_policy(policy: Policy, path: Path, iteration: int | None = None, run_id: str | None = None) -> Path:
    """Write policy's actor to path (atomically: a reader never sees half a file).
    The batch dimension stays free. Raises ImportError without onnx / onnxscript."""
    import onnx
    policy = policy.eval()
    dev = next(policy.parameters()).device
    w, h = policy.obs_size
    # channels = policy.obs_frames * (2 if policy.obs_depth else 1) + (1 if policy.obs_map else 0)   (until 2026-12-11)
    channels = policy.obs_channels
    obs = torch.zeros(2, channels, h, w, dtype=torch.uint8, device=dev)
    state = policy.initial_state(2, dev)
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    with torch.no_grad():
        # prog = torch.onnx.export(Actor(policy).eval(), (obs,), dynamo=True, input_names=["obs"], output_names=["logits"],
        #                          dynamic_shapes=({0: torch.export.Dim("batch")},))   (no state, until 2026-12-13)
        batch = torch.export.Dim("batch")
        prog = torch.onnx.export(Actor(policy).eval(), (obs, state), dynamo=True, input_names=["obs", "h"],
                                 output_names=["logits", "h_out"], dynamic_shapes=({0: batch}, {0: batch}))
    model = prog.model_proto
    for k, v in onnx_meta(policy, iteration, run_id).items():
        model.metadata_props.add(key=k, value=v)
    onnx.save(model, str(tmp))
    os.replace(tmp, path)
    return path


def export_checkpoint(ckpt_path: Path, out: Path | None = None) -> Path:
    """A checkpoint file's policy as ONNX, on the CPU (out: ONNX_NAME beside it).
    Loads a fresh copy, so a training policy on the GPU is never touched."""
    ckpt_path = Path(ckpt_path)
    ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    if not checkpoint_impala(ckpt):
        raise SystemExit(f"{ckpt_path}: from before the IMPALA CNN and GRU (2026-12-13): it doesn't load")
    policy = Policy(obs_size=checkpoint_obs_size(ckpt), depth=checkpoint_obs_depth(ckpt), map=checkpoint_obs_map(ckpt),
                    offsets=checkpoint_obs_offsets(ckpt), gray=checkpoint_obs_gray(ckpt),
                    feat_norm=checkpoint_feat_norm(ckpt), map_fine=checkpoint_map_fine(ckpt),
                    map_norm=checkpoint_map_norm(ckpt))
    load_policy_weights(policy, ckpt["policy"])
    return export_policy(policy, out or ckpt_path.with_name(ONNX_NAME), ckpt.get("iteration"), ckpt.get("run_id"))


def try_export_checkpoint(ckpt_path: Path, warned: list | None = None) -> Path | None:
    """train.py's: export_checkpoint, or None with a warning (once, through
    warned) when the export extra isn't installed; any other failure is printed
    and never stops training."""
    try:
        return export_checkpoint(ckpt_path)
    except ImportError as e:
        if warned is None or not warned:
            print(f"[onnx] not written ({e.name or e}): install the export extra "
                  f"(uv pip install --python .venv/bin/python -e '.[export]')")
            if warned is not None:
                warned.append(True)
    except Exception as e:
        print(f"[onnx] export of {ckpt_path} failed: {e!r}")
    return None


if __name__ == "__main__":
    if not 2 <= len(sys.argv) <= 3:
        sys.exit(__doc__)
    out = export_checkpoint(Path(sys.argv[1]), Path(sys.argv[2]) if len(sys.argv) == 3 else None)
    print(f"[onnx] wrote {out}")
