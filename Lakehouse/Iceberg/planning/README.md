# planning/ — difficulty signals for Gold, and the planning diagnostic

The folder holds two things:

- the programs that write the **difficulty signals** Gold selects clips by (next
  section). Gold needs them: without a traffic conflict or perception score for any
  clip it stops and names the folders it searched;
- `runner.py`, a **planning diagnostic** that the Gold scorer can record. It is
  designed to be fully detachable (MEDALLION_PROGRESS.md §13): if it never matures,
  delete it with no effect on the rest of the pipeline. The sections after the next
  one are about it.

## Difficulty signals

They run on the host, from `Lakehouse/Iceberg`, in this order. They know no dataset: its adapter
(`evaluation/adapters.py`) hands them the boxes and the pictures. Without options they score NVIDIA's
dataset. `--root` or `NFS_ROOT` names its folder. Without either it is the one the adapter knows: `AV_ROOT`,
else `/mnt/netai-e2e/nvidia-physicalai-av-subset` where that exists, else
`netai-e2e/nvidia-physicalai-av-subset` in `Lakehouse/Iceberg`.

```bash
python3 planning/conflict_runner.py             # .conflict/           traffic conflict, the behavioral axis of Gold
python3 planning/behavioral_runner.py           # .behavioral/         tells empty roads from hard ones
python3 planning/camera_perception_runner.py    # .camera_perception/camera_perception.parquet  (GPU)
python3 planning/write_camera_gated.py          # .camera_perception/camera_gated.parquet       camera axis of Gold
```

One more belongs to them, `python -m nvidia_ingestion.sky_brightness_runner`: it writes `.sky/`, how dark it is in
the pictures. Without it, Gold takes the darkness from the clip's date, hour and country.

`evaluation/failures.py` writes a signal of another kind to `.failures/`: the clips in which driving policies
fail. These failures do not enter any score. Instead, failed clips get places of their own in Gold
([Finding failures](../evaluation/README.md#finding-failures)), though Gold can be built without them.

For another dataset, name it. The folder is the one its signal files go to, and Gold reads them from there
(`evaluation/README.md`, "Gold of another dataset", has the steps that follow):

```bash
python3 planning/conflict_runner.py --dataset synthetic --root user_data/synthetic
```

An adapter that serves the evaluation serves these programs too; two of them also need the name of its front camera
(`front_camera`). `scenario.DatasetAdapter` lists what else an adapter can offer so that a run over many clips is
faster. `write_camera_gated.py` reads only the signal files, so it takes the folder from `NFS_ROOT`.

Then run Gold scoring again (`nvidia_ingestion/run_gold_score.py`, in the Spark
container). All scores are ranks or are ranked over all clips, so a signal that changes
for some clips can move every clip. `python -m nvidia_ingestion.release_gold make NAME`
keeps a Gold under a name before the next run replaces it.

The camera run can be split over GPUs. Each part writes a file of its own, and
`analyze_camera_perception.py` joins them into `camera_perception.parquet` (and compares
the scores with BEVFusion's, if `.perception_bevfusion/` has some):

```bash
SHARD=0 NSHARDS=2 DEV=0 python3 planning/camera_perception_runner.py &
SHARD=1 NSHARDS=2 DEV=1 python3 planning/camera_perception_runner.py &
wait
python3 planning/analyze_camera_perception.py
```

What to know about them:

- **The traffic conflict also names a moment.** `peak_us` is when the load on the road ahead is highest, on the clock
  of the clip. A closed-loop test starts shortly before it (`evaluation/README.md`, "Suites of Gold"). Files from
  before this column stay valid. To get the moments, run `conflict_runner.py` again and Gold scoring after it, before
  you release Gold. The scores do not change by that.
- **NVIDIA's label archives must stay zips.** The first two programs read
  `labels/obstacle.offline/obstacle.offline.chunk_*.zip`. They do not find extracted labels.
- **A run never makes a file smaller by accident.** Without input, or if nothing can be
  scored, the stored file stays as it is. If some clips cannot be scored, they keep their
  row of an earlier run, and ranks are computed again over all rows. In both cases the
  exit code is 1 and the reason is printed. Clips that the publisher withdrew lose their row.
- **An empty road is not a missing label.** A clip whose label file holds no boxes gets 0
  on every behavioral axis, and `write_camera_gated.py` takes its camera score back to 0.
  A clip without a readable label file has no behavioral row, and its camera score is
  used as it is.
- **Camera scores without `bgr_input = true` were made with red and blue swapped.**
  ultralytics takes numpy pictures in BGR order, and earlier versions of the runner gave
  it RGB. Such rows are still used, and `analyze_camera_perception.py`,
  `write_camera_gated.py` and Gold say how many there are. To replace them, run the camera
  runner, `write_camera_gated.py` and Gold again. Afterwards, move older
  `camera_perception_shard_*.parquet` files out of `.camera_perception/`:
  `cosmos3_reason/gate_runner.py` reads every file there, in no particular order.
- **If several files of one signal score the same clip, the last file by name counts.**
  `diffusiondrive/finalize.sh` relies on it. The Gold log says which files are used.

## Status of the diagnostic: rung 1 (constant-velocity open-loop planner)

`runner.py` computes a per-clip open-loop difficulty = the L2 error (@3 s) of a
trivial **constant-velocity planner** vs the ground-truth ego trajectory, from
`labels/egomotion`. CPU + NFS only — **no GPU, no catalog, no learned model**.

The June 22 gate measured Spearman 0.69 against `ego_dynamics`. The subsequent
validity battery found that this L2 signal mainly measures ego kinematics.

Later rungs (separate work) keep the same output contract:
- rung 2: map-free PDMS (collision / time-to-collision / progress) using a real
  E2E planner's trajectory + the BEVFusion boxes;
- rung 3: map-dependent PDMS (needs an estimated drivable-area map).

## Interface of the diagnostic (its only coupling)

- **Output**: `<NFS>/.planning/planning_shard_NN.parquet` with columns
  `clip_id, planning_score ∈ [0,1], cv_l2_3s_m, n_points, scored_at`.
- **Consumer hook**: `edge_case_scorer._load_planning_scores()` reads that dir
  via Spark. `compute_scene_score(..., planning_score=...)` stores it in the
  score detail under `sub_scores.planning`, or null when unavailable.
- **Gold selection** uses the noisy-OR of behavioral conflict and the ranked
  perceptual axis. The old planning weight has no effect on either modality.

Nothing in the core Spark pipeline (`canonical_bronze`, `quality_checks`,
`pipeline`) imports this module.

## Run the diagnostic

```bash
# host python3 (has pyarrow; NFS mounted at ./netai-e2e)
python3 planning/runner.py            # scores all on-disk egomotion clips
# options: --horizon 3.0 --scale 10.0 --workers 32 --max-clips N
```

Clips that a run does not score (`--max-clips`, an unreadable file) keep the row of an
earlier run. Use another `--output-dir` to try a different horizon or scale.

Then re-run Gold scoring (`edge_case_scorer --backend metadata`) — it will log
"Loaded planning scores for N clips" and record the diagnostic.

## Remove the diagnostic (cost = 3 deletions)

1. delete `planning/runner.py` and the experiments with learned driving policies
   (`diffusiondrive/`, `sparsedrive/`), but not the signal programs above,
2. delete `_load_planning_scores` + its call in `edge_case_scorer._score_metadata_bulk`,
3. delete `"planning"` from `_SCENE_WEIGHTS` (and the `planning_score` arg/dim in
   `compute_scene_score`).

Optionally `rm -rf <NFS>/.planning/`. No schema migration is involved — the
planning diagnostic is stored in the `detail` JSON.
