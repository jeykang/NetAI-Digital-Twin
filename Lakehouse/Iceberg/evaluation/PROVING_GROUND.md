# The proving ground on Gold: gap analysis and implementation plan

2026-12-26. Updated on 2026-12-29: the first of three [milestones](#milestones) is built. Gold now works with any
dataset, dataset and policy must pass an input check before any score is made, a policy gets the images of the
cameras that it was trained with, one command tests whether Gold is harder than random clips, the clips in which a
policy fails come back in the next Gold release, and no clip serves both training and judging.

The long-term goal is one system that evaluates driving policies (each in its turn the system
under test, SUT) on Gold-tier data, open loop and closed loop, and feeds what they get wrong back
into curation. This note compares that goal with the repository at `f62094f`, to which its line
numbers refer, and plans the work. Steps marked ✓ are done; [README.md](README.md) says how to use
what they brought.

Four facts frame the plan:

- The licence for NVIDIA's dataset ends on 9 January 2027. Another dataset follows; which one is
  open.
- The system is not meant for one policy. It should take as many kinds of policy as possible.
- The only machine available for now is the DGX Spark, which has an ARM processor. The A10 is down.
- There is no HD map apart from those inside NVIDIA's own scenes.

Terms follow [TERMINOLOGY.md](../TERMINOLOGY.md). Paths are relative to this folder, or to
`Lakehouse/Iceberg/` for `nvidia_ingestion/` and `planning/`. Numbers marked ≈ are estimates.

## Short answer

**Most of the parts exist, and for policies that drive by tracks they now work together.** One
command, `python gate.py synthetic`, runs a candidate and a baseline on frozen suites, open loop and
closed loop, keeps what it takes to repeat the runs, and ends in a verdict. CI does that with every
change, on x86 and on ARM, without a dataset or a GPU. Gold can be built from any dataset with an
adapter, and kept as a release that suites and results cite.

**Still missing are the next dataset and a renderer.** No learned policy has run in its own server yet, and the
Spark has no renderer. Even so, the loop is closed: a policy's failures get places in the next Gold release, and
one program lists the clips for training. So far this loop has been tried only on synthetic scenes. Two
contracts sit at the centre of the plan, one for datasets and one for driving policies.

Five findings set the order of work:

1. **The evaluator could change datasets, Gold and the learned policies could not.** The evaluator reads
   any dataset through one adapter (`DatasetAdapter` in `scenario.py`). The programs that compute Gold's
   signals opened NVIDIA's files directly; now they use the adapter as well ✓, all but the lidar detector
   (`bevfusion/runner.py:206`). The learned policies asked for NVIDIA's cameras by name; now each asks for
   those it was trained with (`policy_vavam.py:43`), and gets their views from any dataset whose cameras are
   calibrated and cover them ✓.
2. **"As many policies as possible" and "only the Spark" pull apart.** Most public policies looked at
   are pinned to PyTorch 1.9 to 2.4; the Spark's GPU needs 2.7 or later. Giving every policy its own
   server settles the software conflict (a policy on Python 3.8 drives in a simulator on Python 3.12),
   but not the GPU. Such a policy has to be ported, or served from an x86 machine.
3. **Closed loop runs without NVIDIA's renderer, but not yet with realistic images.** The simulator
   AlpaSim drives any clip with an adapter on four CPU cores, with policies that read tracks and with
   one that sees only the images of a small stand-in renderer. What the Spark lacks is a photorealistic
   renderer. Until it has one, policies that use cameras get open-loop scores, not a verdict.
4. **Open loop cannot be the judge, and Gold has not been shown to select failures.** For VaVAM, the
   learned policy tested most so far, the open-loop score does not separate the scenes it drives
   cleanly from those it fails (`ALPASIM.md:245`). The curation axes rank its failures no better than
   chance (`SKIP.md:30`), and traffic conflict alone ranks them the wrong way round (`SKIP.md:34`).
   So closed loop decides, and "Gold is harder" is a registered test with a random control. The program for
   it is ready ✓; the test itself needs a dataset (E2).
5. **Older results cannot be compared with new ones.** The published scores come from version 1 of the
   evaluator (`README.md:100`), which is now at version 3, and the older rollouts do not say which
   version or seed produced them. Runs made with `run_suite.py` do.

The order that follows: close the old dataset (0), make results comparable (A), accept any dataset
(B) and any policy (C), run a suite with one command that ends in a verdict (D), drive in closed loop
(E), send failures back (F). A and D are done, B up to the new dataset itself, and the part of C and E that
the first milestone needs, with the input check (C3), the policies' cameras (C5) and the program that compares
two suites (for E2). Of F, the failures (F1) and the training manifests (F4) are done. **What can be built next
without a dataset or a GPU:** the search for similar clips (F2). Whether it beats random picking, only real clips
can tell. C4 and C6 need the Spark. The rest waits for the first of three [open questions](#open-questions):
which dataset comes next.

## What "done" means

1. One command runs a policy on a suite and resumes where it stopped.
2. Every number names its dataset, Gold release, suite, policy checkpoint, simulator, seed and scene.
3. A candidate gets a verdict against a baseline (pass, fail or inconclusive) by a rule that was
   fixed before the run.
4. A new dataset takes one adapter. A new policy takes one description and at most one bridge. The
   system itself says which policy can run on which dataset, and why not.
5. Failures enter the next Gold release as a quota of their own, and a registered test shows whether
   mining them finds more failures than random picking.

```mermaid
flowchart LR
  D["Dataset<br/>adapter"] --> G["Gold<br/>signals"]
  G --> L["Gold<br/>releases"]
  L --> S["Suites"]
  S --> N["Suite<br/>runner"]
  B["Bridges to<br/>learned policies"] --> P["Policy sheets<br/>and server"]
  P --> N
  N --> O["Open-loop<br/>evaluator"]
  N --> T["AlpaSim<br/>on tracks"]
  N --> R["AlpaSim with<br/>a renderer"]
  O --> E["Records"]
  T --> E
  R --> E
  E --> V["Verdict"]
  E --> C["Scorecard"]
  E --> F["Failures"]
  F -- "next release" --> L
  L --> M["Training<br/>manifests"]
  classDef todo stroke-dasharray:6 4
  class B,R todo
```

Dashed: still to be built. Only failures from discovery suites go back.

## Before 9 January

The licence runs twelve months from the download. When it ends, the dataset may no longer be used and
all copies have to be destroyed; annotations and metadata count as part of it ([dataset card][pai],
section 8). Whether that covers what was derived from it is for NVIDIA to say.

| | step | why |
|---|---|---|
| 0.1 | Ask NVIDIA: do scores, labels, twins, Cosmos variants, lists of clip identifiers and policies trained on it count as the dataset? Do the NuRec scenes (NVIDIA's neural reconstructions), which have an agreement of their own ([card][nurec-data]), end on their own date? | the answers decide how much has to go |
| 0.2 | List every copy: file share, MinIO with old snapshots and tags, Gold releases, slices, converted clips, twins and scenes, variants, runs and scorecards (`user_data/runs/`: the pages have drawings of its scenes), suites and training manifests (`suites/`, `manifests/`) with the lists exported from them, download and container caches on every machine, sample frames in this repository | the licence asks for such a list anyway (section 4.8) |
| 0.3 | If the data can still be reached: score the five reference policies that run on it with version 3 of the evaluator on the published slices. CPU only, ≈0.5 s per clip. All it needs is there | otherwise the version 1 tables have to be marked as final for this dataset |
| 0.4 | If time allows: test whether Gold is harder than random clips (E2). Constant velocity drives the 3,174 Gold clips and as many random ones in closed loop on tracks. CPU only. All it needs is there | shows on thousands of clips whether the traffic-conflict axis finds harder situations. The axis carries over to the next dataset |
| 0.5 | Say in the documents what will not run any more: `rerun_after_fixes.sh`, the registered triage test (`SKIP.md:155`), the nine-clip HUGSIM comparison (`HUGSIM.md:410`) | nobody should wait for them |
| 0.6 | Delete, and keep a log. Replace the sample frames | `DROP TABLE` alone leaves the files in place ([Iceberg][iceberg-ddl]), so check that the storage is empty |

For 0.3 and 0.4, in this folder. `slice.txt` has one clip id per line. 0.4 starts from a Gold release
([how to make one](README.md#suites-of-gold)), after `planning/conflict_runner.py` and the Gold stage have
run once more. Closed loop needs AlpaSim ([how to install it](README.md#closed-loop)).

```bash
python suites.py build slice-60 --dataset nvidia --level open_loop --clips slice.txt
python run_suite.py --suite slice-60 --workers 8 \
  --policy replay_human,constant_velocity,constant_turn_rate,reactive_idm,stationary

R=../user_data/releases/nvidia/2027-01.json
python suites.py build gold-tracks --release $R --level closed_loop_tracks --clips gold
python suites.py build control-tracks --release $R --level closed_loop_tracks --clips control --draw 3174
python compare_suites.py nvidia-constant-velocity
python compare_suites.py nvidia-route-idm           # optional
```

Each run begins with the [input check](README.md#input-check) of NVIDIA's adapter, which looks at 12 clips. So far the
adapter has passed it on computed files in NVIDIA's layout, not on the dataset itself, so try it before anything else:
`python check_inputs.py --dataset nvidia`. If something fails, nothing is scored until the adapter is repaired or the
sheet says why it may fail.

The test in 0.4 counts failed cases, and a suite with at most 5 points more of them counts as equally hard
([how it decides](README.md#comparing-two-suites)). These terms are in `comparisons/` and can be edited until the first
start registers them. Including the recorded driver, there are at most 12,696 drives. On four x86 cores they take
≈9 hours in light traffic and ≈13 hours with 80 road users per clip, less with more cores, plus the time to load the
clips. They leave up to 90 GB of logs, which may be deleted. With `--draw 1000` for both suites it is a third of that. In
4 of 5 tries this still finds a difference of 7 points, and with all clips one of 4 points. Times and sizes were measured
on up to 120 synthetic clips; nobody has tried it on the dataset, on a file share, or on thousands of clips.

The two suites use all of Gold, so no policy can be trained on any of it until both have done their work and are
[given up](README.md#training-manifests) (`--give-up gold-tracks,control-tracks`).

The second comparison is for `route_idm`, which keeps its distance and lets others pass. It takes half as long again and
asks something else: does Gold hold situations that are not solved by braking for whoever is in the way? The policy needs a
route, and in closed loop [the path of the recorded driver is one](README.md#closed-loop). On real traffic it fails in only
one or two drives in a hundred, so here only 2 points more count as equally hard. With all clips, a difference of 1.5 points
is then found in 4 of 5 tries.

## What exists, and what carries over

| part | today | carries over to a new dataset | missing |
|---|---|---|---|
| Gold ✓ | a camera and a lidar difficulty per clip (`nvidia_ingestion/edge_case_scorer.py`), from any dataset with an adapter; releases that stay as they were made (`nvidia_ingestion/release_gold.py`) | yes | the lidar detector for another dataset; until then the lidar difficulty knows only traffic and darkness there |
| Bronze, episodes | 16 common tables built from NVIDIA's files (`nvidia_ingestion/canonical_bronze.py`), seven of them from any dataset with an adapter (`nvidia_ingestion/common_tables.py`); episodes in 20 scenario classes (`EPISODES.md:42`) | table layout and code | episodes of another dataset |
| suites ✓ | frozen lists of cases with a hash, from any dataset with an adapter or from a Gold release (`suites.py`) | yes | |
| open-loop evaluator | six reference policies; VaVAM, DiffusionDrive and three Alpamayo versions | yes; images are converted to the cameras that a policy knows ✓ | the learned policies behind the policy server |
| closed loop on tracks ✓ | AlpaSim 0.224.0 on any clip with an adapter, the policy in a process of its own (`closed_loop.py`) | yes | |
| closed loop with images | AlpaSim 0.134.0 with our policy bridge on NVIDIA's scenes (`EPISODES.md:54`) | the bridge, after a port to 0.224.0 | scenes of the new dataset; a renderer for ARM |
| our own twins | NCore v4 (NVIDIA's sensor format) to NuRec, checked on nine clips (`nurec/README.md:215`) | the method | a converter for the new dataset |
| rollout triage | a screen and a budget dial (`skip.py`) | the method | rollouts to fit the screen on |
| runs and verdicts ✓ | one runner that resumes, a gate for policies and a comparison of suites, both with a rule fixed beforehand, a scorecard by class of clips, twelve `eval.*` tables landed run by run, a dashboard over them | yes | |
| the way back | the failures of a policy as a signal of Gold, with places of their own in the next release ✓ (`failures.py`); lists of clips to train on, with none of a drive that is in a suite for verdicts ✓ (`manifests.py`) | yes | a search for similar clips |

## What stands in the way

**One policy, three programs.** VaVAM sees eight frames in the open-loop evaluator and one in both
simulators, and AlpaSim's own driver does not seed it (`policy_vavam.py:44`,
`hugsim/clients/vavam_client.py:34`, `HUGSIM.md:275`). In our bridge every policy drives as if told
to go straight (`alpasim/plugin/alpasim_harness/harness_model.py:186`).

**Wrong inputs raise no error.** In June, SparseDrive and DiffusionDrive were judged on wrong inputs.
Between them these were velocities in world axes, an ego state from another moment than the images,
left and right swapped, and lidar points in the sensor's frame. That was found six months later
(`nvidia_ingestion/progress/2026-06.md:143`, `planning/diffusiondrive/VALIDITY_REPORT.md:8`). In the
trial for this note a test policy misread the frame of the tracks and ran into the car it should have
followed. Bench2Drive had to correct a camera projection error in its UniAD and VAD ports
([news][b2d]). The more policies are connected, the more often this will happen.

Seven more obstacles are gone:

- *Gold's signals went around the adapter.* Four programs looked for NVIDIA's label archives or its 120° front
  camera (`conflict_runner.py`, `behavioral_runner.py` and `camera_perception_runner.py` in `planning/`, and
  `nvidia_ingestion/sky_brightness_runner.py`), and the scorer read NVIDIA's own tables
  (`nvidia_ingestion/edge_case_scorer.py`). Now the programs ask the adapter and the scorer reads the common
  tables. NVIDIA's scores did not change.
- *Gold had no version*: each scoring run replaced it. Now a release keeps it (`nvidia_ingestion/release_gold.py`).
- *Each policy was scored at its own moments*, so runs with other horizons could not be paired. A suite now
  fixes the moments for all (`suites.py`).
- *Dropped cases left no trace.* Now every case that was asked for has a row with a status and a reason
  (`evaluator.dropped_case`).
- *A rollout did not say how it was made* (`rollouts.py`). Now a run names what it takes to repeat it, and is
  identified by a hash of all that can change a score.
- *The learned policies knew one vehicle.* VaVAM and DiffusionDrive took NVIDIA's cameras for nuPlan's, whose lenses are
  others. Now their images are converted.
- *Most evaluation tests never ran in CI*, 244 of 526 being skipped. Now each runs in at least one job.

AlpaSim keeps one trap: on a scene without a map, its own summary gives the off-road rate as 0.0. This
repository reads the outcome from the path instead, and leaves it empty where nobody can tell.

## What the next dataset has to offer

| the dataset has | what that makes possible |
|---|---|
| ego poses and tracked boxes | reference policies, the map-free predictive driver model score (MF-PDMS), the traffic-conflict axis, closed loop on tracks |
| + a front camera with calibration | policies with one camera, such as VaVAM; the perceptual axis |
| + cameras all around | policies with several cameras; reconstructing scenes |
| + lidar | policies that use it, such as DiffusionDrive; better reconstruction |
| + road edges or an HD map | off-road verdicts; policies written for nuPlan |
| + place and time of each clip | darkness where the sky cannot be measured |

- **Size.** Finding a difference of about 10 points in failure rate takes 230 Gold scenes that no compared
  policy has seen (see [Verdicts](#verdicts-)). nuScenes, for example, keeps 150 labelled scenes outside
  its training part ([split file][nusc-splits]). Long recordings can be cut into several windows, but
  windows of one drive are not independent and count for less.
- **Label rate.** In open loop, an actor is there for 0.2 s before and after each of its boxes. Where boxes
  are more than 0.4 s apart, as in nuScenes with two per second ([schema][nusc-schema]), the adapter has to
  fill in those between.
- **Which clips share a drive.** NVIDIA's dataset does not say. Each clip then counts as a drive of its own,
  and a verdict is less certain than it says.
- **Leakage.** A public dataset may be the one a policy learned from: UniAD was trained on nuScenes
  ([guide][uniad-train]), NAVSIM's policies on nuPlan recordings ([splits][navsim-splits]), VaVAM on
  both (`BENCHMARKS.md:159`). With a dataset that none of them knows, every clip counts for every
  policy.
- **Tools.** Loaders for scene reconstruction exist for Waymo, nuScenes, nuPlan, Argoverse, PandaSet
  and KITTI ([DriveStudio][drivestudio]).
- **Licence.** How long does it last? May scenes and variants be derived from the data, and results be
  published? May it be processed on a rented GPU?

## What runs where

| step | CPU, also in CI | DGX Spark (ARM) | GPU in an x86 machine |
|---|---|---|---|
| the lakehouse itself | yes | every image in `docker-compose.yml` is published for ARM; not tried | yes |
| Gold's signals | traffic conflict, behavioural score, sky brightness | detector confidence: not tried | yes |
| open loop, policies on tracks | yes | runs in CI on GitHub's ARM machines; not tried on the Spark | yes |
| open loop, learned policies | no | VaVAM and Alpamayo: AlpaSim's ARM image includes them ([Dockerfile][alpasim-docker]); others after a port | yes |
| closed loop on tracks | yes | runs in CI on GitHub's ARM machines, with the same verdicts as on x86; not tried on the Spark | yes |
| rendering | stand-in images only | NVIDIA publishes no ARM image; according to an AlpaSim collaborator at NVIDIA one might come in Q1 2027 ([issue][arm-issue]). An open library is to be tried (E3) | yes; the A10 with 24 GB was enough |
| reconstructing scenes | no | conversion to NCore yes (`ncore/README.md:107`), NuRec no (`ncore/README.md:104`); open library to be tried | yes |

There are three ways to realistic images: NVIDIA's ARM image once it is out, a renderer of our own on
an open library on the Spark, or a GPU in an x86 machine, own or rented. AlpaSim does not care which:
the stand-in renderer (`stand_in.py`) answers just five calls of its [renderer protocol][sensorsim].

## Design

### Four levels of evaluation

| | level | images | what it may decide |
|---|---|---|---|
| 1 | open loop: the policy plans at recorded moments and is scored by MF-PDMS | recorded | may stop a candidate that scores below constant velocity; never promotes one |
| 2 | closed loop on tracks: AlpaSim without a renderer | none | verdicts on policies that use no camera |
| 3 | two stages: the policy also plans from shifted start points, with views rendered in advance | rendered once | nothing until it agrees with level 4 on the same scenes; reported |
| 4 | closed loop with a renderer | rendered live | verdicts on every policy |

Level 3 is known as pseudo-simulation. On nuPlan it follows closed loop more closely than plain open
loop does (r = 0.89 against 0.83), with 13 calls of the policy per case instead of 80
([paper][pseudo]). It suits the Spark: the views are rendered once, wherever that is possible, and
every policy is then evaluated without a renderer.

### Datasets

The adapter is the only way into a dataset, for Gold's signals too ✓. Besides ego motion, tracks
and sensors it supplies camera calibration and mounting, route and driving command, the drive a clip
belongs to, its training or test part, place and time, and road edges if there are any. What it cannot
supply it says, in the same terms in which a policy says what it needs. A synthetic dataset is the
second adapter from the start: it keeps the contract honest and runs in CI.

### Gold releases and suites ✓

`release_gold.py` gives Gold a name. An Iceberg tag on `clip_scores` keeps the scores readable after the table
has been replaced and old snapshots have expired. `release` holds snapshot, axis, top share, threshold,
population and hashes of the signal files and of the scoring code; `release_clip` holds the axis values of
each clip, what brought it in, the moment with the heaviest traffic and the policies that failed in it. Both lie
in the Gold layer of their dataset, because a threshold holds for one dataset only: Gold is a top share of its own
population, and on top of that the clips in which [policies failed](#the-way-back). A release is never edited.

A suite is a frozen list of cases, each a clip and a moment, with a hash of the list and of every clip.
The runner refuses a list or a clip that does not match. `suites.py` makes these from a release
([how](README.md#suites-of-gold)):

| suite | cases | used for |
|---|---|---|
| `gold-closed` | ≈230 Gold scenes | the verdict |
| `control-closed` | as many random scenes from outside Gold | is Gold harder? |
| `gold-open` | ≈230 Gold clips outside the policies' training data | the open-loop screen |
| `discovery` | ≈500 random clips of the release, in Gold or not | finding failures, never a verdict |

- Two policies are compared only on cases neither was trained on ✓. This requires lists of their training clips,
  named in the policy sheets. NVIDIA publishes such a list for its Alpamayo models, marking 28,317 of 306,150 clips
  for testing ([dataset card][pai]).
- No suite for verdicts takes more of Gold than it needs, because any drive it uses is lost for training
  ([the way back](#the-way-back)).
- The policy takes over three seconds before the traffic is heaviest, or earlier if the drive would not fit into
  the clip. A clip in which that comes too early is left out, one without traffic begins after four seconds.
- A scene in which the recorded drive itself fails when replayed is left out, with the reason ✓.

### Driving policies

**Describe ✓.** Each policy has a sheet, a YAML file in `evaluation/registry/`: cameras (number, field of
view, projection, image history), lidar, tracks, route, command, text and map; what it returns, how far
ahead and how often; seed, memory, Python and PyTorch version, processor; training data and licence.
Set against what the dataset supplies, this gives one of three answers: *runs*, *runs adapted*, with a
list of what was adapted, or *cannot run*, with the reason. The table of all policies against all
datasets is generated from the sheets. An empty sheet is also the form to send to a partner who wants a
policy evaluated.

**Connect.** The server is there ✓, the bridges to learned policies are not. Every learned policy runs in
its own environment behind a small server (`policy_server.py`) that speaks `EgodriverService`,
AlpaSim's [protocol for policies][egodriver]. It covers sessions, seeds, images, ego motion, route, text
and tracks, and accepts a trajectory or acceleration and steering. The open-loop evaluator calls the same
server, so a policy is connected once and is the same program everywhere. Lidar is missing from the
protocol; a second service on the same port can carry it (tried). Behind the server sits one bridge per
family:

| family | the policy gets | it returns | brings in | bridge |
|---|---|---|---|---|
| AlpaSim driver | images, ego motion, route, command, text | trajectory | VaVAM, Alpamayo 1 to 2 | port of ours |
| our own `plan(obs)` | tracks, ego motion, images | trajectory | reference policies, any Python function | exists |
| NAVSIM, `AbstractAgent` ([guide][navsim-guide]) | up to 8 cameras, lidar, 2 s of history, command | trajectory | DiffusionDrive, TransFuser | small |
| HUGSIM client ([repository][hugsim]) | images, ego motion, command | waypoints | UniAD, VAD, LTF | our server in place of its pipes |
| CARLA leaderboard ([guide][carla]) | the sensors it asks for, route points | steering, throttle, brake | UniAD, VAD, TCP, ADMLP as ported by [Bench2Drive][b2d] | larger; closed loop only |
| nuPlan, `AbstractPlanner` ([source][nuplan-planner]) | tracks, route, HD map, traffic lights | trajectory | policies on tracks and map | only with a map |

ROS 2 stacks such as Autoware were not examined.

**Adapt the cameras ✓.** A policy expects the cameras it was trained with. How much that matters shows in
our own runs: with a 100° front view VaVAM passes a work zone in the opposing lane, with 65° it keeps
its lane and collides (`HUGSIM.md:302`, `:303`). So the images are converted to the views of the expected
cameras, and every result says how much of them is covered ([how](README.md#converted-images)). An image does
not say how far away things are: what lies below the horizon is taken to be on a flat road, the rest to be far
away. In closed loop the simulated vehicle carries the policy's cameras. Two versions of one policy are still
compared fairly that way. Between different policies the comparison only says which one drives better
with these cameras. The verdict says so, and with it the scorecard.

The evaluation code of the KITScenes dataset offers the same, by turning the image of one camera
([source][kitscenes]). **Still to be shown:** whether a trained network drives better with converted images than
with those of the dataset. That can be measured with C4.

**Prove the inputs ✓.** Nothing is scored before both sides have passed the input check
([how](README.md#input-check)). It asks every question for the usual mistakes as well, so that an answer
which the data cannot give is "not measured" and no pass.

- *Dataset:* the reported speed matches the poses at the same moment, what stands stays in its place, lidar
  points fall inside the tracked boxes, the ground lies at height zero, and the road moves through the images as
  the calibration says. Whether boxes projected into photographs cover the vehicles, a person sees in saved
  pictures.
- *Policy:* turning the world axes changes nothing. Every input that its sheet names reaches it. It goes on with the
  speed that it has now. At a junction the plan follows the command, left for left. A policy on tracks plans a
  shorter way behind a slower car, and not for the same car elsewhere. The same seed gives the same plan. On an
  example of its authors it plans the same through the server as in their code. Time per plan and peak memory are
  measured on the machine that runs it.

Put back on purpose, the errors of June are rejected. **Still to be shown:** no trained network has gone through the check
yet, and no policy has an example of its authors. Both come with C4.

**Choose the machine.** On the Spark, VaVAM and Alpamayo come first. DiffusionDrive is the next
candidate for a port, since it needs no compiled extensions (`planning/diffusiondrive/Dockerfile:7`);
UniAD, VAD and SparseDrive need those of mmcv and are harder. A policy that is not worth porting is
served from an x86 machine (`run_suite.py --policy-at host:port`), which AlpaSim allows
([operations][alpasim-ops]).

### Records ✓

`run_suite.py`, `gate.py` and `compare_suites.py` write files only, because the evaluation deliberately does not depend on
Spark (`README.md:969`). `nvidia_ingestion/land_runs.py` lands them, and landing a run again replaces its
own rows and no others.

| table | a row per | holds |
|---|---|---|
| `eval.run` | run | suite and policy with their hashes, what was adapted, commit, machine, versions of evaluator, simulator and renderer; how many cases were scored, withdrawn or failed by the policy |
| `eval.decision` | open-loop decision | the plan itself, so that a new scorer can score old runs; status and reason |
| `eval.rollout` | closed-loop rollout | run, seed, scene, takeover time, path, outcome, status and reason |
| `eval.suite`, `eval.suite_case`, `eval.policy` | suite, case in it, policy sheet | what the runs refer to, with the Gold release of a suite and what it is for; situation, light and ranks of each clip |
| `eval.run_class` | run and class of clips | share of failed cases and score, with intervals |
| `eval.gate` | version of a candidate that was judged | terms as registered before the run; estimate, interval and verdict |
| `eval.gate_class`, `eval.gate_scene` | verdict and class of clips, verdict and case | the comparison in each class; who failed in the case, and when |
| `eval.comparison`, `eval.comparison_class` | version of a policy with which two suites were compared; verdict and class of clips in the suite | the same for two suites: terms, estimate, interval and verdict; each class of the suite against the whole control |

A measure that could not be taken is stored as "not measured", never as zero.

### Runner ✓

`run_suite.py` takes a suite, checks policy against dataset, runs every case and seed, and writes a row as
soon as a case is over. The same command continues a run that was stopped. A run is named after a hash of
all that can change a score, so a change in code, weights or suite starts another one.

```bash
python registry.py check --dataset nvidia                    # which policy runs, runs adapted, cannot run
python suites.py build my-suite --release $R --level closed_loop_tracks --clips gold --draw 230
python run_suite.py --suite my-suite --policy constant_velocity,reactive_idm
python gate.py my-gate                                       # gates/my-gate.yaml: suite, policies, margin
python compare_suites.py my-comparison                       # comparisons/my-comparison.yaml: policy, suites, margin
```

Two things wait for the renderer: a lock on the GPU, and batches of scenes that fit the disk.

### Verdicts ✓

A gate compares a candidate with a baseline on the same cases. Suite, measure, margin and seeds are
registered before the candidate runs, as this project already did for its earlier tests (`SKIP.md:133`,
`HUGSIM.md:456`). Before that, the recorded driver drives the suite. A case in which even that fails, or
that the simulator cannot finish with it, is left out. If these are more than one case in twenty, the gate
stops. Then the candidate's share of failed cases minus the baseline's decides, averaged over drives, with a
95% interval:

- **fail**: the whole interval lies above zero;
- **pass**: it does not, its upper end is at most the margin, and there are enough drives for that to count;
- **inconclusive**: anything else. This is a result, not a pass.

| drives | smallest difference found in 4 of 5 tries | an equally good policy passes a 10-point margin in |
|---|---|---|
| 60 | 20 points | 22% of tries |
| 100 | 16 points | 36% |
| 150 | 13 points | 52% |
| 230 | 11 points | 72% |
| 400 | 8 points | 93% |
| 940 | 5 points | 98% |

(Exact values for two policies that differ on 30% of the drives, with one rollout each. The less they
differ, the fewer drives it takes: at 10%, an equally good policy passes in 72% of tries with 100 drives.
More seeds narrow the interval.)

The first version of this plan took the interval from resampling whole drives. That is not strict enough:
a policy that is worse by the margin would pass in 4 to 6% of tries instead of at most 2.5%, because the
few failures that decide are easily missed. The interval of [Tango][tango] for paired shares, extended to
graded scores, keeps the promise (`gate.py`, computed in `tests/audit/test_gate.py`). It holds for one try.
Whoever sends one version after the other to the same gate gets one through at some time, so every verdict
says how many there were before.

**The measure depends on how often a policy fails.** VaVAM fails often (`ALPASIM.md:305`), so counting
failed scenes works. A strong policy rarely fails on ordinary scenes: Alpamayo 2 Edge had 33 to 38
at-fault incidents in 2,625 rollouts ([notes][edge-notes]), and telling such a rate from twice that
takes more than 1,000 scenes. The gate therefore counts failed scenes while the baseline fails in at
least one scene in ten, and uses the score otherwise. This is also the best argument for testing on
Gold: if its scenes are hard enough, failures are frequent enough to count.

Results by axis, by scenario class and by situation are reported only, since they rest on too few drives ✓. A
scenario class is condition × augmentation × serving mode. Within a suite only the condition differs, so the
scorecard has classes by light. As many classes are looked at together, their intervals are wider than the
one of the verdict. With two equally good policies, a class looks better or worse in fewer than 5% of such
tables (computed in `tests/audit/test_scorecard.py`). [More about it](README.md#scorecard).

**Is one suite harder than another? ✓** `compare_suites.py` answers this for one policy and two suites. As in a
gate, the terms are registered first, the recorded driver goes ahead, and the interval of the difference decides:
*harder*, *not harder* or *inconclusive*. Because the two suites have different clips, chance plays a part in both,
and more drives are needed. With 230 in each suite, a difference of 10 to 14 points is found in 4 of 5 tries; with
3,000 it is one of 3 to 4 points ([table](README.md#comparing-two-suites)). The interval combines those of the two
suites, following [Newcombe][newcombe] for shares and [Zou and Donner][zou-donner] for other means; the usual one
would take two suites without a single failure for exactly alike. A suite that is no harder is called harder in at
most 2.5% of all tries, and one that is harder by the margin is called not harder in at most 2.5% (computed in
`tests/audit/test_compare_suites.py`).

### The way back

- **Only discovery suites feed it ✓.** Mining failures from a gate suite ruins it as a test. A suite's purpose
  is therefore fixed when it is built: no drive belongs to both kinds of suite, and gates and comparisons reject
  discovery suites.
- **A failure is a signal of its own ✓**, written per policy and clip like the other signals (`failures.py`,
  [how](README.md#finding-failures)). It enters a release through its own quota rather than the difficulty
  score; the score marks a clip as hard, whereas this signal marks where a specific policy failed. Because the
  clip was picked for one policy's failure, a verdict does not count it as Gold.
- **Similar clips** are searched by scenario class and axis values first, and by embeddings only if that
  does not beat random picking.
- **What comes out** is the next discovery suite, a list of windows to augment, and a training manifest free of
  any clip from a suite for verdicts ✓. Retraining is left to whoever owns the policy. That is an assumption of
  this plan, since the system serves many policies.

**Failures ✓.** The first version of this plan drew discovery suites from Gold, where a found failure adds
nothing because the clip is in Gold already. Now discovery suites draw random clips from the whole release. The
quota for failures is a cap, set to 10% of Gold for now; this is a first guess until a search on real clips
shows how often policies fail. A policy that rarely fails needs a large suite: at a failure rate of two clips in
a hundred, 500 random clips yield ≈10 failures. Triage (`skip.py`) or similar clips (F2) could make the search
more productive.

**Training manifests ✓.** `manifests.py` lists the clips of a release available for training
([how](README.md#training-manifests)). Drives in suites for verdicts stay out of manifests, and new suites leave
out every drive already in a manifest. Suites and training therefore compete for clips: with the sizes above,
≈2,200 of 3,174 Gold clips remain for training, plus the clips added for failures. Because a policy retrained on
every release would otherwise see all drives over time, every manifest also leaves out the same fifth of all
drives, kept back for later suites. Once a suite has done its work, it can be given up to free its clips for
training.

## Implementation plan

"Needs" says what a step takes besides writing code: **–** means it can be written and tested on
synthetic scenes, without a dataset or a GPU. ✓ means that a step is done and its "done when" is checked
by tests in CI.

### A. Make results comparable

| | work | done when | needs |
|---|---|---|---|
| A1 ✓ | CI installs `numpy`, `pandas<3`, `pyarrow` and `opencv-python-headless`; a second job adds PySpark 3.5.5 and Iceberg; the evaluation tests also run on GitHub's ARM machines, [free for public repositories][arm-ci] (`.github/workflows/lakehouse-ci.yml`) | no test is skipped for a missing package | – |
| A2 ✓ | A row with status and reason for every requested clip and decision (`evaluator.py`, `adapters.py`, `run_eval.py`); an error when a scene list is missing (`episodes.py:152`) | requested = scored + listed reasons, checked by a test | – |
| A3 ✓ | Provenance written when a run happens: policy, checkpoint hash, seed, machine and commit (`run_eval.py`, `provenance.py`), simulator version, seed and scene file (`rollouts.py`); the plan stored with each decision (`evaluator.score_decision`) | a row names everything needed to repeat it, and a stored run can be scored again | – |

### B. Accept any dataset

| | work | done when | needs |
|---|---|---|---|
| B1 ✓ | Extended adapter contract (`scenario.py`, `adapters.py`) and a synthetic dataset behind it: straight roads, bends, braking and crossing traffic, simple images | the open-loop evaluator runs on it in CI | – |
| B2 ✓ | Gold's signal programs read through the adapter and write the same files as before, traffic conflict also the moment of the highest load. Their rules can stay; the behavioural score is meant for any dataset already (`planning/behavioral_runner.py:6`) | old and new programs give the same values on synthetic files in NVIDIA's layout | – |
| B3 ✓ | The scorer reads the common tables only (`nvidia_ingestion/edge_case_scorer.py`); table names without a dataset in them | Gold is built from the synthetic dataset, locally | – |
| B4 ✓ | Gold releases: tag and two tables; an existing name is refused; `suites.py` takes clips and moments from a release (`nvidia_ingestion/release_gold.py`) | after a new scoring run the old release still returns its clips | – |
| B5 ✓ | `suites.py` builds, freezes and exports suites; decisions at the suite's times | two policies with different horizons share every decision point | – |
| B6 | The new dataset: its adapter, the lidar detector connected to it (`bevfusion/runner.py`), a run of both detectors, first Gold release | the adapter passes the input check; every clip has a score or a reason | the dataset; a GPU for the detectors |

### C. Accept any policy

| | work | done when | needs |
|---|---|---|---|
| C1 ✓ | Policy sheets, dataset sheets, and the generated table of what runs where (`registry.py`) | every existing policy has a sheet; an unregistered one is refused | – |
| C2 ✓ | The policy server, and the open-loop evaluator as its client | the reference policies score the same through the server as in process | – |
| C3 ✓ | The input check of dataset adapters and policies; runner and gate ask for it (`check_inputs.py`) | it rejects the wrong inputs of June when they are put back on purpose | – |
| C4 | Our bridge on AlpaSim 0.224.0, with the driving command (`alpasim/plugin/alpasim_harness/harness_model.py`); VaVAM and one Alpamayo version on the Spark, each with an example of its authors | both pass the input check there | the Spark |
| C5 ✓ | Images converted to a policy's cameras, with the covered share recorded (`cameras.py`, `registry/cameras/`) | images projected there and back match where they overlap | – |
| C6 | Bridges in this order: NAVSIM with a port of DiffusionDrive, HUGSIM's clients, CARLA leaderboard, nuPlan if there is a map | one policy per family passes the input check | the Spark, or an x86 GPU for policies that are not ported |

### D. One command, one record, one verdict

| | work | done when | needs |
|---|---|---|---|
| D1 ✓ | The `eval.*` tables, landed per run instead of replacing the whole table (`nvidia_ingestion/table_updates.py`) | landing a run again changes only its own rows | – |
| D2 ✓ | `run_suite.py` | stopped at any point, it resumes without a missing or doubled case | – |
| D3 ✓ | `gate.py` | a policy that is worse by the margin passes at most 2.5% of the time, computed for shares and scores of many shapes | – |
| D4 ✓ | Scorecard by scenario class, axis and situation (`classes.py`, `scorecard.py`); three more tables; a dashboard over `eval.*` (`superset/build_eval_import.py`) | classes with too few drives say so; a reader gets from a verdict to the scenes behind it | –; Superset for the dashboard |

### E. Drive in closed loop

| | work | done when | needs |
|---|---|---|---|
| E1 ✓ | Converter from the adapter's `Scenario` to AlpaSim's scene file; AlpaSim without a renderer; the stand-in renderer as a test of the image path | the synthetic suite runs in CI, on x86 and ARM | – |
| E2 | Registered test on tracks: do policies fail more often on Gold than on the control? The program (`compare_suites.py`) and the terms for NVIDIA's dataset (`comparisons/nvidia-constant-velocity.yaml`, `comparisons/nvidia-route-idm.yaml`) are ready ✓ | reported either way | the dataset; CPU |
| E3 | Renderer trial on one scene of the new dataset, with a time limit set beforehand. First choice is [gsplat][gsplat], an open library whose current version supports the PyTorch and CUDA versions of the Spark. Fallback is re-projecting the recorded frames, as [VISTA][vista] does, which works only near the recorded path; `cameras.py` is a start for it | image quality on held-out frames and time per image are known, and one of the [three ways](#what-runs-where) is chosen | the dataset, the Spark |
| E4 | Scenes for `gold-closed` and its control; replay of the recorded drive in each | failing scenes are left out, with the reason | the way chosen in E3 |
| E5 | Registered tests with a camera policy: is Gold harder than the control, and does level 3 agree with level 4? | reported either way; a "no" changes Gold's quotas, or level 3 stays a report | E4 |
| E6 | Road edges for scenes without a map, from image semantics and lidar, in the format AlpaSim reads | off-road verdicts agree with a map at a rate fixed beforehand; until then off-road is "not measured" | a few scenes with a map |

### F. The way back

| | work | done when | needs |
|---|---|---|---|
| F1 ✓ | Failure signal (`failures.py`) and quota in the next release (`nvidia_ingestion/edge_case_scorer.py`, `release_gold.py`). Suites are either for discovery or for verdicts | the release names the clips that came in this way | –; a discovery run on real clips to choose the quota |
| F2 | Search for similar clips | registered test: does a policy fail more often on the found clips than on random ones (`compare_suites.py`)? `planning/cosmos3_reason/downstream_utility.py` is the template | F1 |
| F3 | Cosmos variants of a failure's window, scored open loop next to the original; later, actors moved or removed in the scene | every variation is paired with its original | the Spark |
| F4 ✓ | Training manifests (`manifests.py`). Suites leave out their drives, and gates and comparisons refuse a suite that a policy was trained on | a test refuses any overlap with a suite for verdicts | – |

### Milestones

1. **On synthetic scenes ✓.** One command in CI runs the reference policies on a synthetic suite, open loop
   and on tracks, stores the full record and ends in a verdict. Took A, B1, B5, C1, C2, D1 to D3 and E1,
   but no dataset and no GPU.
2. **On the new dataset.** Its first Gold release, and learned policies of three families scored open loop,
   each past the input check. Policies on tracks get verdicts. Needs B6, C4, C6 and E2; B2 to B4, C3, C5 and
   the program for E2 are done.
3. **With images.** The first closed-loop verdict on a camera policy, and the answer to whether Gold is
   harder than random. Needs E3 to E5.

## What it costs to run

| step | measured | on |
|---|---|---|
| open loop, reference policy | ≈0.5 s per clip (`README.md:217`) | CPU, 8 workers |
| open loop, VaVAM | 11.6 s per clip (`nvidia_ingestion/STORAGE_SIZING.md:79`) | A10 |
| closed loop on tracks, 12 s per drive | ≈10 core-seconds with a few other road users, ≈14 with 80; loading the clip comes on top | x86 CPU |
| the whole gate `synthetic`: 180 drives, 360 open-loop decisions | 7 to 8 min, on x86 as on ARM | GitHub's machines in CI |
| closed loop with images, VaVAM | 38 s per rollout (`ALPASIM.md:300`) | A10 |
| reconstructing a scene with NuRec | 5.8 h with our pipeline (`nvidia_ingestion/STORAGE_SIZING.md:89`); 55 min with NVIDIA's ([how to reproduce][nurec-repro]) | A10; L40S |
| Cosmos variant of 4 s, one camera | 90 min (`nvidia_ingestion/STORAGE_SIZING.md:91`) | Spark |

Reconstruction is the largest item: 230 scenes would take ≈9 days on an L40S or ≈8 weeks on the A10, and
the control as much again. Driving them with three seeds takes ≈7 hours per policy on the A10. No learned
policy, closed-loop run or reconstruction has been timed on the Spark.

## Choices made, and what was left out

- **One simulator, AlpaSim.** Its renderer, physics, traffic and policy are separate services that can be
  replaced or switched off one by one, and it supports ARM. HUGSIM is built for x86 only (`HUGSIM.md:46`);
  it serves as a source of policies and, for some public datasets, of ready scenes (`HUGSIM.md:47`).
- **NVIDIA's NuRec scenes are not part of the plan.** They need NVIDIA's renderer, and their licence date
  has to be confirmed (0.1). Should an x86 GPU be back while they may still be used, they are the quickest
  test of level 4.
- **NAVSIM** contributes policies, not its scorer: four of its nine terms need a map (`FEASIBILITY.md:79`).
- **Generative renderers** (OmniDreams, Cosmos3 Sim-Auto) are conditioned on HD-map layers
  ([requirements][alpasim-video]) and do not get around the missing map.
- **No orchestration service.** A resumable script with a lock is enough for one machine.

## Risks

| risk | how we notice | what we do |
|---|---|---|
| the next dataset has no tracks or no calibration | the table [above](#what-the-next-dataset-has-to-offer), before it is chosen | choose another, or label tracks automatically and measure the error first |
| no renderer works well enough on the Spark | E3 | an x86 GPU for rendering and reconstruction only; level 3 keeps that need small |
| too few scenes that no policy has seen | B6 counts them | keep one drive in five out of all training ✓; a wider margin or fewer policies per gate, stated in the gate |
| Gold scenes are no harder than random ones | E2, E5 | keep the suite for coverage, change the quotas, give observed failures more room in training |
| the gate suite is tuned against | number of verdicts per suite in `eval.gate` | a new suite with each release |

## Open questions

All three were still open on 2026-12-27.

1. **Which dataset comes next?** Its sensors, tracks, size and licence decide B6, C6 and E3. If the
   choice is still open, the table [above](#what-the-next-dataset-has-to-offer) and the policies' training
   data are the criteria.
2. **Which policies should come first**, and what do partners' policies expect as input? That sets the order
   in C6.
3. **Will there be an x86 GPU with 24 GB or more**, own or rented? With one, policies need no port and
   images have a safe way. Without one, both depend on work whose outcome is open.

## Sources

Upstream as of 2026-12-26. AlpaSim was read and run at `8f5b8941` (0.224.0).

Everything marked ✓ is tested in CI. Other runs made for this note, on CPU and without the dataset; their
code is not in the repository:

- the test suite with exactly the packages CI installed at `f62094f`;
- Gold on Polaris 1.5.0, the version in `docker-compose.yml`: a release still returned its clips after another
  scoring run and expired snapshots, two suites of it were driven in AlpaSim, and the landed results led back to
  it. Later, failures found in AlpaSim came into the next Gold there. Trino 479 read it, and the release from before
  was still the same file;
- lidar on a second service next to AlpaSim's protocol;
- a first trial of AlpaSim without NVIDIA's renderer: 24 scenes with a car ahead, on straight and curved
  road, 18 of them braking. AlpaSim's collision verdict and this repository's own (`metrics.py`) agreed in
  all 72 rollouts;
- times and sizes in closed loop: 240 synthetic scenes in one go, 120 clips in NVIDIA's file layout, and 48
  scenes with 80 more road users;
- the table of drives and differences, and the error rate of resampling whole drives (both exact).

PyTorch versions: [UniAD][uniad-install] and [VAD][vad-install] 1.9.1, [NAVSIM][navsim-req] 2.0.1,
[VaVAM][vavam-req] 2.4.0. [PyTorch 2.7][torch27] added support for the GPU generation of the Spark.

[tango]: https://www.niph.go.jp/soshiki/gijutsu/staffs/tango/sm_eng2.html
[newcombe]: https://doi.org/10.1002/(SICI)1097-0258(19980430)17:8%3C873::AID-SIM779%3E3.0.CO;2-I
[zou-donner]: https://doi.org/10.1002/sim.3095
[pai]: https://huggingface.co/datasets/nvidia/PhysicalAI-Autonomous-Vehicles
[nurec-data]: https://huggingface.co/datasets/nvidia/PhysicalAI-Autonomous-Vehicles-NuRec
[nurec-repro]: https://huggingface.co/datasets/nvidia/PhysicalAI-Autonomous-Vehicles-NuRec/blob/main/REPRODUCE.md
[iceberg-ddl]: https://github.com/apache/iceberg/blob/main/docs/docs/spark-ddl.md
[alpasim-log]: https://github.com/NVlabs/alpasim/blob/main/CHANGELOG.md
[alpasim-docker]: https://github.com/NVlabs/alpasim/blob/main/Dockerfile
[alpasim-ops]: https://github.com/NVlabs/alpasim/blob/main/docs/OPERATIONS.md
[alpasim-video]: https://github.com/NVlabs/alpasim/blob/main/docs/VIDEO_MODEL.md
[egodriver]: https://github.com/NVlabs/alpasim/blob/main/src/grpc/alpasim_grpc/v0/egodriver.proto
[sensorsim]: https://github.com/NVlabs/alpasim/blob/main/src/grpc/alpasim_grpc/v0/sensorsim.proto
[edge-notes]: https://github.com/NVlabs/alpasim/blob/main/docs/model_notes/ALPAMAYO2EDGE.md
[arm-issue]: https://github.com/NVlabs/alpasim/issues/249
[arm-ci]: https://github.blog/changelog/2025-08-07-arm64-hosted-runners-for-public-repositories-are-now-generally-available/
[pseudo]: https://arxiv.org/abs/2506.04218
[vista]: https://arxiv.org/abs/2111.12083
[gsplat]: https://github.com/nerfstudio-project/gsplat
[drivestudio]: https://github.com/ziyc/drivestudio
[hugsim]: https://github.com/hyzhou404/HUGSIM
[kitscenes]: https://github.com/KITScenes/kitscenes-e2e-eval
[b2d]: https://github.com/Thinklab-SJTU/Bench2Drive
[carla]: https://leaderboard.carla.org/get_started_v1
[navsim-guide]: https://github.com/autonomousvision/navsim/blob/main/docs/agents.md
[navsim-splits]: https://github.com/autonomousvision/navsim/blob/main/docs/splits.md
[navsim-req]: https://github.com/autonomousvision/navsim/blob/main/requirements.txt
[nuplan-planner]: https://github.com/motional/nuplan-devkit/blob/master/nuplan/planning/simulation/planner/abstract_planner.py
[nusc-schema]: https://github.com/nutonomy/nuscenes-devkit/blob/master/docs/schema_nuscenes.md
[nusc-splits]: https://github.com/nutonomy/nuscenes-devkit/blob/master/python-sdk/nuscenes/utils/splits.py
[uniad-train]: https://github.com/OpenDriveLab/UniAD/blob/main/docs/TRAIN_EVAL.md
[uniad-install]: https://github.com/OpenDriveLab/UniAD/blob/main/docs/INSTALL.md
[vad-install]: https://github.com/hustvl/VAD/blob/main/docs/install.md
[vavam-req]: https://github.com/valeoai/VideoActionModel/blob/main/pyproject.toml
[torch27]: https://github.com/pytorch/pytorch/releases/tag/v2.7.0
