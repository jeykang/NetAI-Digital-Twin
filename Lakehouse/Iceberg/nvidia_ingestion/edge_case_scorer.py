"""
Gold-tier edge-case scoring, for any dataset (NVIDIA's PhysicalAI by default).

What a clip's score is made of: the `Clip` table of Silver, which every dataset has
(common_tables.py), and the signal files below the dataset's folder (planning/README.md).
The aux_* tables, which only NVIDIA's dataset has, add nothing but diagnostics.

Under the redefined medallion architecture:
  Bronze = full dataset ingested as-is
  Silver = Bronze minus broken/unusable data
  Gold   = curated edge-case subset (hardest clips for an AV model)

Composite difficulty score has two components:

  1. Scene Complexity Score (CPU, no GPU needed)
     Derived from metadata: time of day, season, country/geography,
     sensor coverage, ego dynamics (acceleration variance, maneuver
     complexity), and obstacle density (when v26.03 labels available).

  2. Perception Difficulty Score (GPU, BEVFusion or similar)
     Run AV model inference per clip, measure:
     - Temporal consistency of detections (jittery = harder)
     - Detection count/density (more objects = more complex)
     - Ego-perception correlation (hard braking + low confidence = difficult)

The two scores are combined: final = w1 * scene + w2 * perception.
Scene-only scoring works without GPU and is the default starting point.

Model backends are pluggable via the ModelBackend interface:
  - DummyBackend: deterministic hash-based scores (testing)
  - MetadataBackend: scene complexity from metadata only (no GPU)
  - BEVFusionBackend: placeholder for multi-modal fusion (~12GB VRAM)

GPU allocation:
  - RTX 6000 (24GB, Turing): one evaluation pipeline
  - A10 (23GB, Ampere): one evaluation pipeline

Usage:
    # Metadata-only scoring (no GPU, works now)
    python -m nvidia_ingestion.edge_case_scorer --backend metadata --top-pct 10

    # Another dataset, into <dataset>_gold
    python -m nvidia_ingestion.edge_case_scorer --dataset my_dataset --root /data/my_dataset

    # With perception model (when available)
    python -m nvidia_ingestion.edge_case_scorer --backend bevfusion --gpu 0 --top-pct 10

    # Pipeline testing
    python -m nvidia_ingestion.edge_case_scorer --backend dummy --top-pct 10

Clips in which a driving policy failed (evaluation/failures.py) get places of their own in Gold regardless of difficulty.
They come on top of the hardest clips and take at most --failures-pct of all places. They do not change any score.

Every run replaces Gold. release_gold.py keeps the Gold of one run under a name.
"""

import abc
import csv
import hashlib
import json
import logging
import math
import os
import re
import time
from fractions import Fraction
from typing import Container, Dict, List, Optional, Tuple

from pyspark.errors import AnalysisException
from pyspark.sql import DataFrame, Row, SparkSession
from pyspark.sql import functions as F
from pyspark.sql.types import (
    BooleanType,
    DoubleType,
    LongType,
    MapType,
    StringType,
    StructField,
    StructType,
)

from .catalog_errors import is_absent
from .config import (
    FAILURES_PCT, NVIDIA, NvidiaPipelineConfig, add_dataset_options, build_spark_session, create_namespaces, dataset_config,
)
from .daylight import REFERENCE_POINTS, clip_darkness, season_of
from .trino_views import CatalogViews, ViewWriter, error_line

log = logging.getLogger("nvidia.gold_scorer")


# ---------------------------------------------------------------------------
# Score schema
# ---------------------------------------------------------------------------

SCORE_SCHEMA = StructType([
    StructField("clip_id", StringType(), False),
    StructField("difficulty_score", DoubleType(), False),   # primary = difficulty_camera (this consumer)
    StructField("difficulty_camera", DoubleType(), True),   # camera-only perceptual axis
    StructField("difficulty_lidar", DoubleType(), True),    # lidar-fused perceptual axis (general)
    StructField("scene_score", DoubleType(), True),         # scene complexity component
    StructField("perception_score", DoubleType(), True),    # perception difficulty component
    StructField("backend", StringType(), False),
    StructField("detail", StringType(), True),              # JSON blob with sub-scores
    StructField("scored_at", StringType(), False),
    StructField("sensor_covered", BooleanType(), True),    # has a sensor-based
    # signal (conflict/perception) — i.e. is in the on-disk 10TB sample. The
    # difficulty tier is scoped to these; catalog-only clips score on weak
    # metadata alone (battery 2026-06-23) and are excluded from Gold.

    # The axes that the two difficulties are made of: ranks between 0 and 1, if the clip is
    # covered. NULL from a per-clip backend, which gives one score.
    StructField("behavioral_axis", DoubleType(), True),
    StructField("perceptual_camera_axis", DoubleType(), True),
    StructField("perceptual_lidar_axis", DoubleType(), True),
    # When the traffic ahead is heaviest, on the clock of the clip. NULL if nobody is ever
    # ahead, or if the file with the conflict scores is older than this column.
    StructField("peak_us", LongType(), True),
])

# build_gold_subset adds two columns, about the clips in which driving policies failed
FAILURE_SCHEMA = StructType([
    StructField("clip_id", StringType(), False),
    StructField("failed_by", MapType(StringType(), LongType()), True),      # policy -> when it failed, on the clock of the clip
    StructField("gold_for_failure", BooleanType(), True),   # only this has brought the clip into Gold
])

# What a scoring run tells about itself in the summary of the snapshot with its scores, as
# JSON. release_gold.py finds it there, also when later runs have replaced the table.
ABOUT = "gold-selection"

# The signals are read from these folders and files, below the dataset's folder
FAILURES = ".failures"
SIGNALS = (".conflict", ".perception", ".camera_perception/camera_gated.parquet", ".planning", ".sky", FAILURES)


# ---------------------------------------------------------------------------
# Model backend interface
# ---------------------------------------------------------------------------

class ModelBackend(abc.ABC):
    """Interface for AV model evaluation backends."""

    @abc.abstractmethod
    def name(self) -> str:
        """Short identifier for this backend."""

    @abc.abstractmethod
    def setup(self, gpu_id: int = 0) -> None:
        """Load model weights and initialize on the given GPU."""

    @abc.abstractmethod
    def score_clip(
        self,
        clip_id: str,
        lidar_paths: List[str],
        ego_trajectory: List[dict],
        camera_paths: Optional[Dict[str, List[str]]] = None,
        radar_data: Optional[List[dict]] = None,
    ) -> Tuple[float, str]:
        """Score a single clip's perception difficulty.

        Returns:
            (perception_score, detail_json)
            score is 0.0 (trivial) to 1.0 (extremely difficult)
        """

    @abc.abstractmethod
    def teardown(self) -> None:
        """Release GPU resources."""


# ---------------------------------------------------------------------------
# Scene complexity scoring (CPU-only, metadata-based)
# ---------------------------------------------------------------------------

# DEPRECATED (2026-06-23): the weighted-average composite is superseded by the
# noisy-OR axis union in `compute_scene_score` (behavioral=conflict ∪ perceptual=
# darkness/low-conf), after the validity battery refuted the metadata dims and the
# edge-case-mining goal called for a union, not an average
# (VALIDITY_BATTERY_FINDINGS.md). Kept only for reference; not read anywhere.
_SCENE_WEIGHTS = {
    "time_of_day": 0.15,       # weak environmental nudge (battery AUC ~0.51)
    "season_geography": 0.0,   # DROPPED: near-constant (92% one value), no signal
    "sensor_coverage": 0.0,    # DROPPED: miscalibrated (47% maxed), anti-aligned
    "ego_dynamics": 0.0,       # DROPPED: 89% default, AUC 0.500 (chance)
    "obstacle_density": 0.20,  # more actors = harder (when available)
    "perception": 0.25,        # BEVFusion damper — validated secondary (modest)
    "planning": 0.15,          # detached driving-difficulty module (open-loop);
                               # refuted by the battery, kept only as a hook
    "conflict": 0.60,          # agent-interaction difficulty (obstacle.offline);
                               # the one validated facet (OOD AUC ~0.65) — primary
}

# Darkness (the perceptual axis' metadata half) is no longer a per-hour table: the
# same clock hour is night in December and daylight in June, month 1 with hour 0 is
# a placeholder for "time not recorded", and some hour labels disagree with the
# footage. `daylight.clip_darkness` takes a measured sky value when the clip has one
# (written by sky_brightness_runner.py) and otherwise the sun's elevation for the
# clip's country, month and hour. Scale: 0.2 = daylight ... 1.0 = night.

# Season difficulty multiplier per latitude band
# Northern European countries in winter are hardest
_NORTHERN_COUNTRIES = {
    "Finland", "Sweden", "Denmark", "Estonia", "Latvia", "Lithuania",
    "Poland", "Germany", "Netherlands", "Belgium", "Luxembourg",
}
_SEASON_DIFFICULTY = {
    "winter": 0.9,
    "fall": 0.5,
    "spring": 0.4,
    "summer": 0.2,
}


def _score_time_of_day(hour, month=None, country: Optional[str] = None,
                       sky_value: Optional[float] = None) -> float:
    """Darkness score in [0.2, 1.0] for one clip (see daylight.clip_darkness)."""
    return clip_darkness(hour, month, country, sky_value)[0]


def _score_season_geography(season: str, country: str) -> float:
    """Score 0-1 based on season and geography."""
    base = _SEASON_DIFFICULTY.get(season, 0.3)
    # Northern countries in winter get a boost
    if country in _NORTHERN_COUNTRIES and season == "winter":
        return min(1.0, base + 0.1)
    return base


def _score_sensor_coverage(sensor_flags: dict) -> float:
    """Score 0-1 based on sensor availability (fewer = harder).

    sensor_flags: dict of sensor_name -> bool from sensor_presence
    """
    radar_sensors = [k for k, v in sensor_flags.items()
                     if k.startswith("radar_") and k != "radar_config"]
    n_radars_present = sum(1 for k in radar_sensors if sensor_flags.get(k, False))
    total_radars = len(radar_sensors)
    if total_radars == 0:
        return 0.5

    # Full radar suite = easy (low score), partial = harder
    coverage_ratio = n_radars_present / total_radars
    # Invert: low coverage = high difficulty
    return 1.0 - coverage_ratio


def _score_ego_dynamics(ego_data: List[dict]) -> float:
    """Score 0-1 based on ego motion dynamics.

    High acceleration variance, speed changes, and angular velocity
    indicate complex maneuvers (turns, lane changes, emergency stops).
    """
    if not ego_data or len(ego_data) < 3:
        return 0.5  # neutral if no data

    # Extract positions over time
    positions = []
    for e in ego_data:
        x = e.get("x", 0.0)
        y = e.get("y", 0.0)
        t = e.get("timestamp", 0.0)
        if t is not None and x is not None and y is not None:
            positions.append((float(t), float(x), float(y)))

    if len(positions) < 3:
        return 0.5

    positions.sort(key=lambda p: p[0])

    # Compute velocities
    velocities = []
    for i in range(1, len(positions)):
        dt = positions[i][0] - positions[i-1][0]
        if dt <= 0:
            continue
        dx = positions[i][1] - positions[i-1][1]
        dy = positions[i][2] - positions[i-1][2]
        speed = math.sqrt(dx*dx + dy*dy) / dt
        velocities.append(speed)

    if len(velocities) < 2:
        return 0.5

    # Compute accelerations
    accels = []
    for i in range(1, len(velocities)):
        dt = positions[i+1][0] - positions[i][0]
        if dt <= 0:
            continue
        accels.append(abs(velocities[i] - velocities[i-1]) / dt)

    if not accels:
        return 0.5

    # Score based on acceleration variance (high variance = complex driving)
    mean_accel = sum(accels) / len(accels)
    var_accel = sum((a - mean_accel) ** 2 for a in accels) / len(accels)
    std_accel = math.sqrt(var_accel)

    # Also compute heading changes (lateral complexity)
    heading_changes = []
    for i in range(1, len(positions)):
        dx = positions[i][1] - positions[i-1][1]
        dy = positions[i][2] - positions[i-1][2]
        heading_changes.append(math.atan2(dy, dx))
    angular_diffs = []
    for i in range(1, len(heading_changes)):
        diff = abs(heading_changes[i] - heading_changes[i-1])
        if diff > math.pi:
            diff = 2 * math.pi - diff
        angular_diffs.append(diff)

    mean_angular = sum(angular_diffs) / len(angular_diffs) if angular_diffs else 0

    # Normalize: typical straight highway has std_accel ~0.5, angular ~0.01
    # Complex urban: std_accel ~3.0, angular ~0.1
    accel_score = min(1.0, std_accel / 3.0)
    angular_score = min(1.0, mean_angular / 0.1)

    return 0.6 * accel_score + 0.4 * angular_score


def compute_scene_score(
    hour: Optional[int],
    season: str,
    country: str,
    sensor_flags: dict,
    ego_data: Optional[List[dict]] = None,
    obstacle_count: Optional[int] = None,
    ego_score: Optional[float] = None,
    perception_score: Optional[float] = None,
    planning_score: Optional[float] = None,
    conflict_score: Optional[float] = None,
    low_conf_score: Optional[float] = None,
    camera_low_conf_score: Optional[float] = None,
    month: Optional[int] = None,
    sky_value: Optional[float] = None,
    darkness: Optional[float] = None,
) -> Tuple[float, dict]:
    """Compute composite difficulty for edge-case mining.

    Returns (score, sub_scores_dict).

    The composite is a **noisy-OR union of two validated hardness axes** (not a
    weighted average), because the goal is to KEEP a clip if it is hard on EITHER
    axis and strip only the trivially-easy (VALIDITY_BATTERY_FINDINGS.md):
      behavioral = agent-interaction difficulty  -> `conflict_score`
      perceptual = perception-degradation difficulty -> darkness (time_of_day)
                   reinforced by low detection confidence (`low_conf_score`).
      difficulty = 1 - (1 - behavioral) * (1 - perceptual)

    Darkness comes from `sky_value` (measured on the clip's footage) when given,
    otherwise from the sun's elevation for `country`, `month` and `hour`; a missing
    or placeholder time without footage counts as daylight (daylight.clip_darkness).
    A caller that has worked it out already hands it over as `darkness`.

    `ego_score`/`perception_score`/`planning_score` are kept in `sub` for
    diagnostics but no longer drive the composite (battery-refuted / superseded).
    `low_conf_score` ∈ [0,1] is 1 − mean_max_conf from the BEVFusion stats.
    """
    sub = {}
    sub["time_of_day"] = (_score_time_of_day(hour, month, country, sky_value)
                          if darkness is None else darkness)
    sub["season_geography"] = _score_season_geography(season, country)
    sub["sensor_coverage"] = _score_sensor_coverage(sensor_flags)
    if ego_score is not None:
        sub["ego_dynamics"] = ego_score
    else:
        sub["ego_dynamics"] = _score_ego_dynamics(ego_data or [])

    # Optional sub-scores — computed into `sub` for diagnostics. season_geography
    # / sensor_coverage / ego_dynamics / obstacle_density / perception / planning
    # are kept for the record but do NOT drive the composite (battery-refuted or
    # superseded by the axis union below).
    def _clamp(v):
        return float(max(0.0, min(1.0, v))) if v is not None else None
    sub["obstacle_density"] = (min(1.0, obstacle_count / 20.0)
                               if obstacle_count is not None else None)
    sub["perception"] = _clamp(perception_score)
    sub["planning"] = _clamp(planning_score)
    sub["conflict"] = _clamp(conflict_score)
    sub["low_conf"] = _clamp(low_conf_score)              # lidar-fused
    sub["camera_low_conf"] = _clamp(camera_low_conf_score)  # camera-only

    # --- Edge-case mining: difficulty = noisy-OR union of validated axes ---
    # Keep a clip if it is hard on EITHER axis (a weighted average would dilute a
    # clip hard on only one axis and wrongly strip it). See VALIDITY_BATTERY_FINDINGS.md.
    #   behavioral  = agent-interaction difficulty  -> conflict (OOD AUC ~0.65)
    #   perceptual  = perception-degradation diff.   -> darkness (time_of_day;
    #                 face-valid + empirically -10% conf / -24% detections in the
    #                 dark), reinforced by low detection confidence where available.
    behavioral = sub["conflict"] if sub["conflict"] is not None else 0.0
    darkness = sub["time_of_day"]
    # Two perceptual axes (each = darkness reinforced by its modality's low-conf):
    #   lidar  -> general-purpose, lidar-fused stack (BEVFusion)
    #   camera -> the consumer's camera-only final product
    perc_lidar = max(darkness, sub["low_conf"]) if sub["low_conf"] is not None else darkness
    perc_camera = max(darkness, sub["camera_low_conf"]) if sub["camera_low_conf"] is not None else darkness
    sub["behavioral_axis"] = behavioral
    sub["perceptual_lidar_raw"] = perc_lidar
    sub["perceptual_camera_raw"] = perc_camera
    # Returned score = camera-based (the active consumer); the main loop computes
    # both difficulties from the rank-normalized axes.
    sub["perceptual_axis"] = perc_camera
    score = 1.0 - (1.0 - behavioral) * (1.0 - perc_camera)
    return score, sub


# ---------------------------------------------------------------------------
# Dummy backend (pipeline testing)
# ---------------------------------------------------------------------------

class DummyBackend(ModelBackend):
    """Deterministic hash-based scores for testing the pipeline end-to-end."""

    def name(self) -> str:
        return "dummy"

    def setup(self, gpu_id: int = 0) -> None:
        log.info("DummyBackend: no GPU needed")

    def score_clip(self, clip_id, lidar_paths, ego_trajectory,
                   camera_paths=None, radar_data=None):
        h = int(hashlib.sha256(clip_id.encode()).hexdigest()[:8], 16)
        score = (h % 1000) / 1000.0
        detail = json.dumps({
            "method": "hash-based-dummy",
            "n_lidar_files": len(lidar_paths),
            "n_ego_samples": len(ego_trajectory),
        })
        return score, detail

    def teardown(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Metadata-only backend (scene complexity, no GPU)
# ---------------------------------------------------------------------------

class MetadataBackend(ModelBackend):
    """Scene-complexity-only scoring using dataset metadata.

    No GPU needed. Uses data_collection (country, hour, month),
    sensor_presence (radar coverage), selected_chunks (season),
    and egomotion (dynamics) to score clip difficulty.

    This is the default starting point. Perception scoring can be
    layered on top later with a GPU-backed backend.
    """

    def __init__(self, chunk_metadata: Optional[Dict[int, dict]] = None):
        self._chunk_meta = chunk_metadata or {}

    def name(self) -> str:
        return "metadata"

    def setup(self, gpu_id: int = 0) -> None:
        log.info("MetadataBackend: CPU-only, no GPU needed")

    def score_clip(self, clip_id, lidar_paths, ego_trajectory,
                   camera_paths=None, radar_data=None):
        # This method is not used directly — MetadataBackend uses
        # score_clip_with_metadata() instead, called by the orchestrator.
        return 0.5, json.dumps({"method": "metadata-fallback"})

    def score_clip_with_metadata(
        self,
        clip_id: str,
        hour: int,
        season: str,
        country: str,
        sensor_flags: dict,
        ego_data: Optional[List[dict]] = None,
        obstacle_count: Optional[int] = None,
        month: Optional[int] = None,
        sky_value: Optional[float] = None,
    ) -> Tuple[float, float, str]:
        """Score using metadata. Returns (final_score, scene_score, detail_json)."""
        scene_score, sub_scores = compute_scene_score(
            hour, season, country, sensor_flags, ego_data, obstacle_count,
            month=month, sky_value=sky_value,
        )
        detail = json.dumps({
            "method": "metadata-scene-complexity",
            "sub_scores": {k: (round(v, 4) if v is not None else None)
                           for k, v in sub_scores.items()},
            "hour": hour,
            "month": month,
            "season": season,
            "country": country,
            "n_ego_samples": len(ego_data) if ego_data else 0,
        })
        return scene_score, scene_score, detail

    def teardown(self) -> None:
        pass


# ---------------------------------------------------------------------------
# BEVFusion backend (placeholder)
# ---------------------------------------------------------------------------

class BEVFusionBackend(ModelBackend):
    """BEVFusion multi-modal perception for difficulty scoring.

    Scoring approach (open-loop, no ground truth needed):
      1. Run BEVFusion on each lidar+camera frame
      2. Measure temporal consistency of detections across frames
      3. Score based on: detection jitter, count variance, confidence drops
      4. Combine with scene complexity for final score

    Requires:
      - mmdetection3d with BEVFusion checkpoint
      - ~12GB VRAM (fits RTX 6000 24GB or A10 23GB)
    """

    def __init__(self, config_path: Optional[str] = None,
                 checkpoint_path: Optional[str] = None,
                 scene_weight: float = 0.4,
                 perception_weight: float = 0.6):
        self._config_path = config_path
        self._checkpoint_path = checkpoint_path
        self._model = None
        self._scene_w = scene_weight
        self._percep_w = perception_weight

    def name(self) -> str:
        return "bevfusion"

    def setup(self, gpu_id: int = 0) -> None:
        try:
            import torch
            if not torch.cuda.is_available():
                raise RuntimeError("CUDA not available")
            device = f"cuda:{gpu_id}"
            log.info("BEVFusionBackend: loading model on %s", device)

            if self._config_path and self._checkpoint_path:
                from mmdet3d.apis import init_model
                self._model = init_model(
                    self._config_path,
                    self._checkpoint_path,
                    device=device,
                )
                log.info("BEVFusionBackend: model loaded (~12GB VRAM)")
            else:
                raise FileNotFoundError(
                    "BEVFusion config/checkpoint paths not provided. "
                    "Download from mmdetection3d model zoo or "
                    "NVIDIA's model registry."
                )
        except ImportError as e:
            raise ImportError(
                f"BEVFusion requires mmdetection3d: {e}. "
                "Install with: pip install mmdet3d"
            ) from e

    def score_clip(self, clip_id, lidar_paths, ego_trajectory,
                   camera_paths=None, radar_data=None):
        if self._model is None:
            raise RuntimeError("Model not loaded — call setup() first")

        # Placeholder for actual BEVFusion inference:
        # 1. Load lidar point clouds from parquet (Draco-decode)
        # 2. Load camera frames from mp4
        # 3. Run BEVFusion forward pass per frame
        # 4. Measure detection temporal consistency:
        #    - Track detections across frames
        #    - High ID switches / position jitter = hard scene
        # 5. Measure confidence drops:
        #    - Frames where avg confidence < threshold = hard
        # 6. Detection density variance:
        #    - Sudden changes in object count = dynamic scene

        # For now, proxy scoring
        n_frames = len(lidar_paths)
        perception_score = 0.5  # placeholder

        detail = json.dumps({
            "method": "bevfusion-placeholder",
            "n_frames": n_frames,
            "perception_score": perception_score,
            "note": "Actual inference not yet implemented",
        })
        return perception_score, detail

    def teardown(self) -> None:
        if self._model is not None:
            del self._model
            try:
                import torch
                torch.cuda.empty_cache()
            except ImportError:
                pass
            self._model = None


# ---------------------------------------------------------------------------
# Scoring orchestrator
# ---------------------------------------------------------------------------

BACKENDS = {
    "dummy": DummyBackend,
    "metadata": MetadataBackend,
    "bevfusion": BEVFusionBackend,
}


def _load_chunk_seasons(source_path: str) -> Dict[int, str]:
    """Load season per chunk from selected_chunks.csv."""
    csv_path = os.path.join(source_path, "selected_chunks.csv")
    chunk_season = {}
    if os.path.exists(csv_path):
        with open(csv_path) as f:
            for row in csv.DictReader(f):
                chunk_season[int(row["chunk"])] = row["season"]
    return chunk_season


class ScoreInputError(RuntimeError):
    """A per-clip score input exists on disk but cannot be read."""


class GoldViewError(RuntimeError):
    """One or more Gold views could not be rebuilt; `results` holds the row count
    of every view that was (failed ones are -1)."""

    def __init__(self, message: str, results: Dict[str, int]):
        super().__init__(message)
        self.results = results


# The text of every Gold view this builder has written, whichever axis and release
# built it: a mirror `s` of one source object (s.* once, the columns by name now), cut
# down to the clips that clip_scores holds above a literal lower bound, and since 2026-12-29
# to those that the failure of a policy brings in. Groups: the source, the scores table, the bound.
_GOLD_MIRROR = re.compile(
    r"SELECT\s+s\.(?:\*|`.+?`)\s+FROM\s+(\S+)\s+s\s+WHERE\s+s\.clip_id\s+IN\s*\(\s*"
    r"SELECT\s+clip_id\s+FROM\s+(\S+)\s+WHERE\s+(\S+\s*>=\s*[-+.\w]+)",
    re.IGNORECASE | re.DOTALL,
)


# Polaris (1.3.0 and 1.5.0) deletes the metadata files of a view it drops unless
# PURGE_VIEW_METADATA_ON_DROP is false, and deletes nothing unless
# DROP_WITH_PURGE_ENABLED is true. With its defaults, true and false, it therefore
# refuses every DROP VIEW. docker-compose.yml and the Helm chart start it with the
# first setting off, which concerns views only; the second covers tables as well.
_PURGE_REFUSED = "Unable to purge entity"
_VIEW_DROP_SETTING = "polaris.features.PURGE_VIEW_METADATA_ON_DROP=false"


def _last_name(qualified: str) -> str:
    """`cat.ns.Name` (parts optionally in backquotes) -> `Name`."""
    return qualified.split(".")[-1].strip("`")


def rank_normalize(values: List[float]) -> List[float]:
    """Rank-normalise `values` to [0, 1]. Equal values share the mean of the ranks
    they span, so the result does not depend on the order of the input."""
    n = len(values)
    out = [0.0] * n
    if n < 2:
        return out
    order = sorted(range(n), key=values.__getitem__)
    i = 0
    while i < n:
        j = i
        while j + 1 < n and values[order[j + 1]] == values[order[i]]:
            j += 1
        shared = (i + j) / 2.0 / (n - 1)
        for k in range(i, j + 1):
            out[order[k]] = shared
        i = j + 1
    return out


def _shard_paths(directory: str) -> List[str]:
    """file:// URIs of the parquet files in `directory`; empty when it is absent."""
    if not os.path.isdir(directory):
        return []
    return [f"file://{os.path.join(directory, f)}"
            for f in sorted(os.listdir(directory)) if f.endswith(".parquet")]


def signal_files(source_path: str, signals=SIGNALS) -> Dict[str, str]:
    """{path below the dataset's folder: SHA-256} of the files with the signals, as they are now."""
    found = {}
    for signal in signals:
        path = os.path.join(source_path, signal)
        for file in [path] if os.path.isfile(path) else [uri[len("file://"):] for uri in _shard_paths(path)]:
            with open(file, "rb") as fh:
                found[os.path.relpath(file, source_path)] = hashlib.sha256(fh.read()).hexdigest()
    return found


def scoring_code() -> Dict[str, str]:
    """{file: its id in Git} of the code that scores. The Spark container has no Git history that could
    be asked for the commit, but `git log --find-object=<id>` names it wherever there is one."""
    ids = {}
    for name in ("edge_case_scorer.py", "daylight.py"):
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name), "rb") as fh:
            content = fh.read()
        ids[name] = hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()
    return ids


def _read_score_column(spark, paths: List[str], column: str, what: str,
                       optional_column: bool = False) -> Dict[str, float]:
    """{clip_id: value} of `column` over per-clip score files, NULLs left out.

    No files means the signal was never produced: the result is empty and the
    axis is skipped. A file without rows says no more than that, so it is named in
    the log and skipped. A file that exists but cannot be read, or lacks `column`,
    raises ScoreInputError, because scoring on without it would silently build
    Gold from a different clip population. With `optional_column`, a file
    without the column is skipped instead (shards from an older runner).
    Files are read one at a time so shards with different schemas can coexist.
    Where several files score the same clip, the last one by name counts, and the
    log says how many values of each file are used.
    """
    out: Dict[str, float] = {}
    used: Dict[str, str] = {}        # clip_id -> the file its value comes from
    held: Dict[str, set] = {}        # file -> the clips it has a value for
    swapped = set()                  # clips whose detector saw red and blue swapped
    for path in paths:
        name = os.path.basename(path)
        try:
            df = spark.read.parquet(path)
            if not df.columns or df.isEmpty():
                print(f"  [WARN] {what}: {path} has no rows and counts as absent")
                continue
            if column not in df.columns:
                if optional_column:
                    print(f"  [WARN] {what}: {path} has no `{column}` column; skipped")
                    continue
                raise ScoreInputError(f"{what}: {path} has no `{column}` column")
            # The camera programs store bgr_input = true with a score whose pictures had
            # their colours in the order the detector expects. Older files lack the column.
            from_camera = column == "low_conf" or "yolo_model" in df.columns
            bgr = F.col("bgr_input") if "bgr_input" in df.columns else F.lit(None)
            rows = df.select("clip_id", column, bgr.alias("bgr_input")).collect()
        except ScoreInputError:
            raise
        except Exception as e:
            raise ScoreInputError(
                f"{what}: cannot read {path} ({type(e).__name__}: {e}). "
                f"Repair or remove the file and score again."
            ) from e
        for r in rows:
            clip_id = r["clip_id"]
            if clip_id is None or r[column] is None:
                continue
            out[clip_id] = float(r[column])
            used[clip_id] = name
            held.setdefault(name, set()).add(clip_id)
            if from_camera and not r["bgr_input"]:
                swapped.add(clip_id)
            else:
                swapped.discard(clip_id)
    if sum(len(clips) for clips in held.values()) > len(out):
        print(f"  [INFO] {what}: several files score the same clips, and the last file by name counts")
        for name, clips in held.items():
            n = sum(used[c] == name for c in clips)
            print(f"         {name}: {n:,} of {len(clips):,} values used" + ("" if n else " (ignored)"))
    if swapped:
        redo = ("planning/camera_perception_runner.py and then planning/write_camera_gated.py"
                if column == "low_conf" else "nvidia_ingestion/camera_perception_scorer.py")
        print(f"  [WARN] {what}: {len(swapped):,} of {len(out):,} were made with red and blue swapped in "
              f"the detector's input. They are used all the same; to replace them run {redo}, "
              "and Gold scoring again")
    return out


def _load_perception_scores(spark, source_path: str) -> Dict[str, float]:
    """Load per-clip perception scores written by the perception scorer
    (BEVFusion runner, or the legacy camera_perception_scorer).

    Each shard writes `<source>/.perception/*.parquet` with columns
    (clip_id, perception_score, ...). Reads them via Spark and merges into a
    `{clip_id: perception_score}` dict. Returns empty dict if none exist
    (perception dimension is then dropped by compute_scene_score); raises
    ScoreInputError if a shard exists but cannot be read.

    Uses Spark rather than pyarrow on purpose: the spark-submit driver Python
    does not bundle pyarrow, so a pyarrow import here silently failed and the
    perception dimension was never applied.
    """
    return _read_score_column(
        spark, _shard_paths(os.path.join(source_path, ".perception")),
        "perception_score", "perception scores")


def _load_low_conf_scores(spark, source_path: str) -> Dict[str, float]:
    """LIDAR-FUSED perception-degradation signal (1 − mean_max_conf from the
    BEVFusion stats, `<source>/.perception/*.parquet`). High = the fused detector
    is uncertain = perceptually hard for a lidar-included stack. Feeds the
    `difficulty_lidar` axis (the general-purpose score). Empty dict if none.
    Pairs with `_load_camera_low_conf_scores` (the camera-only axis) — the scorer
    emits BOTH difficulties so Gold serves both lidar-fused and camera-only
    consumers (see cosmos_augmentation/FINDINGS.md).

    Shards of the legacy camera scorer have no `mean_max_conf` and are skipped.
    """
    conf = _read_score_column(
        spark, _shard_paths(os.path.join(source_path, ".perception")),
        "mean_max_conf", "lidar low-confidence scores", optional_column=True)
    return {c: max(0.0, min(1.0, 1.0 - v)) for c, v in conf.items()}


def _load_camera_low_conf_scores(spark, source_path: str) -> Dict[str, float]:
    """CAMERA-ONLY agent-gated perception-degradation signal (`<source>/
    .camera_perception/camera_gated.parquet`, 1 − front-cam YOLO max-conf, gated
    to scenes with agents present). Feeds the `difficulty_camera` axis — matches
    the consumer's camera-only final product, which the lidar-fused signal is
    blind to (lidar masks camera degradation). Empty dict if absent."""
    cam_gated = os.path.join(source_path, ".camera_perception", "camera_gated.parquet")
    paths = [f"file://{cam_gated}"] if os.path.isfile(cam_gated) else []
    low = _read_score_column(spark, paths, "low_conf", "camera low-confidence scores")
    return {c: max(0.0, min(1.0, v)) for c, v in low.items()}


def _load_planning_scores(spark, source_path: str) -> Dict[str, float]:
    """Load per-clip driving-difficulty scores from the planning/ module.

    Reads `<source>/.planning/*.parquet` (clip_id, planning_score) via Spark
    and returns `{clip_id: planning_score}`. Empty dict if the module hasn't
    run — the `planning` dimension is then dropped by compute_scene_score, so
    the module is fully detachable.
    """
    return _read_score_column(
        spark, _shard_paths(os.path.join(source_path, ".planning")),
        "planning_score", "planning scores")


def _load_conflict_scores(spark, source_path: str) -> Dict[str, float]:
    """Load per-clip agent-interaction (conflict) scores (.conflict/ file-drop).

    Reads `<source>/.conflict/*.parquet` (clip_id, conflict_score) via Spark.
    Empty dict if the conflict runner hasn't run — the `conflict` dimension is
    then dropped by compute_scene_score, so the sub-score is fully detachable.
    """
    return _read_score_column(
        spark, _shard_paths(os.path.join(source_path, ".conflict")),
        "conflict_score", "conflict scores")


def _load_peaks(spark, source_path: str) -> Dict[str, int]:
    """When the traffic ahead of a clip is heaviest, in microseconds on its clock. From the files with the
    conflict scores; those from before 2026-12-27 have no such column (planning/conflict_runner.py writes it)."""
    peaks = _read_score_column(
        spark, _shard_paths(os.path.join(source_path, ".conflict")),
        "peak_us", "moments with the heaviest traffic", optional_column=True)
    return {clip_id: int(peak) for clip_id, peak in peaks.items()}


def _load_sky_values(spark, source_path: str) -> Dict[str, float]:
    """Measured sky value per clip (`<source>/.sky/*.parquet`, written by
    sky_brightness_runner.py). Clips whose video could not be read have a NULL
    value and are left out. Empty dict if the runner hasn't run — darkness then
    comes from the sun's position for the clip's country, month and hour."""
    return _read_score_column(
        spark, _shard_paths(os.path.join(source_path, ".sky")),
        "sky_value", "sky brightness")


def _load_failures(spark, source_path: str) -> Dict[str, Dict[str, Optional[int]]]:
    """{policy: {clip in which it failed: when, on the clock of the clip}}, with the clips in the order in which they get places in Gold.
    From `<source>/.failures/*.parquet`, one file per discovery suite and policy (evaluation/failures.py). Empty without files."""
    found: Dict[str, list] = {}
    for path in _shard_paths(os.path.join(source_path, FAILURES)):
        try:
            rows = spark.read.parquet(path).where("failed").select("policy", "position", "clip_id", "failed_us").collect()
        except Exception as e:
            raise ScoreInputError(
                f"failures of driving policies: cannot read {path} ({error_line(e)}). "
                f"Repair or remove the file and score again."
            ) from e
        for r in rows:
            found.setdefault(r.policy, []).append((r.position, path, r.clip_id, r.failed_us))
    return {policy: {clip_id: failed_us for _, _, clip_id, failed_us in sorted(rows, key=lambda row: row[:3])}
            for policy, rows in sorted(found.items())}


def places_for_failures(n_gold: int, failures_pct: float) -> int:
    """How many clips may join the `n_gold` hardest ones because of a failure, so that they are at most `failures_pct` percent of all."""
    if not 0 <= failures_pct < 100:
        raise ValueError(f"failures cannot be {failures_pct:g}% of Gold: it takes a number from 0 to below 100")
    share = Fraction(str(failures_pct))         # floating-point numbers would lose a place now and then
    return math.floor(n_gold * share / (100 - share))


def failures_in_turn(failures: Dict[str, Dict[str, Optional[int]]], outside: Container[str]) -> List[str]:
    """The clips `outside` Gold in which a policy failed (_load_failures), in the order in which they get places. Policies take turns, so
    one that fails often still leaves room for the rest. A clip in which several policies fail appears only once."""
    turns = sorted((n, policy, clip_id) for policy, clips in failures.items()
                   for n, clip_id in enumerate(clip_id for clip_id in clips if clip_id in outside))
    return list(dict.fromkeys(clip_id for _, _, clip_id in turns))


_UUID_IN_PATH = r"/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\."
_UUID_PREFIX = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _index_clip_files(directory: str, suffix: str) -> Dict[str, List[str]]:
    """{clip_id: paths} of the files under `directory` that start with a clip UUID
    and end with `suffix`, from one walk of the tree."""
    index: Dict[str, List[str]] = {}
    if not os.path.isdir(directory):
        return index
    for dirpath, _dirs, files in os.walk(directory):
        for name in files:
            m = _UUID_PREFIX.match(name)
            if m and name.endswith(suffix):
                index.setdefault(m.group(0), []).append(os.path.join(dirpath, name))
    for paths in index.values():
        paths.sort()
    return index


class EdgeCaseScorer:
    """Orchestrates clip scoring and Gold subset selection."""

    def __init__(self, spark: SparkSession, config: NvidiaPipelineConfig,
                 backend: ModelBackend):
        self.spark = spark
        self.config = config
        self.backend = backend
        self.nvidia = config.nvidia.dataset in NVIDIA
        self.signals: Dict[str, str] = {}       # the files that the scores were made from (signal_files)
        self.failures: Dict[str, Dict[str, Optional[int]]] = {}     # in which clips policies failed (_load_failures)
        self.cat = config.spark_catalog_name
        self.ns_b = config.nvidia.namespace_bronze
        self.ns_s = config.nvidia.namespace_silver
        self.ns_g = config.nvidia.namespace_gold

    def _bronze(self, t: str) -> str:
        return f"{self.cat}.{self.ns_b}.{t}"

    def _silver(self, t: str) -> str:
        return f"{self.cat}.{self.ns_s}.{t}"

    def _gold(self, t: str) -> str:
        return f"{self.cat}.{self.ns_g}.{t}"

    # -- views of earlier runs -------------------------------------------

    def _views_not_rebuilt(self, rebuilt) -> Tuple[Dict[str, str], List[str]]:
        """Views in the Gold namespace that this run did not rebuild.

        A Gold view is rebuilt for every object Silver has now. A view of an earlier
        run whose source has since left Silver (the first runs mirrored Bronze,
        auxiliary tables included) is not touched, and it goes on applying that
        run's threshold to the scores this run has just written.

        Returns ``(stale, other)``: ``stale`` maps each such view to the condition
        it selects clips by, ``other`` names the remaining views, which are left
        alone. A view counts as this builder's only if its text is the one the
        builder writes: the mirror of a source object of the same name, selected
        through clip_scores. A view somebody else defined over the scores, under a
        name of its own, is not touched.
        """
        stale: Dict[str, str] = {}
        other: List[str] = []
        try:
            rows = self.spark.sql(f"SHOW VIEWS IN {self.cat}.{self.ns_g}").collect()
        except AnalysisException as e:
            log.info("SHOW VIEWS IN %s.%s not available: %s", self.cat, self.ns_g, e)
            return stale, other
        for row in rows:
            name = row[1]
            if (len(row) > 2 and row[2]) or name in rebuilt:
                continue        # a temporary view of this session, or rebuilt just now
            try:
                text = self.spark.sql(f"SHOW CREATE TABLE {self._gold(name)}").collect()[0][0]
            except Exception as e:
                print(f"  [WARN] {self._gold(name)} was not rebuilt by this run and its "
                      f"definition cannot be read ({type(e).__name__}): check it by hand")
                other.append(name)
                continue
            mirror = _GOLD_MIRROR.search(text or "")
            if (mirror and _last_name(mirror.group(1)) == name
                    and _last_name(mirror.group(2)) == "clip_scores"):
                stale[name] = " ".join(mirror.group(3).split())
            else:
                other.append(name)
        return stale, sorted(other)

    # -- sources ---------------------------------------------------------

    def _layer_table(self, name: str, required: bool = True) -> Optional[DataFrame]:
        """Silver `name`: the quality-filtered object Gold is selected from.

        Bronze is read instead only when the Silver object does not exist AND
        NVIDIA_GOLD_ALLOW_BRONZE is set. Any other failure (a catalog timeout,
        a permission error, a Silver view that misses a table it reads) is raised:
        falling back to Bronze on it would score clips that Silver had excluded. So is
        a Silver view that shows values under the wrong names.
        """
        try:
            return self.spark.table(CatalogViews(self.spark).rightly_named(self._silver(name)))
        except AnalysisException as e:
            if not is_absent(e, self._silver(name)):
                raise
            missing = e
        if self.config.nvidia.gold_allow_bronze:
            try:
                table = self.spark.table(self._bronze(name))
            except AnalysisException as e:
                if not is_absent(e, self._bronze(name)):
                    raise
                table = None
            if table is not None:
                print(f"  [WARN] {self._silver(name)} not found; reading UNFILTERED "
                      f"{self._bronze(name)} (NVIDIA_GOLD_ALLOW_BRONZE is set)")
                return table
        if not required:
            return None
        raise RuntimeError(
            f"{self._silver(name)} not found. Gold is selected from Silver: run the "
            f"Silver stage first (python -m nvidia_ingestion.pipeline --silver{self.config.nvidia.options}), or "
            f"set NVIDIA_GOLD_ALLOW_BRONZE=1 to score unfiltered Bronze."
        ) from missing

    def _clips(self) -> DataFrame:
        """A row per clip of Silver: clip_id, and what tells how dark it was (country,
        month, hour_of_day). NVIDIA's have a chunk and a flag for each radar as well."""
        clips = self._layer_table("Clip")
        chunk = F.regexp_extract("session_id", r"session_chunk_(\d+)", 1).cast("int").alias("chunk")
        if "hour_of_day" in clips.columns:
            month = F.substring("date", 6, 2).cast("int").alias("month")    # of YYYY-MM-DD, or XXXX-MM-01
            clips = clips.select("clip_id", chunk, "country", month, "hour_of_day")
        else:
            # `Clip` was built before it had these columns, which only NVIDIA's can have been
            when = self.spark.table(self._bronze("aux_data_collection"))
            clips = clips.select("clip_id", chunk).join(when.select("clip_id", *(
                c for c in ("country", "month", "hour_of_day") if c in when.columns)), "clip_id", "left")
        if not self.nvidia:
            return clips
        radars = self.spark.table(self._bronze("aux_sensor_presence"))
        return clips.join(radars.select("clip_id", *(
            c for c in radars.columns if c.startswith("radar_") and c != "radar_config")), "clip_id", "left")

    def _darkness(self, clip: dict, sky: Optional[float]) -> Tuple[float, dict]:
        """How dark a row of _clips() is (daylight.clip_darkness)."""
        return clip_darkness(clip.get("hour_of_day"), clip.get("month"), clip.get("country") or "Unknown", sky,
                             placeholder=self.nvidia)

    def _season(self, clip: dict, chunk_seasons: Dict[int, str]) -> str:
        """The season of a row of _clips(). A month has the season of the northern half of
        the world, where NVIDIA's clips and all countries with a reference point are."""
        northern = self.nvidia or clip.get("country") in REFERENCE_POINTS
        return (chunk_seasons.get(clip.get("chunk"))
                or (season_of(clip.get("month")) if northern else None) or "unknown")

    def _ego_table(self) -> DataFrame:
        """aux_egomotion with a clip_id column. The zero-copy source has none (the
        clip is encoded in the file name), so it is derived from the file path."""
        ego_tbl = self.spark.table(self._bronze("aux_egomotion"))
        if "clip_id" not in ego_tbl.columns:
            ego_tbl = ego_tbl.withColumn(
                "clip_id", F.regexp_extract(F.input_file_name(), _UUID_IN_PATH, 1)
            ).filter(F.col("clip_id") != "")
        return ego_tbl

    def _bulk_ego_scores(self) -> Dict[str, float]:
        """Per-clip ego-dynamics score from one aggregation over aux_egomotion
        (a single pass over ~101M rows instead of per-clip reads). Diagnostic
        only: it does not drive the composite, so a failure here is logged."""
        ego_scores: Dict[str, float] = {}
        if not self.nvidia:
            return ego_scores
        try:
            ego_tbl = self._ego_table()
            if {"ax", "ay", "az", "curvature", "clip_id"} <= set(ego_tbl.columns):
                print("  Computing bulk ego_dynamics aggregates...")
                t_ego = time.time()
                accel_mag = F.sqrt(
                    F.col("ax") * F.col("ax")
                    + F.col("ay") * F.col("ay")
                    + F.col("az") * F.col("az")
                )
                ego_agg = (
                    ego_tbl
                    .groupBy("clip_id")
                    .agg(
                        F.stddev(accel_mag).alias("accel_std"),
                        F.stddev(F.col("curvature")).alias("curv_std"),
                    )
                    .collect()
                )
                for r in ego_agg:
                    a = r["accel_std"] or 0.0
                    c = r["curv_std"] or 0.0
                    accel_s = min(1.0, float(a) / 3.0)
                    angular_s = min(1.0, float(c) / 0.1)
                    ego_scores[r["clip_id"]] = 0.6 * accel_s + 0.4 * angular_s
                print(f"  Ego aggregates for {len(ego_scores):,} clips "
                      f"in {time.time() - t_ego:.1f}s")
        except Exception as e:
            log.warning("Bulk ego aggregation skipped: %s", e)
        return ego_scores

    def score_all_clips(self, limit: int = 0) -> DataFrame:
        """Score all clips using the composite approach.

        For MetadataBackend: uses Spark to join metadata tables and score
        in bulk (much faster than per-clip iteration).

        For GPU backends: iterates clips and runs model inference.
        """
        ts = time.strftime("%Y-%m-%dT%H:%M:%S")

        if isinstance(self.backend, MetadataBackend):
            return self._score_metadata_bulk(limit, ts)
        else:
            return self._score_per_clip(limit, ts)

    def _check_signals(self, *signals) -> None:
        """The scores say which files they were made from, so these must not change while they are read."""
        if signal_files(self.config.nvidia.source_path, signals or SIGNALS) != self.signals:
            raise ScoreInputError("a file with signals was replaced while it was read. Score again.")

    def _score_metadata_bulk(self, limit: int, ts: str) -> DataFrame:
        """Efficient bulk scoring using Spark SQL on metadata tables."""
        print("[GOLD SCORER] Bulk metadata scoring via Spark")
        source = self.config.nvidia.source_path

        # Load chunk -> season mapping
        chunk_seasons = _load_chunk_seasons(source) if self.nvidia else {}
        self.signals = signal_files(source)

        joined = self._clips()
        if limit > 0:
            joined = joined.limit(limit)

        # Collect and score (metadata scoring is fast, ~1ms per clip)
        rows = joined.collect()
        total = len(rows)
        print(f"  Scoring {total:,} clips...")

        radar_cols = [c for c in joined.columns if c.startswith("radar_")]
        ego_scores = self._bulk_ego_scores()

        # Load externally-computed perception scores if the YOLO-based camera
        # scorer has already run. Each shard writes a parquet with per-clip
        # `perception_score` under <source>/.perception/. A signal whose files
        # are absent is skipped; one whose files cannot be read stops the run.
        perception_scores = _load_perception_scores(self.spark, source)
        if perception_scores:
            print(f"  Loaded perception scores for {len(perception_scores):,} clips")
        else:
            print("  No perception scores found; scoring will skip that dimension")

        planning_scores = _load_planning_scores(self.spark, source)
        if planning_scores:
            print(f"  Loaded planning scores for {len(planning_scores):,} clips")
        else:
            print("  No planning scores found; scoring will skip that dimension")

        conflict_scores = _load_conflict_scores(self.spark, source)
        if conflict_scores:
            print(f"  Loaded conflict scores for {len(conflict_scores):,} clips")
        else:
            print("  No conflict scores found; scoring will skip that dimension")
        peaks = _load_peaks(self.spark, source)
        self.failures = _load_failures(self.spark, source)

        low_conf_scores = _load_low_conf_scores(self.spark, source)
        if low_conf_scores:
            print(f"  Loaded LIDAR-fused low-conf scores for "
                  f"{len(low_conf_scores):,} clips")
        camera_low_conf_scores = _load_camera_low_conf_scores(self.spark, source)
        if camera_low_conf_scores:
            print(f"  Loaded CAMERA-only low-conf scores for "
                  f"{len(camera_low_conf_scores):,} clips")

        sky_values = _load_sky_values(self.spark, source)
        if sky_values:
            print(f"  Loaded measured sky brightness for {len(sky_values):,} clips")
        else:
            print("  No sky brightness measurements found; darkness is estimated from "
                  "the sun's position (run nvidia_ingestion.sky_brightness_runner "
                  "to measure it from the footage)")
        self._check_signals()

        # First pass: compute per-clip axes (behavioral=conflict, perceptual=raw).
        recs = []
        t0 = time.time()
        for i, row in enumerate(rows):
            d = row.asDict()
            clip_id = d["clip_id"]
            chunk = d.get("chunk")
            hour = d.get("hour_of_day")
            month = d.get("month")
            country = d.get("country") or "Unknown"
            season = self._season(d, chunk_seasons)
            sensor_flags = {rc: bool(d.get(rc)) for rc in radar_cols}
            dark, darkness = self._darkness(d, sky_values.get(clip_id))

            _, sub = compute_scene_score(
                hour, season, country, sensor_flags,
                ego_data=None, obstacle_count=None,
                ego_score=ego_scores.get(clip_id),
                perception_score=perception_scores.get(clip_id),
                planning_score=planning_scores.get(clip_id),
                conflict_score=conflict_scores.get(clip_id),
                low_conf_score=low_conf_scores.get(clip_id),
                camera_low_conf_score=camera_low_conf_scores.get(clip_id),
                darkness=dark,
            )
            if not self.nvidia:     # not known, which is not the same as an average value
                sub["sensor_coverage"] = sub["ego_dynamics"] = None
                if season == "unknown":
                    sub["season_geography"] = None
            recs.append({
                "clip_id": clip_id, "hour": hour, "month": month, "season": season,
                "country": country, "chunk": chunk, "sub": sub,
                "darkness": darkness,
                "behavioral": sub["behavioral_axis"],
                "perceptual_lidar_raw": sub["perceptual_lidar_raw"],
                "perceptual_camera_raw": sub["perceptual_camera_raw"],
                "covered": (conflict_scores.get(clip_id) is not None
                            or perception_scores.get(clip_id) is not None),
            })
            if (i + 1) % 50000 == 0:
                el = time.time() - t0
                print(f"  [{i+1}/{total}] {el:.0f}s, {(i+1)/el:.0f} clips/s")

        # Rank-normalize the perceptual axis over the covered population so it is
        # on the same uniform [0,1] scale as conflict (already rank-normalized by
        # the conflict runner). Otherwise darkness=1.0 for night saturates the
        # noisy-OR into a veto and crowds out validated daytime behavioral cases.
        # Rank-normalize BOTH perceptual axes (lidar-fused + camera-only) over the
        # covered population, independently, so each is on the same [0,1] scale as
        # the (already rank-normed) conflict axis. Clips with the same raw value
        # share one rank: Gold membership must not depend on row order.
        cov = [r for r in recs if r["covered"]]
        for axis in ("perceptual_lidar", "perceptual_camera"):
            ranks = rank_normalize([r[axis + "_raw"] for r in cov])
            for r, rank in zip(cov, ranks):
                r[axis] = rank
        for r in recs:                                   # non-covered (excluded from Gold)
            r.setdefault("perceptual_lidar", r["perceptual_lidar_raw"])
            r.setdefault("perceptual_camera", r["perceptual_camera_raw"])
        by_source: Dict[str, int] = {}
        for r in cov:
            by_source[r["darkness"]["source"]] = by_source.get(r["darkness"]["source"], 0) + 1
        print("  Darkness source for the sensor-covered clips: "
              + (", ".join(f"{k}={v:,}" for k, v in sorted(by_source.items())) or "none"))
        unlisted = {r["country"] for r in cov if r["darkness"]["source"] == "sun"} - set(REFERENCE_POINTS)
        if unlisted:
            print(f"  [WARN] no reference point for {', '.join(sorted(unlisted))}: there the sun was taken to stand "
                  "as at 45 degrees north. Add one to daylight.REFERENCE_POINTS, or measure the sky on the "
                  "footage (nvidia_ingestion.sky_brightness_runner)")

        # Second pass: emit BOTH difficulties = noisy-OR union (behavioral ∪ perceptual).
        scores = []
        for r in recs:
            diff_lidar = 1.0 - (1.0 - r["behavioral"]) * (1.0 - r["perceptual_lidar"])
            diff_camera = 1.0 - (1.0 - r["behavioral"]) * (1.0 - r["perceptual_camera"])
            r["sub"]["perceptual_lidar_axis"] = round(r["perceptual_lidar"], 4)
            r["sub"]["perceptual_camera_axis"] = round(r["perceptual_camera"], 4)
            dark = r["darkness"]
            detail = json.dumps({
                "method": "noisy-or-union(behavioral=conflict, perceptual=darkness/low_conf); dual lidar+camera",
                "sub_scores": {k: (round(v, 4) if v is not None else None)
                               for k, v in r["sub"].items()},
                "hour": r["hour"], "month": r["month"], "season": r["season"],
                "country": r["country"], "chunk": r["chunk"],
                "darkness_source": dark["source"],
                "sun_elevation": (round(dark["sun_elevation"], 2)
                                  if dark["sun_elevation"] is not None else None),
                "sky_value": dark["sky_value"],
            })
            scores.append(Row(
                clip_id=r["clip_id"],
                difficulty_score=float(diff_camera),   # primary = camera (this consumer)
                difficulty_camera=float(diff_camera),
                difficulty_lidar=float(diff_lidar),
                scene_score=float(diff_camera),
                perception_score=perception_scores.get(r["clip_id"]),
                backend="metadata",
                detail=detail,
                scored_at=ts,
                sensor_covered=r["covered"],
                behavioral_axis=float(r["behavioral"]),
                perceptual_camera_axis=float(r["perceptual_camera"]),
                perceptual_lidar_axis=float(r["perceptual_lidar"]),
                peak_us=peaks.get(r["clip_id"]),
            ))

        elapsed = time.time() - t0
        print(f"  Scored {total:,} clips in {elapsed:.1f}s "
              f"({total/max(elapsed, 1e-9):.0f} clips/s)")

        return self.spark.createDataFrame(scores, SCORE_SCHEMA)

    def _score_per_clip(self, limit: int, ts: str) -> DataFrame:
        """Per-clip scoring for GPU backends.

        Only clips with Camera or Lidar rows are scored: a per-clip backend
        reads sensor files, and catalog-only clips (in the index, not on disk)
        have none. Everything scored here is therefore `sensor_covered`.
        """
        if not self.nvidia:
            raise RuntimeError(f"the backend {self.backend.name()} reads the folders of NVIDIA's dataset. "
                               f"Score {self.config.nvidia.dataset} with --backend metadata.")
        print(f"[GOLD SCORER] Per-clip scoring with {self.backend.name()}")

        # Load chunk -> season mapping for scene score
        source = self.config.nvidia.source_path
        chunk_seasons = _load_chunk_seasons(source)

        sensor_ids = None
        for name in ("Camera", "Lidar"):
            table = self._layer_table(name, required=False)
            if table is not None:
                ids = table.select("clip_id")
                sensor_ids = ids if sensor_ids is None else sensor_ids.union(ids)
        if sensor_ids is None:
            raise RuntimeError(
                f"neither {self._silver('Camera')} nor {self._silver('Lidar')} exists; "
                f"a per-clip backend needs clips with sensor data on disk")
        clips_df = self._clips().join(sensor_ids.distinct(), "clip_id", "left_semi")
        if limit > 0:
            clips_df = clips_df.limit(limit)
        clip_rows = clips_df.collect()
        print(f"  Scoring {len(clip_rows):,} clips with sensor data")

        radar_cols = [c for c in clips_df.columns if c.startswith("radar_")]

        # One pass each instead of a table scan or a recursive glob per clip.
        ego_scores = self._bulk_ego_scores()
        self.signals = signal_files(source, (".sky", FAILURES))
        sky_values = _load_sky_values(self.spark, source)
        self.failures = _load_failures(self.spark, source)
        self._check_signals(".sky", FAILURES)
        lidar_files = _index_clip_files(
            os.path.join(source, "lidar", "lidar_top_360fov"), "parquet")
        ego_files = _index_clip_files(
            os.path.join(source, "labels", "egomotion"), "parquet")
        camera_files: Dict[str, Dict[str, List[str]]] = {}
        cam_base = os.path.join(source, "camera")
        if os.path.isdir(cam_base):
            for cam_sensor in sorted(os.listdir(cam_base)):
                camera_files[cam_sensor] = _index_clip_files(
                    os.path.join(cam_base, cam_sensor), ".mp4")

        scores = []
        t0 = time.time()
        for i, row in enumerate(clip_rows):
            d = row.asDict()
            clip_id = d["clip_id"]
            hour = d.get("hour_of_day")
            country = d.get("country") or "Unknown"
            season = self._season(d, chunk_seasons)
            sensor_flags = {rc: bool(d.get(rc)) for rc in radar_cols}
            lidar_paths = lidar_files.get(clip_id, [])

            # Ego trajectory from the clip's own egomotion file
            ego_traj = []
            for path in ego_files.get(clip_id, []):
                try:
                    ego_rows = (
                        self.spark.read.parquet(f"file://{path}")
                        .select("timestamp", "x", "y", "z", "qw", "qx", "qy", "qz")
                        .collect()
                    )
                    ego_traj.extend(r.asDict() for r in ego_rows)
                except Exception as e:
                    log.warning("Ego trajectory unreadable for %s: %s", clip_id, e)

            # Scene complexity score
            scene_score, scene_sub = compute_scene_score(
                hour, season, country, sensor_flags, ego_traj,
                ego_score=ego_scores.get(clip_id),
                darkness=self._darkness(d, sky_values.get(clip_id))[0])

            # Perception score from model
            try:
                camera_paths = {
                    cam_sensor: index[clip_id]
                    for cam_sensor, index in camera_files.items() if clip_id in index
                }
                percep_score, percep_detail = self.backend.score_clip(
                    clip_id, lidar_paths, ego_traj, camera_paths)
            except Exception as e:
                log.warning("Perception scoring failed for %s: %s", clip_id, e)
                percep_score = 0.5

            # Combine: scene + perception
            scene_w = 0.4
            percep_w = 0.6
            final = scene_w * scene_score + percep_w * percep_score

            detail = json.dumps({
                "method": f"composite-{self.backend.name()}",
                "scene_sub_scores": {k: (round(v, 4) if v is not None else None)
                                     for k, v in scene_sub.items()},
                "scene_score": round(scene_score, 4),
                "perception_score": round(percep_score, 4),
                "weights": {"scene": scene_w, "perception": percep_w},
            })

            scores.append(Row(
                clip_id=clip_id,
                difficulty_score=float(final),
                difficulty_camera=None,
                difficulty_lidar=None,
                scene_score=float(scene_score),
                perception_score=float(percep_score),
                backend=self.backend.name(),
                detail=detail,
                scored_at=ts,
                sensor_covered=True,   # the loop only covers clips with sensor rows
                behavioral_axis=None, perceptual_camera_axis=None, perceptual_lidar_axis=None, peak_us=None,
            ))

            if (i + 1) % 100 == 0 or (i + 1) == len(clip_rows):
                elapsed = time.time() - t0
                rate = (i + 1) / elapsed if elapsed > 0 else 0
                print(f"  [{i+1}/{len(clip_rows)}] "
                      f"{elapsed:.0f}s, {rate:.1f} clips/s")

        return self.spark.createDataFrame(scores, SCORE_SCHEMA)

    def _why_nothing_is_covered(self, total: int) -> str:
        """The reason for a scoring run without a single sensor-covered clip."""
        if not isinstance(self.backend, MetadataBackend):
            return "no clip with Camera or Lidar rows was scored."
        folders = [os.path.join(self.config.nvidia.source_path, d) for d in (".conflict", ".perception")]
        return (
            f"none of the {total:,} scored clips has a traffic conflict or a perception score. Searched "
            + " and ".join(f"{d} ({len(_shard_paths(d))} parquet files)" for d in folders)
            + f". planning/conflict_runner.py{self.config.nvidia.options} writes the first; the second holds copies "
              "of the shards that bevfusion/run_cascade.sh writes to .perception_bevfusion. If the files are "
              "there, they are about other clips, or a limit left out the clips they are about."
        )

    def _with_failures(self, scores_df: DataFrame, hardest, failures_pct: float) -> Tuple[DataFrame, int]:
        """(the scores with the columns of FAILURE_SCHEMA, how many clips a failure alone brings into Gold). `hardest` is the condition
        by which a covered clip is in Gold for its difficulty."""
        in_gold = {r.clip_id: bool(r.hardest) for r in
                   scores_df.where("sensor_covered").select("clip_id", hardest.alias("hardest")).collect()} if self.failures else {}
        places = places_for_failures(sum(in_gold.values()), failures_pct)
        waiting = failures_in_turn(self.failures, {clip_id for clip_id, there in in_gold.items() if not there})
        chosen = set(waiting[:places])
        failed_by: Dict[str, Dict[str, Optional[int]]] = {}
        for policy, clips in self.failures.items():
            for clip_id, failed_us in clips.items():
                failed_by.setdefault(clip_id, {})[policy] = failed_us
        if failed_by:
            elsewhere = sum(clip_id not in in_gold for clip_id in failed_by)
            print(f"  Clips in which policies failed: {len(failed_by):,} ("
                  + ", ".join(f"{policy} {len(clips):,}" for policy, clips in self.failures.items()) + "). "
                  f"Already in Gold: {sum(in_gold.get(clip_id, False) for clip_id in failed_by):,}. "
                  f"Given one of the {places:,} places for failures (at most {failures_pct:g}% of Gold): {len(chosen):,}. "
                  f"Left without one: {len(waiting) - len(chosen):,}"
                  + (f". Not among the covered clips: {elsewhere:,}" if elsewhere else ""))
        marks = self.spark.createDataFrame([(clip_id, by, clip_id in chosen) for clip_id, by in failed_by.items()], FAILURE_SCHEMA)
        return (scores_df.join(marks, "clip_id", "left")
                .withColumn("gold_for_failure", F.coalesce("gold_for_failure", F.lit(False)))), len(chosen)

    def build_gold_subset(self, scores_df: DataFrame, top_pct: float = 10.0,
                          gold_axis: str = "camera", failures_pct: float = FAILURES_PCT) -> Dict[str, int]:
        """Select the hardest clips as the Gold subset, and with them clips in which driving policies failed.

        clip_scores stores BOTH `difficulty_camera` (camera-only, this consumer)
        and `difficulty_lidar` (lidar-fused, general purpose). `gold_axis` picks
        which one materializes the Gold VIEWS (default "camera"); the other tier
        is reported + remains derivable from clip_scores by thresholding its column.

        One view is built for every object Silver has. A score-selected mirror that an
        earlier run of this builder left in Gold and that has no Silver source now is
        dropped, since it would keep that run's threshold; other views in Gold are
        not touched.

        Without a sensor-covered clip, or without anything to build a view from, this
        raises before it writes, and Gold stays as the last run left it.

        Args:
            scores_df: DataFrame with difficulty scores
            top_pct: percentage of hardest clips to include (default 10%)
            gold_axis: "camera" or "lidar" — which difficulty drives the Gold views
            failures_pct: the largest share of Gold, in percent, for clips that are not among the
                hardest and in which a policy failed. They come on top, so the others stay the same

        Returns:
            Dict of Gold table name -> row count
        """
        axes = {"camera": "difficulty_camera", "lidar": "difficulty_lidar"}
        if not isinstance(self.backend, MetadataBackend):
            # Per-clip backends emit one model score, without separate modality scores.
            gold_axis = self.backend.name()
            axes = {gold_axis: "difficulty_score"}
        diff_col = axes[gold_axis]
        print(f"[GOLD] Building Gold subset (top {top_pct}%, axis={gold_axis} -> {diff_col})")

        # Determine threshold — over the SENSOR-COVERED clips only (the on-disk
        # 10TB sample). Catalog-only clips lack a validated signal and are
        # excluded from the difficulty tier (battery, 2026-06-23).
        total_scored = scores_df.count()
        covered = scores_df.filter(F.col("sensor_covered"))
        n_covered = covered.count()
        print(f"  Sensor-covered (on-disk) clips: {n_covered:,} of {total_scored:,}")
        if not n_covered:
            raise RuntimeError(
                f"Gold would be empty, so nothing was written: {self._why_nothing_is_covered(total_scored)}")

        # Report BOTH tiers (camera + lidar) so each Gold subset is quantified.
        q = 1.0 - top_pct / 100.0
        for ax, col in axes.items():
            tr = covered.filter(F.col(col) >= 0).selectExpr(
                f"percentile_approx({col}, {q}) as t").collect()
            if tr and tr[0].t is not None:
                ng = covered.filter(F.col(col) >= tr[0].t).filter(F.col(col) >= 0).count()
                tag = "  <- materialized" if ax == gold_axis else ""
                print(f"  [{ax:6s}] threshold={tr[0].t:.4f}  Gold={ng:,}{tag}")

        threshold_row = (
            covered
            .filter(F.col(diff_col) >= 0)
            .selectExpr(f"percentile_approx({diff_col}, {q}) as threshold")
            .collect()
        )
        # No eligible rows: None, which the views write as NULL, an empty Gold selection.
        threshold = threshold_row[0].threshold

        # Gold clip_ids (sensor-covered + above threshold on the chosen axis)
        hardest = (F.col(diff_col) >= threshold) & (F.col(diff_col) >= 0)
        scores_df, n_failures = self._with_failures(scores_df, hardest, failures_pct)
        n_gold = covered.filter(hardest).count() + n_failures
        print(f"  Gold clips ({gold_axis}): {n_gold:,} (of {n_covered:,} sensor-covered)"
              + (f", {n_failures:,} of them only because a policy failed there" if n_failures else ""))

        # Create Gold views for each Silver table+view.
        # Silver sensor objects are Iceberg VIEWs, so SHOW TABLES misses them;
        # union SHOW TABLES with SHOW VIEWS. Only "this namespace does not exist"
        # and "this catalog has no views" count as an empty answer: any other
        # error is raised, so a catalog hiccup cannot redirect Gold to Bronze.
        def _list_all(ns: str) -> List[str]:
            names: set[str] = set()
            try:
                names.update(
                    r[1] for r in
                    self.spark.sql(f"SHOW TABLES IN {self.cat}.{ns}").collect()
                )
            except AnalysisException as e:
                if not is_absent(e, f"{self.cat}.{ns}"):
                    raise
                return []
            try:
                # (namespace, viewName, isTemporary): SHOW VIEWS also returns the
                # session's temporary views, which are not objects of this namespace
                names.update(
                    r[1] for r in
                    self.spark.sql(f"SHOW VIEWS IN {self.cat}.{ns}").collect()
                    if not (len(r) > 2 and r[2])
                )
            except AnalysisException as e:
                log.info("SHOW VIEWS IN %s.%s not available: %s", self.cat, ns, e)
            # Report tables and Silver helper views (e.g. `_failed_clips`) are internal:
            # they get no Gold mirror, and a layer that holds nothing else is empty.
            return sorted(n for n in names
                          if n not in ("quality_report", "clip_scores") and not n.startswith("_"))

        results = {}
        source_tables = _list_all(self.ns_s)
        source_ns = self.ns_s
        if not source_tables:
            if not self.config.nvidia.gold_allow_bronze:
                raise RuntimeError(
                    f"no tables or views of clips in {self.cat}.{self.ns_s}. Gold views are "
                    f"built over Silver: run the Silver stage first, or set "
                    f"NVIDIA_GOLD_ALLOW_BRONZE=1 to build them over unfiltered Bronze.")
            print(f"  [WARN] {self.cat}.{self.ns_s} is empty; building Gold views over "
                  f"UNFILTERED {self.cat}.{self.ns_b} (NVIDIA_GOLD_ALLOW_BRONZE is set)")
            source_tables = _list_all(self.ns_b)
            source_ns = self.ns_b
            if not source_tables:
                raise RuntimeError(f"nothing to build Gold views from: {self.cat}.{self.ns_s} "
                                   f"and {self.cat}.{self.ns_b} are both empty")

        # Write scores table (both difficulty columns persisted), and with it what
        # release_gold.py has to know about this selection
        scores_table = self._gold("clip_scores")
        about = {"dataset": self.config.nvidia.dataset, "backend": self.backend.name(), "axis": gold_axis,
                 "column": diff_col, "top_pct": float(top_pct), "threshold": threshold, "scored": total_scored,
                 "covered": n_covered, "gold": n_gold, "failures_pct": float(failures_pct), "failures": n_failures,
                 "signals": self.signals, "code": scoring_code()}
        scores_df.writeTo(scores_table).using("iceberg").tableProperty(
            "format-version", "2"
        ).option(f"snapshot-property.{ABOUT}", json.dumps(about)).createOrReplace()
        print(f"  Wrote {self.spark.table(scores_table).count():,} scores to {scores_table}")

        # Each view carries its query for Spark and for Trino (trino_views.py): `d` is
        # the dialect a text is written for. The threshold is written through it,
        # since the same digits are not the same DOUBLE in the two engines.
        views = ViewWriter(self.spark, self.config)
        failed: Dict[str, str] = {}
        for tbl in source_tables:
            try:
                source = views.rightly_named(f"{self.cat}.{source_ns}.{tbl}")
                cols = self.spark.table(source).columns
                if "clip_id" in cols:
                    def select(d, source=source, cols=cols):
                        return (
                            f"SELECT {', '.join('s.' + d.column(c) for c in cols)} "
                            f"FROM {d.table(source)} s "
                            f"WHERE s.clip_id IN ("
                            f"  SELECT clip_id FROM {d.table(scores_table)} "
                            f"  WHERE {diff_col} >= {d.double(threshold)} "
                            f"  AND {diff_col} >= 0 "
                            f"  AND sensor_covered"
                            f"  OR gold_for_failure"
                            f")"
                        )
                else:
                    def select(d, source=source, cols=cols):
                        return f"SELECT {', '.join(map(d.column, cols))} FROM {d.table(source)}"
                views.create_or_replace(self._gold(tbl), select)
                count = self.spark.table(self._gold(tbl)).count()
                results[tbl] = count
                print(f"  [VIEW] {self._gold(tbl)}: {count:,} rows")
            except Exception as e:
                print(f"  [ERROR] {tbl}: {e}")
                results[tbl] = -1
                failed[tbl] = f"{type(e).__name__}: {e}"

        # Views this builder made in an earlier run and has no source for now would
        # keep that run's threshold: remove them, so that every score-selected view in
        # Gold describes the selection of this run. If no view at all could be built, the
        # fault is a common one, and nothing is taken away.
        stale, other = {}, []
        if any(count >= 0 for count in results.values()):
            stale, other = self._views_not_rebuilt(results)
        refused_by_catalog = False
        for name, condition in sorted(stale.items()):
            try:
                self.spark.sql(f"DROP VIEW IF EXISTS {self._gold(name)}")
                print(f"  [DROP] {self._gold(name)}: view of an earlier run ({condition}), "
                      f"and {self.cat}.{source_ns} has no {name} to rebuild it from")
            except Exception as e:
                why = error_line(e)
                print(f"  [ERROR] {self._gold(name)}: view of an earlier run ({condition}) "
                      f"could not be dropped: {why}")
                results[name] = -1
                if _PURGE_REFUSED in why:
                    refused_by_catalog = True
                    failed[name] = "stale, and the catalog drops no view"
                else:
                    failed[name] = f"stale and could not be dropped, {why}"
        if refused_by_catalog:
            print("  [ERROR] Polaris deletes the metadata files of a view it drops, and "
                  "deletes nothing by default, so it drops no view. Start it with "
                  f"{_VIEW_DROP_SETTING}, as docker-compose.yml and the Helm chart do "
                  "(a dropped view then leaves its metadata files in the bucket), and run "
                  "Gold scoring again. DROP_WITH_PURGE_ENABLED, which its message names, "
                  "also lets it delete the files of tables.")
        if other:
            print(f"  [INFO] other views in {self.cat}.{self.ns_g}, not written by this "
                  f"builder as a score selection and left as they are: {', '.join(other)}")
        views.report()

        if failed:
            # A view that was not rebuilt still filters the NEW clip_scores with the
            # PREVIOUS run's threshold, so the Gold views no longer describe one
            # clip set. Report it as a failure instead of a successful run.
            raise GoldViewError(
                f"{len(failed)} of {len(results)} Gold views were not rebuilt and may "
                f"still carry the previous threshold: "
                + "; ".join(f"{t} ({m[:200]})" for t, m in sorted(failed.items()))
                + (f". Start Polaris with {_VIEW_DROP_SETTING}, then run Gold scoring again."
                   if refused_by_catalog else ". Run Gold scoring again."),
                results,
            )

        return results


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def run_gold_scoring(
    config: Optional[NvidiaPipelineConfig] = None,
    backend_name: str = "metadata",
    gpu_id: int = 0,
    top_pct: float = 10.0,
    limit: int = 0,
    backend_kwargs: Optional[dict] = None,
    gold_axis: str = "camera",
    failures_pct: float = FAILURES_PCT,
) -> Tuple[DataFrame, Dict[str, int]]:
    """Run edge-case scoring and build Gold subset.

    Args:
        config: pipeline config
        backend_name: "dummy", "metadata", or "bevfusion"
        gpu_id: GPU device ID (0 = RTX 6000, 1 = A10 typically)
        top_pct: percentage of hardest clips for Gold
        limit: max clips to score (0 = all)
        backend_kwargs: extra kwargs for backend constructor
        failures_pct: largest share of Gold for clips that only the failure of a policy brings in

    Returns:
        (scores_df, gold_view_counts)
    """
    places_for_failures(0, failures_pct)        # nobody should wait for the scores to learn that this is no share
    if config is None:
        config = NvidiaPipelineConfig()
    dataset = config.nvidia.dataset

    if backend_name not in BACKENDS:
        raise ValueError(
            f"Unknown backend: {backend_name}. "
            f"Available: {list(BACKENDS.keys())}")
    backend_cls = BACKENDS[backend_name]
    backend = backend_cls(**(backend_kwargs or {}))

    spark = build_spark_session(config, app_name=f"{dataset}-gold-{backend_name}")
    try:
        create_namespaces(spark, config)
        backend.setup(gpu_id=gpu_id)

        scorer = EdgeCaseScorer(spark, config, backend)
        scores_df = scorer.score_all_clips(limit=limit)
        gold_results = scorer.build_gold_subset(scores_df, top_pct=top_pct, gold_axis=gold_axis, failures_pct=failures_pct)

        # Score distribution summary (over the sensor-covered difficulty tier)
        stats = (
            scores_df
            .filter(F.col("difficulty_score") >= 0)
            .filter(F.col("sensor_covered"))
            .agg(
                F.min("difficulty_score").alias("min"),
                F.max("difficulty_score").alias("max"),
                F.avg("difficulty_score").alias("mean"),
                F.stddev("difficulty_score").alias("std"),
            )
            .collect()[0]
        )

        print(f"\n{'='*60}")
        print(f"GOLD SCORING COMPLETE")
        print(f"{'='*60}")
        print(f"  Dataset:       {dataset}")
        print(f"  Backend:       {backend_name}")
        print(f"  Clips scored:  {scores_df.count():,}")
        if stats["mean"] is not None:
            deviation = "n/a" if stats["std"] is None else f"{stats['std']:.4f}"
            print(f"  Score range:   [{stats['min']:.4f}, {stats['max']:.4f}]")
            print(f"  Score mean:    {stats['mean']:.4f} (std: {deviation})")
        print(f"  Top {top_pct}%:     {sum(1 for v in gold_results.values() if v >= 0)} Gold views")
        print("  The next run replaces this Gold. To keep it under a name that results can cite: "
              f"python -m nvidia_ingestion.release_gold make NAME{config.nvidia.dataset_option}")

        return scores_df, gold_results

    finally:
        backend.teardown()
        spark.stop()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Gold edge-case scoring pipeline")
    parser.add_argument("--backend", default="metadata",
                        choices=list(BACKENDS.keys()),
                        help="Scoring backend (default: metadata)")
    parser.add_argument("--gpu", type=int, default=0,
                        help="GPU device ID (default: 0)")
    parser.add_argument("--top-pct", type=float, default=10.0,
                        help="Percentage of hardest clips for Gold (default: 10)")
    parser.add_argument("--failures-pct", type=float, default=FAILURES_PCT,
                        help="Largest share of Gold, in percent, for clips that only the failure of a driving policy brings in "
                             "(default: %(default)g; 0 for none)")
    parser.add_argument("--limit", type=int, default=0,
                        help="Max clips to score (0 = all)")
    parser.add_argument("--bevfusion-config", default=None)
    parser.add_argument("--bevfusion-checkpoint", default=None)
    add_dataset_options(parser)
    args = parser.parse_args()

    backend_kwargs = {}
    if args.backend == "bevfusion":
        backend_kwargs = {
            "config_path": args.bevfusion_config,
            "checkpoint_path": args.bevfusion_checkpoint,
        }

    scores_df, gold_results = run_gold_scoring(
        config=dataset_config(args.dataset, args.root),
        backend_name=args.backend,
        gpu_id=args.gpu,
        top_pct=args.top_pct,
        failures_pct=args.failures_pct,
        limit=args.limit,
        backend_kwargs=backend_kwargs,
    )

    for tbl, count in sorted(gold_results.items()):
        status = "+" if count >= 0 else "-"
        print(f"  {status} {tbl}: {count:,}")
