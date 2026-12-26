# The proving ground on Gold: gap analysis and implementation plan (2026-12-26)

The long-term goal is one system that evaluates a driving policy (the system under test, SUT) on
Gold-tier data, open loop and closed loop, and feeds what the policy gets wrong back into
curation. This note compares that goal with the repository at `f62094f` and plans the work.
Nothing in the phases below has been built yet.

Terms follow [TERMINOLOGY.md](../TERMINOLOGY.md). Paths are relative to this folder, or to
`Lakehouse/Iceberg/` for `nvidia_ingestion/`, `planning/`, `cosmos_augmentation/` and
`superset/`. Scores are left to the documents that report them, because most will be measured
again (phase A). Numbers marked ≈ are estimates; [Counts to take](#counts-to-take-on-the-workstation)
says what each rests on.

## Short answer

**Most of the parts exist. What is missing is what connects them.** Curation, the open-loop
evaluator, two closed-loop simulators, the policy bridge, our own twins and the episode tables
all work. But no evaluation code reads Gold, Gold has no version that a result could cite, every
run is started by hand, no rule turns scores into a verdict, and nothing flows back into curation.

Five findings set the order of work:

1. **Closed loop cannot run on Gold as it stands.** A clip can only be driven in a reconstructed
   scene. NVIDIA publishes 2,364 that AlpaSim can load (NuRec, its neural reconstruction), and only
   ≈23 of them should be Gold clips of ours. Reconstructing all of Gold ourselves would take 2.1
   years on the A10 (`nvidia_ingestion/STORAGE_SIZING.md:69`). The way out is to bring Gold to the
   scenes: score the 2,364 clips with Gold's own signals and threshold. ≈227 should qualify, about
   as many as it takes to see a 10-point difference in failure rate.
2. **Open loop cannot be the judge.** For VaVAM, the learned policy tested most so far, the
   open-loop score does not separate the scenes it drives cleanly from those it fails
   (`ALPASIM.md:245`). Closed loop decides, open loop screens.
3. **Gold has not been shown to select what makes a policy fail.** Gold joins two axes, traffic
   conflict and a perceptual one (darkness, low detector confidence). On the scenes driven so far
   the curation axes rank VaVAM's failures no better than chance (`SKIP.md:30`), and traffic
   conflict alone ranks them the wrong way round (`SKIP.md:34`). For camera detection, the union of
   both axes finds fewer failures than random sampling
   (`nvidia_ingestion/VALIDITY_BATTERY_FINDINGS.md:234`). So the suites keep the axes apart and
   carry a random control, and "Gold is harder" becomes a registered test, not an assumption.
4. **Results of different dates cannot be compared.** The evaluator is at version 2 but every
   published score is version 1, the policy bridge is at version 3, AlpaSim has moved from 0.134.0
   to 0.224.0 with different scoring, and a rollout does not say which version or seed produced it.
5. **Test clips must be kept away from training clips.** 90% of the dataset is in the partition on
   which NVIDIA trained its Alpamayo models ([dataset card][pai]). Only ≈310 of the 3,174 Gold clips
   should lie outside it.

The order that follows: make results comparable (A), give Gold releases and suites (B), run a suite
with one command and one record (C), drive the Gold suite in closed loop (D), turn results into
verdicts (E), send failures back (F). A to C are mostly code, D is mostly A10 time, and the last
step of F depends on whether retraining is in scope. Five [decisions](#decisions-needed) are open.

## What "done" means

1. One command runs a policy on a suite and resumes where it stopped.
2. Every number names its Gold release, suite, policy checkpoint, simulator, seed and scene file.
3. A candidate gets a verdict against a baseline (pass, fail or inconclusive) by a rule that was
   fixed before the run.
4. Failures enter the next Gold release as a quota of their own, and a registered test shows whether
   mining them finds more failures than random picking.

```mermaid
flowchart LR
  G["Gold scores<br/>and views"] --> R["Gold release<br/>and its suites"]
  R --> N["Suite<br/>runner"]
  P["Policy registry<br/>and server"] --> N
  N --> O["Open-loop<br/>evaluator"]
  N --> A["AlpaSim: NuRec<br/>scenes, our twins"]
  N --> H["HUGSIM: twins<br/>without a map"]
  O --> E["Records"]
  A --> E
  H --> E
  E --> V["Verdict and<br/>scorecard"]
  E --> F["Failures for the<br/>next release and<br/>for training"]
  classDef todo stroke-dasharray:6 4
  class R,P,N,V,F todo
```

Dashed: to be built. The records exist in part. Only failures from discovery suites go back.

## What exists and what is missing

| part | today | missing |
|---|---|---|
| Gold selection | a camera and a lidar difficulty per clip, views over Silver (`nvidia_ingestion/edge_case_scorer.py`) | a version; NVIDIA's partition of each clip |
| episodes and scenario classes | 189,638 episodes in 20 classes (`EPISODES.md:40`) | suites: which episodes a policy is judged on |
| serving | four serving modes (`materialize.py`) | a link to Gold: it takes clip lists from files |
| open-loop evaluator | five reference policies, adapters for VaVAM, DiffusionDrive and three Alpamayo versions | a reason for every dropped case; the same moments for every policy; scores at version 2 |
| closed loop on NuRec scenes | AlpaSim 0.134.0 with our policy bridge; 89 of 2,364 scenes driven (`EPISODES.md:52`) | a port to the current AlpaSim, where the bridge no longer imports |
| our own twins | NCore v4 (NVIDIA's sensor format) to NuRec, compared with NVIDIA's scenes on nine clips (`nurec/README.md:215`) | a map, so no off-road verdict; a download step that works (`nurec/twin_pipeline.sh:59`) |
| closed loop without a map | HUGSIM twins | the nine-clip comparison is not finished in the repository (`HUGSIM.md:391`) |
| rollout triage | a screen and a budget dial (`skip.py`) | its registered prospective test has not run (`SKIP.md:155`) |
| results in Iceberg | `eval.policy_runs`, `eval.rollout` | what it takes to repeat a run; a row per decision |
| running | one script per simulator | one resumable runner; a policy registry |
| verdict | a paired comparison started by hand (`compare_runs.py`) | a rule, a scorecard per scenario class, a dashboard (none reads `eval.*`) |
| the way back | nothing | a failure signal, a search for similar clips, a training manifest |

## What stands in the way

**Gold has no version.** Each scoring run replaces `clip_scores`, and the Gold views carry the
threshold as a number (`nvidia_ingestion/edge_case_scorer.py:1431`, `:1452`). A result cannot say
which Gold it was measured on.

**Each policy is scored at its own moments.** The decision times depend on the horizon and on
whether the policy needs images (`evaluator.py:106`). With horizons of 3 and 4 seconds, none of a
clip's three decision points coincide (tried for this note), so such runs cannot be paired.

**Dropped cases leave no trace.** A clip that fails to load is printed and forgotten
(`evaluator.py:206`). A clip whose labels are missing is dropped like one without traffic
(`adapters.py:181`). Without AlpaSim's scene list there are no NuRec episodes, and no error
(`episodes.py:152`).

**A rollout does not say how it was made.** The rollout table leaves AlpaSim's seed empty, writes the
warm-up as a constant, takes the scene file from today's list instead of the run, and has no
simulator version (`rollouts.py:76`, `:157`). Open-loop rows get date and commit when they are
published, not when they were measured, and lose their decision points (`publish.py:126`).

**One policy, three programs.** VaVAM sees eight frames in the open-loop evaluator, one frame in
AlpaSim's own driver, which does not seed it, and one frame in HUGSIM, which does
(`policy_vavam.py:42`, `hugsim/clients/vavam_client.py:34`, `HUGSIM.md:258`). Part of any
difference between open and closed loop is a difference between these programs.

**Most evaluation tests never run in CI.** With the packages it installs, 244 of 526 tests are
skipped (run for this note), among them most tests of the evaluator.

**Upstream has moved on:**

| what changed | what it means here |
|---|---|
| AlpaSim 0.224.0 renamed `ModelPrediction`, `scenes.scene_ids` and the scene list, and changed scoring and vehicle model ([change log][alpasim-log]) | the bridge does not import; `materialize.py:58`, `episodes.py:61` and `rollouts.py:50` look for the old list; results of the two versions must not be mixed |
| NuRec 26.10 replaced 26.04 on the main branch ([card][nurec-data]) | `nurec/twin_pipeline.sh:59` downloads from a path that is gone, so every new twin stops at this step |
| on very dark clips, 26.04 scenes render black as dark grey; 26.10 corrects it ([card][nurec-data]) | perceptual cases need 26.10 scenes, which AlpaSim's scene list does not hold yet |
| NVIDIA published its scene-building workflow: 55 minutes per clip on one 48 GB L40S ([how to reproduce][nurec-repro]) | six times faster than our pipeline on the A10 (5.8 h, `nvidia_ingestion/STORAGE_SIZING.md:89`) |
| train/test partitions, critical events and turn-by-turn text are now files of their own ([card][pai]) | Bronze does not register them yet |

## Design

### Gold releases

An Iceberg tag on `clip_scores` keeps a release readable after the table has been replaced and old
snapshots have expired. This was tried for this note with Iceberg 1.8.1 and a local catalogue, not
yet with Polaris. Two tables go with it:

| table | a row per | holds |
|---|---|---|
| `nvidia_gold.release` | release | tag, scorer commit, axis, top share, threshold, population size, hashes of the signal files, dataset version |
| `nvidia_gold.release_clip` | clip | axis values; what brought it in (traffic conflict, perceptual, both, later policy failure); NVIDIA's partition; origin (our corpus or a NuRec scene) |

A release is never edited. A clip belongs to it if a reader of the Gold views would get it: above the
threshold and through Silver's quality filter. NuRec clips are ranked against the release's
population without joining it. NVIDIA chose those clips, so adding them would shift the rank of
every other clip. `skip.py:97` already ranks traffic conflict this way.

### Suites

A suite is a frozen list of cases: clip, serving mode, time `t0`, horizon, scene file with its
revision, axis and partition. Its hash is stored, and the runner refuses a list that does not match.
If NVIDIA withdraws a clip, a new suite replaces the old one.

| suite | cases | size | used for |
|---|---|---|---|
| `gold-r1-closed` | NuRec scenes whose clip meets the threshold of release r1 | ≈227 | the closed-loop verdict |
| `control-r1-closed` | other NuRec scenes, drawn at random with the same mix of NuRec releases | 230 | is Gold harder? |
| `gold-r1-open` | Gold clips outside NVIDIA's training partition | ≈310 | the open-loop screen |
| `discovery-r1` | the rest of Gold in open loop; the remaining scenes in closed loop, chosen by triage | ≈2,900 clips, ≈1,900 scenes | finding failures, never a verdict |
| `nvidia-events` | NVIDIA's critical events with their times | 1,156 clips, ≈127 on our disk | an outside reference |

- **Leakage.** The runner drops the cases a policy was trained on, and two policies are compared
  only on cases that neither has seen. VaVAM learned from other datasets (`BENCHMARKS.md:157`), so
  every scene is open to it. Alpamayo models may only use the clips NVIDIA held out.
- **Takeover at the moment that matters.** In our runs AlpaSim hands over after 3 s of recorded
  driving. By the time of the conflict that made a clip Gold, the policy may be somewhere else.
  AlpaSim 0.224.0 accepts a takeover time per scene (`event_t0_us`, [suite files][alpasim-suites]).
  The conflict runner computes the load at three moments but keeps only their mean
  (`planning/conflict_runner.py:43`); keeping the moments supplies that time.
- **Scenes that fail their own recording are left out.** Replaying the recorded drive in each scene
  comes first. AlpaSim's maintainers dropped 38 of 913 scenes for this reason
  ([suites][alpasim-scenes]).

### Records

| table | a row per | new in it |
|---|---|---|
| `eval.suite`, `eval.suite_case` | suite, case | all of it |
| `eval.policy` | registered policy | checkpoint hash, cameras, context, horizon, training partition, licence |
| `eval.run` | run | suite and hash, policy, commit, GPU, evaluator or simulator version, bridge version, requested, scored and dropped cases |
| `eval.decision` | open-loop decision | status and reason besides the scores |
| `eval.rollout` | closed-loop rollout | run, seed, simulator version, scene file as used, takeover time, status and reason |
| `eval.gate` | comparison | baseline, candidate, measure, margin and seeds before the run; estimate, interval and verdict after it |

Results stay with the people covered by the dataset licence until someone has checked what it allows
to be published. Scorecards are not committed to this repository.

### Policies

A YAML file per policy in `evaluation/registry/` is the source of `eval.policy`. `Observation`
(`scenario.py:140`) gains route, navigation text and camera calibration, and the contract a
`reset(seed)`. Each learned policy is then written once, behind a server that speaks AlpaSim's
`EgodriverService`, which already covers sessions, seeds, images, ego motion, route and navigation.
The open-loop evaluator and HUGSIM become clients of that server. Simple policies keep `plan(obs)`.

### Runner

`run_suite.py` resolves a suite, downloads a batch of scenes that fits the disk, runs every policy and
seed on it, writes the rows, removes the scenes and takes the next batch. It holds a lock on the GPU
and skips finished cases after a restart. It reads and writes files only. Landing them in Iceberg is a
separate step, because `run_eval.py` deliberately does not depend on Spark (`README.md:273`).

```text
# target commands, none of them exists yet
run_gold_score.py --release r1
suites.py build --release r1
run_suite.py --suite gold-r1-closed --policy vavam --seeds 3
gate.py --gate r1-closed-001 --baseline vavam --candidate <policy>
```

### Verdicts

A gate compares a candidate with a baseline on the same cases. Suite, measure, margin and seeds are
registered before the candidate runs, as this project already does for triage (`SKIP.md:133`) and
twins (`HUGSIM.md:436`). Take the candidate's share of failed scenes minus the baseline's, with a 95%
interval from resampling clips and seeds averaged per clip:

- **fail**: the whole interval lies above zero;
- **pass**: it does not, and its upper end is at most the margin;
- **inconclusive**: anything else. This is a result, not a pass.

| scenes | smallest difference found in 4 of 5 tries | an equally good policy passes a 10-point margin in |
|---|---|---|
| 100 | 15 points | 45% of tries |
| 150 | 12 points | 61% |
| 230 | 10 points | 79% |
| 400 | 8 points | 95% |
| 940 | 5 points | 98% |

(Assumes that two policies differ on 30% of the scenes, with one rollout per scene. Three seeds narrow
the interval; D1 shows by how much.)

**The measure depends on how often a policy fails.** VaVAM fails often (`ALPASIM.md:305`), so the
share of failed scenes works. A strong policy rarely fails: in AlpaSim's own runs, Alpamayo 2 Edge
has 33 to 38 at-fault incidents in 2,625 rollouts on ordinary scenes ([notes][edge-notes]). On 230
such scenes with three seeds that is nine or ten incidents, and telling a failure rate of 1.4% from
twice that would take more than 1,000 scenes. At 10%, about 200 are enough. The gate therefore uses
the share of failed scenes while the baseline fails in at least one scene in ten, and AlpaSim's
graded scene score otherwise. This is also the strongest argument for testing on Gold: if its scenes
are hard enough, failures become frequent enough to count.

**What may decide.** Closed loop on NVIDIA's scenes decides. Our own twins and HUGSIM are reported
next to it and never mixed in. Open loop, measured by the map-free predictive driver model score
(MF-PDMS), may stop a candidate that scores below constant velocity; it never promotes one. Results
per axis and per scenario class are reported only, since about 115 scenes per axis show a difference
of 14 points at best.

### The way back

- **Only discovery suites feed it.** A gate suite whose failures are mined stops being a test.
- **A failure is a signal of its own.** The share of failed seeds per policy and clip is written
  next to the other signal files and read the same way (`nvidia_ingestion/edge_case_scorer.py:645`).
  It enters a release through its own quota, not through the difficulty score: the score says that a
  clip is hard, the signal says that this policy failed.
- **Similar clips** are searched by scenario class and axis values first. No such search exists yet.
  Embeddings follow only if the simple search does not beat random picking.
- **What comes out** is the next discovery suite, a list of windows to augment, and a training
  manifest with clips of the training partition only and none that is in any suite.

## Implementation plan

"Needs" says what a step takes besides writing code: **–** means it can be written and tested without
the dataset or a GPU. A1 to A3 come first, because every later run should carry its record.

### A. Make results comparable

| | work | done when | needs |
|---|---|---|---|
| A1 | CI installs `numpy`, `pandas<3`, `pyarrow` and `opencv-python-headless`; a second job adds PySpark 3.5.5 and the Iceberg jar (`.github/workflows/lakehouse-ci.yml`) | no test is skipped for a missing package | – |
| A2 | A row with status and reason for every requested clip and decision (`evaluator.py`, `adapters.py`, `run_eval.py`); an error when a scene list is missing (`episodes.py`) | requested = scored + listed reasons, checked by a test | – |
| A3 | Provenance written when a run happens: policy, checkpoint hash, seed, GPU and commit in `.runmeta.json` (`run_eval.py:294`); simulator version, seed and scene file from the run in `rollouts.py`; `publish.py` copies them | a row names everything needed to repeat it; old rows say "unknown" | – |
| A4 | Finish what belongs to the old versions, where it has not been done since: `rerun_after_fixes.sh`, the constant-velocity runs it does not cover (`ALPASIM.md:214`), and the registered triage test on AlpaSim 0.134.0 | reported whatever the outcome | A10, ~107 GB of disk, decision 1 |
| A5 | Measure evaluator version 2 on the published slices, the recorded driver's collision rate on Gold, and the spread between two identical runs on one GPU | the README tables are version 2 and carry a noise figure | A10 |
| A6 | Port the bridge to AlpaSim 0.224.0 beside the old checkout (`alpasim/plugin/alpasim_harness/harness_model.py`: prediction type, order of the driving commands), with the new scene list and config keys; drive the 80 VaVAM scenes on both | the shift between the versions is known; one version is pinned from then on | A10, ~1 h per version |
| A7 | Pin `revision="26.04"` in `nurec/twin_pipeline.sh:59`; after A6, drive one 26.10 scene in AlpaSim | new twins can start; we know whether 26.10 scenes load | A10 |

### B. Gold releases and suites

| | work | done when | needs |
|---|---|---|---|
| B1 | `nvidia_ingestion/gold_release.py` and `run_gold_score.py --release`: tag, two tables through `table_updates.replace_groups`, an existing id is refused | after a new scoring run, the old release still returns its clips, on Polaris too | workstation |
| B2 | Register partitions, critical events and navigation text (`nvidia_ingestion/register_bronze.py:61`, joined in `canonical_bronze.py`); move the scripts that read `split` from the clip index | every Gold clip has a partition | workstation |
| B3 | Score the NuRec clips: the existing runners with `NFS_ROOT`, ranked against release r1 | the counts below replace the estimates of this note | A10; at most ≈140 GB of label archives; ≈33 GB of front video, read in pieces |
| B4 | Keep the load at each of the three moments (`planning/conflict_runner.py`) | every clip that is Gold by conflict has a time | – |
| B5 | `suites.py` builds, freezes and exports suites, also as AlpaSim CSV; `--suite` in `run_eval.py` and `materialize.py`; decisions at the suite's times | two policies with different horizons share every decision point | – |
| B6 | Replay the recorded drive in every closed-loop case | failing scenes are left out, with the reason | A10, ≈5 h for 460 scenes |

### C. One runner, one record

| | work | done when | needs |
|---|---|---|---|
| C1 | The `eval.*` tables above, landed per run instead of replacing the whole table (`nvidia_ingestion/build_rollout_table.py:39`) | landing a run again changes only its own rows | – |
| C2 | Policy registry | a run of an unregistered policy is refused | – |
| C3 | Extended contract and one policy server | VaVAM returns the same plan through the server as in process | A10 |
| C4 | `run_suite.py` | stopped at any point, it resumes without a missing or doubled case | A10 for the last test |
| C5 | Open loop on augmented windows: images from the variant, tracks and future from the recording, decision at the end of the window (121 frames at 30 fps cover VaVAM's 3.5 s of context) | the 50 `augmented-openloop` episodes have results, each paired with its original window | A10 |

### D. Drive Gold in closed loop

| | work | done when | needs |
|---|---|---|---|
| D1 | `gold-r1-closed` and its control: VaVAM with three seeds, constant velocity once (it is deterministic) | every case has a result or a reason | A10, ≈20 h; 72 GB for batches of 40 scenes |
| D2 | Registered test: does a policy fail more often on Gold than on the control, per axis? 230 scenes a side show about 13 points, half of them (one axis) about 16 | reported either way; a "no" changes Gold's quotas, not the test | D1 |
| D3 | Does rendering keep what makes a clip hard to see? The same policy on recorded and on rendered frames of the recorded drive, by darkness | perceptual cases may decide, or are reported only | A10 |
| D4 | Road edges for scenes without a map, from semantics, lidar and ground mesh, in the format of AlpaSim's online-map files. AlpaSim reads such files but ships nothing that writes them. Checked first on the nine twin clips, which have NVIDIA's map and our semantics, by re-scoring the same logs | off-road verdicts agree at a rate fixed beforehand; until then twins report collisions only | A10; ~2.9 h per further clip for its semantics |
| D5 | Twins on demand, for clips that fail in discovery. First compare NVIDIA's workflow with ours on the nine twin clips | one pipeline is chosen and its cost measured | a 48 GB card, or ~6 A10-hours per twin |
| D6 | A second configuration with reactive traffic (`trafficsim=track_idm`, CPU only, no map) and a second learned policy, Alpamayo 2 Edge: 12 GiB at its peak ([card][edge]), fit beside the renderer on the 23 GB A10 not measured | both are reported next to the main configuration | A10, or the policy server on another machine |

### E. Verdicts

| | work | done when | needs |
|---|---|---|---|
| E1 | `gate.py` on top of `compare_runs.py` | in simulated trials, a policy that is worse by the margin passes at most 2.5% of the time | – |
| E2 | Scorecard per scenario class and axis, with AlpaSim's checks of stop signs, signals and construction zones where a scene is annotated (182 scenes, [change log][alpasim-log]) | classes with too few scenes say so | – |
| E3 | Dashboard over `eval.*` through Trino | a reader gets from a verdict to the scenes behind it | workstation |

### F. The way back

| | work | done when | needs |
|---|---|---|---|
| F1 | Failure signal and quota in release r2 | r2 names the clips that came in this way | D1 |
| F2 | Search for similar clips | registered test: do the found clips fail more often than random ones? `planning/cosmos3_reason/downstream_utility.py` is the template | A10 |
| F3 | Variations of a failure: Cosmos variants of the window, or actors hidden or cloned in the scene ([NuRec 26.11][nurec-repo]) | every variation is paired with its original | DGX Spark for Cosmos, A10 for scenes |
| F4 | Training manifest | a test refuses any overlap with a suite or another partition | – |
| F5 | The proof of the flywheel: one policy fine-tuned on Gold and failure clips, and once more on as many random clips; both judged on the frozen suites | reported either way | decision 2, a card with 40 GB or more |

### First milestone

VaVAM and constant velocity on `gold-r1-closed` and its control, from one command, with a complete
record. It needs A1 to A3, A6, B1, B3 to B6, C1, C2, C4 and D1. A6, B6 and D1 take ≈26 A10-hours. The
scoring in B3 comes on top; the repository records no rate for it. A4 goes before A6, because the
registered triage test belongs to AlpaSim 0.134.0. D2 and D3 then say how much of Gold may decide. E1
can be written at any time.

## What one evaluation costs

| step | measured rate | cost for one learned policy |
|---|---|---|
| open-loop screen, `gold-r1-open` | 11.6 s per clip (VaVAM) | ≈1 A10-hour |
| closed loop, `gold-r1-closed`, three seeds | 38 s per rollout (VaVAM, AlpaSim 0.134.0) | ≈7.3 A10-hours |
| closed loop, control, three seeds | same | ≈7.3 A10-hours |
| discovery, half of the scenes, one seed | same | ≈10 A10-hours |
| scenes for suite and control | 1.79 GB each | ≈820 GB downloaded, 72 GB on disk at a time |
| a twin of our own | 55 min on an L40S (NVIDIA), about 6 h on the A10 (ours) | only for failures from discovery |
| a Cosmos variant of a 4 s window, one camera | 90 min on the DGX Spark | only for failures from discovery |

Rates: `nvidia_ingestion/STORAGE_SIZING.md:79` and `:91`, `ALPASIM.md:300`, `alpasim/README.md:80`.

## Choices made, and what was left out

- **NVIDIA's scenes before our own twins.** They exist and carry maps. All twins of Gold together
  would take 2.1 A10-years, or a third of a year on one L40S.
- **No orchestration service.** There is one usable GPU. A resumable script with a lock is enough
  until a second machine renders.
- **NAVSIM** stays out as a dependency (`FEASIBILITY.md:70`).
- **Generative renderers** (OmniDreams, Cosmos3 Sim-Auto) are conditioned on HD-map layers
  ([requirements][alpasim-video]), so they do not get around the missing map.
- **No training framework of our own.** [AlpaGym][alpagym] trains in AlpaSim and takes a list of
  scenes, so a Gold suite could feed it. Today it needs a card with 40 GB and pins an older AlpaSim.
- **Later, perhaps:** pseudo-simulation, which scores a policy from pre-rendered shifted start
  points and follows closed loop more closely than open loop does ([paper][pseudo]). Our twins could
  supply the views.

## Risks

| risk | how we notice | what we do |
|---|---|---|
| Gold scenes are no harder for a policy than random ones | D2 | keep the suite for coverage, change the quotas, give observed failures more room |
| fewer scenes qualify than estimated, above all for policies trained on NVIDIA's partition | B3 | widen the suite's cut to the top 15% (≈355 scenes) and say so in the suite, or accept a wider margin |
| the gate suite is tuned against | number of comparisons per suite in `eval.gate` | a new suite with each release |
| the renderer changes the verdict | our twins and NVIDIA's scenes disagree on some of the nine clips (`nurec/README.md:215`) | compare on the same scene file only |
| upstream replaces files or versions | hash of the scene file does not match | pin file and version per suite; upgrade only with a bridging run like A6 |
| one GPU for everything | queue length | lock, batches, policy server on another machine |

## Decisions needed

1. **Disk.** May the 64 GB scene cache be cleared, so that the registered triage test can run before
   the AlpaSim upgrade? Otherwise it has to be registered again for the new version.
2. **Target.** Which driving policy is this for in the end, and is retraining it part of the goal?
   That decides F5 and most of the GPU question.
3. **Machines.** Is the A100 cluster back (unavailable since 2026-08-24, `cluster/README.md:3`)? Is
   there a card with 48 GB? Can the DGX Spark run policies? It cannot render, because NuRec runs on
   x86 only (`ncore/README.md:104`).
4. **Maps.** Is there an HD map for any of our clips that has no NuRec scene?
5. **Licence.** When was the dataset downloaded? The licence runs twelve months from there
   ([dataset card][pai]).

## Counts to take on the workstation

| count | estimate used here | rests on |
|---|---|---|
| NuRec clips on our disk, and in Gold | ≈235, ≈23 | 160 of the 1,607 scenes of 26.04 were on disk (`FEASIBILITY.md:43`); 9.6% of the clips on disk are Gold (`nvidia_ingestion/STORAGE_SIZING.md:15`) |
| NuRec clips that meet Gold's threshold, by axis | ≈227 of 2,364; ≈154 of the 1,601 scenes of 26.10 | the same 9.6% |
| NuRec clips outside NVIDIA's training partition | unknown; if they are the 1,550 clips reserved for closed-loop evaluation, ≈149 of them meet the threshold | [dataset card][pai] |
| Gold clips outside NVIDIA's training partition | ≈310 of 3,174, of them ≈294 in the test partition | partition sizes |
| critical events on our disk | ≈127 of 1,156 clips | our share of the dataset |
| seconds per rollout on AlpaSim 0.224.0 | 38 s | measured on 0.134.0 |
| labels and front video of the NuRec clips | ≈77 GB for the 962 chunks of 26.04, at most ≈140 GB for all; ≈33 GB | `cluster/plan_nurec_slice.py` assumes 0.08 and 1.4 GB per chunk; a chunk holds about 100 clips; at most one more chunk for each of the other 757 clips |

## Sources

Upstream as of 2026-12-26: AlpaSim at `8f5b8941` (0.224.0), NuRec at `eabaf434` (26.11), AlpaGym at
`7f761d7c`. Runs made for this note, without the dataset or a GPU: the test suite with exactly the
packages CI installs, the Iceberg tag, the two decision horizons, and the sample sizes (paired McNemar
test, 5% level, 80% power).

[pai]: https://huggingface.co/datasets/nvidia/PhysicalAI-Autonomous-Vehicles
[nurec-data]: https://huggingface.co/datasets/nvidia/PhysicalAI-Autonomous-Vehicles-NuRec
[nurec-repro]: https://huggingface.co/datasets/nvidia/PhysicalAI-Autonomous-Vehicles-NuRec/blob/main/REPRODUCE.md
[nurec-repo]: https://github.com/NVIDIA/NuRec
[alpasim-log]: https://github.com/NVlabs/alpasim/blob/main/CHANGELOG.md
[alpasim-suites]: https://github.com/NVlabs/alpasim/blob/main/data/scenes/scene_suites/README.md
[alpasim-scenes]: https://github.com/NVlabs/alpasim/blob/main/data/scenes/README.md
[alpasim-video]: https://github.com/NVlabs/alpasim/blob/main/docs/VIDEO_MODEL.md
[edge]: https://huggingface.co/nvidia/Alpamayo2-Edge
[edge-notes]: https://github.com/NVlabs/alpasim/blob/main/docs/model_notes/ALPAMAYO2EDGE.md
[alpagym]: https://github.com/NVlabs/alpagym
[pseudo]: https://arxiv.org/abs/2506.04218
