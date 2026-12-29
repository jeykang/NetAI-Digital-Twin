# evaluation: how well driving policies drive on clips of the lakehouse

Terms follow [TERMINOLOGY.md](../TERMINOLOGY.md) (evaluator, driving policy, actors, policy bridge, rollout triage, serving mode).

| to | use |
|---|---|
| score a policy at recorded moments (open loop) | `run_eval.py`: [What it reports](#what-it-reports), [Usage](#usage) |
| let it drive (closed loop) | `closed_loop.py`: [Closed loop](#closed-loop) |
| find out whether a new adapter or a new policy gets its inputs right | `check_inputs.py`: [Input check](#input-check) |
| run a policy on a dataset with other cameras than it was trained with | the same programs: [Converted images](#converted-images) |
| compare policies on the same cases, for example on Gold | `run_suite.py`: [Suites](#suites), [Runs and verdicts](#runs-and-verdicts) |
| decide whether a new version may replace the old one | `gate.py`: [Runs and verdicts](#runs-and-verdicts) |
| find out whether one suite is harder than another, for example Gold than random clips | `compare_suites.py`: [Comparing two suites](#comparing-two-suites) |
| see how a verdict breaks down by class of clips, and watch the scenes | the page beside the verdict: [Scorecard](#scorecard) |
| find the clips in which a policy fails, for the next Gold and for training | `failures.py`: [Finding failures](#finding-failures) |
| train a policy on Gold and still have clips left that it has never seen | `manifests.py`: [Training manifests](#training-manifests) |

A clip needs ego poses and actor tracks for all of this, but no map, no images and no GPU. A policy may need more.
Closed loop runs in NVIDIA's simulator AlpaSim; open loop needs no NVIDIA component. [FEASIBILITY.md](FEASIBILITY.md) says
why open loop came first, [PROVING_GROUND.md](PROVING_GROUND.md) what is still missing.

On a new machine, with Python 3.12:

```bash
pip install numpy pyarrow pyyaml grpcio grpcio-tools    # and opencv-python-headless, if a policy uses images
```

AlpaSim gets a Python of its own ([Closed loop](#closed-loop)), and so can every policy.

## What a consumer has to do

Implement one method:

```python
class MyPlanner:
    name = "my-planner"
    def plan(self, obs):                 # obs: history only, never the future
        return [(x, y), ...]             # obs.n_steps points, ego frame at t0,
                                         # +x forward, +y left, at t0+(k+1)*dt
```

```bash
python run_eval.py --policy mypkg.planner:MyPlanner --workers 8
```

No dataset knowledge, no map handling, no I/O. That is the whole contract.

`obs.agent_history` still holds actors whose track has ended. Look at the time of the last box before you brake for one.

Suites and gates also want a sheet for the policy, which says what it has to be given ([registry/](registry/README.md)). There
it can run in a process and a Python version of its own (`--policy-python`), or on another machine (`--policy-at`).
They score nothing before it has passed the [input check](#input-check).

A **vision** model additionally reads `obs.sensors`, a history-bounded reader that
refuses any request past the decision time or outside recorded sensor coverage, and
sets `needs_sensors = True` so decision points are restricted to frames that exist.
If its sheet says with which cameras it was trained, it gets the images of those, whatever cameras the dataset has
([Converted images](#converted-images)).
`policy_alpamayo.py` is a worked example: it builds Alpamayo's 4-camera / 16-step
inputs from the Observation alone, and was verified bit-identical to the model's own
dataset loader (ego history to 0.0019 m, decoded pixels to 0).

## What it reports

**MF-PDMS** — map-free PDMS, the five EPDMS sub-metrics computable without an HD map:

| term | weight | meaning |
|---|---|---|
| NC | multiplier | no at-fault collision from the decision to the end of the horizon, tested every 0.1 s |
| TTC | 5 | no collision under a 1 s constant-velocity projection |
| EP | 5 | path length achieved vs the human's, same horizon |
| HC | 2 | comfort relative to how this clip was actually driven |
| EC | 2 | comfort against absolute (nuPlan-derived) bounds, separate ones for speeding up and braking |

An actor counts for neither NC nor TTC when it hits the ego from behind or while it stands
(at most 0.05 m/s, as in nuPlan and NAVSIM), or touches it already at the decision: a replayed
road user cannot stop for a vehicle that has let it pass. TTC also leaves out every actor that is
behind the ego, and everybody while it stands. Behind means
that the middle of the actor is behind the rear bumper and no part of it more than 0.3 m past
it. If the middle is within 30 degrees of straight behind (the angle is NAVSIM's), its front
may be up to 3 m past it. Where the plan backs up, what is behind it counts. A
vehicle beside the moving ego counts as well, whichever of the two changes lanes, because only a map
could tell. A plan with a waypoint that is not a finite number is recorded as a failed decision
and not scored.

`MF-PDMS = NC * (5*TTC + 5*EP + 2*HC + 2*EC) / 14`

**It is not EPDMS and must never be reported as one.** EPDMS's other four terms
(DAC, DDC, TLC, LK) need map layers this dataset has no equivalent of, and since
DAC/DDC/TLC are multipliers, dropping them makes EPDMS *undefined* rather than
merely degraded. MF-PDMS scores are comparable to each other, never to a published
EPDMS number.

## Calibration — read this before trusting a score

Reference policies exist so a number is interpretable. All rows below are the **same
60 clips at the same decision points** (`--require-sensors`, which every policy in a
comparison must use once one of them consumes sensors).

> **All numbers in this section come from version 1 of the evaluator and have to be measured
> again.** Version 2 (2026-12-23, `evaluator.EVALUATOR_VERSION`) corrects the collision and
> comfort rules, and the inputs of DiffusionDrive (ego motion, lidar) and `reactive_idm`. Version 3
> (2026-12-28) no longer blames the ego for who runs into it while it stands. The
> same policy can get another score, so scores of different versions must not be compared. Result files
> say which version they are from in `evaluator_version`; files without that column are version
> 1. `compare_runs.py` does not pair decisions of different versions.

| policy | MF-PDMS | NC | TTC | EP | HC | EC | clips w/ collision |
|---|---|---|---|---|---|---|---|
| `replay_human` *(oracle)* | 0.949 | 0.994 | 0.871 | 1.000 | 0.997 | 0.997 | 1.8% |
| **`alpamayo_1_5`** *(real VLA model)* | **0.884** | 0.988 | 0.825 | 0.877 | 0.993 | 0.991 | **3.5%** |
| `constant_velocity` | 0.853 | 0.942 | 0.801 | 0.880 | 1.000 | 1.000 | 15.8% |
| `stationary` | 0.421 | 0.690 | 0.591 | 0.035 | 1.000 | 1.000 | 38.6% |

The ordering is the one a working benchmark should produce: oracle > real model >
naive > degenerate. Alpamayo-1.5-10B lands between ground truth and constant
velocity, and the interesting detail is *where*: its collision rate is 3.5% against
constant velocity's 15.8% — near-oracle safety — while its progress (EP 0.877) is
essentially the same as the naive baseline's 0.880. It drives carefully, slightly
conservatively. That is a believable portrait of a real planner, and it is the
evidence that the evaluator measures something.

Note also that the MF-PDMS aggregate compresses this: 0.884 vs 0.853 is a 0.031 gap,
while the safety term underneath differs by 4.5x. When comparing policies, read NC
and TTC, not just the aggregate.

### Curation sharpens the suite

Same policies on the top 60 clips by `conflict_score`:

| policy | MF-PDMS | NC | TTC | clips w/ collision |
|---|---|---|---|---|
| `replay_human` *(oracle)* | 0.829 | 0.883 | 0.733 | 21.7% |
| `constant_velocity` | 0.656 | 0.739 | 0.572 | 50.0% |
| `stationary` | 0.337 | 0.472 | 0.378 | 71.7% |

| | random slice | curated slice | change |
|---|---|---|---|
| oracle − constant_velocity gap | 0.096 | **0.173** | **1.8x** |
| constant_velocity collision rate | 15.8% | **50.0%** | **3.2x** |

Selecting on a traffic-interaction axis makes the benchmark measurably better at
separating a trivial baseline from ground truth. That is the lakehouse's value
proposition for evaluation, measured rather than asserted.

### The bug that a real model exposed

An earlier version of this README reported the random-slice oracle−baseline gap as
**0.010** and concluded that open-loop metrics "barely separate a trivial baseline
from ground truth". **That was my bug, not a property of the metric.**

`decision_times()` derived its window from the **ego** span. On this dataset
egomotion runs to ~140 s while obstacle labels and video stop at ~20 s, so **89% of
decision points landed outside the annotated window** — scoring collisions against
scenes containing no annotated actors, where every safety metric is trivially
perfect. Fixing it to intersect ego ∩ actor ∩ (optionally) sensor coverage moved the
oracle−baseline gap from 0.010 to 0.096 and stationary's collision rate from 4.7% to
38.6%.

Two things worth carrying forward. First, the track-only baselines could never have
revealed this: they ran happily on empty scenes and produced plausible numbers.
It surfaced only when a **sensor-consuming** policy asked for camera frames 22 s past
the end of the video. Plugging in a real model is not just a demo — it exercises
constraints that synthetic baselines cannot. Second, `NvidiaSensorReader.frames()`
originally *clamped* out-of-range requests to the nearest frame, silently pairing
stale pixels with fresh ego history; it now raises. Silent nearest-neighbour lookup
across a coverage gap is exactly how confidently-wrong numbers get produced.

### Known limitation: the collision false-positive floor

The oracle replays recorded human driving, so its collision rate is a pure false
positive rate: **1.8% on random clips, 21.7% on the curated slice**. Humans do not
crash a fifth of the time in dense traffic — on crowded scenes the OBB check
over-triggers from track jitter and box-size noise, and `metrics.no_collision` uses a
deliberately simplified at-fault rule (it only excludes strikes from behind, contact with a
standing ego and contact that exists at the decision, since right-of-way needs a map). Read
absolute NC against that floor, and prefer policy-minus-oracle deltas on the same slice over
absolute values.

Three errors of version 1 raised that floor, by how much is not known yet: the ego's box was
centred on the rear axle, about 1.4 m too far back, an actor that ran into the ego from
behind counted once it had driven far enough into the ego's box, and one that touched it while it
stood counted always.

## Usage

```bash
# without any data: 60 computed drives (synthetic.py), a few seconds on a CPU
python run_eval.py --dataset synthetic --policy route_idm

# calibrate (add --require-sensors to match a sensor model's decision points)
python run_eval.py --policy replay_human --limit 60 --workers 8 --require-sensors
python run_eval.py --policy stationary   --limit 60 --workers 8 --require-sensors

# a real driving model (needs the vendored Alpamayo venv; ~22 GB VRAM, workers=1)
PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True PYTHONPATH=. \
  ../planning/alpamayo/alpamayo1.5/a1_5_venv/bin/python run_eval.py \
  --policy policy_alpamayo:AlpamayoPolicy --limit 60 --workers 1 --require-sensors

# a curated slice, ranked by any score column in the lakehouse
python run_eval.py --policy constant_velocity --workers 8 \
  --clips-from-parquet <NFS>/.conflict/conflict_shard_00_of_01.parquet \
  --rank-col conflict_score --top-frac 0.1

# paired comparison of per-clip results, or two outputs from --per-decision
python compare_runs.py run_a.parquet run_b.parquet

# land these results in Iceberg beside the curation scores (runs on a suite: see "Runs and verdicts")
python publish.py .results_constant_velocity.parquet --run-id nightly-2026-08-11
```

Per-clip comparisons match the scored episode IDs, the evaluation settings and the version of
the evaluator (`evaluator_version`). For runs that scored different subsets of a clip, compare
the two `--per-decision` files to use their shared decisions. Historical clip averages without
episode IDs cannot establish a paired result.

Cost: ~0.5 s/clip for track-only policies at `--workers 8` (loading is NFS-bound;
scoring itself is 0.016 s/clip, so workers are near-linear). Alpamayo-1.5-10B is
**26.4 s/clip** at `--workers 1` — three decision points, each a VLM rollout plus a
diffusion action expert, on one A10 at 23.2 GB peak. Budget ~7 h for a 1,000-clip
model evaluation, or shard it.

A long run keeps what it has scored: every `--checkpoint-s` seconds (default 60) the rows
so far are saved to `<out>.partial` (and `<per-decision>.partial`), and once more if the
run is interrupted. A periodic save that fails, on a full disk for example, is reported and
tried again after the next interval; the run goes on. The partial files are ordinary
Parquet, carry that suffix so a `*.parquet` glob does not pick them up, and are removed when
the final files exist. A partial file from an earlier run that did not finish is overwritten
by the first save of the next run with the same `--out`; a run too short to save leaves it
and says so. There is no resume: a restarted run scores every clip again.

A clip or a decision without a score does not end the run. The run metadata lists every one of
them under `dropped` with the reason (`evaluator.REASONS`), so the clips asked for are the clips
scored plus those listed. A clip whose labels are missing or cannot be read is among them and is
not taken for one without traffic. `decisions_failed` counts the decisions on which the policy or
the metrics raised an error.

Each row names the policy, the hash of its weights, the commit and a hash of the evaluation code,
the machine and the time of the run. `--per-decision` also keeps the plans, so that a later
version of the metrics can score them without running the policy again (`evaluator.score_plan`).

The NVIDIA adapter leaves out clips that were withdrawn from the dataset. It reads them from
`nvidia_ingestion/withdrawn.py` and `withdrawn_clips.csv` and stops when these are not next to
`evaluation/`: mount or copy `Lakehouse/Iceberg` as a whole, or at least these two files. The
list of clips on disk is cached in `evaluation/.clip_list.json`, separately for each dataset
root; delete that file after the dataset has changed.

## Adding a dataset

The pipeline is multi-dataset by construction: metrics and evaluator see only
`scenario.Scenario`, and nothing downstream imports a dataset module. Implement
`scenario.DatasetAdapter` — `list_clips()`, `load(clip_id) -> Scenario` and
`clip_info(clip_id)` — and register it in `adapters.ADAPTERS`. Suites and gates also want a
sheet for it in `registry/datasets/`. Required source data is only **actor tracks and
ego poses**, which every AV dataset has.

The one thing an adapter must get right is the frame convention: ego poses, ego
velocity and actor boxes in a single per-clip world frame, metres, yaw CCW from +x, and the
ego's acceleration in the vehicle's own frame. If the poses are those of the rear axle, as in
NVIDIA PhysicalAI, `Scenario.ego_center` has to say how far ahead of it the middle of the
vehicle is. Datasets that
store actors in a per-timestamp rig frame (NVIDIA PhysicalAI does) must lift each
box using the ego pose at *that box's* reference timestamp — see
`NvidiaAdapter._agents`. Whether all of that is right, the [input check](#input-check) says.

**Boxes have to come often enough.** In open loop an actor is there for 0.2 s before and after each of
its boxes (`metrics.agent_at`). If more than 0.4 s lie between two of them it vanishes in between, and
nobody can run into it. For labels that are further apart, the adapter has to fill in the boxes between
them. In closed loop AlpaSim does that itself, in a straight line.

Whatever else a dataset has goes into the optional fields: camera calibration, a route, road
edges, and the drive a clip was cut from (`clip_info`). With the calibration, policies that know other cameras can
run on it as well ([Converted images](#converted-images)). What a dataset lacks stays `None`. Labels that
are missing or cannot be read belong into `Scenario.actors_missing`, because an empty list of
actors means an empty road. `synthetic.py` is a small adapter that fills in all of them.

### Gold of another dataset

Gold is a top share of one dataset. So each dataset has tables of its own, `<dataset>_bronze`, `<dataset>_silver` and
`<dataset>_gold`, with the columns of NVIDIA's. All of them are made from what the adapter hands out. `--root` names the
dataset's folder. The signals of Gold, and the tables on their way to Bronze, are kept in there as well.

```bash
# on the host, from Lakehouse/Iceberg
python3 planning/conflict_runner.py --dataset synthetic --root user_data/synthetic                      # needed
python3 -m nvidia_ingestion.sky_brightness_runner --dataset synthetic --root user_data/synthetic        # with a front camera
python3 -m nvidia_ingestion.common_tables --dataset synthetic --root user_data/synthetic                # needed
# in the Spark container, where the same folder has another name
docker compose exec -w /opt/spark spark-iceberg python -m nvidia_ingestion.pipeline --all \
    --dataset synthetic --root /user_data/synthetic
```

[planning/README.md](../planning/README.md) has the other signals. What to know about the result:

- **The next scoring run replaces it.** Give it a name before you test policies on it ([Suites of Gold](#suites-of-gold)).
- **How dark a clip is** gets measured in its pictures, if the adapter names a `front_camera`. Otherwise the height of the
  sun has to say it, and `clip_info` the country and the time on a clock there (`country`, `recorded_at`). The scorer names
  countries that `nvidia_ingestion/daylight.py` has no reference point for: add one, or the sun stands there as at 45° N.
- **Silver leaves out** clips without ego motion, or with a gap of more than a second in it. Which sensors a clip should
  have, only its publisher knows. A clip without pictures, in a dataset that has some, gets no more than a warning.
- **The lidar difficulty knows only traffic and darkness.** The lidar detector (`bevfusion/runner.py`) still opens NVIDIA's
  folders. By default, Gold is chosen by the camera difficulty, and the camera detector (`planning/camera_perception_runner.py`,
  on a GPU) works with every adapter that names a `front_camera`.
- **Lidar and radar sweeps are in no table.** An adapter hands out points, but does not say when the sweeps were.

## Closed loop

In open loop a policy plans at a few moments of a recorded drive and never has to live with what it
planned. In closed loop it takes over: AlpaSim moves the vehicle by its plans, ten a second, and the
next plan starts from where that has led.

```bash
alpasim/install_runtime.sh ~/alpasim-runtime          # once; needs git, uv and Rust
export ALPASIM_PYTHON=~/alpasim-runtime/venv/bin/python
python closed_loop.py --policy route_idm --clips bend-01,crossing-02 --folder /tmp/drives
```

This is AlpaSim without its renderer: runtime and controller only, on a CPU, on x86 and on ARM. What it
drives in are the poses, boxes, route and road edges of a `Scenario`, which `alpasim_scene.py` writes as a
scene file, so any dataset with an adapter can be driven in. The policy runs in a process of its own behind
AlpaSim's driver protocol (`policy_server.py`); its sheet in [registry/](registry/README.md) says what it is given.

A drive ends in `collision`, `off-road`, `policy-fault`, `no-progress` or `clean`; `closed_loop.py` defines
them. Six things to know before reading a result:

- **The others do not react.** They drive as they did in the recording, whatever the policy does. A
  policy that brakes earlier than the recorded driver is run into from behind, and one that stops to let somebody pass
  may stand where they drove. Neither counts against it.
- **Without a renderer there are no images.** On tracks, a policy is given the boxes of the other road users. One
  that drives by cameras needs a renderer: for the synthetic dataset `stand_in.py` draws the images, which tests the
  way from the camera to the plan but is no test of a policy that was trained on photographs.
- **The route is where the recorded driver went**, lane changes included, but not when. AlpaSim makes it from the recorded
  path. So `route_idm`, which needs a route, can drive here even if the dataset has none. Its route then ends where the
  recording ends, and `route_idm` stops there. With a route in the dataset, it goes on along that one.
- **The vehicle brakes with 8 m/s² at most.** If a plan stops sooner than that allows, the vehicle stays on its path and stops
  later. AlpaSim's controller does not see to that by itself: a vehicle that was to stand still at once could drive on at full
  speed, or swerve.
- **Without road edges a drive can fail but not pass.** Only a collision, a policy fault or no progress can be told;
  `outcome` stays empty otherwise.
- **A drive that the simulator could not finish has no outcome.** It counts for nobody and has to be repeated. The same goes for a
  drive with more than five steps in which the controller found no way to follow the plan. If the simulator cannot finish a drive
  with the recorded driver either, gates and comparisons leave the case out. One reason is known: AlpaSim makes no route from a
  path that turns back on itself. So a clip whose driver reverses during the drive is in no suite.

On four x86 cores, a drive takes about 2.5 seconds with a few other road users and 3.5 with 80 (measured on 120 and 60 computed
drives). Most of that is the controller, which follows a plan by trying out steering and acceleration in a model of the vehicle.
It is the one that AlpaSim's own command chooses. There are as many drives at a time as there are cores, up to eight
(`--parallel`), and each takes about 1.5 GB of memory. Loading the clips comes on top, one after the other. If they lie on a slow
file share that can take longer than the driving; runs of different policies or suites may then be started side by side. A drive
leaves 1 to 7 MB behind, nearly all of it in `rollouts/`. These are AlpaSim's own logs, for its tools; nothing here reads them
once the drive is scored, so they may be deleted when a run is complete.

On the 60 synthetic clips, from the fourth second on for twelve seconds:

| policy | clean | score | what it fails on |
|---|---|---|---|
| `replay_human` | 60 | 1.000 | |
| `route_idm` | 60 | 0.995 | |
| `constant_velocity`, `constant_turn_rate`, `reactive_idm` | 12 | 0.200 | runs into whoever brakes, stands or crosses; leaves the road in every bend |
| `stationary` | 0 | 0.000 | makes no progress |

Real traffic has only been tried with recordings that are not in this repository, nor is their adapter: 147 of the 150 drives in
the validation split of [Argoverse 2](https://www.argoverse.org/av2.html), eight seconds of each. The recorded driver fails in none
of them, `route_idm` in 2 and `constant_velocity` in 46.

[alpasim/](alpasim/README.md) is the older way into AlpaSim, with NVIDIA's reconstructed scenes and renderer.

## Converted images

A policy reads directions and distances out of pixels. Behind another lens, or from another height, the same street looks
different to it, and no error says so. So if the sheet of a policy names other cameras than that of the dataset, the policy gets
the views of its own cameras, made from the images there are (`cameras.py`). `run_suite.py`, `gate.py` and `run_eval.py` do that by
themselves. What it will get, `python registry.py check --dataset nvidia --policy vavam` says beforehand:

```text
open loop:                runs adapted
                          cam_f0 is made from camera_front_wide_120fov (covers 100% of it, 0.6 times as sharp)
```

In closed loop nothing has to be converted. There the simulated vehicle carries the cameras of the policy.

**Which cameras they are** is written in `registry/cameras/`, in one file per vehicle with their lenses and places. Those of
nuPlan, of NVIDIA and of the synthetic dataset are there. The sheets of policies and datasets name their file under `camera_set`.
For a dataset whose adapter gives the calibration, this writes it:

```bash
python registry.py cameras --dataset my_dataset > registry/cameras/my_dataset.yaml
```

The file only serves to say beforehand what is possible. A run converts each clip with the calibration of that clip.

**What is right in a converted image.** An image does not say how far away anything is. What lies below the horizon is taken to
be on a flat road, and the rest to be far away. Nothing is made up.

| in the image | in the converted one |
|---|---|
| the road with its markings, and the places where others stand on it | in the right place, as long as the road is flat |
| the upper part of cars and people | seen from a point between the two cameras: the higher it is, the closer to that of the dataset. It leans if one camera sits beside the other. If the image had only been turned, it would be off by at least as much |
| the sky, and what is far away | in the right place |
| what no camera of the dataset saw | black, which the policy has not seen in its training |
| sharpness, colours, exposure, the vehicle's own bonnet | as in the dataset. "0.6 times as sharp" means that along a line there are six of its pixels for ten of the view |

**What the results say about it.** Each row has the share of the view that is covered (`covered`, of the camera with the least).
A case is left out, with the reason `no_images`, if less than half is covered or the clip has no calibration. Slices of NVIDIA's
dataset that were fetched before 28 December 2026 lack it. This adds it without loading the videos again:

```bash
python cluster/fetch_slice_local.py --manifest cluster/slice_manifest_nurec.json --out .av_slice_nurec --calibration-only
```

The cameras are part of what a suite holds on to. So one that was made from NVIDIA's data before then is refused as changed:
build it again under another name.

**What it has been tried on:**

- **Drawings** of 15 computed drives, for which the right view is known, with five cameras of nuPlan and NVIDIA (225 images). On an
  empty road 0.5% of the pixels differ from it, and 2.0% if the images are only turned. With road users it is 1.2%, and 3.1% if only
  turned. Cars right beside or behind the vehicle are worst: up to 27% of a view to the side. `tests/audit/test_cameras.py` checks
  part of that with every change.
- **Photographs** of [KITTI](https://www.cvlibs.net/datasets/kitti/), taken by two cameras 0.53 m apart (12 pairs of
  images, 1,242 pixels wide). In the left image made from the right one, the road 6 to 25 m ahead is 2 pixels off its place (median
  of 1,958 pieces), and 36 if the image is only turned. Above the horizon it is 12 pixels in both cases.
- **No trained network yet.** Whether VaVAM or DiffusionDrive drive better with converted images than with those of the dataset
  has to be measured. The scores in [BENCHMARKS.md](BENCHMARKS.md) were made without conversion.

## Input check

A wrong frame, unit or clock raises no error, it only makes scores worse. Until December 2026 the adapter for NVIDIA's dataset turned
velocities once too often, and two experiments in June gave their policies the speed of another moment. No program complained. So
`run_suite.py` and `gate.py` score nothing before the dataset's adapter and the policy have passed this check. They start it
themselves, for the clips of the suite and the sensors that the policy uses. While you write an adapter or connect a policy,
start it alone:

```bash
python check_inputs.py --dataset synthetic                      # the adapter, with all of its sensors
python check_inputs.py --dataset synthetic --policy route_idm   # and the policy, with the cameras of this dataset
```

With the old adapter, a run now ends like this:

```text
nvidia_physicalai_av has not passed the input check, so nothing is scored:
  speed: the velocity fits the way driven in 0% of 1376 half seconds. It would in 100% if it had been turned by the ego's heading once too often
  acceleration: the acceleration bends the way as it was driven in 0% of 42 seconds in which the velocity changes. It would in 95% if it were given in the world's frame
```

**A dataset is compared with itself** (`check_dataset.py`), because an adapter says most things more than once. The velocity is
also the change of position. A parked car keeps its place while the ego drives past it. The road lies at the height of the wheels,
the points of a car lie in its box, and the road moves through the images as motion and calibration say.

**A policy is asked for plans in small computed scenes** (`check_policy.py`), through the same server and code as in a run. One
thing is changed at a time: the place and direction in the world, an image, the speed, the route, a car ahead. The plan has to
change with everything that its sheet names, and with nothing else. Left has to be left. The check also measures the time per plan
and the memory.

| answer | means |
|---|---|
| passed | it is as promised, and the usual mistakes would have shown |
| failed | it is not, and nothing is scored. The text names the mistake that would explain it, if one does |
| not measured | this material cannot tell. If all drives go straight to the east, no velocity says which frame it is in |
| does not apply | the sheet does not promise it |

- **What could not be measured is no pass.** Every run repeats it in its remarks, and so does the verdict of a gate.
- **Results are kept** in `../user_data/runs/checks/`, and used until the code, the sheet, the weights, the clips or something else
  that can change an answer is another one. What has failed, or lacked a package, is looked at again each time. Two changes go unnoticed and need
  `--again`: images or clouds that were replaced while the clips kept their names, and a module that the adapter only imports.
- **What the policy said itself** is in `policy.log` beside the result, with the line at which it failed, if it did.
- **Look at the pictures.** Whether the boxes fit on photographs, a person has to say: next to `check.json` are images with the boxes
  drawn in them. They belong to the dataset, and its licence holds for them.
- **Some things fail and are right.** Alpamayo 2 wants the images of seven cameras and drives by six of them. Such a question is
  named in the sheet under `waived`, with the reason. Every run repeats that as well.
- **`run_eval.py` and `closed_loop.py` do not ask for it.** Whoever uses them alone starts the check by hand.

### An example of the authors

Images in the wrong order, size or colours reach a policy as well, and no plan looks wrong for it. Only the plan that its authors' own
code makes of the same input tells. So for a learned policy, run their demo, and keep what it was given and what it planned:

```python
import registry
from check_policy import SAMPLES, Stills, write_sample
from scenario import EgoState, Observation

# As many images as the sheet says (height x width x 3, RGB), as its own camera takes them, and at least the pose at the decision (frames as in scenario.py).
# The last one of each is from the moment of the decision, t0_us.
images = [(t_us, image), ...]
motion = [EgoState(t_us, x, y, yaw, vx, vy), ...]
given = Observation(clip_id="demo", dataset="", t0_us=t0_us, ego_history=motion, agent_history={}, ego_length=4.9, ego_width=1.9,
                    ego_center=1.4, horizon_s=3.0, dt_s=0.5, sensors=Stills({"cam_f0": images}))
# plan: what their code made of it, as (metres ahead, metres to the left) every dt_s
write_sample(f"{SAMPLES}/vavam/demo", registry.policy("vavam"), given, plan, "their demo, at commit 1234567")
```

From then on the check asks the policy the same and compares the plans (`within_m`, 0.1 m unless said otherwise). `SAMPLES` is
`../user_data/samples/`, which is not part of the repository. No policy has an example yet. Until it has, `sample` is "not measured".

### What it has been tried on

- **Dataset side, real recordings:** 40 mistakes, built into right adapters one after the other. On Argoverse 2 all were rejected, on
  KITTI 39. There, images that are half a second old are "not measured". With the right adapters nothing fails.
- **Dataset side, a computed recording** whose truth is known (`tests/audit/recording.py`), with every change of the code: more than
  80 mistakes have to be rejected by name, and what is only unusual has to pass, such as a vehicle that waits, or poses with gaps.
- **NVIDIA's adapter** has been tried on computed files in NVIDIA's layout, not on the dataset itself. With videos through NVIDIA's
  lens, the right calibration passes, and one that is half a metre too high or turned by four degrees is rejected. A lens that is
  only wrong towards the rim passes: from one image to the next, that hardly shows. Look at the pictures for it.
- **Policy side:** the policies of this repository, and the code that prepares the input of Alpamayo 1.5, Alpamayo 2, VaVAM and
  DiffusionDrive, with a small stand-in for the network. The errors of June were put back into it and are rejected. No trained
  network has gone through it yet. The scenes are drawings: a network that knows only photographs may plan nothing sensible in them.
  Then `speed`, `command` and `tracks` are "not measured", and only an example of its authors shows whether it reads its input right.

## Suites

Left to themselves, two policies with plans of different length are not asked at the same moments, and
their scores cannot be compared case by case. A suite is a fixed list of clips and moments, chosen once for all
policies and kept in `suites/<name>.json` together with a hash of every clip.

```bash
python suites.py check                                  # suites and clips are what they were
python suites.py build my-suite --dataset synthetic --level closed_loop_tracks --clips all
python suites.py build my-list --dataset nvidia --level open_loop --clips clips.txt      # a clip id per line
```

`build` says what it has left out and why. It also says when the dataset does not tell which clips are from one drive, as
NVIDIA's does not. Each clip then counts as a drive of its own, and every verdict on the suite repeats that note.

| suite | level | cases |
|---|---|---|
| `synthetic-open` | open loop | 60 clips, 3 decisions each |
| `synthetic-closed` | closed loop on tracks | the same 60 clips, one drive each |
| `synthetic-images` | closed loop with images | 6 of them, for policies that drive by drawn images |
| `synthetic-busy`, `synthetic-quiet` | closed loop on tracks | 30 clips each, for comparison: in `synthetic-busy`, somebody brakes, stands or crosses ahead in every clip; `synthetic-quiet` has mostly bends and slower cars |

Git ignores new files in `suites/` and `manifests/` unless their names begin with `synthetic-`. A list of clips may count as part of
its dataset, and NVIDIA's licence forbids passing any part of its dataset on (section 4.6 on its
[page](https://huggingface.co/datasets/nvidia/PhysicalAI-Autonomous-Vehicles)). Where the licence allows it, `git add -f` commits a
list anyway.

### Suites of Gold

Every scoring run changes what is in Gold. A suite therefore takes its clips from a **release**: Gold as it was after one run,
under a name that stays.

```bash
# in the Spark container, after Gold scoring. For another dataset than NVIDIA's, add --dataset
docker compose exec -w /opt/spark spark-iceberg python -m nvidia_ingestion.release_gold make 2027-01
# on the host
R=../user_data/releases/nvidia/2027-01.json
python suites.py build gold-closed --release $R --level closed_loop_tracks --clips gold --draw 230          # for verdicts
python suites.py build control-closed --release $R --level closed_loop_tracks --clips control --draw 230    # outside Gold, to compare it with
python suites.py build gold-open --release $R --level open_loop --clips gold --draw 230 --without trained_on.txt
python suites.py build discovery --release $R --level closed_loop_tracks --clips all --draw 500 --discovery    # to search for failures
python manifests.py build train-2027-01 --release $R --clips gold       # of what is left, the clips to train a policy on
```

`trained_on.txt` names the clips that a policy was trained on, one in each line. For its Alpamayo models NVIDIA publishes them
with the dataset ([since version 26.10](https://huggingface.co/datasets/nvidia/PhysicalAI-Autonomous-Vehicles)):

```bash
python -c "
import pyarrow.parquet as pq
clips = pq.read_table('splits/alpamayo_aligned.parquet').to_pylist()
print(*(c['clip_id'] for c in clips if c['split'] == 'train'), sep='\n')" > trained_on.txt
```

- **In closed loop the policy takes over before it gets difficult**: three seconds (`--lead-s`) before the moment with the
  heaviest traffic, or earlier if the drive would not fit into the rest of the clip. Where that moment comes too early, the
  clip is left out. A clip without one begins after four seconds, as in any other suite.
- **The moments come from `planning/conflict_runner.py`.** If its file is from before 2026-12-27 it has none: run it again,
  and Gold scoring after it. `make` says how many Gold clips have one.
- **`--draw` takes clips at random**, always picking the same clips for a given suite name. It takes a second clip from a drive only
  after every drive has given one. If a clip has no case, the next clip takes its place.
- **`--without` leaves out whole drives**: those in other suites or in training manifests, or the drives of the clips in a file. A
  policy must not be judged on what it was trained on. When a dataset does not say which clips come from the same drive, as
  NVIDIA's does not, `--without` leaves out only the listed clips themselves, and the suite notes this.
- **For verdicts, take no more clips than needed** ([how many](#runs-and-verdicts)), because their drives cannot be used for
  training afterwards ([Training manifests](#training-manifests)).
- **A suite keeps what is known about its clips**: the kind of situation, the light, how much traffic there is and how hard it
  is to see. Results are broken down by these ([Scorecard](#scorecard)). If the dataset names no situation, it is what brought
  the clip into Gold: `traffic`, `perception`, `either` (each would have been enough) or `both` (it took the two together). In a
  discovery suite, it can also be `failure` ([Finding failures](#finding-failures)).
- **A release is never changed, and its name is not used again.** It is stored in `<dataset>_gold.release` and
  `<dataset>_gold.release_clip`. The scores it was made from can still be read in Spark, however often Gold is scored again:
  `SELECT * FROM iceberg.nvidia_gold.clip_scores VERSION AS OF '2027-01'`. A suite holds the name and the hash of its release,
  so every result leads back to it.

## Finding failures

Gold holds the clips with the heaviest traffic and the worst view, whoever drives. A driving policy may also fail in other clips.
`failures.py` finds these, and the next Gold release takes them in for training.

```bash
# on the host: a suite to search in, and what policies get wrong there
python suites.py build discovery --release $R --level closed_loop_tracks --clips all --draw 500 --discovery
python failures.py discovery --policy route_idm,constant_velocity
# in the Spark container: Gold once more, with the options that it was built with before, and the next release
docker compose exec -w /opt/spark spark-iceberg python -m nvidia_ingestion.pipeline --gold
docker compose exec -w /opt/spark spark-iceberg python -m nvidia_ingestion.release_gold make 2027-02
# on the host: the clips to train on
python manifests.py build train-2027-02 --release ../user_data/releases/nvidia/2027-02.json --clips gold
```

- **A suite is for searching or for judging, never for both.** Found failures are meant for training, and no policy may be judged on
  clips it was trained on. Therefore, no drive appears in both kinds of suite. `failures.py` accepts only discovery suites
  (`--discovery`), which gates and comparisons reject. A discovery suite leaves out the drives of all other suites, the drives of
  all training manifests, and the one drive in five [kept back](#training-manifests) for later suites.
- **Search in all clips of a release, not only in Gold.** Finding a failure in a clip that is already in Gold adds nothing to Gold.
- **A clip counts as failed** if the policy fails in one of its cases in at least half of the seeds. Cases that say nothing about
  the policy do not count: those where the recorded driver also fails, those that the simulator cannot finish, and those where the
  policy's own program ends with an error or without a usable plan.
- **Closed loop finds more reliable failures.** In open loop nobody drives, and where a plan collides says little about where the
  policy fails when it does drive ([ALPASIM.md](ALPASIM.md)). Running 500 clips takes 500 simulated drives for the recorded driver,
  who goes first, plus 500 for each policy. On four x86 cores, 1,000 simulated drives take 40 to 60 minutes
  ([Closed loop](#closed-loop)), plus the time the policy takes to plan.
- **Each suite and policy has a file** in the dataset folder: `.failures/<suite>--<policy>.parquet`. This file records which clips
  failed, when, how, and with whom. Re-running the policy on the same suite replaces the file; deleting it keeps those failures out
  of the next Gold.
- **Failures get places of their own in Gold.** No score changes, and the hardest clips stay the same. Failures are added on top, up
  to 10% of Gold (`--failures-pct`, 0 for none), which means up to 352 places alongside 3,174 other clips. If there are more
  failures than places, the policies take turns, each drawing from its failed clips in random order. Gold scoring prints how many
  were left without a place. The 10% limit is a first guess; a search on real clips must show how many places are needed.
- **The release names them.** When a clip enters Gold only because of a failure, `why` is set to `failure`. For every clip with a
  failure, whether it gets a place or not, `failed_by` lists the policies that failed in it, each with the moment of failure in
  microseconds on the clip's clock. Training code can read both fields from the [exported table](#training-manifests).
- **For a verdict, these clips are not in Gold.** Because each was picked for the failure of a specific policy, comparing policies
  on them would be unfair to that one. A suite for verdicts counts them among the clips outside Gold.
- **Search somewhere else after training.** On clips that it was trained on, a policy shows what it remembers. `failures.py` reports
  how many clips in the suite the policy has already seen in training.

## Training manifests

How a policy drives in a clip it was trained on says little about how it drives anywhere else. Every drive therefore serves either
training or judging, never both. A **training manifest** lists the clips for training. Like a suite, it is a file with a hash, in
`manifests/<name>.json`, and is never edited.

```bash
python manifests.py build train-2027-01 --release $R --clips gold       # after the suites
python manifests.py check                                               # do manifests and suites still keep apart?
python manifests.py export train-2027-01 --out ../user_data/lists       # for the training code
```

`build` reports what it leaves out and why:

- **Every drive in a suite that judges policies.** Likewise, `suites.py build` automatically leaves out every drive in a manifest.
  Discovery suites do not count here, because [what is found in them](#finding-failures) is meant for training.
- **One drive in five** (`--reserve`), for later suites. Otherwise, a policy trained again and again would soon have seen everything.
  A hash of the drive's name decides, so all manifests leave out the same drives.
- **What the publisher keeps for tests**, if the adapter marks it (`ClipInfo.split`). NVIDIA's adapter does not. Instead, write the
  list with the command [above](#suites-of-gold), using `!= 'train'`, and pass it to `--without`.
- **Withdrawn clips.** NVIDIA, for example, withdraws some now and then. `export` also drops clips that were withdrawn after the
  manifest was built.

`export` writes two files: a `.txt` file with one clip id per line (which `materialize.py --clips-file` also accepts), and a `.parquet`
file with one row per clip: its drive, the light, and what the release knows about it, including the policies that failed in it.

**A suite that has done its work can be given up** with `--give-up gold-closed`, for example once the next release has its own
suite. The manifest records this choice, and no policy trained with that manifest can be judged by the given-up suite again.

**A policy's sheet names the manifests it was trained with** ([registry/](registry/README.md)). A run then reports how many clips of
its suite the policy knows, and gates and comparisons reject such a suite. The same check works for a policy from elsewhere if its
training clips are known. Record them, and name the record in the sheet:

```bash
python manifests.py record alpamayo --dataset nvidia --clips trained_on.txt
```

A record leaves nothing out and blocks no clips from new suites. It only states what that one policy has seen.

**What it does not notice.** If the dataset does not say which clips come from the same drive, the manifest leaves out only the exact
clips in the suites and notes this. Nor does anything detect whether another drive passed through the same place, or whether the same
drive appears in another dataset. The place can matter: 89.6% of the test scenes in NAVSIM v1 lie within 4 m of a training scene. When
trained without those places, DiffusionDrive and two other policies with sensors score 3.4 to 6.1 points lower on the same scenes
([Poh et al., 2026](https://arxiv.org/abs/2611.28177)).

## Runs and verdicts

`run_suite.py` runs policies on a suite, `gate.py` decides whether a new policy may take the place of an old one. The
gate runs whatever has not run yet, so this one line goes from nothing to a verdict:

```bash
python gate.py synthetic
```

```text
synthetic: is route_idm at least as good as constant_velocity?
  recorded driver   fails in 0 of 60 cases
  baseline          constant_velocity on synthetic-closed; measured is the share of failed cases
  open loop         route_idm 0.933, constant_velocity 0.768: no reason to stop
  closed loop       60 drives, 60 cases: route_idm 0.0%, constant_velocity 80.0%
  difference        -80.0 points (above zero is worse), 95% interval -91.1 to -66.9, margin +10.0
                  drives  route_idm  constant_velocity  difference (interval)
  by situation
    bend              12       0.0%             100.0%  -100.0 (-100.0 to -20.1)   better
    braking           12       0.0%             100.0%  -100.0 (-100.0 to -20.1)   better
    crossing          12       0.0%             100.0%  -100.0 (-100.0 to -20.1)   better
    lead              12       0.0%               0.0%    +0.0 (-40.0 to +40.0)    too few drives
    standing          12       0.0%             100.0%  -100.0 (-100.0 to -20.1)   better
  note              input check of the dataset: could not tell: slope, standing, classes

PASS: route_idm against constant_velocity: it is better, by at least 66.9 points
```

**Runs.** `python run_suite.py --suite synthetic-open --policy constant_velocity,route_idm` alone gives the scores side by
side. Each run has a folder in `../user_data/runs/`, whose name contains a hash of everything that can change a score. The same
command therefore continues a run that was stopped and only reports one that is complete, and a change in the code, the
weights or the suite starts another run. What the policy does wrong counts as a failure. What the evaluation could not do
does not count, and leaves the run incomplete until it has been repeated. Up to one in twenty cases are repeated at once, at
the end of the run. A clip that can never be read has to be left out, in a suite with another name. Large suites are driven
in batches of 200 cases.

**Gates.** A gate is a file in `gates/` with suite, baseline, candidate, measure and margin. It is registered with the first
start and cannot be changed afterwards. To ask another question, give it another name.

```yaml
name: my-gate
suite: synthetic-closed             # closed loop: open loop never lets a policy through
screen: synthetic-open              # optional: stop here if it is worse than constant velocity
baseline: constant_velocity
candidate: route_idm
measure: auto                       # failed cases if the baseline fails often enough, scores otherwise
margin: {failed: 0.10, score: 0.05} # how much worse it may be before it matters
seeds: 1
```

The verdict is `pass`, `fail` or `inconclusive`. The last is the usual one with too few drives, and no pass:

| drives | smallest difference found in 4 of 5 tries | an equally good policy passes a 10-point margin in |
|---|---|---|
| 60 | 20 points | 22% of tries |
| 100 | 16 points | 36% |
| 150 | 13 points | 52% |
| 230 | 11 points | 72% |
| 400 | 8 points | 93% |
| 940 | 5 points | 98% |

These are exact values for two policies that differ on 30% of the drives. The less they differ, the fewer drives it takes: at
10%, an equally good policy passes in 72% of tries with 100 drives, and in 92% with 150. A policy that is worse by the margin
passes in at most 2.5% of all tries. `intervals.py` says how that is achieved, and `tests/audit/test_gate.py` computes it.
Clips from one drive count as one, however many there are.

**In Iceberg.** These programs and `compare_suites.py` only write files. One job lands whatever is new in their folder:

```bash
docker exec -w /opt/spark spark-iceberg /opt/spark/bin/spark-submit nvidia_ingestion/land_runs.py
```

| table | a row per |
|---|---|
| `eval.run` | complete run: suite, policy, versions, machine, result, and `run.json` in full (`record`) |
| `eval.decision` | open-loop case and seed, with the plan, and the share of the view that converted images cover |
| `eval.rollout` | closed-loop case and seed, with the path, beside the rollouts of `rollouts.py` ([EPISODES.md](EPISODES.md)) |
| `eval.suite`, `eval.suite_case`, `eval.policy` | suite with its Gold release (`purpose` marks discovery suites), case in it with what is known about the clip, policy sheet |
| `eval.run_class` | run and class of clips: share of failed cases and score, with their intervals |
| `eval.gate` | version of a candidate that a gate has judged, with the terms and the verdict |
| `eval.gate_class`, `eval.gate_scene` | verdict and class of clips, verdict and case that was compared: what the scorecard shows |
| `eval.comparison`, `eval.comparison_class` | version of a policy with which two suites were compared, with the terms and the verdict; verdict and class of clips in the suite |

Landing a run again replaces only its own rows, and incomplete runs are not landed. A gate or a comparison may have seen several
versions of a policy; `latest` marks the last one.

This finds the clips that a candidate fails and the baseline does not, to look at them and to curate more of their kind. If the
suite is one of a Gold release, it also says how much traffic each of them had in that release and how hard it was to see, as
ranks from 0 to 1:

```sql
SELECT clip_id, situation, condition, traffic, perception, candidate_outcome, candidate_after_s
FROM iceberg.eval.gate_scene
WHERE gate = 'my-gate' AND latest AND fails = 'candidate'
ORDER BY traffic DESC, clip_id
```

Not there yet: a lock on the GPU, and fetching scenes in batches that fit the disk. Both come with the renderer
([PROVING_GROUND.md](PROVING_GROUND.md)).

## Comparing two suites

Gold is meant to hold the harder situations. To test whether it does, one policy drives a suite of Gold clips and a second suite,
its **control**, of clips picked at random outside Gold. If the policy fails more often on Gold, then Gold is harder for that policy.
Again, one command goes from nothing to an answer:

```bash
python compare_suites.py synthetic-constant-velocity
```

```text
synthetic-constant-velocity: is synthetic-busy harder than synthetic-quiet for constant_velocity?
  recorded driver   fails in 0 of 30 cases of synthetic-busy
  recorded driver   fails in 0 of 30 cases of synthetic-quiet
  suite             synthetic-busy: constant_velocity 100.0% in 30 drives, 30 cases
  control           synthetic-quiet: constant_velocity 60.0% in 30 drives, 30 cases
  measured          share of failed cases
  difference        +40.0 points (above zero is harder), 95% interval +16.6 to +59.3, margin +15.0
                  drives  constant_velocity  difference to the whole control (interval)
  by situation
    braking           10             100.0%   +40.0 (-7.1 to +63.5)     too few drives
    crossing          10             100.0%   +40.0 (-7.1 to +63.5)     too few drives
    standing          10             100.0%   +40.0 (-7.1 to +63.5)     too few drives
  note              synthetic-busy: input check of the dataset: could not tell: slope, acceleration, origin, standing, classes
  note              synthetic-quiet: input check of the dataset: could not tell: slope, standing, classes

HARDER: synthetic-busy against synthetic-quiet for constant_velocity: it is harder, by at least 16.6 points
```

A comparison is a file in `comparisons/`. Like a gate, it is registered with the first start and cannot be changed afterwards:

```yaml
name: my-comparison
suite: gold-closed
control: control-closed
policy: constant_velocity
measure: failed                     # or score, for a policy that hardly ever fails
margin: 0.10                        # up to so much harder still counts as equally hard
seeds: 1
```

The verdict is `harder`, `not harder` or `inconclusive`. In a gate, both policies drive the same clips. Here the two suites have
different ones, so chance plays a part in both, and more drives are needed:

| drives in each suite | smallest difference found in 4 of 5 tries, if the policy fails in 10% / 50% of the control | with a margin of 10 points, two equally hard suites are called `not harder` in |
|---|---|---|
| 60 | 23 / 26 points | 23% / 16% of tries |
| 100 | 17 / 21 points | 46% / 22% |
| 150 | 13 / 17 points | 68% / 34% |
| 230 | 10 / 14 points | 89% / 49% |
| 400 | 8 / 11 points | 99% / 75% |
| 940 | 5 / 7 points | 99% / 98% |
| 3,000 | 3 / 4 points | 99% / 98% |

These numbers are exact for drives that either fail or do not. A suite that is no harder gets the verdict `harder` in at most 2.5% of
all tries, and one that is harder by the margin gets `not harder` in at most 2.5%. `intervals.py` explains the method, and
`tests/audit/test_compare_suites.py` computes these rates along with this table.

- **The two suites must match in everything except their clips**: dataset, level, length of the drives, and the rule for when the
  policy takes over. Two suites that `suites.py` has built from the same release with the same options do
  ([Suites of Gold](#suites-of-gold)). Suites that do not match are refused.
- **A verdict applies to one policy.** Another policy may find the two suites equally hard, and needs its own comparison. Each
  comparison is a separate try: with two of them, luck alone produces a `harder` verdict in up to 5% of the cases.
- **Quiet clips can be missing.** A drive has to lie between the first and the last label of its clip. Outside them, nobody can tell
  whether the road was empty or was just not labelled. So a clip is in no suite if its first road user appears after the start of the
  drive, or its last one is gone before the end. If the control has lost more such clips than Gold, it tends to be harder than random
  clips are, and the difference tends to come out too small. The verdict says how many clips each suite has lost, and why.
- **What makes a suite harder?** Each class of clips in the suite is compared with the whole control. This breakdown does not affect
  the verdict ([Scorecard](#scorecard)).
- **Existing runs are reused.** If the policy drove either suite before the terms were registered, the verdict says so, because the
  terms could have been chosen with those results in view.
- **Terms for NVIDIA's dataset are ready** in `nvidia-constant-velocity.yaml`, which also has the commands that build both suites.
  `nvidia-route-idm.yaml` asks the same for a policy that yields to everybody in its way. It is optional.

## Scorecard

A verdict says whether a policy is good enough. The scorecard says where it is not. `gate.py` writes it beside the verdict, as a
page that needs no network: `../user_data/runs/gates/<gate>/scorecard.html`. `python scorecard.py <gate>` writes it once more. It
has the comparison of the verdict for each class of clips, and every case behind it, those first in which only the candidate
fails. A click on a class leaves only its scenes. A click on a scene shows it from above: both drives, the recorded driver, everybody
near them and whom they hit.

`compare_suites.py` writes such a page too: `../user_data/runs/comparisons/<comparison>/scorecard.html` (once more with
`python scorecard.py comparisons/<comparison>`). It sets each class of clips in the suite against the whole control and lists the
cases of both suites. Because only one policy is involved, each scene shows one drive rather than two.

| clips are looked at by | classes | where that is known from |
|---|---|---|
| situation | as the dataset calls them, or what brought the clip into Gold | the adapter, else the release |
| light | day, dawn or dusk, night | the sky in the images if it has been measured (`nvidia_ingestion/sky_brightness_runner.py`), else the height of the sun at the time and place of the recording |
| traffic, and how hard it is to see | the lower half of the dataset, up to 90%, up to 98%, and the rest | the two axes of the release, as ranks among all clips of the dataset |

- **Classes decide nothing.** The rule of the verdict was fixed beforehand, and it is about all clips. A class shows where to
  look, and can be a reason to register a gate on more clips of its kind.
- **Most classes hold too few drives, and the scorecard says so.** Since many are looked at together, their intervals are wider
  than the one of the verdict. Only then are all of them right in 95% of such tables: with intervals of the usual width, one class
  of twenty would look better or worse by chance alone. With ten classes, it takes 86 drives in one before a policy that is just as
  good can be called so (within 10 points).
- **Each kind of class is looked at alone.** Hardly a drive would be left where night meets heavy traffic.
- **A suite only knows what was known when it was built.** What it says nothing about is named below the table. Suites from before
  2026-12-28 know the situation only. To have the rest, build them again under another name.
- **A verdict from before 2026-12-28 has no classes yet.** Start its gate again: it keeps all complete runs, and does not count as
  another try.
- **The page is made from the dataset**, so the dataset's licence applies to it, and it has to be deleted together with the
  dataset. Without the dataset, the page is still written, but without the drawings.

`run_suite.py` prints the same classes for each policy alone: share of failed cases, score, and a mark where the drives are too few.

**Dashboard.** Superset shows the same for all runs and verdicts that have been landed. While the stack is running (`./start.sh`), this puts
the dashboard there, or brings it up to date after a change in this repository. In `Lakehouse/Iceberg`:

```bash
python superset/build_eval_import.py
```

It needs `requests` and `pyyaml`, and the environment variable `SUPERSET_ADMIN_PASSWORD` if the password is not `admin`. The dashboard is at
`http://localhost:8088/superset/dashboard/proving-ground/`. Under *Verdicts* one chooses a verdict and sees its classes and scenes, and a click on
a class leaves only its scenes. *Policies* compares the newest run of every policy on a suite, and *Suites* has the comparisons of two suites.
What somebody has changed in these charts is replaced, so save your own ones under another name. The Helm chart has no Superset.

## Serving, budgeting and the episode space (added 2026-09-21)

Three tools sit beside the evaluator; none imports it or AlpaSim, they consume outputs.

**`materialize.py MODE`** — serve a Gold selection in a validator's compatibility
mode (호환 모드로 진열). `openloop` writes a clip list for `run_eval.py`; `nurec`
builds a `LOCAL_USDZ_DIR` directory of NuRec scenes (cached ones hardlinked, missing
ones fetched with `--download`, clips with no artifact listed as reconstruction
candidates). Reusing a NuRec directory replaces its previous selection. A directory with unmanaged
USDZ files must stay separate from the served cohort. `ncore` stages each clip in NVIDIA's `pai-clip-dl` layout and runs
NVIDIA's own PAI→NCore converter (`ncore/README.md`). Every mode writes a
`manifest.json` naming what was served and what was skipped.

**`skip.py`** — rollout triage, the validation-budget tool. `features` joins the curation axes,
the open-loop reference ladder and closed-loop per-clip outcomes into one table;
`fit` evaluates a leave-one-out screen (predicted closed-loop failure) against the
baselines as recall-vs-budget; `select` ranks every featured clip and emits the
rollout list for a budget — the dial. Needs `.skip_venv` (numpy, pandas,
scikit-learn). Results in `SKIP.md`.

**`episodes.py`** — makes the scenario × episode space explicit: one row per
decision window (`harness.decision_times`), Cosmos augmentation window
(`cosmos_augmentation/batch_manifest.json`) and NuRec scene, each tagged with a
`scenario_id` = recording condition × augmentation × serving mode. Writes
`user_data/episodes_*.parquet`; `nvidia_ingestion/build_episode_tables.py` lands them
as `nvidia_gold.episode` and `nvidia_gold.scenario`. `--clips-file`
limits it to the clips of a manifest.

The curation-axis runners (`planning/conflict_runner.py`, `behavioral_runner.py`,
`camera_perception_runner.py`) take `NFS_ROOT=<dir>` to score a slice such as
`.av_slice_nurec` instead of the NFS subset; the NuRec slice is scored that way
because its clips are not in the on-disk subset.

## Files

| file | role |
|---|---|
| `scenario.py` | `Scenario` / `Observation` types and the `DatasetAdapter` contract |
| `adapters.py` | `NvidiaAdapter` (rig→world lift, footprint, tracks) and the list of adapters |
| `synthetic.py` | a computed dataset: 60 short drives in five situations with known answers, for tests and CI |
| `stand_in.py` | drawn images for it, as an adapter's images and as AlpaSim's renderer, and a policy that drives by them alone |
| `registry.py`, `registry/` | a sheet for every policy and dataset, the cameras they mean, and the table of what runs where |
| `cameras.py` | lenses, and the images of one camera made out of those of others |
| `suites.py`, `suites/` | fixed lists of cases, also from a Gold release, so that all policies are measured at the same moments |
| `failures.py` | finds the clips in which policies fail, as a signal for the next Gold |
| `manifests.py`, `manifests/` | fixed lists of clips to train policies on, with none of a drive that is in a suite for verdicts, and records of what policies were trained on |
| `check_inputs.py`, `check_dataset.py`, `check_images.py`, `check_policy.py` | the input check: the program, and what it asks of an adapter, its cameras and a policy |
| `findings.py`, `drive.py` | how an answer is found, and a clip as arrays for it |
| `run_suite.py` | runs policies on a suite, continues what was stopped, keeps the full record |
| `gate.py`, `gates/` | compares a candidate with a baseline on terms that were registered before, and gives the verdict |
| `compare_suites.py`, `comparisons/` | compares two suites for one policy in the same way: is Gold harder? |
| `registered.py` | what gates and comparisons share: the terms fixed before any run, the runs themselves (these also for `failures.py`), and their verdicts |
| `intervals.py` | intervals from the drives that were seen: for one group, for the difference between two, and for many groups at once |
| `classes.py` | the classes of clips that results are broken down by |
| `scorecard.py`, `scorecard.html` | the page of a verdict: classes, scenes, drawings |
| `policy_server.py`, `policy_client.py` | a policy in a process and Python of its own, behind AlpaSim's driver protocol |
| `protocol.py`, `proto/`, `frames.py` | that protocol: AlpaSim's message files, and vehicle frames in both conventions |
| `closed_loop.py` | the closed-loop evaluator: outcome and score of every drive |
| `alpasim_scene.py` | writes a `Scenario` as a scene that AlpaSim can drive in |
| `alpasim_drive.py` | runs in AlpaSim's own Python and starts its runtime |
| `metrics.py` | MF-PDMS sub-metrics, OBB collision, comfort |
| `evaluator.py` (`harness.py` is a re-export shim) | decision times, no-future `Observation` construction, scoring; per-decision rows with `run_eval.py --per-decision` |
| `policies.py` | `Policy` contract + oracle, naive baselines and two rule-based planners |
| `policy_alpamayo.py` | Alpamayo-1.5-10B (real VLA driving model) through the same contract |
| `run_eval.py` | CLI for any policy and any list of clips, open loop only |
| `provenance.py` | commit, hashes of code and weights, and the machine, as each run records them |
| `publish.py` | optional Iceberg write of what `run_eval.py` found (`eval.policy_runs`) |
| `BENCHMARKS.md` | recorded scores, cost and resources per run; model-availability notes |
| `PROVING_GROUND.md` | gap analysis and implementation plan: from these parts to one evaluation system on Gold |
| `materialize.py` | serve a Gold selection in a serving mode (openloop / nurec / ncore) |
| `skip.py` | validation-budget screen: features / fit / select |
| `episodes.py` | scenario × episode rows for Iceberg (`nvidia_ingestion/build_episode_tables.py`) |
| `alpasim/` | `install_runtime.sh` for `closed_loop.py`. The older layer with NVIDIA's scenes: policy bridge (AlpaSim plugin, `driver=harness`), `run_scene.sh` (catalog or `LOCAL_USDZ_DIR`), `per_clip.py` |
| `ncore/` | NCore v4 serving mode: staging script + vendored NVIDIA converter |

`run_eval.py` deliberately has no Spark dependency — the evaluation pipeline should
be usable by people who do not run this lakehouse. `publish.py` and
`nvidia_ingestion/land_runs.py` are the opt-in steps for people who do.
