"""The update step of the trainer (SPEC.md §7.1, §7.4), used by train.py:
group-normalized process advantages (per-step rewards summed from each
step onward, plus the step's own one-off rewards), tic-discounted
value targets, the clipped-ratio update,
the training metrics and line, and the learner's setup (policy, optimizer
and reference policy, resumed from the newest checkpoint)."""

from __future__ import annotations

import argparse
import random
import uuid
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn

from model import (ACTIONS, N_ACTIONS, DEFAULT_OBS_DEPTH, DEFAULT_OBS_GRAY, DEFAULT_OBS_MAP, DEFAULT_OBS_SIZE, Policy, checkpoint_obs_depth,
                   checkpoint_obs_gray, checkpoint_impala, FIRST_CONV, checkpoint_feat_norm, DEFAULT_FEAT_NORM,
                   checkpoint_map_fine, DEFAULT_MAP_FINE, checkpoint_map_norm, DEFAULT_MAP_NORM, MAP_NORM_PREFIX, N_THREAT,
                   checkpoint_obs_map, checkpoint_obs_offsets, checkpoint_obs_size,
                   convert_stack_weights, DEFAULT_OBS_OFFSETS,
                   MAX_ENT, action_dist, action_entropy, action_kl, action_logp, load_latest_checkpoint, load_optimizer_state,
                   load_policy_weights, unpack_actions,
                   load_weights, make_optimizer, restore_rng, CORE, SEQ_LEN)
from env.env import GUN_NAMES  # noqa: E402  (model.py put env on sys.path)
from env.obs import stack_offsets  # noqa: E402


# ---------------------------------------------------------------------------
# Advantages, targets, batch (shared with train.py)
# ---------------------------------------------------------------------------


# The chained stream's scale, points per group std (2026-11-24): each group's
# summed chained rewards are divided by their std and times this, so they sit
# in points beside the one-off terms, which stay unscaled; the balance the
# reward values were tuned at (the group std ran about 27-47 points before
# the -1000 death). Before, one scale for both: a group with a death in it
# reached std 100-300, which shrank every one-off (a blind press) to ~nothing.
CHAIN_POINTS = 30.0


def group_advantages(groups: list[list[dict]], scales: list | None = None,
                     chain_points: float = CHAIN_POINTS,
                     chain_gamma: float = 1.0) -> tuple[list[np.ndarray | None], int]:
    """Per-rollout advantage arrays (one value per decision), in the order
    of the flattened groups; None for rollouts in collapsed (zero-variance)
    groups. Groups may differ in size. Returns (advs, collapsed); appends
    each kept group's chained scale (points) to `scales` if given.
    chain_gamma: the chained stream's per-tic discount (1: none; chain_gamma_tic)."""
    advs: list[np.ndarray | None] = []
    collapsed = 0
    # Rewards in points, one baseline and one scale per group. Two streams:
    # chained rewards, less the group's mean chained step reward
    # (the baseline), are summed from each step onward with a per-tic decay
    # (chain_gamma); one-off rewards (rew_immediate, the env's RewardConfig.immediate
    # terms) count on their own step only, no mean shift (most steps have none). The chained stream is divided by
    # its std over the group and times chain_points, which balances groups
    # of different lengths and swings against each other; the one-off
    # stream stays in points, the same in every group.
    for members in groups:
        allr = np.concatenate([np.array(m["rew"], dtype=np.float64) for m in members])
        if allr.std() < 1e-6:
            collapsed += 1
            advs += [None] * len(members)
            continue
        ret_oneoff = [_rollout_return_oneoff(m) for m in members]
        chain = [np.array(m["rew"], dtype=np.float64) - n for m, n in zip(members, ret_oneoff)]
        mean = np.concatenate(chain).mean()
        ret_chained = [_rollout_return_chained(c - mean, m.get("tics"), chain_gamma) for c, m in zip(chain, members)]
        scale = np.concatenate(ret_chained).std()
        if scales is not None:
            scales.append(float(scale))
        k = chain_points / scale if scale > 1e-6 else 0.0     # no chained spread: one-offs alone
        for t, n in zip(ret_chained, ret_oneoff):
            advs.append((t * k + n).astype(np.float32))
    return advs, collapsed


def chain_gamma_tic(horizon_s: float) -> float:
    """The chained stream's per-tic discount for --chain-horizon (2026-11-28):
    a reward horizon_s seconds after a step weighs e^-3 (5%) of one on it,
    e^-1 (37%) a third of the way; 0 or less: no decay (1.0)."""
    return float(np.exp(-3.0 / (horizon_s * 35.0))) if horizon_s > 0 else 1.0


def _rollout_return_chained(x: np.ndarray, tics, gamma: float) -> np.ndarray:
    """Reward-to-go of x, each later step discounted by gamma per tic of the
    steps between (tics: game tics per step; 1 each when missing)."""
    if gamma >= 1.0:
        return np.cumsum(x[::-1])[::-1]
    decay = gamma ** (np.ones(len(x)) if tics is None else np.asarray(tics, dtype=np.float64))
    out = np.empty(len(x))
    g = 0.0
    for t in range(len(x) - 1, -1, -1):
        g = x[t] + decay[t] * g
        out[t] = g
    return out


def _rollout_return_oneoff(r: dict) -> np.ndarray:
    """A rollout's per-step one-off rewards (zeros if it has none)."""
    n = r.get("rew_immediate")
    return np.zeros(len(r["rew"])) if n is None else np.array(n, dtype=np.float64)


# Terms the conflict check counts as one (2026-11-19): a tic pays either
# waypoint_time (a waypoint set) or time (none), so apart their gradients
# are opposite by construction. waypoint_time is gone since 2026-11-20.
CONFLICT_MERGE = {"waypoint_time": "time"}
# Pairs the conflict check never reports (2026-11-21): a hit is one kind or
# the other, so these two always trade off within a fight -- not a conflict.
# health|hit_avoidable too (2026-11-23): a health pickup follows a hurt, so
# within a rollout the two always pull apart (the aim drill stopped on it).
# fall|health too (2026-12-17, the user's): both rare, so a check often has one sequence
# with each, a drop and a stimpack at its foot together; their gradients then are one
# vector, negated (-0.99999 between checks near 0), and the waypoint drill stopped on it.
CONFLICT_SKIP = {frozenset(("hit_avoidable", "hit_unavoidable")),
                 frozenset(("health", "hit_avoidable")),
                 frozenset(("fall", "health"))}
# CONFLICT_SKIP = {frozenset(("hit_avoidable", "hit_unavoidable")),
#                  frozenset(("health", "hit_avoidable"))}   (before 2026-12-17)
# CONFLICT_SKIP = {frozenset(("hit_avoidable", "hit_unavoidable"))}   (before 2026-11-23)


def term_advantages(groups: list[list[dict]], advs: list[np.ndarray | None],
                    immediate: tuple, chain_gamma: float = 1.0) -> dict[str, np.ndarray]:
    """The gradient conflict check (2026-11-19): per reward term, the
    advantages group_advantages gives with only that term's rewards
    (r["step_terms"]; a term in `immediate` one-off), concatenated as
    build_batch concatenates the rollouts it keeps (advs not None);
    zeros where the term's own group collapsed."""
    recs = [m for g in groups for m in g]
    names = sorted({CONFLICT_MERGE.get(t, t) for r in recs for st in r["step_terms"] for t in st})
    out = {}
    for name in names:
        tg = []
        for g in groups:
            tg.append([])
            for m in g:
                rew = [sum(v for t, v in st.items() if CONFLICT_MERGE.get(t, t) == name)
                       for st in m["step_terms"]]
                tg[-1].append({"rew": rew, "rew_immediate": rew if name in immediate else None,
                               "len": len(rew), "tics": m.get("tics")})
        ta, _ = group_advantages(tg, chain_gamma=chain_gamma)
        out[name] = np.concatenate([np.zeros(len(m["step_terms"]), np.float32) if t is None else t
                                    for m, t, a in zip(recs, ta, advs) if a is not None])
    return out


def term_grad_cosines(policy: Policy, batch: dict, args, device: torch.device) -> dict[str, float]:
    """The cosine similarity of each pair of reward terms' policy
    gradients (batch["term_adv"], term_advantages), at the current
    weights (the update's gradient at its start, where the clipped ratio
    is 1), on about --conflict-samples steps of the batch, in random whole
    training sequences (2026-12-13; random steps before); "a|b" -> cosine. A
    term zero on every sample is left out."""
    seq_idx, seq_mask = torch.as_tensor(batch["seq_idx"]), torch.as_tensor(batch["seq_mask"])
    h0 = torch.as_tensor(batch["h0"])
    pick = torch.randperm(len(seq_idx))[:max(1, args.conflict_samples // SEQ_LEN)]
    idx = seq_idx[pick][seq_mask[pick]]
    k = len(idx)
    names = [t for t, a in batch["term_adv"].items() if np.abs(a[idx.numpy()]).max() > 0]
    if len(names) < 2:
        return {}
    params = [p for p in policy.parameters() if p.requires_grad]
    grads = {t: torch.zeros(sum(p.numel() for p in params), device=device) for t in names}
    obs, priv = torch.as_tensor(batch["obs"]), torch.as_tensor(batch["priv"])
    acts = torch.as_tensor(batch["act"])
    per_micro = max(1, (getattr(args, "micro_batch", 0) or k) // SEQ_LEN)
    for m0 in range(0, len(pick), per_micro):
        c = pick[m0:m0 + per_micro]
        rows, mask = seq_idx[c], seq_mask[c]
        sub = rows[mask]
        logits = policy.forward_seq(obs[rows].to(device), priv[rows].to(device), h0[c].to(device))[0][mask.to(device)]
        lp = action_logp(logits, acts[sub].to(device))
        for j, t in enumerate(names):
            a = torch.as_tensor(batch["term_adv"][t][sub.numpy()], device=device)
            g = torch.autograd.grad(-(a * lp).sum() / k, params, retain_graph=j < len(names) - 1,
                                    allow_unused=True)
            grads[t] += torch.cat([(torch.zeros_like(p) if gi is None else gi).flatten()
                                   for p, gi in zip(params, g)])
    out = {}
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if frozenset((a, b)) in CONFLICT_SKIP:
                continue
            na, nb = grads[a].norm(), grads[b].norm()
            if na > 0 and nb > 0:
                out[f"{a}|{b}"] = float((grads[a] @ grads[b]) / (na * nb))
    return out


def value_targets(rew: list[float], tics: list[int], gamma_tic: float) -> np.ndarray:
    """Return-to-go with the discount raised to the tics each step took
    (SPEC.md §7.3), so long walks count as more time than quick turns.
    Rollout ends bootstrap with 0."""
    out = np.zeros(len(rew), dtype=np.float32)
    g = 0.0
    for t in range(len(rew) - 1, -1, -1):
        g = rew[t] + (gamma_tic ** tics[t]) * g
        out[t] = g
    return out


def build_batch(recs: list[dict], advs: list[np.ndarray | None], gamma_tic: float) -> dict | None:
    """Training arrays from every rollout that has an advantage (collapsed
    groups contribute nothing). None if nothing is left. The frames are
    the batch's bulk (frame_stack * W * H bytes a step, 4 * 128 * 80 =
    40 KB), so they are copied into
    one preallocated array and each rollout's own frames are released as
    they go (r["obs"] is None afterwards, collapsed rollouts' too): one
    copy of the batch's frames at a time instead of three."""
    keep = [(r, a) for r, a in zip(recs, advs) if a is not None]
    obs = None
    if keep:
        n = sum(len(r["obs"]) for r, _ in keep)
        obs = np.empty((n, *np.shape(keep[0][0]["obs"][0])), dtype=np.uint8)
        at = 0
        for r, _ in keep:
            for frame in r["obs"]:
                obs[at] = frame
                at += 1
            r["obs"] = None
    for r in recs:
        r["obs"] = None
    if not keep:
        return None
    # The training sequences (2026-12-13): each rollout cut every SEQ_LEN steps,
    # its last one padded (seq_mask False); seq_idx the steps' rows, h0 the
    # GRU's state at each one's start, as the rollout had it.
    seq_idx, seq_mask, at = [], [], 0
    for r, _ in keep:
        t = len(r["act"])
        for s0 in range(0, t, SEQ_LEN):
            rows = np.arange(at + s0, at + min(s0 + SEQ_LEN, t))
            seq_idx.append(np.pad(rows, (0, SEQ_LEN - len(rows))))
            seq_mask.append(np.arange(SEQ_LEN) < len(rows))
        at += t
    return {"obs": obs,
            "seq_idx": np.stack(seq_idx).astype(np.int64), "seq_mask": np.stack(seq_mask),
            "h0": np.concatenate([np.asarray(r["h0"], dtype=np.float32).reshape(-1, CORE) for r, _ in keep]),
            "priv": np.concatenate([np.asarray(r["priv"], dtype=np.float32) for r, _ in keep]),
            "gun": np.concatenate([np.asarray(r.get("gun_t") or [-1] * len(r["act"]), dtype=np.int64)
                                   for r, _ in keep]),
            "threat": np.concatenate([np.asarray(r.get("threat_t") or [[-1.0] + [0.0] * (N_THREAT - 1)] * len(r["act"]),
                                                 dtype=np.float32).reshape(-1, N_THREAT) for r, _ in keep]),
            # the actions the policy picked [n, N_ACTIONS] 0/1, from the decisions (bit i ACTIONS[i]);
            # until 2026-12-28 "act" the old table's index and "keys" these
            "act": np.concatenate([unpack_actions(torch.as_tensor(np.asarray(r["act"], dtype=np.int64))).numpy()
                                   for r, _ in keep]),
            "logp": np.concatenate([np.asarray(r["logp"], dtype=np.float32) for r, _ in keep]),
            # the actions' logits as the playing policy had them (2026-12-19): the exact KLs
            "logits": np.concatenate([np.asarray(r["logits"], dtype=np.float32).reshape(-1, N_ACTIONS) for r, _ in keep]),
            "adv": np.concatenate([a for _, a in keep]).astype(np.float32),
            # chained rewards only: one-off ones are credited on their own step
            "ret": np.concatenate([value_targets(np.array(r["rew"]) - _rollout_return_oneoff(r), r["tics"], gamma_tic)
                                   for r, _ in keep])}


IW_MAX = 2.0   # decoupled PPO: the cap on the playing-to-proximal importance weight


def proximal_logp(policy: Policy, seqs, obs, priv, act, args, device) -> torch.Tensor:
    """Decoupled PPO (2026-12-13, --overlap): the batch's log-probs under the
    weights at the update's start, the proximal policy its clip is centred on,
    through forward_seq as the epochs run it (the same precision)."""
    return action_logp(proximal_logits(policy, seqs, obs, priv, len(act), args, device), act)


def proximal_logits(policy: Policy, seqs, obs, priv, n: int, args, device) -> torch.Tensor:
    """The batch's key logits [n, N_ACTIONS] under the weights at the update's start
    (2026-12-19: proximal_logp's pass, its logits kept for the exact KLs)."""
    seq_idx, seq_mask, h0 = seqs
    # out = torch.empty(len(act), device=device)   (log-probs alone, before 2026-12-19)
    out = torch.empty(n, N_ACTIONS, device=device)
    per_micro = max(1, (getattr(args, "micro_batch", 0) or args.minibatch) // SEQ_LEN)
    with torch.no_grad():
        for m0 in range(0, len(seq_idx), per_micro):
            rows, mask = seq_idx[m0:m0 + per_micro], seq_mask[m0:m0 + per_micro]
            sub = rows[mask]
            logits = policy.forward_seq(obs[rows].to(device, non_blocking=True), priv[rows].to(device, non_blocking=True),
                                        h0[m0:m0 + per_micro].to(device, non_blocking=True))[0][mask.to(device)]
            # out[sub.to(device)] = key_logp(logits, act[sub.to(device)])   (before 2026-12-19)
            out[sub.to(device)] = logits.float()
    return out


def policy_update(policy: Policy, optimizer: torch.optim.Optimizer, ref: Policy | None,
           batch: dict, args, device: torch.device) -> dict:
    policy.train()
    n = len(batch["act"])
    obs = torch.as_tensor(batch["obs"])                # stays on CPU; moved per minibatch
    priv = torch.as_tensor(batch["priv"])
    gun = torch.as_tensor(batch["gun"] if "gun" in batch else np.full(n, -1), device=device)
    threat = torch.as_tensor(batch["threat"], device=device) if "threat" in batch else None   # [n, N_THREAT] (2026-12-16)
    act = torch.as_tensor(batch["act"], device=device)        # the actions, 0/1 (2026-11-28; the old table's indices before)
    old_lp = torch.as_tensor(batch["logp"], device=device)
    old_logits = torch.as_tensor(batch["logits"], device=device)   # the playing policy's (2026-12-19)
    adv = torch.as_tensor(batch["adv"], device=device)
    ret = torch.as_tensor(batch["ret"], device=device)
    # --norm-adv: scale the batch's advantages to a standard deviation of 1
    # (no mean shift, so no sign changes and the proportions stay). Process
    # advantages sum every later step's score, so their size follows the
    # rollout length (525-2100 tics); unscaled, long batches swamp the
    # entropy bonus and swing the gradient norm.
    adv_std = adv.std().item() if n > 1 else 0.0
    if getattr(args, "norm_adv", False) and adv_std > 1e-8:
        adv = adv / adv_std
    stats = {k: [] for k in ("pg_loss", "v_loss", "entropy", "approx_kl", "clipfrac", "ref_kl",
                             "grad_norm", "pg_grad_norm", "v_grad_norm", "gun_loss", "gun_acc",
                             "threat_loss", "threat_acc", "view_acc", "threat_dir_err")}
    # Health (training_health): which units of the trunk's last layer (the
    # ReLU features both heads read) fire on any sample of the batch, and
    # the optimizer steps skipped for a non-finite loss or gradient.
    alive = None
    nonfinite = 0
    term_cos = term_grad_cosines(policy, batch, args, device) if batch.get("term_adv") else None

    def watch(_module, _inp, out):
        nonlocal alive
        fired = (out.detach() > 0).any(0)
        alive = fired if alive is None else alive | fired
    hook = policy.trunk[-1].register_forward_hook(watch)     # the features' ReLU (the map's added before it)
    try:
        seqs = (torch.as_tensor(batch["seq_idx"]), torch.as_tensor(batch["seq_mask"]), torch.as_tensor(batch["h0"]))
        # nonfinite = _policy_epochs(policy, optimizer, ref, args, device, seqs, obs, priv, act,
        #                            old_lp, adv, ret, stats, gun)   (before decoupled PPO, 2026-12-13)
        prox_lp = None
        center = old_logits                 # the distribution the clip is centred on, for approx_kl
        if getattr(args, "overlap", False):
            # prox_lp = proximal_logp(policy, seqs, obs, priv, act, args, device)
            # lr = prox_lp - old_lp
            # stats["lag_kl"] = [((lr.exp() - 1) - lr).mean().item()]   (a sampled estimate, before 2026-12-19)
            center = proximal_logits(policy, seqs, obs, priv, n, args, device)
            prox_lp = action_logp(center, act)
            # KL(playing || proximal), exactly: every key's distribution, not the sampled action's ratio
            stats["lag_kl"] = [action_kl(old_logits, center).mean().item()]
        # nonfinite = _policy_epochs(policy, optimizer, ref, args, device, seqs, obs, priv, act,
        #                            old_lp, adv, ret, stats, gun, prox_lp)   (before the threat head, 2026-12-16)
        # nonfinite = _policy_epochs(policy, optimizer, ref, args, device, seqs, obs, priv, act,
        #                            old_lp, adv, ret, stats, gun, prox_lp, threat)   (before the exact KL, 2026-12-19)
        nonfinite = _policy_epochs(policy, optimizer, ref, args, device, seqs, obs, priv, act,
                                   old_lp, adv, ret, stats, gun, prox_lp, threat, center)
    finally:
        hook.remove()
    out = {k: float(np.mean(v)) for k, v in stats.items() if v}
    if stats["grad_norm"]:
        out["grad_norm_max"] = float(np.max(stats["grad_norm"]))
    if alive is not None:
        out["dead_units"] = 1.0 - alive.float().mean().item()
    out["nonfinite_steps"] = nonfinite
    out["adv_std"] = adv_std
    if term_cos is not None:
        out["term_cos"] = term_cos
    return out


def threat_loss(out: torch.Tensor, target: torch.Tensor):
    """The threat head's loss (2026-12-16): out [N, N_THREAT] logits for threat and
    in view, then sin, cos and distance; target the env's labels (model.get_threat_label,
    threat -1 unknown). Cross-entropy on threat and in view over the known steps, squared
    error on the angle and distance over the steps with a monster in view. Returns the loss
    (None with nothing known) and [known, threat right, view right, angle error in degrees
    summed over the in-view steps, in-view steps]."""
    known = target[:, 0] >= 0
    if not known.any():
        return None, None
    o, t = out[known], target[known]
    bce = nn.functional.binary_cross_entropy_with_logits
    loss = bce(o[:, 0], t[:, 0]) + bce(o[:, 1], t[:, 1])
    view = t[:, 1] > 0.5
    err = 0.0
    if view.any():
        loss = loss + (o[view, 2:] - t[view, 2:]).pow(2).sum(1).mean()
        with torch.no_grad():
            d = torch.atan2(o[view, 2], o[view, 3]) - torch.atan2(t[view, 2], t[view, 3])
            err = torch.rad2deg(torch.atan2(d.sin(), d.cos())).abs().sum().item()
    with torch.no_grad():
        right = ((o[:, 0] > 0) == (t[:, 0] > 0.5)).float().sum().item()
        vright = ((o[:, 1] > 0) == view).float().sum().item()
    return loss, [int(known.sum()), right, vright, err, int(view.sum())]


def entropy_loss(ent_s: torch.Tensor, args, max_ent: torch.Tensor | None = None) -> torch.Tensor:
    """The loss's entropy term from each sample's entropy: with --ent-target,
    a floor (only states below it pay); else the plain bonus. The floor is
    --ent-target times the sample's highest possible entropy, max_ent = ln
    of the actions it could take (2026-11-20; default every action; since
    2026-11-28 the per-key head's MAX_ENT, N_ACTIONS * ln 2): one
    rule for every sample (an absolute floor before, 2.5 nats; the combat
    drill's action mask, 2026-11-20, had 6 actions, so ln 6)."""
    if ent_s.numel() == 0:
        return torch.zeros((), device=ent_s.device)
    target = getattr(args, "ent_target", 0.0)
    if target > 0:
        if max_ent is None:
            # max_ent = torch.full_like(ent_s, float(np.log(len(ACTIONS))))   (one softmax, before 2026-11-28)
            max_ent = torch.full_like(ent_s, MAX_ENT)
        return args.ent_coef * torch.relu(target * max_ent - ent_s).mean()
    return -args.ent_coef * ent_s.mean()


def _policy_epochs(policy, optimizer, ref, args, device, seqs, obs, priv, act, old_lp, adv, ret,
                   stats, gun=None, prox_lp=None, threat=None, center=None) -> int:
    """The epochs of policy_update(); returns the optimizer steps skipped for
    a non-finite loss or gradient norm (so a blow-up never reaches the
    weights). seqs: the batch's training sequences (seq_idx, seq_mask, h0;
    build_batch), what the minibatches are drawn as (2026-12-13; steps before):
    --minibatch and --micro-batch count steps, SEQ_LEN a sequence.
    prox_lp (decoupled PPO, --overlap): the clip is centred on the proximal
    policy instead of the one that played, and the playing-to-proximal
    importance weight (capped at IW_MAX) corrects for the batch being older.
    center: the logits [N, N_ACTIONS] the clip is centred on (the proximal policy's, or the
    playing one's), for approx_kl, KL(center || current) exactly (2026-12-19)."""
    nonfinite = 0
    if prox_lp is not None:
        iw = (prox_lp - old_lp).exp().clamp(max=IW_MAX)
        old_lp = prox_lp
    else:
        iw = None
    aux_coef = getattr(args, "aux_gun_coef", 0.0)
    threat_coef = getattr(args, "aux_threat_coef", 0.0) if threat is not None else 0.0
    seq_idx, seq_mask, h0 = seqs
    n_seq = len(seq_idx)
    per_mb = max(1, args.minibatch // SEQ_LEN)
    per_micro = max(1, (getattr(args, "micro_batch", 0) or args.minibatch) // SEQ_LEN)
    for _ in range(args.epochs):
        perm = torch.randperm(n_seq)
        for start in range(0, n_seq, per_mb):
            cidx = perm[start:start + per_mb]
            n_mb = int(seq_mask[cidx].sum())
            # One optimizer step per minibatch, its gradient accumulated
            # over --micro-batch pieces (GPU memory): each piece's means
            # are weighted by its share, so the sum is the minibatch's.
            optimizer.zero_grad(set_to_none=True)
            sums = dict.fromkeys(("pg", "v", "ent", "kl", "clip", "ref_kl", "loss"), 0.0)
            gun_sums, gun_n = [0.0, 0.0], 0
            th_sums, th_n, th_view = [0.0, 0.0, 0.0, 0.0], 0, 0   # loss, threat right, view right, angle error
            for m0 in range(0, len(cidx), per_micro):
                sub_c = cidx[m0:m0 + per_micro]
                rows, mask = seq_idx[sub_c], seq_mask[sub_c]
                sub_idx = rows[mask]                       # the real steps, in the sequences' order
                w = len(sub_idx) / n_mb
                mb_obs = obs[rows].to(device, non_blocking=True)      # [sequences, SEQ_LEN, C, H, W]
                mb_priv = priv[rows].to(device, non_blocking=True)
                mb_h0 = h0[sub_c].to(device, non_blocking=True)
                md = mask.to(device)
                gl = tl = None
                # if aux_coef > 0 and gun is not None:   (before the threat head, 2026-12-16)
                #     logits, value, gl = policy.forward_seq(mb_obs, mb_priv, mb_h0, aux=True)
                #     gl = gl[md]
                if (aux_coef > 0 and gun is not None) or threat_coef > 0:
                    logits, value, gl, tl = policy.forward_seq(mb_obs, mb_priv, mb_h0, aux=True)
                    gl, tl = (gl[md] if aux_coef > 0 and gun is not None else None), (tl[md] if threat_coef > 0 else None)
                else:
                    logits, value = policy.forward_seq(mb_obs, mb_priv, mb_h0)
                logits, value = logits[md], value[md]
                lp = action_logp(logits, act[sub_idx])
                ratio = (lp - old_lp[sub_idx]).exp()
                a = adv[sub_idx]
                # Token-level mean over the minibatch: the 1/sum|o_i| of
                # SPEC.md §7.1, estimated per minibatch.
                # pg = -torch.min(ratio * a, ratio.clamp(1 - args.clip, 1 + args.clip) * a).mean()   (before decoupled PPO, 2026-12-13)
                pg = -torch.min(ratio * a, ratio.clamp(1 - args.clip, 1 + args.clip) * a)
                pg = (pg if iw is None else iw[sub_idx] * pg).mean()
                ent_s = action_entropy(logits)
                ent = ent_s.mean()
                v_loss = 0.5 * (value - ret[sub_idx]).pow(2).mean()
                loss = pg + entropy_loss(ent_s, args) + args.vf_coef * v_loss
                if gl is not None:
                    # the auxiliary gun head (2026-11-28): cross-entropy on the
                    # samples whose gun is known
                    g = gun[sub_idx]
                    known = g >= 0
                    if known.any():
                        g_loss = nn.functional.cross_entropy(gl[known], g[known])
                        loss = loss + aux_coef * g_loss
                        k = int(known.sum())
                        gun_sums[0] += g_loss.item() * k
                        gun_sums[1] += (gl[known].argmax(1) == g[known]).float().sum().item()
                        gun_n += k
                if tl is not None:
                    th_loss, th_stats = threat_loss(tl, threat[sub_idx])
                    if th_loss is not None:
                        loss = loss + threat_coef * th_loss
                        k = th_stats[0]
                        th_sums[0] += th_loss.item() * k
                        th_sums[1] += th_stats[1]
                        th_sums[2] += th_stats[2]
                        th_sums[3] += th_stats[3]
                        th_n += k
                        th_view += th_stats[4]
                if ref is not None and args.beta > 0:
                    with torch.no_grad():   # from zeros: its own state isn't recorded (2026-12-13)
                        ref_logits = ref.forward_seq(mb_obs, mb_priv, ref.initial_state(len(sub_c), device))[0][md]
                    # kl = sum p (log p - log p_ref) over the softmax, before 2026-11-28
                    kl = torch.distributions.kl_divergence(action_dist(logits), action_dist(ref_logits)).sum(1).mean()
                    loss = loss + args.beta * kl
                    sums["ref_kl"] += w * kl.item()
                (w * loss).backward()
                with torch.no_grad():
                    log_ratio = lp - old_lp[sub_idx]
                    # sums["kl"] += w * ((log_ratio.exp() - 1) - log_ratio).mean().item()   (sampled, before 2026-12-19)
                    sums["kl"] += w * action_kl(center[sub_idx], logits).mean().item()
                    sums["clip"] += w * ((ratio - 1).abs() > args.clip).float().mean().item()
                sums["pg"] += w * pg.item()
                sums["v"] += w * v_loss.item()
                sums["ent"] += w * ent.item()
                sums["loss"] += w * loss.item()
            # Clipped apart (2026-11-20; one clip over every parameter
            # before): the value head (its loss is unnormalized returns,
            # thousands) and the rest (trunk and policy head), each to
            # --max-grad-norm, so the value error no longer scales the
            # policy's step down (its norm was ~38 against the policy's
            # ~0.13: the policy moved ~250x less than the clip allows).
            # The norms are before clipping; grad_norm is the whole
            # gradient's, as before (the health checks judge it).
            vids = {id(q) for q in policy.value_head.parameters()}
            pgn = nn.utils.clip_grad_norm_([q for q in policy.parameters() if id(q) not in vids],
                                           args.max_grad_norm).item()
            vgn = nn.utils.clip_grad_norm_(list(policy.value_head.parameters()), args.max_grad_norm).item()
            gn = (pgn ** 2 + vgn ** 2) ** 0.5
            sq = [pgn ** 2, vgn ** 2]
            if not (np.isfinite(gn) and np.isfinite(sums["loss"])):
                nonfinite += 1
                optimizer.zero_grad(set_to_none=True)
                continue
            optimizer.step()
            stats["grad_norm"].append(gn)
            stats["pg_grad_norm"].append(sq[0] ** 0.5)
            stats["v_grad_norm"].append(sq[1] ** 0.5)
            stats["approx_kl"].append(sums["kl"])
            stats["clipfrac"].append(sums["clip"])
            stats["pg_loss"].append(sums["pg"])
            stats["v_loss"].append(sums["v"])
            stats["entropy"].append(sums["ent"])
            if gun_n:
                stats["gun_loss"].append(gun_sums[0] / gun_n)
                stats["gun_acc"].append(gun_sums[1] / gun_n)
            if th_n:
                stats["threat_loss"].append(th_sums[0] / th_n)
                stats["threat_acc"].append(th_sums[1] / th_n)
                stats["view_acc"].append(th_sums[2] / th_n)
                if th_view:
                    stats["threat_dir_err"].append(th_sums[3] / th_view)
            if ref is not None and args.beta > 0:
                stats["ref_kl"].append(sums["ref_kl"])
    return nonfinite


# The relative gradient check (training_health): the median of the last
# GRAD_WINDOW healthy updates' gradient_norm_max, used once GRAD_WARMUP of
# them exist. Over 1,169 updates of one run (unscaled advantages) the
# largest spike was 25x that median, and clipping made it harmless.
GRAD_WINDOW = 50
GRAD_WARMUP = 20


def redundant_pairs(cos_hist: dict[str, list[float]], args) -> dict[str, float]:
    """Reward-term pairs whose gradient cosine (term_grad_cosines) averages
    --redundant-cos or more over the last --redundant-window checks
    (2026-11-20): candidates for merging, pair -> mean. A warning only:
    terms with different purposes can point the same way for a while."""
    win, thr = getattr(args, "redundant_window", 0), getattr(args, "redundant_cos", 2.0)
    if win <= 0:
        return {}
    return {pair: float(np.mean(cs[-win:])) for pair, cs in (cos_hist or {}).items()
            if len(cs) >= win and np.mean(cs[-win:]) >= thr}


def training_health(upd: dict, args, recent: list[float] | None = None,
                    cos_hist: dict[str, list[float]] | None = None) -> str | None:
    """Why training must stop after this update, or None if it's healthy:
    - exploding gradient: an optimizer step had a non-finite loss or
      gradient (skipped); the gradient norm before clipping went past
      --stop-grad-ratio times the median of the last GRAD_WINDOW healthy
      updates (`recent`, once it holds GRAD_WARMUP of them: a resumed run
      starts the history again); or past --stop-grad-norm;
    - ReLU collapse: at least --stop-dead-units of the trunk's last-layer
      units never fired on the whole batch (a dead unit gets no gradient
      and never comes back; with all of them dead the policy ignores the
      screen and only its biases still learn);
    - reward conflict (2026-11-19): two reward terms' policy gradients
      point apart: their cosine (term_grad_cosines), averaged over the
      last --conflict-window checks (`cos_hist`, pair -> cosines), is
      below --stop-conflict (-1: off).
    A threshold of 0 turns that check off."""
    if upd.get("nonfinite_steps", 0):
        return (f"exploding gradient: {upd['nonfinite_steps']} optimizer steps had a non-finite "
                "loss or gradient (skipped)")
    gmax = upd.get("grad_norm_max")
    ratio = getattr(args, "stop_grad_ratio", 0)
    if ratio > 0 and gmax is not None and recent is not None and len(recent) >= GRAD_WARMUP:
        med = float(np.median(recent[-GRAD_WINDOW:]))
        if gmax > ratio * med:
            return (f"exploding gradient: gradient norm {gmax:.3g} before clipping, "
                    f"{gmax / med:.0f}x the median of the last {min(len(recent), GRAD_WINDOW)} "
                    f"updates ({med:.3g}; --stop-grad-ratio {ratio:g})")
    if args.stop_grad_norm > 0 and gmax is not None and gmax > args.stop_grad_norm:
        return (f"exploding gradient: gradient norm {gmax:.3g} before clipping "
                f"(--stop-grad-norm {args.stop_grad_norm:g})")
    win = getattr(args, "conflict_window", 0)
    worst = None
    for pair, cs in (cos_hist or {}).items():
        if win > 0 and len(cs) >= win and (worst is None or np.mean(cs[-win:]) < worst[1]):
            worst = (pair, float(np.mean(cs[-win:])))
    if worst is not None and worst[1] < getattr(args, "stop_conflict", -1.0):
        return (f"reward conflict: {worst[0].replace('|', ' and ')} have a gradient cosine of "
                f"{worst[1]:.3f} averaged over the last {win} checks (--stop-conflict "
                f"{args.stop_conflict:g})")
    dead = upd.get("dead_units")
    if args.stop_dead_units > 0 and dead is not None and dead >= args.stop_dead_units:
        return (f"ReLU collapse: {dead:.0%} of the trunk's last-layer units never fired on this "
                f"batch (--stop-dead-units {args.stop_dead_units:g})")
    return None


def train_metrics(recs: list[dict], n_groups: int, collapsed: int) -> dict:
    """Rollout statistics for one update. Adds per-IWAD sectors and exit
    rate when the rollouts cover more than one IWAD (recs carry "iwad")."""
    # acts = np.bincount(np.concatenate([np.asarray(r["act"], dtype=np.int64) for r in recs]),
    #                    minlength=len(ACTIONS))   (the old table's indices, until 2026-12-28)
    on = unpack_actions(torch.as_tensor(np.concatenate([np.asarray(r["act"], dtype=np.int64) for r in recs]))).numpy()
    m = {"steps": sum(r["len"] for r in recs), "tics": sum(r["rollout_tics"] for r in recs),
         "return": float(np.mean([r["ret"] for r in recs])),
         "return_std": float(np.std([r["ret"] for r in recs])),
         "sectors": float(np.mean([r["sectors_gained"] for r in recs])),
         "exit_rate": float(np.mean([r["exit"] for r in recs])),
         "death_rate": float(np.mean([r["death"] for r in recs])),
         "key_rate": float(np.mean([r.get("key", False) for r in recs])),
         "items_spawned": int(sum(r.get("items", [0, 0])[0] for r in recs)),
         "items_picked": int(sum(r.get("items", [0, 0])[1] for r in recs)),
         "waypoints_set": int(sum(r.get("waypoints", [0, 0])[0] for r in recs)),
         "waypoints_reached": int(sum(r.get("waypoints", [0, 0])[1] for r in recs)),
         # Combat (2026-11-18): the fighting rollouts' shots, hits, kills, damage dealt.
         "combat_rollouts": int(sum(r.get("combat", [0])[0] for r in recs)),
         "shots": int(sum(r.get("combat", [0, 0])[1] for r in recs)),
         "hits": int(sum(r.get("combat", [0, 0, 0])[2] for r in recs)),
         "kills": int(sum(r.get("combat", [0, 0, 0, 0])[3] for r in recs)),
         "damage_dealt": float(sum(r.get("combat", [0, 0, 0, 0, 0])[4] for r in recs)),
         "combat_death_rate": float(np.mean([r["death"] for r in recs if r.get("combat", [0])[0]] or [0.0])),
         "collapsed_share": collapsed / max(n_groups, 1),
         # each action's share of the steps it was on (2026-12-28; a share per old table entry before)
         "action_share": {a: round(float(x), 3) for a, x in zip(ACTIONS, on.mean(0) if len(on) else np.zeros(N_ACTIONS))}}
    fs = np.sum([r.get("fire_stats", [0, 0, 0, 0]) for r in recs], axis=0)
    if fs[0]:
        m["fire_seen"] = float(fs[1] / fs[0])      # P(fire | a monster on screen)
    if fs[2]:
        m["fire_blind"] = float(fs[3] / fs[2])     # P(fire | none on screen): blind firing
    # Accuracy by gun (2026-11-24; fire_on / fire_off before, the press rate on
    # and off target with a monster in sight): hits / shots of the rollouts that
    # had each gun -- a hitscan shot that hurt a monster at once, a projectile
    # that hurt any.
    shots_by, hits_by = {}, {}
    for r in recs:
        g, c = GUN_NAMES.get(r.get("gun")), r.get("combat", [0, 0, 0])
        if g is not None and c[1]:
            shots_by[g] = shots_by.get(g, 0) + c[1]
            hits_by[g] = hits_by.get(g, 0) + c[2]
    m["acc"] = {g: round(hits_by[g] / shots_by[g], 3) for g in sorted(shots_by)}
    m["acc_shots"] = shots_by
    # Projectiles (2026-11-22): split out of hit, which became hitscan only;
    # proj is monsters hit per projectile fired (splash can hit several).
    pst = np.sum([r.get("proj_stats", [0, 0, 0]) for r in recs], axis=0)
    m["proj_fired"], m["proj_hits"] = int(pst[0]), int(pst[2])
    m["hitscan_shots"] = m["shots"] - int(pst[0])
    m["hitscan_hits"] = m["hits"] - int(pst[1])
    if any("frontier" in r for r in recs):
        m["frontier_share"] = float(np.mean([bool(r.get("frontier")) for r in recs]))
    if recs and recs[0].get("frontier_saved"):
        m["frontier_saved"] = recs[0]["frontier_saved"]
    if recs and recs[0].get("eval_frontier_saved"):      # the eval drill's (2026-12-18)
        m["eval_frontier_saved"] = recs[0]["eval_frontier_saved"]
    if recs and recs[0].get("groups"):
        m["groups"] = recs[0]["groups"]       # the maps the groups played (MapRotation)
    labels = sorted({r["iwad"] for r in recs if "iwad" in r})
    if len(labels) > 1:
        for w in labels:
            rs = [r for r in recs if r.get("iwad") == w]
            m[f"sectors_{w}"] = float(np.mean([r["sectors_gained"] for r in rs]))
            m[f"exit_rate_{w}"] = float(np.mean([r["exit"] for r in rs]))
    return m


def print_train(it: int, m: dict, upd: dict, extra: str = "") -> None:
    print(f"[it {it:5d}] ret {m['return']:7.2f} sectors {m['sectors']:5.2f} exit {m['exit_rate']:.2f}"
          + (f" front {m['frontier_share']:.2f}" if "frontier_share" in m else "")
          + (f" wp {m['waypoints_reached'] / m['waypoints_set']:.2f}" if m.get("waypoints_set") else "")
          + (f" items {m['items_picked'] / m['items_spawned']:.2f}" if m.get("items_spawned") else "")
          + (f" kills {m['kills']}" if m.get("shots") else "")
          # + (f" hit {m['hits'] / m['shots']:.2f}" ...) before 2026-11-22: projectiles too
          + (f" hit {m['hitscan_hits'] / m['hitscan_shots']:.2f}" if m.get("hitscan_shots") else "")
          + (f" proj {m['proj_hits'] / m['proj_fired']:.2f}" if m.get("proj_fired") else "")
          # + (f" aim {m.get('fire_on', 0):.2f}/{m.get('fire_off', 0):.2f}" ...) until 2026-11-24
          # + ("".join(f" {g} {v:.2f}" for g, v in m["acc"].items()) ...) 2026-11-24: too much; acc stays in metrics.jsonl
          + (f" dead {upd['dead_units']:.2f}" if "dead_units" in upd else "")
          + (f" gun {upd['gun_acc']:.2f}" if "gun_acc" in upd else "")
          + (f" threat {upd['threat_acc']:.2f}/{upd['view_acc']:.2f}" if "threat_acc" in upd else "")
          + (f" dir {upd['threat_dir_err']:.0f}deg" if "threat_dir_err" in upd else "")
          + (" cos min {} {:.3f}".format(*min(upd["term_cos"].items(), key=lambda kv: kv[1]))
             if upd.get("term_cos") else "")
          + (f" collapsed {m['collapsed_share']:.2f} steps {m['steps']}")
          + (f" ent {upd.get('entropy', float('nan')):.3f} kl {upd.get('approx_kl', float('nan')):.4f}")
          + extra)


def _share(text: str) -> float:
    """--ent-target: a share of the highest possible entropy, 0..1 (an
    absolute floor in nats before 2026-11-20: 2.5 is now 0.62)."""
    v = float(text)
    if not 0.0 <= v <= 1.0:
        raise argparse.ArgumentTypeError(f"{v:g} is not a share in 0..1 (since 2026-11-20 --ent-target is a share "
                                         f"of the highest possible entropy; the old 2.5 nats is 0.62)")
    return v


class _Given(argparse.Action):
    """Stores the value and marks it given (args.<dest>_given)."""
    def __call__(self, parser, ns, values, option_string=None):
        setattr(ns, self.dest, values)
        setattr(ns, self.dest + "_given", True)


def add_learn_args(p) -> None:
    """Optimizer and checkpoint arguments shared with train.py."""
    p.add_argument("--iterations", type=int, default=1000)
    # p.add_argument("--lr", type=float, default=2.5e-4)
    # p.add_argument("--lr", type=float, default=1.5e-4, action=_Given,   # 2026-12-06: KL had climbed to 0.020, clipfrac 0.20 (2.5e-4 before)
    #                help="Adam step size (default 1.5e-4; a resumed run keeps its checkpoint's unless given)")
    # p.add_argument("--lr", type=float, default=7e-5, action=_Given,   # 2026-12-15: the lr stage1 has run at; KL 0.030, clipfrac 0.25 even there (1.5e-4 before)
    #                help="Adam step size (default 7e-5; a resumed run keeps its checkpoint's unless given)")
    p.add_argument("--lr", type=float, default=5e-5, action=_Given,   # 2026-12-17, the user's: the lr stage1 has run at since 2026-12-16 (7e-5 before)
                   help="Adam step size (default 5e-5; a resumed run keeps its checkpoint's unless given)")
    # p.add_argument("--epochs", type=int, default=4)
    p.add_argument("--epochs", type=int, default=3)   # 2026-11-27: at 4 the clip fraction reached 0.4 and accuracy oscillated (4 before)
    p.add_argument("--minibatch", type=int, default=4096,   # 8192 before 2026-11-20
                   help="samples per optimizer step (default 4096 since 2026-11-20, for a KL of about 0.001 at 8192; 8192 before: with a decision every tic a batch is 20,000-70,000 samples, and every step is clipped to the same size by --max-grad-norm, so the policy moves by about the number of steps per update; 2048 made about 100 steps and a KL of about 0.1)")
    p.add_argument("--micro-batch", type=int, default=2048,
                   help="samples per forward/backward pass on the GPU; a --minibatch's gradient is "
                        "accumulated over pieces this size before its one optimizer step, so the "
                        "update is the same, only the memory changes (0: the whole minibatch at once; "
                        "8192 at 160x100 ran out of 16 GB)")
    p.add_argument("--clip", type=float, default=0.2)
    p.add_argument("--ent-coef", type=float, default=0.1)   # 0.01 before 2026-11-19, as a plain bonus
    p.add_argument("--ent-target", type=_share, default=0.35,   # 0.55 until the per-key head (2026-11-28): 0.55 * ln 56 = 2.2 nats then, 0.35 * 9 ln 2 = 2.2 now; 0.62 before 2026-11-23 (entropy sat on the floor, accuracy flat); 2.5 nats (absolute) before 2026-11-20; 1.0 before 2026-11-19
                   help="entropy floor per state, as a share of its highest possible entropy (the per-key head, "
                        "2026-11-28: every key a coin flip, 9 ln 2 = 6.2 nats; ln 56 before): --ent-coef then weighs "
                        "max(0, target * max entropy - entropy), so only states below it are pushed back up "
                        "(default 0.35: 2.2 nats, the old head's 0.55; "
                        "0: the plain bonus on all states, which wants a smaller "
                        "--ent-coef, e.g. 0.01)")
    p.add_argument("--vf-coef", type=float, default=0.5)
    p.add_argument("--aux-threat-coef", type=float, default=0.1,
                   help="weight of the auxiliary threat head's loss (2026-12-16): from the GRU's state, whether a "
                        "monster shows within EnvConfig.threat_dist or the red flash of monster damage, and the "
                        "monster's direction and distance; training only, never a policy input (0: off)")
    p.add_argument("--aux-gun-coef", type=float, default=0.1,
                   help="weight of the auxiliary gun head's loss (2026-11-28): naming the ready gun from the "
                        "frame features, so the trunk encodes it; training only, never a policy input (0: off)")
    p.add_argument("--max-grad-norm", type=float, default=0.5,
                   help="gradient norm limit per optimizer step, applied to the value head and to the rest (trunk and policy head) apart since 2026-11-20 (one limit over both before)")
    p.add_argument("--stop-dead-units", type=float, default=0.5,
                   help="stop training (no save, no upload) when this share of the trunk's last-layer "
                        "units never fire on a batch: ReLU collapse (0: off)")
    p.add_argument("--stop-grad-ratio", type=float, default=100.0,
                   help="stop training (no save, no upload) when the gradient norm before clipping "
                        "goes past this many times the median of the last 50 updates: an exploding "
                        "gradient (0: off; a non-finite one always stops)")
    p.add_argument("--stop-grad-norm", type=float, default=0.0,
                   help="also stop when the gradient norm before clipping goes past this absolute "
                        "value (0: off, the default)")
    p.add_argument("--conflict-every", type=int, default=10,
                   help="every this many updates, the cosine similarity of each pair of reward terms' "
                        "policy gradients (metrics term_cos; 0: off)")
    p.add_argument("--conflict-samples", type=int, default=4096,
                   help="batch samples the reward-term gradients are taken on")
    p.add_argument("--conflict-window", type=int, default=10,   # 5, then 14, before 2026-11-20
                   help="checks a pair's cosine is averaged over before --stop-conflict judges it "
                        "(10 at --conflict-every 10: 100 updates)")
    p.add_argument("--stop-conflict", type=float, default=-0.5,   # -0.1 before 2026-11-20
                   help="stop training (no save, no upload) when two reward terms' gradient cosine, "
                        "averaged over --conflict-window checks, is below this (-1: never)")
    p.add_argument("--redundant-cos", type=float, default=0.9,
                   help="warn (never stop) when two reward terms' gradient cosine averages this or more over "
                        "--redundant-window checks: likely redundant, candidates to merge (2026-11-20)")
    p.add_argument("--redundant-window", type=int, default=30,
                   help="checks the redundancy warning averages over (30 at --conflict-every 10: 300 "
                        "updates; 0: off)")
    p.add_argument("--norm-adv", action=argparse.BooleanOptionalAction, default=True,
                   help="scale each batch's advantages to a standard deviation of 1 (no mean shift), "
                        "so their size doesn't follow the rollout length")
    p.add_argument("--chain-horizon", type=float, default=3.0,
                   help="seconds over which a chained reward's credit to the steps before it fades "
                        "(process advantage: e^-3, 5%%, by then; 0: no decay, every later reward counts "
                        "in full, as before 2026-11-28)")
    p.add_argument("--gamma-tic", type=float, default=0.999,
                   help="per-tic discount for value targets (0.999 ~ 30 s horizon)")
    p.add_argument("--beta", type=float, default=0.0, help="KL weight to --ref (0: no reference policy)")
    p.add_argument("--ref", default=None, help="reference policy checkpoint (e.g. a behavior clone)")
    p.add_argument("--init", default=None, help="initialize weights from a checkpoint (new run)")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")


def require_obs_size(path: str, size: tuple[int, int], what: str, depth: bool = DEFAULT_OBS_DEPTH) -> None:
    """Stop unless the checkpoint at path was trained at this --obs-size, and
    with depth or without it as this run is."""
    ckpt = torch.load(path, map_location="cpu", weights_only=False)
    own = checkpoint_obs_size(ckpt)
    if own != tuple(size):
        raise SystemExit(f"{what} {path} was trained at {own[0]}x{own[1]}, this run is {size[0]}x{size[1]}")
    if checkpoint_obs_depth(ckpt) != depth:
        raise SystemExit(f"{what} {path} was trained {'with' if not depth else 'without'} depth, "
                         f"this run is {'with' if depth else 'without'} it")


def setup_learner(args, run_dir: Path, device: torch.device, sampler: np.random.Generator | None = None):
    """Policy, optimizer and reference policy, resumed from the newest
    checkpoint in run_dir or initialized from --init. Returns (policy,
    optimizer, ref, start_it, total_steps, total_tics, run_id)."""
    ckpt = load_latest_checkpoint(run_dir)
    # The observation size (--obs-size): a resumed run keeps its own;
    # another size can't load its weights, so asking for one stops.
    asked = getattr(args, "obs_size", None)
    if ckpt is not None:
        own = checkpoint_obs_size(ckpt)
        if asked is not None and tuple(asked) != own:
            raise SystemExit(f"--obs-size {asked[0]}x{asked[1]}: {run_dir} was trained at {own[0]}x{own[1]}; "
                             f"start a new --run-dir for another size")
        args.obs_size = own
        # Depth too (2026-11-22): a resumed run keeps its own.
        args.obs_depth = checkpoint_obs_depth(ckpt)
        if args.obs_depth != DEFAULT_OBS_DEPTH:
            print(f"[ckpt] {run_dir} was trained {'with' if args.obs_depth else 'without'} depth: it keeps that "
                  f"(new runs: {'with' if DEFAULT_OBS_DEPTH else 'without'}; start a new --run-dir for those)")
        # The map too (2026-12-03).
        args.obs_map = checkpoint_obs_map(ckpt)
        if args.obs_map != DEFAULT_OBS_MAP:
            print(f"[ckpt] {run_dir} was trained {'with' if args.obs_map else 'without'} the map: it keeps that "
                  f"(new runs: {'with' if DEFAULT_OBS_MAP else 'without'}; start a new --run-dir for those)")
        if not checkpoint_impala(ckpt):    # 2026-12-13: Nature's convs and no GRU before
            raise SystemExit(f"{run_dir} is from before the IMPALA CNN and GRU (2026-12-13), which doesn't load: "
                             "start a new --run-dir")
        # The stack too (2026-12-04), and its offsets (2026-12-06): --obs-offsets converts.
        own_offsets = checkpoint_obs_offsets(ckpt)
        asked_offsets = getattr(args, "obs_offsets", None)
        args.obs_offsets = tuple(asked_offsets) if asked_offsets is not None else own_offsets
        args.obs_frames = len(args.obs_offsets)
        # The frames with gray too (2026-12-11): --obs-gray converts; else its own, of the frames still stacked.
        own_gray = checkpoint_obs_gray(ckpt)
        asked_gray = getattr(args, "obs_gray", None)
        args.obs_gray = (tuple(asked_gray) if asked_gray is not None
                         else args.obs_offsets if set(own_gray) >= set(own_offsets)    # every frame's, as before
                         else tuple(o for o in own_gray if o in args.obs_offsets) or (0,))
        if not set(args.obs_gray) <= set(args.obs_offsets):
            raise SystemExit(f"--obs-gray {args.obs_gray}: not all of them in the stack {args.obs_offsets}")
        # if args.obs_offsets != own_offsets:   (offsets alone, until 2026-12-11)
        if args.obs_offsets != own_offsets or args.obs_gray != own_gray:
            print(f"[ckpt] {run_dir} was trained on frames {own_offsets} back (gray {own_gray}): converting its "
                  f"first conv to {args.obs_offsets} (gray {args.obs_gray})")
            # ckpt["policy"] = convert_stack_weights(ckpt["policy"], own_offsets, args.obs_offsets, args.obs_depth)
            ckpt["policy"] = convert_stack_weights(ckpt["policy"], own_offsets, args.obs_offsets, args.obs_depth,
                                                   own_gray, args.obs_gray)
        elif args.obs_offsets != DEFAULT_OBS_OFFSETS or args.obs_gray != DEFAULT_OBS_GRAY:
            print(f"[ckpt] {run_dir} was trained on frames {args.obs_offsets} back (gray {args.obs_gray}): it keeps "
                  f"that (new runs: {DEFAULT_OBS_OFFSETS}, gray {DEFAULT_OBS_GRAY}; --obs-offsets / --obs-gray convert)")
        args.feat_norm = checkpoint_feat_norm(ckpt)   # its own (2026-12-13; none before)
        if args.obs_map and DEFAULT_MAP_FINE and not checkpoint_map_fine(ckpt):
            print(f"[ckpt] {run_dir} has the coarse map encoder: the fine one (2026-12-15) starts fresh, "
                  f"its output at zero")
    else:
        args.obs_size = tuple(asked) if asked is not None else DEFAULT_OBS_SIZE
        args.obs_depth = DEFAULT_OBS_DEPTH
        args.obs_map = DEFAULT_OBS_MAP
        args.obs_offsets = tuple(getattr(args, "obs_offsets", None) or DEFAULT_OBS_OFFSETS)
        args.obs_frames = len(args.obs_offsets)
        args.obs_gray = tuple(getattr(args, "obs_gray", None) or DEFAULT_OBS_GRAY)
        if not set(args.obs_gray) <= set(args.obs_offsets):
            raise SystemExit(f"--obs-gray {args.obs_gray}: not all of them in the stack {args.obs_offsets}")
        args.feat_norm = DEFAULT_FEAT_NORM
    # policy = Policy(obs_size=args.obs_size, depth=args.obs_depth, map=args.obs_map, offsets=args.obs_offsets,
    #                 gray=args.obs_gray).to(device)   (before the feature norm, 2026-12-13)
    policy = Policy(obs_size=args.obs_size, depth=args.obs_depth, map=args.obs_map, offsets=args.obs_offsets,
                    gray=args.obs_gray, feat_norm=args.feat_norm, map_fine=DEFAULT_MAP_FINE,
                    map_norm=DEFAULT_MAP_NORM).to(device)
    # optimizer = torch.optim.Adam(policy.parameters(), lr=args.lr, eps=1e-5)   (one group, before 2026-11-28)
    optimizer = make_optimizer(policy, args.lr)
    random.seed(args.seed)
    np.random.seed(args.seed)
    torch.manual_seed(args.seed)
    start_it, total_steps, total_tics = 0, 0, 0
    run_id = uuid.uuid4().hex[:8]
    if ckpt is not None:
        if fresh := load_policy_weights(policy, ckpt["policy"]):
            print(f"[ckpt] not in the checkpoint or reshaped, starting fresh: {', '.join(fresh)}")
        if policy.map_norm is not None and any(k.startswith(MAP_NORM_PREFIX) for k in fresh):
            policy.map_norm_calib = True    # its gains from the first batch acted on (2026-12-15)
            print("[ckpt] the map norm (2026-12-15) is new: its gains are set from the first batch's maps")
        load_optimizer_state(optimizer, ckpt["optimizer"])
        if getattr(args, "lr_given", False):   # else the lr saved with the Adam state
            for g in optimizer.param_groups:
                # g["lr"] = args.lr   (one lr for every group, before the map norm's, 2026-12-15)
                g["lr"] = args.lr * g.get("lr_mult", 1.0)
        restore_rng(ckpt["rng"], sampler)
        start_it = ckpt["iteration"] + 1
        total_steps, total_tics = ckpt["total_steps"], ckpt["total_tics"]
        run_id = ckpt["run_id"]
        if ckpt.get("ref") != args.ref:
            print(f"[ckpt] warning: reference policy changed ({ckpt.get('ref')} -> {args.ref})")
    elif args.init:
        require_obs_size(args.init, args.obs_size, "--init", args.obs_depth)
        init_ck = torch.load(args.init, map_location="cpu", weights_only=False)
        init_w = init_ck["policy"]
        if not checkpoint_impala(init_ck):    # 2026-12-13
            raise SystemExit(f"--init {args.init}: from before the IMPALA CNN and GRU (2026-12-13), which doesn't load")
        # if fresh := load_policy_weights(policy, load_weights(args.init)):   (before 2026-12-12)
        if fresh := load_policy_weights(policy, init_w):
            print(f"[init] not in {args.init} or reshaped, starting fresh: {', '.join(fresh)}")
        if policy.map_norm is not None and any(k.startswith(MAP_NORM_PREFIX) for k in fresh):
            policy.map_norm_calib = True    # as a resumed run's (2026-12-15)
        print(f"[init] weights from {args.init}")
    args.lr = optimizer.param_groups[0]["lr"]   # the one in use, for config.json
    ref = None
    if args.ref:
        require_obs_size(args.ref, args.obs_size, "--ref", args.obs_depth)
        ref_ck = torch.load(args.ref, map_location="cpu", weights_only=False)
        if not checkpoint_impala(ref_ck):
            raise SystemExit(f"--ref {args.ref}: from before the IMPALA CNN and GRU (2026-12-13), which doesn't load")
        # ref = Policy(obs_size=args.obs_size, depth=args.obs_depth, map=args.obs_map, offsets=args.obs_offsets,
        #              gray=args.obs_gray).to(device)   (before the feature norm, 2026-12-13)
        ref = Policy(obs_size=args.obs_size, depth=args.obs_depth, map=args.obs_map, offsets=args.obs_offsets,
                     gray=args.obs_gray, feat_norm=checkpoint_feat_norm(ref_ck),
                     map_fine=checkpoint_map_fine(ref_ck),
                     map_norm=checkpoint_map_norm(ref_ck)).to(device)   # its own norms and map encoder
        ref_w = ref_ck["policy"]
        if "obs_offsets" in ref_ck or "obs_gray" in ref_ck:    # its own stack (2026-12-11)
            ref_off, ref_gray = checkpoint_obs_offsets(ref_ck), checkpoint_obs_gray(ref_ck)
            if (ref_off, ref_gray) != (args.obs_offsets, args.obs_gray):
                ref_w = convert_stack_weights(ref_w, ref_off, args.obs_offsets, args.obs_depth, ref_gray, args.obs_gray)
        elif ref_w[FIRST_CONV].shape[1] != ref.trunk[0].conv.weight.shape[1]:    # the last N decisions' stack
            n_ref = ref_w[FIRST_CONV].shape[1] // (2 if args.obs_depth else 1)
            ref_w = convert_stack_weights(ref_w, stack_offsets(n_ref), args.obs_offsets, args.obs_depth,
                                          None, args.obs_gray)
        load_policy_weights(ref, ref_w)
        ref.eval()
        for prm in ref.parameters():
            prm.requires_grad_(False)
    return policy, optimizer, ref, start_it, total_steps, total_tics, run_id
