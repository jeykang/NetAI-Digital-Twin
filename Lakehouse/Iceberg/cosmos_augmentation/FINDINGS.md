# Cosmos / difficulty-augmentation — feasibility findings (2026-06-27)

Goal: use Gold difficulty scores to generate variants of *easy* clips matching
*hard* criteria (detachable augmentation module).

**Colour order.** All YOLO numbers in this file (Δconf, Δndet, detection counts, gate
results, the camera-only axis) were measured with red and blue swapped: the programs handed
RGB arrays to Ultralytics, which reads numpy images as BGR. The numbers are kept as they were
measured; the scripts in this folder now pass BGR, so a new run will not reproduce them exactly.

## Compute feasibility — Cosmos is cluster-only
- **No hosted generation API.** Key authenticates (200, 121 models) but only
  `cosmos-reason2-8b` (reasoning VLM) is served; `cosmos-transfer*/predict*` all
  404 on `integrate.api.nvidia.com`. build.nvidia.com offers Transfer as
  "Download and Post-Train" only — generation is download/self-host.
- **Local infeasible.** Cosmos-Transfer1-7B needs ~80 GB VRAM (~39 GB with
  aggressive offload) ≫ the 24 GB local cards. (x86 was a red herring — it's VRAM.)
- → Any Cosmos-Transfer generation requires the A100 cluster (SLURM + Singularity).

## Cheap prototype (validated the GENERATION side, no Cosmos/cluster)
`transforms.py` (classical night/rain/fog, same frames-in/out contract Cosmos would
have, geometry preserved) + `cheap_validate.py`. Produces measurable perceptual
degradation: night −85% brightness / −70% contrast; rain/fog −50% / −66%
contrast & edges. Composites at /tmp/aug_samples (crude but recognizable).

## Modality decides everything — measured both ways
Same night transform, two perception yardsticks:

| condition | lidar-fused BEVFusion Δconf | camera-only YOLO Δconf | cam-only Δndet |
|-----------|----------------------------|------------------------|----------------|
| night     | ≈0 (+0.001, 5/6 clips ~0)  | **−0.427**             | −2.12          |
| rain      | —                          | **−0.218**             | −1.00          |
| fog       | —                          | −0.046                 | −0.62          |

- `bevfusion/augment_rescore_test.py` (fused): camera degradation does NOT lower
  confidence — **clean lidar masks it**; a lidar-fused stack is night/weather-robust.
  (Suppressing lidar doesn't make BEVFusion a camera-only proxy — it collapses to 0
  detections; it's intrinsically fused.)
- `cosmos_augmentation/camera_only_probe.py` (YOLO, camera-only): night **collapses**
  perception (most clips lose all detections, conf→0); rain strong, fog mild.

## Consumer is camera-only → augmentation is RESCUED
Confirmed (2026-06-27): the downstream consumer's stack is currently lidar-assisted
but its **final product is camera-only** (for scalability). So:
1. **Perceptual augmentation is valuable** — night/rain variants of easy clips are
   genuinely much harder for the camera-only model (−0.43 conf on night). Cosmos
   camera transforms target exactly this.
2. **The difficulty scorer's perceptual axis must be camera-only**, not lidar-fused.
   The current fused axis is *blind* to the difficulty the final product will face —
   it under-rates the very clips that matter. Re-point it to a camera-only detector
   (YOLO-2D now; camera-3D — fcos3d/pgd, in the image — for closer 3D alignment).

## Camera-only perceptual axis — built + analyzed (2026-06-27)
`planning/camera_perception_runner.py` (YOLO-2D front-cam, 33,767 clips) →
`.camera_perception/camera_perception.parquet`. `analyze_camera_perception.py`:
- vs lidar-fused (3,338 overlap): Spearman **0.739** (agree on real clips — clutter is
  hard for both), divergence (camera-hard/fused-easy) only **2.2%** → the real data is
  overwhelmingly **camera-easy**. That is the strongest case FOR augmentation: the
  camera-adverse cases the camera-only endgame needs barely exist → must be generated.
- Coverage: camera 33,767 vs fused 3,338 (10×).
- **Empty-scene confound:** 25% of clips have 0 camera detections; these have low agent
  load (conflict_rank 0.21 vs 0.59) → EMPTY, not hard. Raw `camera_low_conf` over-flags
  them. **Fix = agent-gating** (count camera difficulty only where obstacle.offline says
  agents are present): camera-hard 27.6%→**11.1%**, conflict_rank 0.22→0.35, OOD
  0.43→0.58, removes 5,218 false positives. This gated axis is the one to integrate.

## Recommendation (updated)
PURSUE it. Next steps:
1. Re-point the perceptual difficulty axis to **camera-only** perception — run a
   camera detector on the cohort → `camera_low_conf` axis → fold into the union
   (behavioral axis is modality-agnostic, stays).
2. With a camera-only difficulty signal, the augmentation loop is coherent
   (Cosmos camera transform → camera-only re-score confirms harder → keep) and the
   A100-cluster Cosmos effort is justified for the camera-only endgame.
3. Architecture unchanged: swap `transforms.py` → Cosmos backend behind the same
   interface; Cosmos-Evaluator as realness gate; difficulty scorer as targeting.

## C VALIDATED END-TO-END (2026-06-28) — Cosmos augmentation works
Built Cosmos-Transfer1 SIF locally (apptainer fakeroot) → transferred to the A100
cluster (login node can't compile/pull images) → weights (113GB+gated 7B) → ran
depth-controlled day→night on an easy daytime clip (4× A100-40GB, pod09, guardrail
disabled, DiT offloaded, 121-frame segment, expandable_segments).
Result (cosmos_augmentation/cosmos_infer.sbatch + night_depth_spec.json):
- Photorealistic night render (streetlights, signals, headlights, wet-road reflections).
- Geometry + agent positions PRESERVED (depth control) → obstacle.offline labels + ego
  stay valid → labels transfer for free.
- HARDER for camera-only perception: YOLO day→night mean Δconf -0.22, Δndet -1.67
  (frame 90: 3 detections → 0). Confirms the augmented clip is genuinely harder for the
  camera-only endgame — the whole pipeline goal.
Pipeline: cluster.py (SSH/SFTP), cosmos_transfer1.def, cluster_download_weights.sh,
patch_transfer_guardrail.py, cosmos_infer.sbatch, night_depth_spec.json. Cluster: 1 node
at a time (pod09; pod17 reserved for user's other project). Per-clip ~7min on 4 GPUs.
Next: batch over easy Gold-adjacent clips (single node, sequential).

## C refinement (2026-06-28) — recipe chosen
Control x condition matrix on one clip (cosmos_refine.sbatch, single node). YOLO
difficulty vs day (frames 30/60/90):
  night_depth  Δconf -0.375  Δndet -0.67   (biggest confidence collapse)
  night_edge   Δconf -0.246  Δndet +0.33   (edge retains daytime -> weakest; magenta cast)
  rain_depth   Δconf -0.260  Δndet -1.33
  fog_depth    Δconf -0.183  Δndet -1.67   (most agents vanish)
  night_multi  FAILED (OOM — 3 controlnets on 40GB)
Verdict: **depth control** (lighting-invariant -> full relight + best geometry
preservation; edge clings to daytime + odd color). **Mix night/rain/fog** — different
failure modes (night=low conf, fog/rain=agents disappear) -> diverse hard augmentations.
Drop edge + multi. Open refinement: chunk full-length clips (only 121-frame tested);
optional prompt-upsampler. Recipe ready for batch (depth + mixed conditions, 1 node).

## Dual Gold scores (2026-06-29) — camera-only + lidar-fused, per user request
Rather than camera replacing fused, clip_scores now emits BOTH:
- difficulty_camera (this consumer's camera-only endgame) — materializes Gold views (default)
- difficulty_lidar (general-purpose lidar-fused stack) — derivable from clip_scores
Each = behavioral noisy-OR its modality's rank-normed perceptual axis; behavioral shared.
Full re-score (top 10% of 31,737): camera Gold 3,174 / lidar Gold 3,176; overlap 2,805,
369 unique to EACH tier (Jaccard 0.79; corrected 2026-10-06 from "2,830 / ~374", recomputed 2026-08-11) — both add real value. `--gold-axis camera|lidar`
picks which materializes views. (Spark driver OOM on the dual write -> use --driver-memory 12g.)

## C batch (2026-06-29) — validated at small scale + caught a label-validity bug
First batch (9 easy clips, depth + rotated night/rain/fog, 1 node ~90min): renders great,
but content-mentioning prompts made Cosmos HALLUCINATE agents on sparse scenes (empty day
road -> night render added vehicle taillights -> obstacle.offline labels invalid). Caught
visually + numerically (empty-day clips gained +0.8 detections).
FIX: condition-only prompts (lighting/weather/road/sky; never vehicles/agents). A/B re-run
(same 9 clips):
  - empty-road aug Δndet +0.8 -> +0.10 (hallucination ~eliminated; ad2948d2 0.7->0.0, visually
    confirmed empty road stays empty at night)
  - agent clips still HARDER: Δconf -0.33, Δndet -2.0
Residual: night occasionally adds faint content (1 of 3) -> needs a hallucination gate.
Production batch TODO: (1) agent-window clip selection (augment clips whose trimmed segment
HAS agents -> valid difficulty signal + something to obscure; first-121-frame trim often
empty); (2) post-hoc label-validity gate (reject augmented clips that GAIN detections vs day
in empty regions). Recipe otherwise ready: depth control + condition-only night/rain/fog.

## C safety features (2026-06-29) — agent-window selection + hallucination gate -> production-safe
Two safeguards (cosmos_augmentation/safety.py), validated end-to-end on a fully-safe batch
(agent-windowed targets + condition-only prompts, 9 easy clips, 1 node):
- find_agent_window: pick the 121-frame window with most agents (first-121 trim often empty;
  e.g. ad2948d2 agents at frame 484, not 0). Wired into select_easy_clips.
- hallucination_gate: reject aug clips that GAIN detections vs original (added unlabeled
  agents). Wired into apply_hallucination_gate (post-batch).
Gate result: KEEP 7/9 (no added agents AND harder, -0.67..-4.33 detections; mean ~-1.4),
REJECT-hallucination 1, drop-not-harder 1. ad2948d2 (the clip that exposed the bug) now
augments its real 4-agent window -> fog -> 4.3->0.0 detections, KEPT.
PRODUCTION PIPELINE READY: select_easy_clips (agent-window) -> stage_batch (trim window) ->
cosmos_batch.sbatch (depth + condition-only night/rain/fog, 1 node) -> apply_hallucination_gate
(keep label-valid + harder only). Scale by raising N in select_easy_clips. ~78% keep-rate.

## Cosmos 3 Edge evaluated for the generation half (2026-08-10) — NO-GO

NVIDIA released Cosmos3-Edge (4B, 2026-07-20), the small tier of the Cosmos 3
family. Evaluated as a way off the A100-cluster dependency. **It cannot replace
Cosmos-Transfer1 here**: its generator input is text + image + action trajectory
only — no video input — and NVIDIA states outright that *"Cosmos3-Edge currently
doesn't support video-to-video transfer."* Nano (16B) and Super (64B) do expose
`transfer-control video-to-video` (edge/blur/depth/seg/wsm) via vLLM-Omni; the
capability was cut from the Edge tier.

Disqualifying rather than inconvenient: our whole label-validity story rests on
**depth-controlled** generation preserving geometry so obstacle.offline labels and
ego pose transfer for free. Edge offers no control-video conditioning — i2v from
frame 0 would re-invent every non-ego agent (exactly the hallucination failure
`safety.hallucination_gate` exists to catch), and AV action conditioning (9D)
steers ego only. Secondary limits, moot given the above: 480p max output (we
render 704); 50-150 frames (our 121-frame window would have fit).

Also recorded, because it is a trap: **param count is a bad VRAM proxy for video
diffusion.** Cosmos-Transfer2.5-**2B** still documents **65.4 GB** single-GPU VRAM
with no offload path, so it does not get us off the cluster either; and its
`--model=edge/distilled` flag means the *Canny-edge control modality*, not an edge
device. If the generation half is revisited, the thing to measure is Cosmos3-Nano's
unified transfer-control v2v (one model consuming the control video in-sequence
instead of Transfer1's per-modality ControlNet stack) — not Edge.

Full evaluation incl. the reasoning half (which IS a go):
`planning/cosmos3_reason/FEASIBILITY.md`.

## Cosmos-Transfer2.5 runs on the DGX Spark (2026-09-21)

The A100 cluster is gone and Cosmos-Transfer1 ships x86-only wheels, so the augmentation
pipeline had no home. Cosmos-Transfer2.5 (github.com/nvidia-cosmos/cosmos-transfer2.5)
added official Blackwell + ARM inference support (Nov 2025) and installs on the lab's DGX
Spark with `uv sync --extra=cu130` (9.3 GB venv). Gates to accept on HuggingFace with the
lab account: `nvidia/Cosmos-Transfer2.5-2B`, `nvidia/Cosmos-Guardrail1`,
`nvidia/Cosmos-Predict2.5-2B` (the shared tokenizer). Checkpoints take **35 GB** on disk,
fetched at first inference through `uvx hf download` (measured 2026-09-23 in the Spark's HF
cache: the Cosmos-Reason1-7B text encoder 16.6 GB, Transfer2.5-2B 5.5, SigLIP + SigLIP2
7.6, Guardrail1 3.6, Qwen3Guard-Gen-0.6B 1.5, the Predict2.5 tokenizer 0.5; an earlier
~55 GB figure here was an estimate).

Measured: the official depth example (121 frames, 640x480, guardrails on) sampled in
**49 min on the GB10** (09:03 -> 09:52 UTC, GPU at 96%, 87 W), versus 8.4 min wall on
4 x A100-40GB for a 121-frame single-camera window with Transfer1 (E-B). The 2B model's
65 GB fits the Spark's 121 GB unified memory; the user's LLM had to be unloaded first.

Spec format maps one-to-one from our Transfer1 specs: `{"name", "prompt" (condition-only
text), "video_path", "guidance": 3, "depth": {"control_weight": 1.0}}` with the depth
control computed on the fly when no `control_path` is given. First run on our data: clip
2daf9698's 121-frame agent window (1920x1080, 4 s at 30 fps) with the night prompt and the
depth control computed on the fly — **90 min wall on the GB10** (18:53 → 20:23 KST: 1.6 min
model load, then two 93-frame chunks of 35 steps at 720p, ~43 min each, written back at the
input resolution; `~/netai-lakehouse/aug/out_2daf9698_night/2daf9698_night.mp4`, 4.0 MB,
plus the depth-control video). Hallucination gate (`safety.hallucination_gate`, frames
30/60/90, yolov8n): day_ndet 0.0 → aug_ndet 0.33, added 0.33 ≤ tol 0.34 → **passed**, but at
the tolerance edge (one spurious box at conf 0.12 in one of three frames); `harder` is
undefined for this window because the day trim has no detected agents at all — the clip was
picked for the smoke run, not by the agent-window selector, so it says nothing about the
difficulty gain. The night look itself is right (dark sky, street-lamp pools, wet-asphalt
reflections; scene geometry preserved by the depth control).

Cost constant for WS4: Transfer2.5-2B on the Spark spends ~22 GB10-minutes per second of
single-camera 1080p video per condition, against 2.1 A100-node-minutes (4 × A100-40GB) per
second with Transfer1 — about 10× the wall time of one A100 node, on a machine that is
otherwise idle and needs no queue. A six-camera full-clip variant (the 235 MB assumption in
`STORAGE_SIZING.md`) would take ~7.5 h per condition at this rate, so the Spark is a
per-window augmentation engine, not a corpus one.

## Code-review corrections to selection, staging and the gate (2026-12-22)

Changes to the scripts of the production path (`select_easy_clips` -> `stage_batch` ->
`cosmos_batch.sbatch` -> `apply_hallucination_gate`). No batch has been run with them yet:
the cluster is gone (see the 2026-09-21 entry), so what follows was checked with the unit
tests in `tests/audit/test_augmentation.py` and against the tracked `gate_report.json`,
which is left as it was written.

- **The gate needs a baseline.** `safety.hallucination_gate` used to judge a clip whose
  original window shows no detections at the compared frames (`day_ndet` 0.0): any detection
  in the augmented video then counted as an added agent, and none as "not harder", although
  there was nothing to compare against. Such a clip now gets the verdict `no_baseline` and is
  not kept. The result carries a `verdict` (`keep`, `hallucination`, `not_harder`,
  `no_baseline`, `unreadable`); `passed` and `harder` are both False unless the comparison
  could be made. Read against the tracked report (50 variants: 43 kept, 2 rejected, 5 not
  harder), 5 originals have `day_ndet` 0.0: 4 of the 5 "not harder" and 1 of the 2 rejected.
  The 43 kept all have a baseline, so the kept set does not change; the report would read
  43 keep, 1 hallucination, 1 not harder, 5 no baseline.
- **The window is chosen on the frames the gate compares.** `find_agent_window` picked the
  window around the busiest sampled frame and reported that one frame's count. Clamped to
  the start or end of a clip, that frame sits at the window's edge, away from frames
  30/60/90 that the gate looks at, which is one way to end up with `day_ndet` 0.0. It now
  scores each proposed window by the mean detections at those gate frames
  (`safety.GATE_IDXS`), the number the gate later reports as `day_ndet`.
- **"Easy daytime" checks the time of day.** `select_easy_clips` selected on a low
  behavioral score only. It now keeps a window only if its own frames show a bright sky
  (`nvidia_ingestion.daylight`, the measure the Gold scorer uses), and never selects a clip
  that was withdrawn upstream or is missing from the clip index.
- **Staging again continues a batch.** `stage_batch.py` used to delete `batch_out/` before
  submitting, so re-staging after the 12-hour limit threw away every finished video. It now
  keeps finished outputs and removes one only when the clip, window or spec it was generated
  from has changed (a fingerprint per variant in `batch_stamps/` on the cluster);
  `--fresh` restores the old behaviour. Specs that are no longer in the manifest are removed
  from the cluster, since the job runs every spec it finds.
- **The cluster's host key is verified.** `cluster.py` accepted any host key and then sent
  the password. It now refuses a host whose key is not in `~/.ssh/known_hosts` (or the file
  named by `CLUSTER_KNOWN_HOSTS` in `.secrets/cluster.env`) and says how to add it;
  `CLUSTER_KEY_FILE` selects key authentication, and `CLUSTER_PASS` is then optional.
