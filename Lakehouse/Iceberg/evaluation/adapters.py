#!/usr/bin/env python3
"""Dataset adapters. One per dataset; the rest of the pipeline is agnostic.

Implemented:
  NvidiaAdapter — NVIDIA PhysicalAI Autonomous Vehicles (the populated dataset).
  SyntheticAdapter — drives that are computed, for tests and CI (synthetic.py).

To add a dataset, implement `scenario.DatasetAdapter`, register it in ADAPTERS and
write its sheet (registry/datasets/). You need exactly two things from the source:
per-timestamp ego poses and agent boxes. Everything else is optional, and decides
which policies can run on it (registry.py).
"""
from __future__ import annotations

from bisect import bisect_right
import glob
import json
import math
import os
import sys
import zipfile
from typing import Dict, FrozenSet, List, Optional, Sequence

import pyarrow as pa
import pyarrow.parquet as pq

from cameras import ftheta
from scenario import AgentBox, Camera, ClipInfo, EgoState, Scenario, nearest
from synthetic import SyntheticAdapter

_C = "/mnt/netai-e2e/nvidia-physicalai-av-subset"
_LOCAL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                      "netai-e2e", "nvidia-physicalai-av-subset")
NVIDIA_ROOT = os.environ.get("AV_ROOT", _C if os.path.isdir(_C) else _LOCAL)


# For a clip without a row in calibration/vehicle_dimensions: length and width of the
# dataset's usual car, and how far the middle of its box lies ahead of the rear axle. The
# last one is an estimate, half the wheelbase of a car of that size.
DEFAULT_VEHICLE = (4.87, 2.12, 1.4)


def _yaw_from_quat(qx: float, qy: float, qz: float, qw: float) -> float:
    """Yaw about +z from a unit quaternion."""
    return math.atan2(2.0 * (qw * qz + qx * qy),
                      1.0 - 2.0 * (qy * qy + qz * qz))


class LabelsMissing(LookupError):
    """A clip has no usable labels of the other road users. An empty road is not that."""


def _in_archive(archive: zipfile.ZipFile, member: str) -> pq.ParquetFile:
    """A Parquet file in a ZIP archive. From a BytesIO, Arrow sometimes aborts the process when it ends
    (nvidia_ingestion/parquet_in_zip.py)."""
    own = pa.BufferOutputStream()
    own.write(archive.read(member))
    return pq.ParquetFile(pa.BufferReader(own.getvalue()))


class NvidiaAdapter:
    """NVIDIA PhysicalAI AV.

    Source layout:
      labels/egomotion/<chunk>/<clip>.egomotion.parquet
        timestamp(us), x,y,z, qx,qy,qz,qw, vx,vy,vz, ax,ay,az — the pose of the rear axle in
        a world/odometry frame. Velocity and acceleration are in that same world frame, not
        in the vehicle's (d(x,y)/dt equals vx,vy whichever way the car is heading).
      labels/obstacle.offline/obstacle.offline.chunk_XXXX.zip -> <clip>.obstacle.offline.parquet
        center_*, size_*, orientation_*, label_class, and crucially
        reference_frame='rig' + reference_frame_timestamp_us.

    The rig->world lift is the part that is easy to get wrong: each agent box is
    expressed in the ego rig frame *at its own reference timestamp*, so it must be
    rotated and translated by the ego pose at THAT timestamp, not at t0.
    """

    name = "nvidia_physicalai_av"

    def __init__(self, root: str = NVIDIA_ROOT):
        self.root = root
        self._chunk_of: Dict[str, str] = {}
        self._dims: Dict[str, dict] = {}
        self._lenses: Dict[str, dict] = {}
        self._blocked = self._read_blocked()

    def blocked(self) -> FrozenSet[str]:
        """Clips that must not be read although their files are on disk: removed by the
        publisher, or left behind without an index entry (nvidia_ingestion/withdrawn.py)."""
        return self._blocked

    def _read_blocked(self) -> FrozenSet[str]:
        """Read when the adapter is made, so that a run that cannot tell which clips are
        withdrawn stops there. Without the list it would score them, and `--limit 60` would
        name other clips than it does on a machine that has the list."""
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if repo not in sys.path:
            sys.path.append(repo)
        try:
            from nvidia_ingestion.withdrawn import withdrawn_clip_ids
        except ImportError as error:
            raise RuntimeError(
                f"the list of withdrawn clips is missing: {repo}/nvidia_ingestion/withdrawn.py "
                f"and withdrawn_clips.csv next to it ({error}). Mount or copy Lakehouse/Iceberg "
                "as a whole, or at least those two files beside evaluation/") from error
        return frozenset(withdrawn_clip_ids(self.root))

    # ── discovery ────────────────────────────────────────────────────────────
    def clip_info(self, clip_id: str) -> ClipInfo:
        """Nothing: the dataset does not say which clips were cut from one drive."""
        return ClipInfo()

    _CLIP_CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".clip_list.json")

    def list_clips(self) -> Sequence[str]:
        """All clip ids, cached to disk per dataset root.

        The underlying glob walks ~33k files over NFS; through a Docker bind-mount
        that took minutes and looked like a hang. Cache it — delete
        `.clip_list.json` after the dataset changes.

        The cache holds what is on disk. Clips that are not part of the published
        dataset any more (`blocked`) are left out of what is returned.
        """
        root = os.path.realpath(self.root)
        try:
            with open(self._CLIP_CACHE) as fh:
                cached = json.load(fh)
        except (OSError, ValueError):
            cached = None
        if not isinstance(cached, dict):
            cached = {}         # none yet, or a bare list that does not say which root it is of
        ids = cached.get(root)
        if not ids:             # an empty list may be from a time when nothing was mounted
            print(f"[adapter] listing the clips under {self.root}; over NFS this can take "
                  "minutes, the next run reads the list from a file", file=sys.stderr, flush=True)
            ids = sorted(os.path.basename(p).split(".")[0]
                         for p in glob.glob(f"{self.root}/labels/egomotion/*/*.egomotion.parquet"))
            cached[root] = ids
            part = f"{self._CLIP_CACHE}.{os.getpid()}.tmp"
            try:
                with open(part, "w") as fh:
                    json.dump(cached, fh)
                os.replace(part, self._CLIP_CACHE)
            except OSError:     # a read-only or full disk only costs the cache
                if os.path.exists(part):
                    os.remove(part)
        return [c for c in ids if c not in self._blocked]

    def _chunk(self, clip_id: str) -> Optional[str]:
        """Chunk id for a clip, taken from its egomotion path."""
        if clip_id not in self._chunk_of:
            m = glob.glob(f"{self.root}/labels/egomotion/*/{clip_id}.egomotion.parquet")
            if not m:
                return None
            self._chunk_of[clip_id] = os.path.basename(os.path.dirname(m[0])).split("chunk_")[-1]
        return self._chunk_of.get(clip_id)

    # ── ego ──────────────────────────────────────────────────────────────────
    def _ego(self, clip_id: str) -> List[EgoState]:
        m = glob.glob(f"{self.root}/labels/egomotion/*/{clip_id}.egomotion.parquet")
        if not m:
            return []
        d = pq.read_table(m[0], columns=["timestamp", "x", "y", "z", "qx", "qy", "qz",
                                         "qw", "vx", "vy", "ax", "ay"]).to_pydict()
        out = []
        for i in range(len(d["timestamp"])):
            yaw = _yaw_from_quat(d["qx"][i], d["qy"][i], d["qz"][i], d["qw"][i])
            # Both are recorded in the world frame. EgoState keeps the velocity there and
            # wants the acceleration as the vehicle feels it: x forward, y left.
            c, s = math.cos(yaw), math.sin(yaw)
            ax, ay = d["ax"][i], d["ay"][i]
            out.append(EgoState(int(d["timestamp"][i]), float(d["x"][i]), float(d["y"][i]),
                                yaw, float(d["vx"][i]), float(d["vy"][i]),
                                float(d["z"][i]), float(d["qx"][i]), float(d["qy"][i]),
                                float(d["qz"][i]), float(d["qw"][i]),
                                c * ax + s * ay, -s * ax + c * ay))
        out.sort(key=lambda e: e.t_us)
        return out

    def _footprint(self, clip_id: str) -> tuple:
        """(length, width, how far the middle is ahead of the rear axle) of the clip's vehicle."""
        ch = self._chunk(clip_id)
        if ch is None:
            return DEFAULT_VEHICLE
        if ch not in self._dims:
            p = f"{self.root}/calibration/vehicle_dimensions/vehicle_dimensions.chunk_{ch}.parquet"
            table = {}
            if os.path.exists(p):
                columns = ("length", "width", "rear_axle_to_bbox_center")
                there = set(pq.read_schema(p).names)
                d = pq.read_table(p, columns=["clip_id", *(c for c in columns if c in there)]
                                  ).to_pydict()
                for i, clip in enumerate(d["clip_id"]):
                    row = (d[c][i] if c in d else None for c in columns)
                    table[clip] = tuple(usual if v is None else float(v)
                                        for v, usual in zip(row, DEFAULT_VEHICLE))
            self._dims[ch] = table
        return self._dims[ch].get(clip_id, DEFAULT_VEHICLE)

    # ── agents ───────────────────────────────────────────────────────────────
    def _labels(self, clip_id: str) -> dict:
        """The columns of the clip's label file. Raises LabelsMissing when there is none, or
        none that can be read: a clip without labels must not pass for one without traffic."""
        name = f"{clip_id}.obstacle.offline.parquet"
        archive = f"{self.root}/labels/obstacle.offline/obstacle.offline.chunk_{self._chunk(clip_id)}.zip"
        if not os.path.exists(archive):
            raise LabelsMissing(f"there is no {archive}")
        try:
            with zipfile.ZipFile(archive) as zf:
                if name in zf.namelist():
                    return _in_archive(zf, name).read().to_pydict()
        except Exception as error:
            raise LabelsMissing(f"{name} in {archive} cannot be read: "
                                f"{type(error).__name__}: {error}") from error
        raise LabelsMissing(f"{archive} has no {name}")

    def _agents(self, clip_id: str, ego: List[EgoState]) -> Dict[str, List[AgentBox]]:
        d = self._labels(clip_id)

        by_t = {e.t_us: e for e in ego}
        poses = [by_t[t] for t in sorted(by_t)]
        tracks: Dict[str, List[AgentBox]] = {}
        for i in range(len(d["timestamp_us"])):
            t = int(d["timestamp_us"][i])
            ref_t = int(d.get("reference_frame_timestamp_us", d["timestamp_us"])[i])
            e = nearest(poses, ref_t)
            if e is None:
                continue
            ax, ay = float(d["center_x"][i]), float(d["center_y"][i])
            a_yaw = _yaw_from_quat(d["orientation_x"][i], d["orientation_y"][i],
                                   d["orientation_z"][i], d["orientation_w"][i])
            c, s = math.cos(e.yaw), math.sin(e.yaw)
            tracks.setdefault(str(d["track_id"][i]), []).append(AgentBox(
                t_us=t, track_id=str(d["track_id"][i]),
                x=e.x + c * ax - s * ay,
                y=e.y + s * ax + c * ay,
                yaw=e.yaw + a_yaw,
                length=float(d["size_x"][i]), width=float(d["size_y"][i]),
                label=str(d["label_class"][i]),
            ))
        for k in tracks:
            tracks[k].sort(key=lambda b: b.t_us)
        return tracks

    # ── for what is computed about all clips (planning/signals.py) ────────────
    front_camera = "camera_front_wide_120fov"
    vulnerable = frozenset({"person", "rider", "stroller", "animal"})       # of this dataset's class names
    _BOX_COLUMNS = {"t": "timestamp_us", "track": "track_id", "x": "center_x", "y": "center_y", "cls": "label_class"}

    def boxes(self, fields: Sequence[str]):
        """The boxes of one clip after the other, with each label archive opened once. They are stored as seen from
        the vehicle, so that a clip needs no ego motion for this."""
        folder = f"{self.root}/labels/obstacle.offline"
        archives = sorted(glob.glob(f"{folder}/obstacle.offline.chunk_*.zip"))
        if not archives:
            raise FileNotFoundError(f"no label archives obstacle.offline.chunk_*.zip in {folder} (the labels are read "
                                    "out of the zip files, extracted ones are not found)")

        def read(archive, member):
            try:
                file = _in_archive(archive, member)
                there = set(file.schema_arrow.names)
                names = {field: self._BOX_COLUMNS[field] for field in fields if self._BOX_COLUMNS[field] in there}
                table = file.read(columns=list(names.values()))
                return {field: table.column(name).to_pylist() for field, name in names.items()}
            except Exception as error:
                return error

        for path in archives:
            try:
                archive = zipfile.ZipFile(path)
            except Exception as error:
                yield os.path.basename(path), error
                continue
            with archive:
                for member in archive.namelist():
                    if member.endswith(".parquet"):
                        clip_id = os.path.basename(member).split(".", 1)[0]
                        yield clip_id, None if clip_id in self._blocked else read(archive, member)

    def front_videos(self) -> Dict[str, str]:
        """{clip: its video of the front camera}, in the order of the files."""
        folder = f"{self.root}/camera/{self.front_camera}"
        found = sorted(glob.glob(f"{folder}/*/*.{self.front_camera}.mp4"))
        if not found:
            raise FileNotFoundError(f"no videos under {folder}/<chunk>/ (is the dataset mounted?)")
        return {os.path.basename(path).split(".", 1)[0]: path for path in found}

    # ── entry point ──────────────────────────────────────────────────────────
    def load(self, clip_id: str) -> Optional[Scenario]:
        if clip_id in self.blocked():
            return None             # named in a clip list, but not part of the dataset
        ego = self._ego(clip_id)
        if len(ego) < 10:
            return None
        try:
            agents, missing = self._agents(clip_id, ego), None
        except LabelsMissing as error:
            agents, missing = {}, str(error)
        length, width, center = self._footprint(clip_id)
        return Scenario(clip_id=clip_id, dataset=self.name, ego=ego, agents=agents,
                        ego_length=length, ego_width=width, ego_center=center,
                        actors_missing=missing, meta={"n_tracks": len(agents)},
                        sensor_factory=self.sensor_reader, cameras=self._cameras(clip_id),
                        sensor_span_fn=lambda cid=clip_id: self.sensor_span(cid))

    # ── sensors ──────────────────────────────────────────────────────────────
    CAMERAS = ("camera_cross_left_120fov", "camera_front_wide_120fov",
               "camera_cross_right_120fov", "camera_front_tele_30fov",
               "camera_rear_left_70fov", "camera_rear_right_70fov",
               "camera_rear_tele_30fov")

    def _cameras(self, clip_id: str) -> Dict[str, Camera]:
        """The cameras of the clip's vehicle, as far as their calibration is there. Places are counted from the ground
        below the rear axle."""
        ch = self._chunk(clip_id)
        if ch is not None and ch not in self._lenses:
            lenses, places = (f"{self.root}/calibration/{what}/{what}.chunk_{ch}.parquet" for what in ("camera_intrinsics", "sensor_extrinsics"))
            table = self._lenses[ch] = {}
            if os.path.exists(lenses) and os.path.exists(places):
                at = {(r["clip_id"], r["sensor_name"]): r for r in pq.read_table(places).to_pylist()}
                for r in pq.read_table(lenses).to_pylist():
                    clip, name = r["clip_id"], r["camera_name"]
                    if (clip, name) in at:
                        place = at[clip, name]
                        q = [place[k] for k in ("qx", "qy", "qz", "qw")]
                        bends = {way: [r.get(f"{short}_poly_{n}") for n in range(5)] for way, short in (("to_pixels", "fw"), ("to_angle", "bw"))}
                        try:
                            table.setdefault(clip, {})[name] = ftheta(
                                name, int(r["width"]), int(r["height"]), r["cx"], r["cy"], [place[k] for k in "xyz"], [v / math.hypot(*q) for v in q],
                                **{way: bend for way, bend in bends.items() if None not in bend})
                        except ValueError as exc:       # then only this camera is without a calibration
                            print(f"[adapter] {clip}: {exc}", flush=True)
        return self._lenses.get(ch, {}).get(clip_id, {})

    def sensor_span(self, clip_id: str, camera: str = front_camera):
        """(first, last) camera timestamp for a clip, from the .timestamps sidecar."""
        ch = self._chunk(clip_id)
        if ch is None:
            return None
        p = (f"{self.root}/camera/{camera}/{camera}.chunk_{ch}/"
             f"{clip_id}.{camera}.timestamps.parquet")
        if not os.path.exists(p):
            return None
        d = pq.read_table(p, columns=["timestamp"]).to_pydict()["timestamp"]
        return (int(min(d)), int(max(d))) if d else None

    def sensor_reader(self, clip_id: str, max_t_us: int):
        ch = self._chunk(clip_id)
        return None if ch is None else NvidiaSensorReader(self.root, clip_id, ch, max_t_us)


class NvidiaSensorReader:
    """Decodes camera frames from the local mp4s, bounded to `max_t_us`.

    Each clip/camera ships a `.timestamps.parquet` sidecar mapping frame_index to
    the same microsecond clock as egomotion and the obstacle labels, so frames can
    be addressed by time rather than by index — which is what a policy needs and
    what makes the history bound enforceable.
    """

    def __init__(self, root: str, clip_id: str, chunk: str, max_t_us: int):
        self.root, self.clip_id, self.chunk = root, clip_id, chunk
        self.max_t_us = max_t_us
        self._ts: Dict[str, list] = {}

    def available(self) -> Sequence[str]:
        return NvidiaAdapter.CAMERAS

    def _paths(self, camera: str):
        base = f"{self.root}/camera/{camera}/{camera}.chunk_{self.chunk}/{self.clip_id}.{camera}"
        return base + ".mp4", base + ".timestamps.parquet"

    def _timestamps(self, camera: str):
        if camera not in self._ts:
            _, tsp = self._paths(camera)
            if not os.path.exists(tsp):
                self._ts[camera] = []
            else:
                d = pq.read_table(tsp, columns=["timestamp", "frame_index"]).to_pydict()
                self._ts[camera] = sorted(zip(d["timestamp"], d["frame_index"]))
        return self._ts[camera]

    def lidar(self, t_us: int, sensor: str = "lidar_top_360fov"):
        """Decoded point cloud (N,3) at or before t_us, or None.

        The points are in the frame of the ego pose: x forward and y left of the rear
        axle, z up from the ground. They are stored in the sensor's own frame, whose
        origin is on the roof.

        Use the end of the sweep when available so that the whole cloud is in
        the observation history. Without a capture timestamp its age is unknown.
        """
        import numpy as np
        if t_us > self.max_t_us:
            raise ValueError(f"lidar request {t_us} past decision time {self.max_t_us}")
        p = (f"{self.root}/lidar/{sensor}/{sensor}.chunk_{self.chunk}/"
             f"{self.clip_id}.{sensor}.parquet")
        if not os.path.exists(p):
            return None
        f = pq.ParquetFile(p)
        timestamps = ("spin_end_timestamp", "reference_timestamp", "spin_start_timestamp",
                      "timestamp_us", "timestamp", "sensor_timestamp")
        tcol = next((c for c in timestamps if c in f.schema_arrow.names), None)
        if tcol is None:
            return None
        ts = f.read(columns=[tcol]).column(0).to_pylist()
        eligible = ((t, i) for i, t in enumerate(ts) if t is not None and t <= t_us)
        sweep = max(eligible, default=None)
        if sweep is None:
            return None
        _, i = sweep
        try:
            import DracoPy
        except ImportError:
            raise RuntimeError("lidar decoding needs DracoPy (present in the "
                               "diffusiondrive-runner image)")

        # Read only the row group containing that sweep.
        seen = 0
        for rg in range(f.metadata.num_row_groups):
            rows = f.metadata.row_group(rg).num_rows
            if seen + rows > i:
                col = f.read_row_group(rg, columns=["draco_encoded_pointcloud"]).column(0)
                blob = col[i - seen].as_py()
                points = np.asarray(DracoPy.decode(blob).points, np.float64).reshape(-1, 3)
                q, offset = self._mounting(sensor)
                turn = 2.0 * np.cross(q[:3], points)        # rotation by a unit quaternion
                points = points + q[3] * turn + np.cross(q[:3], turn) + offset
                return points.astype(np.float32)
            seen += rows
        return None

    def _mounting(self, sensor: str):
        """Rotation (unit quaternion x, y, z, w) and position of a sensor on the vehicle."""
        import numpy as np
        p = (f"{self.root}/calibration/sensor_extrinsics/"
             f"sensor_extrinsics.chunk_{self.chunk}.parquet")
        if not os.path.exists(p):
            raise RuntimeError(f"no {p}: without it the {sensor} cloud cannot be placed on the "
                               "vehicle")
        rows = pq.read_table(p, columns=["clip_id", "sensor_name", "qx", "qy", "qz", "qw",
                                         "x", "y", "z"]).to_pylist()
        row = next((r for r in rows if r["clip_id"] == self.clip_id
                    and r["sensor_name"] == sensor), None)
        if row is None:
            raise RuntimeError(f"{p} has no row for {sensor} of clip {self.clip_id}")
        q = np.array([row["qx"], row["qy"], row["qz"], row["qw"]], np.float64)
        return q / np.linalg.norm(q), np.array([row["x"], row["y"], row["z"]], np.float64)

    def _history_frames(self, camera: str, t_us: Sequence[int]):
        if any(t > self.max_t_us for t in t_us):
            raise ValueError(f"{camera}: request past decision time {self.max_t_us}")
        ts = self._timestamps(camera)
        if not ts:
            return []
        lo, hi = ts[0][0], ts[-1][0]
        tol = 2 * (ts[1][0] - lo) if len(ts) > 1 else 100_000
        if any(t < lo - tol or t > hi + tol for t in t_us):
            raise ValueError(f"{camera}: request outside recorded coverage [{lo}, {hi}] us")
        if any(t < lo for t in t_us):
            return []  # no history available at the start of this requested sequence
        return [ts[bisect_right(ts, t, key=lambda sample: sample[0]) - 1] for t in t_us]

    def frame_times(self, camera: str, t_us: Sequence[int]):
        """Actual capture timestamps for the frames served to the policy."""
        return [stamp for stamp, _ in self._history_frames(camera, t_us)]

    def frames(self, camera: str, t_us: Sequence[int]):
        """RGB frames at or before each time. A frame that cannot be decoded is an error: a
        black image in its place would be scored as what the policy makes of the night."""
        import cv2

        samples = self._history_frames(camera, t_us)
        mp4, _ = self._paths(camera)
        if not samples or not os.path.exists(mp4):
            return []
        cap = cv2.VideoCapture(mp4)
        out = []
        try:
            for _, frame_index in samples:
                cap.set(cv2.CAP_PROP_POS_FRAMES, int(frame_index))
                ok, fr = cap.read()
                if not ok:
                    raise RuntimeError(f"{camera}: frame {frame_index} of {mp4} cannot be decoded")
                out.append(cv2.cvtColor(fr, cv2.COLOR_BGR2RGB))
        finally:
            cap.release()
        return out


ADAPTERS = {NvidiaAdapter.name: NvidiaAdapter, "nvidia": NvidiaAdapter, SyntheticAdapter.name: SyntheticAdapter}


def get_adapter(name: str = "nvidia", **kw):
    if name not in ADAPTERS:
        raise KeyError(f"unknown dataset '{name}'; have {sorted(set(ADAPTERS))}. "
                       "Add one by implementing scenario.DatasetAdapter.")
    return ADAPTERS[name](**kw)
