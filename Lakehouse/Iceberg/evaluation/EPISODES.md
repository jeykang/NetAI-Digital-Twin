# Scenario × episode — the space the proving ground validates in (2026-09-21, updated 2026-10-06)

Every result the proving ground produces is a driving policy scored on an **episode**, and every
episode belongs to a **scenario class**. Both used to be implicit (decision windows chosen in
memory by the evaluator, interaction windows in a Cosmos manifest, closed-loop capability decided
by the NuRec catalog, twins in pipeline output folders). They are now rows in Iceberg, and the
closed-loop results are keyed to them.

![scenario x episode space](figures/fig_scenario_space.png)

## Definitions

- **Episode** (≈ ISO 34502 "concrete scenario", a test case): one scored time window of one clip,
  in one serving mode. Four kinds: a *decision window* (the open-loop evaluator's decision point,
  history + horizon around it), an *interaction window* (the 121 frames a Cosmos variant was
  rendered from), a *NuRec scene* (NVIDIA's reconstruction of the whole clip), and a *twin scene*
  (our own reconstruction of the whole clip, NuRec or HUGS).
- **Scenario class** (≈ ISO "logical scenario"): recording condition × augmentation × serving mode.
  The condition (`clip_conditions` in `nvidia_ingestion/build_episode_tables.py`: night, dawn/dusk,
  day or unknown) comes from the darkness estimate the Gold scorer uses
  (`nvidia_ingestion/daylight.py`): the sky brightness measured on the clip's footage where
  `nvidia_ingestion/sky_brightness_runner.py` has written one, else the sun's elevation for the
  clip's country, month and `hour_of_day`. Until 2026-12 it was `hour_of_day` in
  fixed bands (night 21–05 h, dawn/dusk 06–07 and 18–20 h, day 08–17 h). The counts and the figure
  in this document were produced with those bands and change when the tables are rebuilt.
- **Serving mode** (진열, `TERMINOLOGY.md`): the form a validator consumes an episode in.

| serving mode | validator | episodes come from |
|---|---|---|
| `openloop-mfpdms` | open-loop evaluator (MF-PDMS) over recorded logs | `harness.decision_times()` |
| `augmented-openloop` | the same, over a Cosmos variant | `cosmos_augmentation/batch_manifest.json` |
| `closedloop-nurec` | AlpaSim over NVIDIA's NuRec scene of the clip | AlpaSim's `sim_scenes.csv` |
| `closedloop-nurec-ours` | AlpaSim over our NuRec twin of the clip (NVIDIA's map layers borrowed) | `nurec/twin_pipeline.sh` outputs |
| `closedloop-hugsim` | HUGSIM over our HUGS twin of the clip (no map) | `hugsim/pai/twin_hugsim.sh` outputs |
| `closedloop-tracks`, `closedloop-standin` | AlpaSim over the recorded boxes of the clip, without images or with drawn ones | a suite (`suites.py`). Not in `nvidia_gold.episode` yet |

## Tables

| table | rows (2026-10-06) | key |
|---|---|---|
| `nvidia_gold.episode` | 189,638: 187,212 decision windows (31,202 clips), 2,364 NuRec scenes, 50 interaction windows, 12 twin scenes | `episode_id` |
| `nvidia_gold.scenario` | 20 scenario classes, with episode, clip and kind counts and mean actors at the decision time | `scenario_id` = `condition\|augmentation\|serving_mode` |
| `eval.rollout` | 182 closed-loop rollouts (AlpaSim 149, HUGSIM 33), every one matched to its episode; the runs of `run_suite.py` come on top | `rollout_key`; joins on `episode_id` |

Episode ids: `<clip>:decision:<t0_us>:<a\|s>`, `<clip>:aug:<window_start>:<cond>`,
`<clip>:nurec:<scene uuid>`, `<clip>:twin:<serving mode>:<twin name>`,
`<clip>:<tracks|standin>:<takeover_us>`.

**Actors at the decision time, by condition** (open-loop decision windows, `mean_actors_at_t0`):
day 37.6, dawn/dusk 32.3, night 25.6. Night scenes carry about a third fewer traffic participants,
which any day/night comparison of difficulty has to account for.

**What the figure shows.** Open-loop covers the recorded data densely (187,212 decision windows).
Closed-loop is where the budget binds: of 2,364 NuRec scenes, 89 have been rolled out (3.8 %), and
our own twins exist for nine clips (NuRec) and one clip (HUGS, eight more in progress). Augmented
episodes are 50, all open-loop. Choosing which of the 2,364 scenes earn a rollout is the job of
rollout triage (`SKIP.md`).

## eval.rollout — closed-loop results keyed by episode

One row per rollout (`rollouts.py`): simulator, run, clip, `episode_id`, serving mode, twin,
driving policy, rollout id or seed, how the run was configured (route generator, image format,
camera; read from the run's own files), each simulator's own metrics, and two harmonised columns:

- `outcome`: AlpaSim records `collision | off-road | clean` within its scoring window. HUGSIM records
  `off-road` if that event precedes a collision. Otherwise it records the terminal result
  `collision | off-route | complete | step-cap`.
- `failed` uses `offroad_or_collision` in AlpaSim. HUGSIM marks both `collision` and `off-road` as failures.

A rollout for which AlpaSim recorded no metrics has no verdict: `outcome` and `failed` are null, and
no failure rate counts it. On a twin without map layers AlpaSim records no off-road, so a rollout
without a collision has no `outcome` there, and its `failed` only says that it did not collide.

`bridge` says which policy bridge drove an AlpaSim rollout, `fixed`, `poses not read` or
`zero-speed bug` (null where AlpaSim's own driver or HUGSIM ran); only `fixed` rollouts show how the
policy drives (`ALPASIM.md`, corrections under Batch 2).

They are not interchangeable: a roadside barrier is off-road in AlpaSim (scenery has no collision
geometry) and a background collision in HUGSIM (`HUGSIM.md`, caveats). Compare where and when a
policy fails, not metric names.

**Runs of `run_suite.py`** (`nvidia_ingestion/land_runs.py`) are in the same table. `run` is the `run_id` in
`eval.run`, `rollout` the repetition and `seed` what the policy was given. They are scored by
`closed_loop.py`, not by AlpaSim: `score` and its parts `score_ttc`, `score_ep`, `score_hc` and `score_ec`, the
driven `path`, and `outcome`, which can also be `no-progress` or `policy-fault`; both count as
failed. A case without a result has a `reason` instead. `condition` is the one that the suite of the run
names for the clip, else the one in `nvidia_gold.episode`. `scenario_id`
and `kind` are null, because `nvidia_gold.episode` does not list these episodes yet.

## Caveats

- In the numbers above the condition is the dataset's hour label, not the pictures: `ba91fe2c` is
  tagged 02:00 and was filmed in daylight (`nurec/README.md`, fidelity table note). After a rebuild
  a clip follows its footage wherever `<root>/.sky/sky_brightness.parquet` has a sky value for it;
  a clip without one still follows the label, now read together with country and month. 718 NuRec
  scenes have no `hour_of_day` in the on-disk metadata; without a sky value they stay `unknown`.
- `nvidia_gold.episode` includes the decision windows of the 143-clip NuRec slice
  (`episodes_nurec_slice.parquet`) beside the on-disk pass; de-duplication is on `episode_id`, and
  the row of the file written last stays. Clips that were withdrawn from the dataset
  (`nvidia_ingestion/withdrawn.py`) have no episodes there, whatever the files say.
- Twin rows are found on disk: rerun the twins step after a twin pipeline finishes.

## Rebuild

```bash
# 0. optional, once: sky brightness per clip, so the condition follows the footage
python -m nvidia_ingestion.sky_brightness_runner        # from Lakehouse/Iceberg
# 1. episodes (host); the full on-disk pass takes hours, the twins pass seconds
.skip_venv/bin/python episodes.py --out ../user_data/episodes_ondisk.parquet --scenarios-out ../user_data/scenarios_ondisk.parquet
.skip_venv/bin/python episodes.py --no-decision --no-aug --no-nurec --out ../user_data/episodes_twins.parquet --scenarios-out ../user_data/scenarios_twins.parquet
# 2. land them (spark-iceberg container; reads /user_data, and the dataset's metadata if it is mounted)
docker exec -w /opt/spark spark-iceberg /opt/spark/bin/spark-submit nvidia_ingestion/build_episode_tables.py
# 3. closed-loop rollouts, keyed by episode
.skip_venv/bin/python rollouts.py
docker exec -w /opt/spark spark-iceberg /opt/spark/bin/spark-submit nvidia_ingestion/build_rollout_table.py
docker exec -w /opt/spark spark-iceberg /opt/spark/bin/spark-submit nvidia_ingestion/land_runs.py --again
# 4. the figure
.skip_venv/bin/python fig_scenario_space.py
```

Files written before 2026-10-06 carry the old column names `validator_mode` and `n_agents`; the
table builder renames them on read.

**One condition per clip.** An episode file stores the condition its clips had on the day it was
written; the rule and the sky measurements can change after that. Step 2 therefore works the
condition out again for every clip, from `metadata/data_collection.parquet` and
`.sky/sky_brightness.parquet` of the dataset, and rebuilds `scenario_id` from it. All rows of a clip
then carry the same condition, also those from a file that step 1 does not write again, such as
`episodes_nurec_slice.parquet`. A clip that is not in the metadata is `unknown`. The job looks for
the dataset at `NVIDIA_SOURCE_PATH`; `--dataset-root` names another place.

In a container that cannot read the dataset (no mount in `docker-compose.override.yml`) the job still
builds the tables: each clip gets the condition that the newest file has for it. The job prints which
of the two it did, how many clips are `unknown`, and how many had another condition in one of the
files. The figure follows the same rules. `eval.rollout` takes its condition from
`nvidia_gold.episode`, so step 3 has to follow step 2. The runs of `run_suite.py` keep the condition that
their suite names.

**Run by run.** Step 3 replaces the rows of the runs that it lands and leaves all others in
`eval.rollout`. A run whose folder is gone therefore stays in the table until it is deleted there:
`DELETE FROM iceberg.eval.rollout WHERE simulator = '...' AND run = '...'`.
