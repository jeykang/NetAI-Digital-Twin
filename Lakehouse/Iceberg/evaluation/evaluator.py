#!/usr/bin/env python3
"""Runs a policy over scenarios and produces MF-PDMS rows.

Responsibilities, deliberately narrow:
  - pick decision times within a clip
  - build Observations that contain NO future data
  - convert the policy's ego-frame trajectory into world poses
  - score with metrics.mf_pdms and aggregate per clip

The no-future guarantee lives here (`_observation` truncates by timestamp), which
is why policies receive an Observation rather than a Scenario.
"""
from __future__ import annotations

import math
import os
import time
from typing import Dict, List, Optional, Sequence

from metrics import Pose, mf_pdms, vehicle_headings
from scenario import Observation, Scenario

DECISION_FRACS = (0.3, 0.5, 0.7)   # same convention as the difficulty runners
# Horizon is configurable because policies disagree: Alpamayo emits 6.4 s at 10 Hz
# (resampled to this grid), while VaVAM's action expert emits exactly 6 steps at 2 Hz
# = 3.0 s. Rather than extrapolate a model's output past what it predicts, run the
# whole ladder at the shorter horizon and report that as its own table.
HORIZON_S = float(os.environ.get("EVAL_HORIZON_S", "4.0"))
DT_S = float(os.environ.get("EVAL_DT_S", "0.5"))
HISTORY_S = 2.0                    # NAVSIM conditions on 2 s of history
# Raised whenever the same policy can get another score for the same decision, because
# the metrics, the decision times or the policy inputs changed. Scores of different
# versions must not be compared. Every result row carries it; rows without are version 1.
#   2  metrics: contact is tested every 0.1 s from the decision on, not at the waypoints
#      only; the ego's box is placed around the vehicle, not around its rear axle, and
#      does not turn on the spot; an actor that comes from behind (unless the ego backs up)
#      or touches the ego already at the decision never counts; speeding up is held to
#      2.40 m/s^2, no longer to the braking limit; a plan that is not finite is skipped, no
#      longer scored as a collision
#      inputs: velocity and acceleration are read in the frame they are recorded in, the
#      lidar cloud is in the vehicle frame, a frame that cannot be decoded is an error,
#      no longer a black image; reactive_idm ignores boxes older than 0.2 s and measures
#      the gap from the front bumper
EVALUATOR_VERSION = 2
# A decision the policy or the metrics cannot handle is skipped, not fatal. But this
# many failures before a single clip has been scored means the policy itself is
# broken, and the run stops with the error instead of grinding through every clip.
ABORT_AFTER_FAILURES = 25


def _observation(sc: Scenario, t0_us: int) -> Optional[Observation]:
    h0 = t0_us - int(HISTORY_S * 1e6)
    ego_hist = [e for e in sc.ego if h0 <= e.t_us <= t0_us]
    if len(ego_hist) < 2:
        return None
    agent_hist = {}
    for k, tr in sc.agents.items():
        past = [b for b in tr if b.t_us <= t0_us]
        if past:
            agent_hist[k] = past
    sensors = None
    if sc.sensor_factory is not None:
        try:
            sensors = sc.sensor_factory(sc.clip_id, t0_us)   # bounded to the decision time
        except Exception:
            sensors = None
    return Observation(clip_id=sc.clip_id, dataset=sc.dataset, t0_us=t0_us,
                       ego_history=ego_hist, agent_history=agent_hist,
                       ego_length=sc.ego_length, ego_width=sc.ego_width,
                       ego_center=sc.ego_center,
                       horizon_s=HORIZON_S, dt_s=DT_S, sensors=sensors)


def _to_world(obs: Observation, traj) -> List[Pose]:
    """Ego-frame (x fwd, y left) points at t0 -> world poses with derived yaw."""
    e = obs.ego_state
    c, s = math.cos(e.yaw), math.sin(e.yaw)
    pts = [(e.x + c * px - s * py, e.y + s * px + c * py) for px, py in traj]
    if not all(math.isfinite(v) for point in pts for v in point):
        raise ValueError("the plan has a waypoint that is not a finite number")
    yaws = vehicle_headings([(e.x, e.y)] + pts, e.yaw)
    return [Pose(obs.t0_us + int((k + 1) * obs.dt_s * 1e6), wx, wy, yaw)
            for k, ((wx, wy), yaw) in enumerate(zip(pts, yaws))]


def human_future(sc: Scenario, t0_us: int, n: int, dt_s: float) -> List[Pose]:
    out = []
    for k in range(n):
        t = t0_us + int((k + 1) * dt_s * 1e6)
        e = sc.ego_at(t)
        if e is None:
            break
        out.append(Pose(t, e.x, e.y, e.yaw))
    return out


def human_future_egoframe(sc: Scenario, t0_us: int, n: int, dt_s: float):
    """Back-compat alias; the implementation lives on Scenario."""
    return sc.future_egoframe(t0_us, n, dt_s)


def history_poses(obs: Observation) -> List[Pose]:
    return [Pose(e.t_us, e.x, e.y, e.yaw) for e in obs.ego_history]


def decision_times(sc: Scenario, require_sensors: bool = False) -> List[int]:
    """Decision points inside the window where the data actually supports scoring.

    The window is the INTERSECTION of ego, agent and (optionally) sensor coverage —
    not the ego span. On this dataset egomotion runs to ~140 s while obstacle labels
    and video stop at ~20 s, so using the ego span put 89% of decision points in a
    region with no annotated agents, where every collision metric is trivially
    perfect. Intersecting is what makes a score mean something.
    """
    t_lo, t_hi = sc.span_us()
    a = sc.agent_span_us()
    if a is None:
        return []
    t_lo, t_hi = max(t_lo, a[0]), min(t_hi, a[1])
    if require_sensors:
        sp = sc.sensor_span_us()
        if sp is None:
            return []
        t_lo, t_hi = max(t_lo, sp[0]), min(t_hi, sp[1])
    need = int((HORIZON_S + 0.5) * 1e6)
    usable = t_hi - need
    lo = t_lo + int(HISTORY_S * 1e6)
    if usable <= lo:
        return []
    return [lo + int(f * (usable - lo)) for f in DECISION_FRACS]


def _failure(clip_id: str, t0_us: Optional[int], stage: str, exc: BaseException) -> dict:
    """Describe (and print) one decision or clip that could not be scored."""
    record = {"clip_id": clip_id, "t0_us": None if t0_us is None else int(t0_us),
              "stage": stage, "error": f"{type(exc).__name__}: {exc}"[:300]}
    where = "" if t0_us is None else f" t0={int(t0_us)}"
    print(f"  [WARN] {stage} {clip_id[:8]}{where}: {record['error'][:150]}", flush=True)
    return record


def evaluate_scenario(policy, sc: Scenario, failures: Optional[list] = None) -> Optional[dict]:
    """Mean MF-PDMS over this clip's decision times.

    The per-decision scores ride along under `_decisions` (one dict per scored decision point,
    keyed by the same episode_id as nvidia_gold.episode's decision windows); run_eval.py strips
    them from the per-clip row and writes them only with --per-decision.

    A decision on which the policy raises, or returns something the metrics cannot score, is
    skipped like one for which it returns None, and described in `failures` when a list is given.
    """
    t_start = time.time()
    rows, plan_s, decisions = [], [], []
    keys = ("nc", "ttc", "ep", "hc", "ec", "mf_pdms")
    req = bool(getattr(policy, "needs_sensors", False))
    for k_dec, t0 in enumerate(decision_times(sc, require_sensors=req)):
        obs = _observation(sc, t0)
        if obs is None:
            continue
        human = human_future(sc, t0, obs.n_steps, obs.dt_s)
        if len(human) < obs.n_steps:
            continue
        _tp = time.time()
        try:
            traj = (policy.plan(obs, sc) if getattr(policy, "needs_scenario", False)
                    else policy.plan(obs))
        except Exception as exc:
            plan_s.append(time.time() - _tp)
            record = _failure(sc.clip_id, t0, "plan", exc)
            if failures is not None:
                failures.append(record)
            continue
        plan_s.append(time.time() - _tp)
        if traj is None or len(traj) < obs.n_steps:
            continue
        try:
            poses = _to_world(obs, list(traj)[:obs.n_steps])
            scores = mf_pdms(poses, human, history_poses(obs), sc.agents,
                             sc.ego_length, sc.ego_width, sc.ego_center)
        except Exception as exc:
            record = _failure(sc.clip_id, t0, "score", exc)
            if failures is not None:
                failures.append(record)
            continue
        rows.append(scores)
        decisions.append({"episode_id": f"{sc.clip_id}:decision:{int(t0)}:{'s' if req else 'a'}",
                          "t0_us": int(t0), "decision_frac": DECISION_FRACS[k_dec],
                          **{k: float(rows[-1][k]) for k in keys}})
    if not rows:
        return None
    out = {k: sum(r[k] for r in rows) / len(rows) for k in keys}
    total = time.time() - t_start
    out.update(wall_s=round(total, 4),
               plan_s=round(sum(plan_s), 4),
               # everything that is not the policy: sensor decode, label reads, metrics
               overhead_s=round(max(0.0, total - sum(plan_s)), 4),
               clip_id=sc.clip_id, dataset=sc.dataset, policy=policy.name,
               n_decisions=len(rows), decision_ids=[d["episode_id"] for d in decisions],
               n_tracks=len(sc.agents),
               is_oracle=bool(getattr(policy, "is_oracle", False)),
               horizon_s=HORIZON_S, dt_s=DT_S, evaluator_version=EVALUATOR_VERSION,
               _decisions=decisions)
    return out


def _score_one(cid: str):
    """(row or None, failures) for one clip. A problem confined to the clip never raises."""
    _t = time.time()
    try:
        sc = _W["adapter"].load(cid)
    except Exception as e:
        print(f"  [WARN] load {cid[:8]}: {str(e)[:70]}", flush=True)
        return None, []
    load_s = time.time() - _t
    if sc is None:
        return None, []
    failures: List[dict] = []
    try:
        row = evaluate_scenario(_W["policy"], sc, failures)
    except Exception as exc:
        failures.append(_failure(cid, None, "clip", exc))
        row = None
    if row is not None:
        row["scenario_load_s"] = round(load_s, 4)
    return row, failures


_W: dict = {}


def _init_worker(adapter, policy):
    _W["adapter"], _W["policy"] = adapter, policy


def evaluate(policy, adapter, clip_ids: Sequence[str], progress_every: int = 200,
             workers: int = 1, on_row=None, failures: Optional[list] = None) -> List[dict]:
    """Score every clip. Loading is NFS-I/O-bound (~0.9 s/clip) while scoring is
    ~0.016 s/clip, so `workers` is almost pure speedup up to the mount's limit.

    `on_row(row)` is called in this process as soon as a clip has been scored, so the
    caller can save results while a long run is still going. Decisions that raised are
    skipped; each one is described in `failures` when a list is passed in. The run
    stops only when ABORT_AFTER_FAILURES of them arrive before any clip was scored.
    """
    rows: List[dict] = []
    failed = failures if failures is not None else []

    def take(result):
        row, errors = result
        failed.extend(errors)
        if row:
            rows.append(row)
            if on_row is not None:
                on_row(row)
        elif not rows and len(failed) >= ABORT_AFTER_FAILURES:
            raise RuntimeError(
                f"{len(failed)} decisions failed before any clip was scored; "
                f"the last one: {failed[-1]['stage']}: {failed[-1]['error']}")

    if workers and workers > 1:
        import multiprocessing as mp
        with mp.Pool(workers, initializer=_init_worker, initargs=(adapter, policy)) as pool:
            for i, r in enumerate(pool.imap_unordered(_score_one, clip_ids, chunksize=4)):
                take(r)
                if progress_every and (i + 1) % progress_every == 0:
                    print(f"[eval] {i+1}/{len(clip_ids)} clips, {len(rows)} scored", flush=True)
        return rows
    _init_worker(adapter, policy)
    for i, cid in enumerate(clip_ids):
        take(_score_one(cid))
        if progress_every and (i + 1) % progress_every == 0:
            print(f"[eval] {i+1}/{len(clip_ids)} clips, {len(rows)} scored", flush=True)
    return rows
