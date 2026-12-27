"""Gold of a dataset that has nothing but an adapter: from its clips over the common tables to the Gold views."""
import contextlib
import dataclasses
import json
import math
import os
import types
from pathlib import Path
from uuid import uuid4

import pytest

from .contracts import expect
from .test_signal_runners import SCORES, _rows

CLIPS = {       # the clip: when and where it was recorded
    "lead-01": ("2027-06-21T12:10:00", "Germany"), "lead-03": ("2027-06-21T13:10:00", "Germany"),
    "braking-01": ("2027-06-21T14:10:00+02:00", "Germany"), "braking-06": ("2027-06-21", "Germany"),
    "standing-02": ("2027-06-21T15:10:00", "Germany"), "standing-09": ("2027-06-21 16:10", "Germany"),
    "crossing-03": ("2027-01-15T00:20:00", "Finland"), "crossing-06": (None, None),
    "bend-01": ("2027-06-21T12:10:00", "Chile"), "bend-02": ("2027-12-21T23:10:00", "Germany"),
    # with something wrong with each
    "lead-07": ("2027-12-21T23:10:00", "Germany"), "braking-03": ("2027-12-21T23:10:00", "Germany"),
    "standing-05": ("2027-12-21T23:10:00", "Germany"), "crossing-05": ("2027-12-21T23:10:00", "Germany")}


@pytest.fixture
def dataset(tmp_path, evaluation, monkeypatch):
    """Fourteen clips from ten drives. lead-07 cannot be read, braking-03 has a hole in its ego motion, standing-05 was
    withdrawn, and crossing-05 has no images."""
    pytest.importorskip("pyarrow")
    import adapters
    from scenario import ClipInfo
    from synthetic import SyntheticAdapter

    class Adapter(SyntheticAdapter):
        name = f"d{uuid4().hex[:10]}"

        def __init__(self, root=str(tmp_path / "the data")):
            super().__init__(root)

        def list_clips(self):
            return list(CLIPS)

        def blocked(self):
            return frozenset({"standing-05"})

        def clip_info(self, clip_id):
            when, country = CLIPS[clip_id]
            return ClipInfo(drive_id=clip_id[:-1], place="a town", recorded_at=when, country=country)

        def load(self, clip_id):
            if clip_id == "lead-07":
                raise OSError("a disk is gone")
            sc = SyntheticAdapter.load(super(), clip_id)
            if clip_id == "braking-03":
                sc = dataclasses.replace(sc, ego=[e for e in sc.ego if not 5e6 < e.t_us - sc.ego[0].t_us < 6.2e6])
            return dataclasses.replace(sc, sensor_factory=None) if clip_id == "crossing-05" else sc

    monkeypatch.setattr(SyntheticAdapter, "list_clips", lambda self: list(CLIPS))
    monkeypatch.setitem(adapters.ADAPTERS, Adapter.name, Adapter)
    return Adapter()


def _stored(dataset, table):
    import pyarrow.parquet as pq

    folder = Path(dataset.root, ".tables", table)
    return [row for path in sorted(folder.glob("*.parquet")) for row in pq.ParquetFile(str(path)).read().to_pylist()]


def test_the_tables_hold_what_the_adapter_hands_out(dataset, capsys):
    from nvidia_ingestion import common_tables
    from planning import signals

    about = common_tables.run(dataset.name, dataset.root)
    tables = {name: _stored(dataset, name) for name in common_tables.TABLES}
    expect({name: len(rows) for name, rows in tables.items()} == about["tables"], f"{about['tables']}")
    expect(about["not_loaded"] == {"lead-07": "a disk is gone"} and "a disk is gone" in capsys.readouterr().out, f"{about}")

    clips = {row["clip_id"]: row for row in tables["Clip"]}
    expect(sorted(clips) == sorted(set(CLIPS) - {"standing-05"}), f"clips: {sorted(clips)}")
    expect({c: (r["date"], r["hour_of_day"], r["country"]) for c, r in clips.items() if c in (
        "braking-01", "braking-06", "standing-09", "crossing-03", "crossing-06")} == {
            "braking-01": ("2027-06-21", 14, "Germany"), "braking-06": ("2027-06-21", None, "Germany"),
            "standing-09": ("2027-06-21", 16, "Germany"), "crossing-03": ("2027-01-15", 0, "Finland"),
            "crossing-06": (None, None, None)}, f"{clips}")
    expect({row["session_id"]: json.loads(row["clip_id_list"]) for row in tables["Session"]}["lead-0"]
           == ["lead-01", "lead-03", "lead-07"] and clips["lead-07"]["clip_idx"] == 3, "clips of one drive")

    frames = {(row["clip_id"], row["frame_id"]): json.loads(row["sensor_timestamps"])[0] for row in tables["Frame"]}
    expect(len(frames) == len(tables["Frame"]), "a frame is listed twice")
    for clip_id in set(clips) - {"lead-07"}:
        sc = dataset.load(clip_id)
        ego = {frames[clip_id, row["frame_id"]]: row for row in tables["EgoMotion"] if row["clip_id"] == clip_id}
        expect(list(ego) == [e.t_us for e in sc.ego], f"{clip_id}: times of the ego motion")
        at = {}
        for e in sc.ego:
            place, turn = json.loads(ego[e.t_us]["translation"]), json.loads(ego[e.t_us]["rotation"])
            at[e.t_us] = place["x"], place["y"], 2 * math.atan2(turn["qz"], turn["qw"])
            expect((place["x"], place["y"], place["z"]) == (e.x, e.y, e.z)
                   and abs(math.remainder(at[e.t_us][2] - e.yaw, 2 * math.pi)) < 1e-6, f"{clip_id}: {ego[e.t_us]}, not {e}")
        stored = [(frames[clip_id, row["frame_id"]], row["category"], json.loads(row["boxes_3d"]))
                  for row in tables["DynamicObject"] if row["clip_id"] == clip_id]
        boxes = [b for track in sc.agents.values() for b in track]
        expect(len(stored) == len(boxes), f"{clip_id}: {len(stored)} boxes of {len(boxes)}")
        for (t_us, label, box), b in zip(stored, boxes):
            x, y, yaw = at.get(t_us) or (lambda e: (e.x, e.y, e.yaw))(sc.ego_at(t_us))
            c, s = math.cos(yaw), math.sin(yaw)
            found = (x + c * box[0] - s * box[1], y + s * box[0] + c * box[1])
            expect((t_us, label, box[3], box[4], box[2], box[5]) == (b.t_us, b.label, b.length, b.width, None, None)
                   and math.dist(found, (b.x, b.y)) < 1e-4
                   and abs(math.remainder(yaw + 2 * math.atan2(box[8], box[9]) - b.yaw, 2 * math.pi)) < 1e-6,
                   f"{clip_id}: {box} at {t_us}, not {b}")
        pictures = [row["sensor_timestamp"] for row in tables["Camera"] if row["clip_id"] == clip_id]
        whole = dataset.load("lead-01").ego
        expect(pictures == ([] if clip_id == "crossing-05" else [e.t_us for e in whole]), f"{clip_id}: {len(pictures)} images")
    sizes = {(r["clip_id"], r["sensor_name"]): (json.loads(r["extrinsics"]), r["camera_intrinsics"]) for r in tables["Calibration"]}
    sc = dataset.load("lead-01")
    camera, (place, lens) = sc.cameras["camera_front"], sizes["lead-01", "camera_front"]
    expect(sizes["lead-01", "vehicle"][0] == {"length": sc.ego_length, "width": sc.ego_width,
                                              "rear_axle_to_bbox_center": sc.ego_center}, f"{sizes['lead-01', 'vehicle']}")
    expect(tuple(place[k] for k in ("x", "y", "z", "qx", "qy", "qz", "qw")) == (*camera.position, *camera.rotation)
           and json.loads(lens)["fx"] == camera.fx, f"{place}, {lens}")
    level = dataclasses.replace(sc.ego[0], yaw=1.0, qx=0.0, qy=0.0, qz=0.0, qw=1.0)         # nothing but a heading is known
    expect(common_tables._rotation(level) == pytest.approx((0, 0, math.sin(0.5), math.cos(0.5))), f"{common_tables._rotation(level)}")
    expect(signals.withdrawn(dataset) == {"standing-05"} and not any(
        row["clip_id"] == "standing-05" for name in tables if name != "Session" for row in tables[name]), "withdrawn")


def test_an_unfinished_or_foreign_set_of_tables_is_not_landed(dataset, monkeypatch):
    from nvidia_ingestion import common_tables, load_common_tables
    from nvidia_ingestion.config import dataset_config

    def refused(action, *args):
        with pytest.raises(SystemExit) as stopped:
            action(*args)
        return str(stopped.value)

    class Nothing:
        def __getattr__(self, name):
            raise AssertionError(f"something was read or written with Spark: {name}")

    config = dataset_config(dataset.name, dataset.root)
    said = refused(load_common_tables.load, Nothing(), config)
    expect(f"common_tables --dataset {dataset.name} --root" in said and "no complete set" in said, said)
    common_tables.run(dataset.name, dataset.root)
    config.nvidia.dataset = "another"
    expect(f"tables of {dataset.name}, not of another" in refused(load_common_tables.load, Nothing(), config), "a foreign one")
    config.nvidia.dataset = dataset.name

    # a run that stops leaves no set that looks complete, and none of the files of the run before
    monkeypatch.setattr(common_tables, "write_batch", lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        common_tables.run(dataset.name, dataset.root)
    expect("no complete set" in refused(load_common_tables.load, Nothing(), config), "after a run that was stopped")
    expect(not _stored(dataset, "Clip") and not _stored(dataset, "EgoMotion"), "files of the run before")
    monkeypatch.undo()


def test_what_the_loader_refuses(dataset, monkeypatch):
    from nvidia_ingestion import common_tables

    def refused(*args):
        with pytest.raises(SystemExit) as stopped:
            common_tables.run(*args)
        return str(stopped.value)

    expect("a loader of its own" in refused("nvidia", dataset.root), "NVIDIA's dataset")
    common_tables.run(dataset.name, dataset.root)
    before = _stored(dataset, "Clip")
    for when in ("14.03.2027", "2027-13-01", "2027-03-14T25:00"):
        monkeypatch.setitem(CLIPS, "lead-01", (when, "Germany"))
        expect(when in refused(dataset.name, dataset.root) and _stored(dataset, "Clip") == before, f"{when}: tables changed")
    monkeypatch.setitem(CLIPS, "lead-01", (None, None))
    monkeypatch.setattr(type(dataset), "blocked", lambda self: frozenset(CLIPS))
    expect("has no clips" in refused(dataset.name, dataset.root) and _stored(dataset, "Clip") == before, "no clips")
    monkeypatch.setattr(type(dataset), "blocked", lambda self: frozenset(set(CLIPS) - {"lead-07"}))
    expect("none of the 1 clips could be loaded" in refused(dataset.name, dataset.root), "nothing can be read")


def test_every_dataset_has_layers_of_its_own(monkeypatch, tmp_path):
    """A deployment sets NVIDIA_NS_* and NVIDIA_SOURCE_PATH for every program in the Spark container."""
    from nvidia_ingestion.config import dataset_config

    for layer in ("BRONZE", "SILVER", "GOLD"):
        monkeypatch.setenv(f"NVIDIA_NS_{layer}", f"set_{layer.lower()}")
    monkeypatch.setenv("NVIDIA_SOURCE_PATH", "/nvidia")

    def names(config):
        nv = config.nvidia
        return nv.dataset, nv.source_path, nv.namespace_bronze, nv.namespace_silver, nv.namespace_gold

    expect(names(dataset_config()) == ("nvidia", "/nvidia", "set_bronze", "set_silver", "set_gold"), "NVIDIA's")
    expect(names(dataset_config("nvidia_physicalai_av", "/copy")) == ("nvidia", "/copy", "set_bronze", "set_silver", "set_gold"),
           "NVIDIA's under the name of its adapter")
    monkeypatch.chdir(tmp_path)
    expect(names(dataset_config("town_2", "data")) == (
        "town_2", str(tmp_path / "data"), "town_2_bronze", "town_2_silver", "town_2_gold"), f"{names(dataset_config('town_2', 'data'))}")
    for name, root in (("town_2", None), ("Town", "/x"), ("a-b", "/x"), ("2nd", "/x"), ("a.b", "/x"), ("", "/x")):
        with pytest.raises(SystemExit):
            dataset_config(name, root)


def test_the_columns_are_those_of_nvidias_tables(iceberg):
    """Each table is built from raw files for NVIDIA's dataset, and from an adapter for any other one."""
    from nvidia_ingestion.canonical_bronze import CanonicalBronzeBuilder
    from nvidia_ingestion.common_tables import TABLES

    spark, config = iceberg
    bronze = f"{config.spark_catalog_name}.{config.nvidia.namespace_bronze}"
    lens = ["width", "height", "cx", "cy", *(f"{way}_poly_{i}" for way in ("bw", "fw") for i in range(5))]
    raw = {
        "clip_index": "clip_id string, chunk long", "camera_intrinsics": "clip_id string, camera_name string, "
        + ", ".join(f"{name} double" for name in lens),
        "data_collection": "clip_id string, country string, month int, hour_of_day int",
        "sensor_extrinsics": "clip_id string, sensor_name string, " + ", ".join(
            f"{name} double" for name in ("qx", "qy", "qz", "qw", "x", "y", "z")),
        "vehicle_dimensions": "clip_id string, " + ", ".join(f"{name} double" for name in (
            "length", "width", "height", "rear_axle_to_bbox_center", "wheelbase", "track_width")),
        "egomotion": "timestamp long, " + ", ".join(f"{name} double" for name in ("x", "y", "z", "qx", "qy", "qz", "qw")),
        "lidar": "spin_start_timestamp long, spin_end_timestamp long", "cam_camera_front_wide_120fov_ts": "timestamp long"}
    for name, columns in raw.items():
        spark.createDataFrame([], columns).writeTo(f"{bronze}.{name}").using("iceberg").create()
    builder = CanonicalBronzeBuilder(spark, config)
    for build in (builder.build_session, builder.build_clip, builder.build_calibration, builder.build_camera,
                  builder.build_egomotion, builder.build_frame, builder.build_dynamic_objects):
        build()
    kinds = {"string": "string", "int": "int32", "bigint": "int64"}
    for table, columns in TABLES.items():
        theirs = {field.name: kinds[field.dataType.simpleString()] for field in spark.table(f"{bronze}.{table}").schema}
        expect(list(theirs.items()) == list(columns.items()), f"{table}: {theirs}, not {columns}")


@pytest.fixture
def pipeline(view_catalog, dataset, monkeypatch):
    """The pipeline as the Spark container runs it for this dataset, and the names of its tables."""
    import importlib

    from nvidia_ingestion.config import dataset_config
    from nvidia_ingestion.pipeline import run_pipeline

    spark, _ = view_catalog
    monkeypatch.setattr(spark, "stop", lambda: None)
    for module in ("load_common_tables", "quality_checks", "edge_case_scorer"):
        monkeypatch.setattr(importlib.import_module(f"nvidia_ingestion.{module}"), "build_spark_session", lambda *_a, **_k: spark)
    config = dataset_config(dataset.name, dataset.root)
    config.spark_catalog_name = "viewcat"

    def run(*stages, **options):
        return run_pipeline({stage: True for stage in stages}, config, **options)

    def table(layer, name):
        return spark.table(f"viewcat.{dataset.name}_{layer}.{name}")

    yield types.SimpleNamespace(run=run, table=table, config=config, spark=spark)
    with contextlib.suppress(FileNotFoundError):
        os.remove(f"/tmp/{dataset.name}_pipeline_report.json")


def _clips_of(table):
    return sorted(row.clip_id for row in table.select("clip_id").distinct().collect())


def test_gold_is_built_from_a_dataset_that_has_only_an_adapter(dataset, pipeline, monkeypatch, capsys):
    from nvidia_ingestion import common_tables, daylight
    from planning import conflict_runner

    for layer in ("BRONZE", "SILVER", "GOLD"):              # as docker-compose.yml does
        monkeypatch.setenv(f"NVIDIA_NS_{layer}", f"nvidia_{layer.lower()}")
    # on the host
    common_tables.run(dataset.name, dataset.root)
    with pytest.raises(SystemExit, match="lead-07"):
        conflict_runner.main(["--dataset", dataset.name, "--root", dataset.root])
    # in the Spark container
    pipeline.run("bronze", "silver", "gold", top_pct=30.0)
    out = capsys.readouterr().out

    findings = {(r.clip_id, r.check_name, r.status) for r in pipeline.table("silver", "quality_report").collect() if r.clip_id != "*"}
    expect(findings == {("lead-07", "missing_sensor", "FAIL"), ("lead-07", "missing_sensor", "WARN"),
                        ("braking-03", "timestamps", "FAIL"), ("crossing-05", "missing_sensor", "WARN")}, f"findings: {findings}")
    usable = sorted(set(CLIPS) - {"standing-05", "lead-07", "braking-03"})
    expect(_clips_of(pipeline.table("silver", "Clip")) == usable, f"Silver: {_clips_of(pipeline.table('silver', 'Clip'))}")

    # the score of each clip, from its load and its time alone
    loads = {c: r["conflict_score"] for c, r in _rows(Path(dataset.root, SCORES["conflict_runner"])).items()}
    dark = {}
    for clip_id in usable:
        when, country = CLIPS[clip_id]
        hour = int(when[11:13]) if when and len(when) > 10 else None
        elevation = None if hour is None else daylight.sun_elevation(country, int(when[5:7]), hour + 0.5)
        dark[clip_id] = 0.2 if elevation is None else 0.2 + 0.8 * min(1, max(0, (3 - elevation) / 12))
    rank = {c: (sum(o < v for o in dark.values()) + (sum(o == v for o in dark.values()) - 1) / 2) / (len(dark) - 1)
            for c, v in dark.items()}
    expected = {c: 1 - (1 - loads[c]) * (1 - rank[c]) for c in usable}
    scores = {r.clip_id: r for r in pipeline.table("gold", "clip_scores").collect()}
    expect({c: r.difficulty_score for c, r in scores.items()} == pytest.approx(expected), f"{scores}, not {expected}")
    expect(dark["crossing-03"] == dark["bend-02"] == 1.0 and dark["crossing-06"] == 0.2, f"how dark it was: {dark}")

    gold = _clips_of(pipeline.table("gold", "Clip"))
    hardest = sorted(sorted(usable, key=expected.get)[-len(gold):])
    expect(gold == hardest and 3 <= len(gold) <= 5, f"Gold: {gold}, not {hardest}")
    expect(any(rank[c] < 0.6 for c in gold) and any(loads[c] < 0.5 for c in gold),
           f"none is in Gold for its traffic, or none for the dark: {gold}")
    for name in ("EgoMotion", "Camera", "Calibration"):
        expect(_clips_of(pipeline.table("gold", name)) == [c for c in gold if name != "Camera" or c != "crossing-05"], name)

    details = {c: json.loads(r.detail) for c, r in scores.items()}
    what = {c: (d["darkness_source"], d["season"], d["sub_scores"]["season_geography"], d["sub_scores"]["sensor_coverage"],
                d["sub_scores"]["ego_dynamics"], d["chunk"]) for c, d in details.items() if c in ("crossing-03", "crossing-06", "bend-01")}
    expect(what == {"crossing-03": ("sun", "winter", 1.0, None, None, None),        # midnight in January is a time here
                    "crossing-06": ("unknown", "unknown", None, None, None, None),
                    "bend-01": ("sun", "unknown", None, None, None, None)}, f"{what}")      # south of the equator
    expect("no reference point for Chile" in out and out.count("nvidia_") == out.count("nvidia_ingestion"),
           "the log names another dataset's tables, or not the country without a reference point")
    names = {r.namespace for r in pipeline.spark.sql("SHOW NAMESPACES IN viewcat").collect()}
    expect({f"{dataset.name}_{layer}" for layer in ("bronze", "silver", "gold")} <= names
           and not any(name.startswith("nvidia") for name in names), f"namespaces: {names}")


def test_a_later_load_replaces_the_tables(dataset, pipeline, monkeypatch):
    from nvidia_ingestion import common_tables

    common_tables.run(dataset.name, dataset.root)
    pipeline.run("bronze")
    expect("bend-01" in _clips_of(pipeline.table("bronze", "Camera")), "the first load")
    # the next release of the dataset has no images, one clip fewer, and one that can be read again
    adapter = type(dataset)
    load = adapter.__mro__[1].load
    monkeypatch.setattr(adapter, "blocked", lambda self: frozenset({"standing-05", "bend-01"}))
    monkeypatch.setattr(adapter, "load", lambda self, clip_id: dataclasses.replace(load(self, clip_id), sensor_factory=None))
    common_tables.run(dataset.name, dataset.root)
    pipeline.run("bronze", "silver")
    expect(pipeline.table("bronze", "Camera").count() == pipeline.table("silver", "Camera").count() == 0, "images of before")
    expect(_clips_of(pipeline.table("silver", "EgoMotion")) == _clips_of(pipeline.table("silver", "Clip"))
           == sorted(set(CLIPS) - {"standing-05", "bend-01"}), f"{_clips_of(pipeline.table('silver', 'Clip'))}")
    expect(not [r for r in pipeline.table("silver", "quality_report").collect() if r.clip_id != "*"],
           "a dataset without images has a finding for each clip")

    # a file of one table that is not of this run
    before = pipeline.table("bronze", "Clip").count()
    Path(dataset.root, ".tables", "Session", "more.parquet").write_bytes(
        Path(dataset.root, ".tables", "Session", "all.parquet").read_bytes())
    with pytest.raises(SystemExit, match="10 rows and not 5"):
        pipeline.run("bronze")
    expect(pipeline.table("bronze", "Clip").count() == before, "landed all the same")


def test_models_that_read_nvidias_folders_refuse_another_dataset(dataset, pipeline):
    with pytest.raises(RuntimeError, match=f"Score {dataset.name} with --backend metadata"):
        pipeline.run("gold", backend_name="dummy")
