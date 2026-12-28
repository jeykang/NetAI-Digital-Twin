#!/usr/bin/env python3
"""Runs a policy over scenarios and produces MF-PDMS rows.

Responsibilities, deliberately narrow:
  - pick decision times within a clip, or take those of a suite
  - build Observations that contain NO future data
  - convert the policy's ego-frame trajectory into world poses
  - score with metrics.mf_pdms and aggregate per clip
  - say of every case that got no score why it did not (REASONS)

The no-future guarantee lives here (`_observation` truncates by timestamp), which
is why policies receive an Observation rather than a Scenario.
"""
from __future__ import annotations

import math
import os
import time
from typing import Dict, List, Optional, Sequence, Tuple

from metrics import Pose, mf_pdms, vehicle_headings
from policies import NoPlan
from scenario import HISTORY_S, Observation, Scenario, derive_seed, route_ahead

DECISION_FRACS = (0.3, 0.5, 0.7)   # same convention as the difficulty runners
# Horizon is configurable because policies disagree: Alpamayo emits 6.4 s at 10 Hz
# (resampled to this grid), while VaVAM's action expert emits exactly 6 steps at 2 Hz
# = 3.0 s. Rather than extrapolate a model's output past what it predicts, run the
# whole ladder at the shorter horizon and report that as its own table.
HORIZON_S = float(os.environ.get("EVAL_HORIZON_S", "4.0"))
DT_S = float(os.environ.get("EVAL_DT_S", "0.5"))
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
#   3  metrics: whoever runs into the ego while it stands counts neither as a collision nor
#      for the time to one. A replayed road user cannot stop for a vehicle that has let it pass
EVALUATOR_VERSION = 3
# A decision the policy or the metrics cannot handle is skipped, not fatal. But this
# many failures before a single clip has been scored means the policy itself is
# broken, and the run stops with the error instead of grinding through every clip.
ABORT_AFTER_FAILURES = 25
SCORES = ("nc", "ttc", "ep", "hc", "ec", "mf_pdms")

# Why a case has no score. Every case that was asked for ends as a score or as one of these:
# without that, a mean over what is left says nothing about what is missing. The first part is
# about whole clips.
REASONS = {
    "withdrawn": "the clip is no longer part of the dataset",
    "load_failed": "reading the clip raised an error",
    "no_data": "the clip has no ego motion",
    "no_actor_labels": "the labels of the other road users are missing or cannot be read",
    "no_actors": "the labels show no other road user",
    "too_short": "ego motion, labels and images do not overlap long enough for a decision",
    "clip_failed": "something outside the policy and the metrics raised an error",
    "no_history": "no ego motion before the decision",
    "not_covered": "ego motion or labels do not reach from the decision to the horizon",
    "no_images": "the images that the policy needs do not exist for this decision",
    "plan_failed": "the policy raised an error",
    "no_plan": "the policy returned no plan",
    "short_plan": "the policy returned fewer waypoints than asked for",
    "bad_plan": "the policy returned something else than numbers",
    "score_failed": "the metrics raised an error",
    "simulation_failed": "the simulator could not finish the drive",
    "undrivable": "the simulator cannot finish the drive, not even with the recorded driver",
}
# The ones that say that the policy or the evaluation is broken, and the ones that are the
# policy's own doing: leaving these out of a comparison would reward a policy for failing where
# it is hard.
ERRORS = frozenset({"clip_failed", "plan_failed", "bad_plan", "score_failed", "simulation_failed"})
POLICY_FAULTS = frozenset({"plan_failed", "no_plan", "short_plan", "bad_plan"})


def judged(row: dict) -> dict:
    """The row of a case with `failed` and `score`, which mean the same in open and in closed loop. What the
    policy does wrong counts as failed. If something else has kept the case from being scored, nobody can tell."""
    if row["status"] == "scored":
        return row if "failed" in row else {**row, "failed": row["nc"] < 1.0, "score": row["mf_pdms"]}
    fault = row["reason"] in POLICY_FAULTS
    return {**row, "failed": True if fault else None, "score": 0.0 if fault else None}


# How far a recording may end before the horizon: the same time metrics.agent_at bridges.
COVERAGE_SLACK_US = 200_000


def _images(sc: Scenario, t0_us: int) -> tuple:
    """(reader bounded to the decision time or None, why there is none)."""
    if sc.sensor_factory is None:
        return None, "the dataset has no images"
    try:
        reader = sc.sensor_factory(sc.clip_id, t0_us)
    except Exception as exc:
        return None, _describe(exc)
    return reader, None if reader is not None else "there are no images for this clip"


def _observation(sc: Scenario, t0_us: int, horizon_s: Optional[float] = None,
                 dt_s: Optional[float] = None, seed: Optional[int] = None) -> Optional[Observation]:
    h0 = t0_us - int(HISTORY_S * 1e6)
    ego_hist = [e for e in sc.ego if h0 <= e.t_us <= t0_us]
    if len(ego_hist) < 2:
        return None
    agent_hist = {}
    for k, tr in sc.agents.items():
        past = [b for b in tr if b.t_us <= t0_us]
        if past:
            agent_hist[k] = past
    return Observation(clip_id=sc.clip_id, dataset=sc.dataset, t0_us=t0_us,
                       ego_history=ego_hist, agent_history=agent_hist,
                       ego_length=sc.ego_length, ego_width=sc.ego_width,
                       ego_center=sc.ego_center,
                       horizon_s=HORIZON_S if horizon_s is None else horizon_s,
                       dt_s=DT_S if dt_s is None else dt_s,
                       seed=None if seed is None else derive_seed(seed, t0_us),
                       sensors=_images(sc, t0_us)[0], cameras=sc.cameras,
                       route=(route_ahead(sc.route, ego_hist[-1].x, ego_hist[-1].y)
                              if sc.route else None))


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


def decision_times(sc: Scenario, require_sensors: bool = False, horizon_s: Optional[float] = None,
                   history_s: float = HISTORY_S) -> List[int]:
    """Decision points inside the window where the data actually supports scoring.

    The window is the INTERSECTION of ego, agent and (optionally) sensor coverage —
    not the ego span. On this dataset egomotion runs to ~140 s while obstacle labels
    and video stop at ~20 s, so using the ego span put 89% of decision points in a
    region with no annotated agents, where every collision metric is trivially
    perfect. Intersecting is what makes a score mean something.

    They move with the horizon and with `require_sensors`. Policies that differ in either
    share no decision unless both are given the times of a suite (suites.py).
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
    need = int(((HORIZON_S if horizon_s is None else horizon_s) + 0.5) * 1e6)
    usable = t_hi - need
    lo = t_lo + int(history_s * 1e6)
    if usable <= lo:
        return []
    return [lo + int(f * (usable - lo)) for f in DECISION_FRACS]


def no_decision(sc: Scenario) -> Tuple[str, Optional[str]]:
    """(reason, detail) for a clip without decision times."""
    if sc.actors_missing:
        return "no_actor_labels", sc.actors_missing
    return "no_actors" if sc.agent_span_us() is None else "too_short", None


def episode_id(clip_id: str, t0_us: int, sensors: bool) -> str:
    """Id of a decision, the same as in nvidia_gold.episode. The last letter says whether the
    decision times were restricted to where there are images."""
    return f"{clip_id}:decision:{int(t0_us)}:{'s' if sensors else 'a'}"


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def dropped_case(clip_id: str, t0_us: Optional[int], reason: str, detail: Optional[str] = None) -> dict:
    """One case without a score, or a whole clip when there is no `t0_us`. Printed as well."""
    where = "" if t0_us is None else f" t0={int(t0_us)}"
    name = clip_id[:8] if len(clip_id) == 36 else clip_id           # of a UUID, the start will do
    print(f"  [WARN] {name}{where}: {REASONS[reason]}" + (f": {detail[:150]}" if detail else ""), flush=True)
    return {"clip_id": clip_id, "t0_us": None if t0_us is None else int(t0_us),
            "reason": reason, "detail": detail}


def load_clip(adapter, clip_id: str) -> Tuple[Optional[Scenario], Optional[str], Optional[str]]:
    """(scenario, None, None), or (None, reason, detail) for a clip that nothing can be said about."""
    try:
        sc = adapter.load(clip_id)
    except Exception as exc:
        return None, "load_failed", _describe(exc)
    if sc is None:
        withdrawn = getattr(adapter, "blocked", frozenset)()
        return None, "withdrawn" if clip_id in withdrawn else "no_data", None
    if sc.actors_missing:
        return None, "no_actor_labels", sc.actors_missing
    return sc, None, None


def score_decision(policy, sc: Scenario, t0_us: int, *, horizon_s: Optional[float] = None,
                   dt_s: Optional[float] = None, seed: Optional[int] = None) -> dict:
    """Let the policy plan at one moment and score the plan.

    Returns a row whatever happens: `status` is "scored" or "dropped", and a dropped one has its
    `reason` (REASONS). The plan stays in the row as it was returned, so that it can be scored
    again (score_plan) when the metrics have changed, without the policy. `seed` is the one of the
    clip in this run; the policy gets one that also depends on the time of the decision.
    """
    row = {"clip_id": sc.clip_id, "t0_us": int(t0_us), "status": "dropped", "reason": None,
           "detail": None, "seed": seed, "plan": None, "plan_s": None, "covered": None,
           "collision_t_us": None, "collision_track": None, **dict.fromkeys(SCORES)}

    def dropped(reason, detail=None):
        row.update(reason=reason, detail=detail)
        return row

    obs = _observation(sc, t0_us, horizon_s, dt_s, seed)
    if obs is None:
        return dropped("no_history")
    end_us = t0_us + int(obs.n_steps * obs.dt_s * 1e6)
    for what, span in (("ego motion", sc.span_us()), ("actor labels", sc.agent_span_us())):
        if span is None or t0_us < span[0] - COVERAGE_SLACK_US or end_us > span[1] + COVERAGE_SLACK_US:
            return dropped("not_covered", f"{what} {span} do not cover [{int(t0_us)}, {end_us}]")
    blind = getattr(policy, "needs_sensors", False) and obs.sensors is None
    started = time.time()
    try:
        plan = (policy.plan(obs, sc) if getattr(policy, "needs_scenario", False) else policy.plan(obs))
    except NoPlan as exc:
        if exc.reason is None:
            raise
        return dropped(exc.reason, str(exc) or None)
    except Exception as exc:
        return dropped("no_images", _images(sc, t0_us)[1]) if blind else dropped("plan_failed", _describe(exc))
    finally:
        # Which share of the policy's own view its images covered, if they were converted for it (cameras.py)
        row.update(plan_s=time.time() - started, covered=getattr(policy, "covered", None))
    if plan is None:
        return dropped("no_images", _images(sc, t0_us)[1]) if blind else dropped("no_plan")
    try:
        plan = [[float(x), float(y)] for x, y in list(plan)[:obs.n_steps]]
    except (TypeError, ValueError) as exc:
        return dropped("bad_plan", _describe(exc))
    if len(plan) < obs.n_steps:
        return dropped("short_plan", f"{len(plan)} of {obs.n_steps} waypoints")
    bad = next((k for k, point in enumerate(plan) if not all(map(math.isfinite, point))), None)
    if bad is not None:
        return dropped("bad_plan", f"waypoint {bad + 1} is not finite: {plan[bad]}")
    row["plan"] = plan
    try:
        scores = _score(obs, sc, plan)
    except Exception as exc:
        return dropped("score_failed", _describe(exc))
    row.update({k: float(scores[k]) for k in SCORES}, status="scored",
               collision_t_us=scores.get("collision_t_us"), collision_track=scores.get("collision_track"))
    return row


def _score(obs: Observation, sc: Scenario, plan) -> dict:
    return mf_pdms(_to_world(obs, plan), human_future(sc, obs.t0_us, obs.n_steps, obs.dt_s),
                   history_poses(obs), sc.agents, sc.ego_length, sc.ego_width, sc.ego_center)


def score_plan(sc: Scenario, t0_us: int, plan, horizon_s: float, dt_s: float) -> dict:
    """Score a stored plan (`plan` of score_decision) with the metrics as they are now."""
    return _score(_observation(sc, t0_us, horizon_s, dt_s), sc, plan)


def evaluate_scenario(policy, sc: Scenario, dropped: Optional[list] = None) -> Optional[dict]:
    """Mean MF-PDMS over this clip's decision times.

    The per-decision scores ride along under `_decisions` (one dict per scored decision point,
    keyed by the same episode_id as nvidia_gold.episode's decision windows); run_eval.py strips
    them from the per-clip row and writes them only with --per-decision.

    A decision without a score is skipped. With a list as `dropped`, each one is described in it.
    """
    t_start = time.time()
    req = bool(getattr(policy, "needs_sensors", False))
    skipped = dropped if dropped is not None else []
    times = decision_times(sc, require_sensors=req)
    if not times:
        skipped.append(dropped_case(sc.clip_id, None, *no_decision(sc)))
    plan_s, decisions = 0.0, []
    for t0, frac in zip(times, DECISION_FRACS):
        row = score_decision(policy, sc, t0)
        plan_s += row["plan_s"] or 0.0
        if row["status"] == "scored":
            decisions.append({"episode_id": episode_id(sc.clip_id, t0, req), "t0_us": row["t0_us"],
                              "decision_frac": frac, **{k: row[k] for k in SCORES}, "plan": row["plan"]})
        else:
            skipped.append(dropped_case(sc.clip_id, t0, row["reason"], row["detail"]))
    if not decisions:
        return None
    out = {k: sum(d[k] for d in decisions) / len(decisions) for k in SCORES}
    total = time.time() - t_start
    out.update(wall_s=round(total, 4),
               plan_s=round(plan_s, 4),
               # everything that is not the policy: sensor decode, label reads, metrics
               overhead_s=round(max(0.0, total - plan_s), 4),
               clip_id=sc.clip_id, dataset=sc.dataset, policy=policy.name,
               n_decisions=len(decisions), decision_ids=[d["episode_id"] for d in decisions],
               n_tracks=len(sc.agents),
               is_oracle=bool(getattr(policy, "is_oracle", False)),
               horizon_s=HORIZON_S, dt_s=DT_S, evaluator_version=EVALUATOR_VERSION,
               _decisions=decisions)
    return out


def _score_one(cid: str):
    """(row or None, dropped cases) for one clip. A problem confined to the clip never raises."""
    _t = time.time()
    sc, reason, detail = load_clip(_W["adapter"], cid)
    if sc is None:
        return None, [dropped_case(cid, None, reason, detail)]
    load_s = time.time() - _t
    dropped: List[dict] = []
    try:
        row = evaluate_scenario(_W["policy"], sc, dropped)
    except NoPlan:
        raise                           # every other clip would end the same way
    except Exception as exc:
        dropped.append(dropped_case(cid, None, "clip_failed", _describe(exc)))
        row = None
    if row is not None:
        row["scenario_load_s"] = round(load_s, 4)
    return row, dropped


_W: dict = {}


def _init_worker(adapter, policy):
    _W["adapter"], _W["policy"] = adapter, policy


def evaluate(policy, adapter, clip_ids: Sequence[str], progress_every: int = 200,
             workers: int = 1, on_row=None, dropped: Optional[list] = None) -> List[dict]:
    """Score every clip. Loading is NFS-I/O-bound (~0.9 s/clip) while scoring is
    ~0.016 s/clip, so `workers` is almost pure speedup up to the mount's limit.

    `on_row(row)` is called in this process as soon as a clip has been scored, so the
    caller can save results while a long run is still going. With a list as `dropped`, every
    clip and every decision without a score is described in it, with the reason. The run
    stops only when ABORT_AFTER_FAILURES decisions raise before any clip was scored.
    """
    rows: List[dict] = []
    missing = dropped if dropped is not None else []
    raised: List[dict] = []

    def take(result):
        row, without_score = result
        missing.extend(without_score)
        raised.extend(d for d in without_score if d["reason"] in ERRORS)
        if row:
            rows.append(row)
            if on_row is not None:
                on_row(row)
        elif not rows and len(raised) >= ABORT_AFTER_FAILURES:
            raise RuntimeError(
                f"{len(raised)} decisions failed before any clip was scored; "
                f"the last one: {raised[-1]['reason']}: {raised[-1]['detail']}")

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
