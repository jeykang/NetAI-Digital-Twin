import errno
import io
import os
import re
import tempfile
import zipfile
from pathlib import Path

import pytest

from .contracts import expect

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")


def write_sample(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table({"sample": [value]}), path)


@pytest.mark.parametrize(
    "interrupt", [False, True], ids=["complete", "retry-after-short-write"]
)
# Audit regression C01
def test_camera_archive_members_survive_enrichment(tmp_path, monkeypatch, interrupt):
    pytest.importorskip("pyspark")
    from nvidia_ingestion.transform_silver import InplaceSilverTransformer

    camera = tmp_path / "camera/camera_front_wide_120fov"
    camera.mkdir(parents=True)
    archive = camera / "chunk_0.zip"
    members = {
        "a.timestamps.parquet": 17,
        "b.timestamps.parquet": 23,
        "a.blurred_boxes.parquet": 31,
    }
    movie = b"unique camera bytes"
    with zipfile.ZipFile(archive, "w") as source:
        for name, value in members.items():
            buf = io.BytesIO()
            pq.write_table(pa.table({"sample": [value]}), buf)
            source.writestr(name, buf.getvalue())
        source.writestr("a.mp4", movie)
    transform = InplaceSilverTransformer(str(tmp_path))
    if interrupt:
        writes = []
        write = pq.write_table

        def run_out_of_space(table, dest, *args, **kwargs):
            writes.append(dest)
            if len(writes) == 2:
                raise OSError(errno.ENOSPC, "injected Parquet write failure")
            return write(table, dest, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(pq, "write_table", run_out_of_space)
            try:
                transform.transform_all()
            except OSError as exc:
                if exc.errno != errno.ENOSPC:
                    raise
        assert len(writes) >= 2, "the I/O fault must have fired"
    transform.transform_all()
    extracted = {}
    for path in camera.rglob("*.parquet"):
        table = pq.read_table(path)
        if "clip_id" in table.column_names:
            extracted[path.name] = table.column("sample").to_pylist()
    available = any(p.read_bytes() == movie for p in camera.rglob("*.mp4"))
    if archive.is_file():
        with zipfile.ZipFile(archive) as source:
            available |= "a.mp4" in source.namelist() and source.read("a.mp4") == movie
    expect(
        available and extracted == {k: [v] for k, v in members.items()},
        f"camera media available={available}, enriched members={sorted(extracted)}",
    )


def test_camera_enrichment_recovers_partial_output_without_following_links(tmp_path):
    pytest.importorskip("pyspark")
    from nvidia_ingestion.transform_silver import InplaceSilverTransformer

    camera = tmp_path / "camera/camera_front_wide_120fov"
    chunk = camera / "chunk_a"
    chunk.mkdir(parents=True)
    unrelated = chunk / "already-there"
    unrelated.write_bytes(b"keep")
    protected = tmp_path / "outside"
    protected.mkdir()
    output_link = chunk / "nested"
    output_link.symlink_to(protected, target_is_directory=True)
    archive = camera / "chunk_a.zip"
    data = io.BytesIO()
    pq.write_table(pa.table({"sample": [17]}), data)
    with zipfile.ZipFile(archive, "w") as source:
        source.writestr("nested/a.timestamps.parquet", data.getvalue())
        source.writestr("nested/a.mp4", b"movie")
    transform = InplaceSilverTransformer(str(tmp_path))
    with pytest.raises(ValueError, match="directory symlink"):
        transform.transform_all()
    assert archive.exists()
    assert list(protected.iterdir()) == []
    output_link.unlink()
    transform.transform_all()
    assert not archive.exists()
    assert unrelated.read_bytes() == b"keep"
    assert (chunk / "nested/a.mp4").read_bytes() == b"movie"
    assert pq.read_table(chunk / "nested/a.timestamps.parquet")[
        "clip_id"
    ].to_pylist() == ["a"]


# extract_zips.sh leaves the files of withdrawn clips in the zip, and keeps a zip with clips that only
# the audit's list names. This step then unpacked them all and deleted it
def test_enrichment_does_not_bring_withdrawn_clips_back(tmp_path, monkeypatch):
    pytest.importorskip("pyspark")
    from nvidia_ingestion.transform_silver import InplaceSilverTransformer

    tracked = "a87729de-9b43-4e2c-834c-4695ae82c8e4"       # on withdrawn_clips.csv
    lidar = tmp_path / "lidar/lidar_top_360fov"
    lidar.mkdir(parents=True)
    (tmp_path / ".withdrawn").mkdir()
    (tmp_path / ".withdrawn/not_in_index.csv").write_text(f"clip_id,reason\nunsure,x\n{tracked},x\n")
    data = io.BytesIO()
    pq.write_table(pa.table({"sample": [17]}), data)
    for chunk, clips in {"chunk_0": ["a", tracked], "chunk_1": ["b", "unsure", tracked]}.items():
        with zipfile.ZipFile(lidar / f"{chunk}.zip", "w") as source:
            for clip in clips:
                source.writestr(f"{clip}.lidar_top_360fov.parquet", data.getvalue())

    def clips_and_zips():
        return (sorted(p.name.split(".")[0] for p in lidar.rglob("*.parquet")),
                sorted(p.name for p in lidar.glob("*.zip")))

    for _ in range(2):          # the zip that was kept is there again the next time
        InplaceSilverTransformer(str(tmp_path)).transform_all()
        expect(clips_and_zips() == (["a", "b"], ["chunk_1.zip"]), f"clips on disk, zips: {clips_and_zips()}")
    monkeypatch.setenv("EXTRACT_TRUST_AUDIT", "1")
    InplaceSilverTransformer(str(tmp_path)).transform_all()
    expect(clips_and_zips() == (["a", "b"], []), f"the list was confirmed: {clips_and_zips()}")


@pytest.mark.parametrize(
    "mode", ["camera-history", "interrupted-camera-history", "full-ingest-current"]
)
# Audit regression M01
def test_registered_snapshot_still_reads_its_data(iceberg, tmp_path, monkeypatch, mode):
    from nvidia_ingestion.register_bronze import BronzeRegistrar
    from nvidia_ingestion import full_ingest

    spark, cfg = iceberg
    reg = BronzeRegistrar(spark, cfg)
    target = reg._full("camera_test")
    camera = tmp_path / "camera"
    original = camera / "chunk_b/old.timestamps.parquet"
    write_sample(original, 42)
    if mode != "full-ingest-current":
        assert (
            reg.register_nfs_sensor("camera_test", "camera", ".timestamps.parquet") == 1
        )
        snapshot = spark.sql(
            f"SELECT snapshot_id FROM {target}.snapshots "
            "ORDER BY committed_at DESC LIMIT 1"
        ).first()[0]
        assert spark.sql(f"SELECT sample FROM {target}").first()[0] == 42
        write_sample(camera / "chunk_a/new.timestamps.parquet", 9)
        if mode == "interrupted-camera-history":
            attempts = []

            def interrupt_append(*args):
                attempts.append(True)
                raise OSError(errno.EIO, "injected append failure")

            monkeypatch.setattr(reg, "_append_files", interrupt_append)
            try:
                reg.register_nfs_sensor("camera_test", "camera", ".timestamps.parquet")
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
            assert attempts
        else:
            assert (
                reg.register_nfs_sensor("camera_test", "camera", ".timestamps.parquet")
                == 2
            )
        query = f"SELECT sample FROM {target} VERSION AS OF {snapshot}"
    else:
        monkeypatch.setattr(full_ingest, "CAT", "audit")
        monkeypatch.setattr(full_ingest, "NS_BRONZE", cfg.nvidia.namespace_bronze)
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        assert full_ingest.register_table(spark, "camera_test", original.as_uri()) == 1
        query = f"SELECT sample FROM {target}"
    assert pq.read_table(original).column("sample").to_pylist() == [42]
    try:
        values = [row.sample for row in spark.sql(query).collect()]
    except Exception as exc:
        if "FileNotFound" not in str(exc) and "does not exist" not in str(exc):
            raise
        values = []
    expect(values == [42], f"{mode} projected {values}, expected the original value")


@pytest.mark.parametrize("case", ["stubs", "camera-suffix"])
# Audit regression M02
def test_registration_membership_and_completion(tmp_path, config, monkeypatch, case):
    from nvidia_ingestion.register_bronze import BronzeRegistrar

    reg = BronzeRegistrar(None, config)
    chunk = tmp_path / "sensor/chunk_0"
    if case == "stubs":
        import glob

        for i in range(4):
            write_sample(chunk / f"{i}.parquet", i)
        # Choose stub files in the filesystem's actual listing order.
        entries = [Path(p) for p in glob.glob(str(chunk / "*.parquet"))]
        for p in entries[:3]:
            p.write_bytes(b"")
        expect(
            str(chunk) in reg._find_nfs_chunk_dirs("sensor"),
            "readable fourth file was omitted",
        )
    elif case == "camera-suffix":
        chunk = tmp_path / "sensor/chunk_0.zip"
        write_sample(chunk / "a.timestamps.parquet", 7)
        write_sample(chunk / "a.blurred_boxes.parquet", 8)
        seen = []

        def inspect_import(table, source, remaining=()):
            assert not list(remaining)
            if isinstance(source, str):
                path = Path(source.removeprefix("file://"))
                files = sorted(path.glob("*.parquet")) if path.is_dir() else [path]
            else:
                files = [Path(path) for path in source]
            seen.extend((p.name, pq.read_table(p)["sample"][0].as_py()) for p in files)
            return len(seen)

        monkeypatch.setattr(reg, "_register", inspect_import)
        reg.register_fuse_sensor(
            "camera", "sensor", ".timestamps.parquet", str(tmp_path)
        )
        expect(
            seen == [("a.timestamps.parquet", 7)], f"timestamp table selected {seen}"
        )


@pytest.mark.parametrize("existing", [False, True], ids=["new-table", "existing-table"])
def test_failed_import_never_publishes_a_partial_table(iceberg, tmp_path, existing):
    from nvidia_ingestion.register_bronze import BronzeRegistrar
    from py4j.protocol import Py4JJavaError

    spark, cfg = iceberg
    reg = BronzeRegistrar(spark, cfg)
    first = tmp_path / "sensor/chunk_0/first.parquet"
    write_sample(first, 7)
    target = reg._full("sensor")
    if existing:
        assert reg.register_nfs_sensor("sensor", "sensor") == 1
        previous = spark.sql(f"SELECT snapshot_id FROM {target}.snapshots").first()[0]
    write_sample(tmp_path / "sensor/chunk_1/second.parquet", 8)
    broken = tmp_path / "sensor/chunk_2/bad.parquet"
    broken.parent.mkdir()
    broken.write_bytes(b"invalid parquet footer")

    with pytest.raises(Py4JJavaError, match="(?i)parquet"):
        reg.register_nfs_sensor("sensor", "sensor")
    if existing:
        assert spark.sql(f"SELECT sample FROM {target}").first()[0] == 7
        assert {
            row.snapshot_id for row in spark.table(target + ".snapshots").collect()
        } == {previous}
    else:
        assert not spark.catalog.tableExists(target)


def egomotion_archive(root, index, clips, columns=None):
    """One chunk archive of per-clip Parquets (two rows each), as the dataset ships them."""
    folder = root / "labels/egomotion"
    folder.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(folder / f"egomotion.chunk_{index:04d}.zip", "w") as archive:
        for clip in clips:
            buf = io.BytesIO()
            pq.write_table(pa.table(columns or {"timestamp": [0, 1], "x": [1, 2]}), buf)
            archive.writestr(f"{clip}.egomotion.parquet", buf.getvalue())


@pytest.fixture
def materializing(iceberg, tmp_path, monkeypatch):
    """The copying Bronze ingest over a small dataset, one archive per batch, with what a
    reader of the table sees after each batch recorded in `seen`."""
    pytest.importorskip("pyspark")
    from nvidia_ingestion import table_updates
    from nvidia_ingestion.ingest_bronze import NvidiaBronzeIngester

    spark, cfg = iceberg
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    ingester = NvidiaBronzeIngester(spark, cfg)
    target = ingester._full("egomotion")
    seen = []
    write = table_updates.StagedLoad.write

    def watched(self, df):
        write(self, df)
        seen.append(spark.table(target).count())

    monkeypatch.setattr(table_updates.StagedLoad, "write", watched)

    def load(**options):
        seen.clear()
        return ingester._ingest_zipped_parquets(
            "egomotion", "labels/egomotion", batch_size=1, **options)

    def clips():
        return sorted(r.clip_id for r in spark.table(target).select("clip_id").distinct().collect())

    def branches():
        return {r.name for r in spark.table(target + ".refs").collect()}

    return spark, target, load, seen, clips, branches


@pytest.mark.parametrize("existing", [False, True], ids=["new-table", "existing-table"])
# Review finding: the first batch replaced the table and the others were appended to it,
# so a run that failed part-way left the first batches where the complete table had been
def test_failed_materialized_load_never_publishes_a_partial_table(materializing, tmp_path, existing):
    spark, target, load, seen, clips, branches = materializing
    egomotion_archive(tmp_path, 0, ["clip-a", "clip-b"])
    if existing:
        assert load() == 4
    egomotion_archive(tmp_path, 1, ["clip-c"])
    broken = tmp_path / "labels/egomotion/egomotion.chunk_0002.zip"
    broken.write_bytes(b"not a zip archive")
    egomotion_archive(tmp_path, 3, ["clip-d"])

    with pytest.raises(zipfile.BadZipFile):
        load()
    if existing:
        expect(seen == [4, 4] and spark.table(target).count() == 4
               and clips() == ["clip-a", "clip-b"] and branches() == {"main"},
               f"the complete table must survive a failed reload: readers saw {seen} rows while "
               f"it ran, then clips {clips()} on branches {branches()}")
    else:
        expect(seen == [0, 0] and not spark.catalog.tableExists(target),
               f"a failed first load must not leave a table: readers saw {seen}")
    expect(not list((tmp_path / "scratch").iterdir()), "the batch scratch directory was left behind")

    egomotion_archive(tmp_path, 2, ["clip-e"])
    rows = load()
    before = 4 if existing else 0
    expect(seen == [before] * 4 and rows == 10 and spark.table(target).count() == 10
           and clips() == ["clip-a", "clip-b", "clip-c", "clip-d", "clip-e"]
           and branches() == {"main"},
           f"the repaired load must appear in one step: readers saw {seen} rows while it ran, "
           f"then {spark.table(target).count()} rows of {clips()} on branches {branches()}")


# The load replaces the table by what the zips hold. After an extraction that kept one zip, or was
# interrupted, the table went on with the clips of the zips that were left
def test_materialized_load_beside_unpacked_chunks_keeps_the_table(materializing, iceberg, tmp_path, capsys):
    from nvidia_ingestion.ingest_bronze import NvidiaBronzeIngester

    spark, target, load, _, clips, _ = materializing
    for index, clip in enumerate(("clip-a", "clip-b", "clip-c")):
        egomotion_archive(tmp_path, index, [clip])
    load()
    zips = sorted((tmp_path / "labels/egomotion").glob("*.zip"))
    for path in zips[:2]:
        with zipfile.ZipFile(path) as archive:
            archive.extractall(path.with_suffix(""))
    capsys.readouterr()
    expect(load() == 6, "a chunk whose zip is still there counts as missing")

    zips[0].unlink()
    said = []
    for _ in range(2):
        rows = load()
        said.append(capsys.readouterr().out)
        expect(rows == -1 and "1 chunks in labels/egomotion are unpacked" in said[-1], f"{rows}, {said[-1]}")
        expect(clips() == ["clip-a", "clip-b", "clip-c"], f"the table went on with {clips()}")
    # a part of the dataset on purpose
    cfg = iceberg[1]
    cfg.nvidia.max_zip_chunks = 1
    expect(NvidiaBronzeIngester(spark, cfg)._ingest_zipped_parquets("egomotion", "labels/egomotion") == 2
           and clips() == ["clip-b"], f"one chunk was asked for: {clips()}")


def test_materialized_reload_replaces_a_changed_layout_without_partial_rows(materializing, tmp_path):
    spark, target, load, seen, clips, branches = materializing
    narrow = {"timestamp": [0, 1], "gear": pa.array([1, 2], pa.int16()), "x": [1, 2]}
    egomotion_archive(tmp_path, 0, ["clip-a"], narrow)
    egomotion_archive(tmp_path, 1, ["clip-b"], narrow)
    assert load() == 4
    assert load() == 4
    expect(seen == [4, 4],
           f"a 16-bit column, which Iceberg holds as int, is not a new layout: the previous "
           f"rows must stay readable during the reload, readers saw {seen}")

    wide = {"timestamp": [0, 1], "x": [0.5, 1.5], "y": [3.0, 4.0]}
    egomotion_archive(tmp_path, 0, ["clip-a"], wide)
    egomotion_archive(tmp_path, 1, ["clip-b"], wide)
    rows = load()
    layout = {f.name: f.dataType.simpleString() for f in spark.table(target).schema}
    values = sorted(r.x for r in spark.table(target).collect())
    expect(seen == [0, 0] and rows == 4 and values == [0.5, 0.5, 1.5, 1.5]
           and layout == {"timestamp": "bigint", "x": "double", "y": "double", "clip_id": "string"}
           and branches() == {"main"},
           f"a changed layout must be taken as it is and never half-loaded: readers saw {seen} "
           f"rows while it ran, then x={values} in {layout}")


def test_a_failed_reload_in_a_new_layout_says_where_the_rows_are(materializing, tmp_path, capsys):
    spark, target, load, *_ = materializing
    egomotion_archive(tmp_path, 0, ["clip-a"], {"timestamp": [0, 1], "x": [1, 2]})
    assert load() == 2
    egomotion_archive(tmp_path, 0, ["clip-a"], {"timestamp": [0, 1], "x": [0.5, 1.5]})
    (tmp_path / "labels/egomotion/egomotion.chunk_0001.zip").write_bytes(b"not a zip archive")
    capsys.readouterr()
    with pytest.raises(zipfile.BadZipFile):
        load()
    said = capsys.readouterr().out
    history = re.search(r"is empty: .* \(VERSION AS OF (\d+)\)", said)
    expect(spark.table(target).count() == 0 and history
           and spark.sql(f"SELECT x FROM {target} VERSION AS OF {history[1]}").count() == 2,
           f"the rows of the previous layout must be in the history: {said}")


def test_repeated_load_keeps_the_table_readable(materializing, tmp_path):
    # The first batch lacks a column that a later one has. That was taken for a new layout,
    # so every further load began by emptying the table, and one that failed left it empty.
    spark, target, load, seen, clips, branches = materializing
    plain, narrow = {"timestamp": [0, 1], "x": [1, 2]}, pa.array([[1], [2]], pa.list_(pa.int32()))
    egomotion_archive(tmp_path, 0, ["clip-a"], plain)
    egomotion_archive(tmp_path, 1, ["clip-b"], {**plain, "Note": ["n", "m"], "path": narrow})
    assert load() == 4
    for _ in range(2):
        rows = load()
        expect(seen == [4, 4] and rows == 4, f"the same files again: readers saw {seen} rows, then {rows}")
    egomotion_archive(tmp_path, 1, ["clip-b"], {**plain, "note": ["n", "m"], "path": [[2**40], None]})
    broken = tmp_path / "labels/egomotion/egomotion.chunk_0002.zip"
    broken.write_bytes(b"not a zip archive")
    with pytest.raises(zipfile.BadZipFile):
        load()
    found = sorted((r.clip_id, r.Note) for r in spark.table(target).collect())
    expect(seen == [4, 4] and found == [("clip-a", None)] * 2 + [("clip-b", "m"), ("clip-b", "n")],
           f"a load that failed: readers saw {seen} rows, then the table holds {found}")
    broken.unlink()
    assert load() == 4
    lists = [r.path for r in spark.table(target).collect() if r.path]
    expect(seen == [4, 4] and lists == [[2**40]],
           f"a list of wider numbers: readers saw {seen} rows, then {lists}")

    egomotion_archive(tmp_path, 1, ["clip-b"], plain)
    assert load() == 4
    columns = spark.table(target).columns
    expect(seen == [4, 4] and columns == ["timestamp", "x", "clip_id"] and branches() == {"main"},
           f"no file has Note or path any more: readers saw {seen} rows, then the columns {columns}")


# A registered table has no clip_id column: Silver takes the clip from the names of the files. A
# failed load left the column behind, NULL in every row, and Silver then took it for the clip
def test_a_load_that_fails_takes_its_columns_with_it(materializing, iceberg, tmp_path, monkeypatch, capsys):
    from nvidia_ingestion.register_bronze import BronzeRegistrar
    from nvidia_ingestion.table_updates import StagedLoad

    spark, target, load, _, clips, branches = materializing
    unpacked = tmp_path / "labels/egomotion/egomotion.chunk_0000/clip-a.egomotion.parquet"
    unpacked.parent.mkdir(parents=True)
    pq.write_table(pa.table({"timestamp": pa.array([0, 1], pa.int32()), "x": [1, 2]}), unpacked)
    registrar = BronzeRegistrar(*iceberg)
    layout = ["timestamp", "x"]

    def table():
        spark.catalog.refreshTable(target)
        return spark.table(target).columns, spark.table(target).count(), branches()

    egomotion_archive(tmp_path, 0, ["clip-a"], {"timestamp": [0, 1], "x": [1, 2], "note": ["n", "m"]})
    egomotion_archive(tmp_path, 1, ["clip-b"])
    broken = tmp_path / "labels/egomotion/egomotion.chunk_0002.zip"
    broken.write_bytes(b"not a zip archive")
    assert registrar.register_nfs_sensor("egomotion", "labels/egomotion") == 2
    with pytest.raises(zipfile.BadZipFile):
        load()
    said = capsys.readouterr().out
    expect(table() == (layout, 2, {"main"}), f"the load that failed left {table()}")
    expect(dict(spark.table(target).dtypes)["timestamp"] == "bigint"
           and "keeps its rows, now with ALTER COLUMN `timestamp` TYPE bigint. " in said,
           f"a wider type stays, and the output says so: {said}")

    # The catalog carries a statement out, and the connection ends before its answer
    broken.unlink()
    real = spark.sql

    def load_without_answer(to, nor_queries=False):
        lost = []

        def sql(statement, *args, **kwargs):
            if lost and nor_queries and statement.startswith("SELECT"):
                raise ConnectionError("no connection to the catalog")
            done = real(statement, *args, **kwargs)
            if to in statement:
                lost.append(statement)
                raise ConnectionError("no answer from the catalog")
            return done

        with monkeypatch.context() as patch:
            patch.setattr(spark, "sql", sql)
            with pytest.raises(ConnectionError):
                load()
        return capsys.readouterr().out

    said = load_without_answer("ADD COLUMN `clip_id`")
    expect(table() == (layout, 2, {"main"}), f"the load that failed left {table()}: {said}")
    for existing, nor_queries in ((True, False), (False, False), (True, True), (False, True)):
        if existing:
            assert registrar.register_nfs_sensor("egomotion", "labels/egomotion") == 2
        else:
            real(f"DROP TABLE {target}")
        said = load_without_answer("fast_forward", nor_queries)
        expect(spark.catalog.tableExists(target) and clips() == ["clip-a", "clip-b"] and "left as it is" in said,
               f"a load that was published is gone: {said}")

    # Stopped after the publication: these are the columns of the rows that readers see
    assert registrar.register_nfs_sensor("egomotion", "labels/egomotion") == 2

    def stopped(self):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(StagedLoad, "_drop_columns_of_no_batch", stopped)
        with pytest.raises(KeyboardInterrupt):
            load()
    said = capsys.readouterr().out
    expect(clips() == ["clip-a", "clip-b"] and "loaded and published before the run stopped" in said,
           f"the clips of a load that was published: {clips()}; {said}")


def test_materialized_load_writes_the_codec_it_was_asked_for(materializing, tmp_path):
    # The lidar load asks for snappy; that used to be set on a Spark option that Iceberg
    # does not read, so the files were written with the table default (zstd) all the same.
    spark, target, load, seen, clips, branches = materializing
    egomotion_archive(tmp_path, 0, ["clip-a"])

    def codecs():
        files = [r.file_path for r in spark.table(target + ".files").collect()]
        return {pq.ParquetFile(f.removeprefix("file:")).metadata.row_group(0).column(0).compression
                for f in files}

    assert load() == 2
    default = codecs()
    assert load(compression_override="snappy") == 2
    expect(codecs() == {"SNAPPY"} and default != {"SNAPPY"}
           and spark.conf.get("spark.sql.iceberg.compression-codec", None) is None,
           f"requested snappy, the data files use {codecs()} (table default {default}); session "
           f"setting afterwards: {spark.conf.get('spark.sql.iceberg.compression-codec', None)}")


def test_staged_load_publishes_only_what_was_written(iceberg):
    pytest.importorskip("pyspark")
    from nvidia_ingestion.table_updates import LOAD_BRANCH, StagedLoad

    spark, cfg = iceberg
    target = f"{cfg.spark_catalog_name}.{cfg.nvidia.namespace_bronze}.staged"
    batch = spark.createDataFrame([("a", 1), ("b", 2)], "clip_id string, v long")

    short = StagedLoad(spark, target)
    short.write(batch)
    with pytest.raises(RuntimeError, match="not published"):
        short.publish(expected_rows=3)
    short.abort()
    expect(not spark.catalog.tableExists(target), "a load that lost rows was published")

    done = StagedLoad(spark, target)
    done.write(batch)
    assert done.publish(expected_rows=2) == 2
    killed = StagedLoad(spark, target)        # a run that died without cleaning up
    killed.write(batch.limit(1))
    again = StagedLoad(spark, target)
    again.write(batch)
    again.write(batch)
    during = spark.table(target).count()
    published = again.publish(expected_rows=4)
    refs = {r.name for r in spark.table(target + ".refs").collect()}
    expect(during == 2 and published == 4 and spark.table(target).count() == 4
           and LOAD_BRANCH not in refs,
           f"the next load must take over an abandoned one: {during} rows during, "
           f"{published} published, refs {refs}")


def test_filtered_chunk_manifests_name_only_readable_original_files(iceberg, tmp_path):
    from nvidia_ingestion.register_bronze import BronzeRegistrar

    spark, cfg = iceberg
    chunk = tmp_path / "sensor/chunk_a"
    first = chunk / "a.timestamps.parquet"
    second = chunk / "clip with spaces.timestamps.parquet"
    write_sample(first, 9)
    write_sample(second, 17)
    write_sample(chunk / "b.blurred_boxes.parquet", 23)
    (chunk / "stub.timestamps.parquet").touch()
    reg = BronzeRegistrar(spark, cfg)
    assert reg.register_nfs_sensor("camera", "sensor", ".timestamps.parquet") == 2
    target = reg._full("camera")
    assert sorted(
        row.sample for row in spark.table(target).select("sample").collect()
    ) == [9, 17]
    from urllib.parse import urlparse

    actual = {
        Path(urlparse(row.file_path).path)
        for row in spark.table(target + ".files").collect()
    }
    assert actual == {first, second}


# Audit regression M06
def test_camera_registration_on_read_only_source(iceberg, tmp_path):
    from nvidia_ingestion.register_bronze import BronzeRegistrar

    if os.geteuid() == 0:
        pytest.skip("requires unprivileged POSIX filesystem permissions")
    spark, cfg = iceberg
    raw = tmp_path / "raw"
    write_sample(raw / "camera/chunk_1/clip.timestamps.parquet", 11)
    cfg.nvidia.source_path = str(raw)
    # Apply the mount constraint to all existing source directories.
    directories = [raw, *[p for p in raw.rglob("*") if p.is_dir()]]
    for d in directories:
        d.chmod(0o555)
    try:
        reg = BronzeRegistrar(spark, cfg)
        try:
            reg.register_nfs_sensor("ts", "camera", ".timestamps.parquet")
        except PermissionError as exc:
            if not Path(exc.filename).is_relative_to(raw):
                raise
            expect(
                False,
                "camera registration attempted a write inside read-only raw storage",
            )
        expect(
            spark.table(reg._full("ts")).select("sample").first()[0] == 11,
            "registered camera row should be readable",
        )
    finally:
        for d in directories:
            d.chmod(0o755)


def test_full_ingest_mount_members_keep_archive_identity(tmp_path):
    pytest.importorskip("pyspark")
    from nvidia_ingestion.full_ingest import mounted_sensor_files

    archives, mount = tmp_path / "source", tmp_path / "mounted"
    archives.mkdir()

    # The recursive FUSE helper exposes each ZIP as a directory under the mount.
    def archive(name, sample):
        with zipfile.ZipFile(archives / name, "w") as z:
            buffer = io.BytesIO()
            pq.write_table(pa.table({"sample": [sample]}), buffer)
            z.writestr("frame.parquet", buffer.getvalue())
            z.extractall(mount / name)
        return mount / name / "frame.parquet"

    old = archive("chunk_b.zip", 42)
    assert mounted_sensor_files(archives, mount, 1) == [old]
    earlier = archive("chunk_a.zip", 9)
    assert mounted_sensor_files(archives, mount, 1) == [earlier]
    assert mounted_sensor_files(archives, mount) == [earlier, old]
    assert pq.read_table(old)["sample"].to_pylist() == [42]

    # A chunk that was extracted has no archive any more; the mount shows its folder.
    # While it is extracted it is there twice, and the archive holds all of its files.
    for chunk in ("chunk_aa", "chunk_b"):
        for place in (archives, mount):
            (place / chunk).mkdir()
            (place / chunk / "frame.parquet").write_bytes(old.read_bytes())
    extracted = mount / "chunk_aa/frame.parquet"
    assert mounted_sensor_files(archives, mount) == [earlier, extracted, old]
    assert mounted_sensor_files(archives, mount, 2) == [earlier, extracted]
    (archives / "chunk_ab").mkdir()
    with pytest.raises(FileNotFoundError, match="chunk_ab is missing"):
        mounted_sensor_files(archives, mount)       # extracted after the sensor was mounted


def test_a_file_beside_the_chunks_is_not_taken_for_the_sensor(tmp_path, capsys):
    """With every chunk extracted there is no archive left. One Parquet file directly in the
    sensor folder was then registered as the whole sensor."""
    pytest.importorskip("pyspark")
    from nvidia_ingestion.full_ingest import mounted_sensor_files

    source, mount = tmp_path / "source", tmp_path / "mounted"
    for place in (source, mount):
        (place / "chunk_a").mkdir(parents=True)
        (place / "copy of a.parquet").write_bytes(b"parquet")
    expect(mounted_sensor_files(source, mount) == [mount / "copy of a.parquet"],
           "files directly in the sensor folder are the data when there are no chunks")
    (mount / "chunk_a/a.parquet").write_bytes(b"parquet")
    expect(mounted_sensor_files(source, mount) == [mount / "chunk_a/a.parquet"]
           and "copy of a.parquet" in capsys.readouterr().out, "the chunk is the sensor's data")


def column(kind, *values):
    return {"v": pa.array(values, kind)}


@pytest.mark.parametrize("files", [
    [column(pa.int32(), 1), column(pa.int64(), 2**40)],
    [column(pa.float32(), 1.5), column(pa.float64(), 0.1)],
    [column(pa.list_(pa.float32()), [1.5]), column(pa.list_(pa.float64()), [0.1])],
    [column(pa.int64(), 1), {**column(pa.int64(), 2), "new `one`": ["x"]}],
    [column(pa.null(), None), column(pa.float64(), 0.5), column(pa.null())],
    [column(pa.list_(pa.null()), []), column(pa.list_(pa.float64()), [0.5])],
], ids=["int-bigint", "float-double", "array", "added-column", "column-without-values", "empty-lists"])
@pytest.mark.parametrize("first_last", [False, True], ids=["as-listed", "reversed"])
# One file does not know the columns of the others: a later file can store a wider type, which
# a table laid out for the first file cannot read, or a column that such a table never shows
def test_a_table_reads_all_of_its_files(iceberg, tmp_path, files, first_last):
    from nvidia_ingestion.ingest_bronze import NvidiaBronzeIngester
    from nvidia_ingestion.register_bronze import BronzeRegistrar

    spark, cfg = iceberg
    for i, columns in enumerate(files[::-1] if first_last else files):
        for folder in (f"sensor/chunk_{i}", "calibration/mixed"):
            path = tmp_path / folder / f"clip [{i}].parquet"
            path.parent.mkdir(parents=True, exist_ok=True)
            pq.write_table(pa.table(columns), path)
    reg = BronzeRegistrar(spark, cfg)
    names = {name: None for columns in files for name in columns}
    wanted = [tuple(columns[name][i] if name in columns else None for name in names)
              for columns in ({k: pa.array(v).to_pylist() for k, v in f.items()} for f in files)
              for i in range(len(columns["v"]))]
    copying = NvidiaBronzeIngester(spark, cfg)
    for name, load in (("mixed", lambda: reg.register_nfs_sensor("mixed", "sensor")),
                       ("mixed", lambda: reg.register_fuse_sensor("mixed", "sensor", ".parquet", str(tmp_path))),
                       ("copied", lambda: copying._ingest_bare_parquets("copied", "calibration/mixed"))):
        assert load() == len(wanted)
        table = spark.table(reg._full(name))
        found = [tuple(row[name] for name in names) for row in table.collect()]
        expect(sorted(found, key=str) == sorted(wanted, key=str),
               f"the files hold {wanted}, the table {table.schema.simpleString()} shows {found}")


@pytest.mark.parametrize("first,second", [
    ({"Width": [1.0]}, {"width": [2.0]}),
    ({"Width": pa.array([1], pa.int32())}, {"width": [2**40]}),
    ({"Width": pa.array([None], pa.int64())}, {"width": ["wide"]}),
    ({"Width": pa.array([[1]], pa.list_(pa.int32()))}, {"width": [[2**40]]}),
], ids=["same-type", "wider-type", "column-without-values", "array"])
# To Spark these are one column. Iceberg finds the columns of a registered file by their exact
# names, so the second file showed NULL, and a copy ended with COLUMN_ALREADY_EXISTS
def test_names_that_differ_only_in_case_are_one_column(iceberg, tmp_path, first, second):
    from nvidia_ingestion.ingest_bronze import NvidiaBronzeIngester
    from nvidia_ingestion.register_bronze import BronzeRegistrar

    spark, cfg = iceberg
    reg, copying = BronzeRegistrar(spark, cfg), NvidiaBronzeIngester(spark, cfg)
    values = [pa.table(columns)[0].to_pylist()[0] for columns in (first, second)]
    for folder, files in (("sensor", (first, second)), ("reversed", (second, first))):
        (tmp_path / folder / "chunk_0").mkdir(parents=True)
        for i, columns in enumerate(files):
            pq.write_table(pa.table({"n": [int(columns is second)], **columns}), tmp_path / folder / f"chunk_0/{i}.parquet")
        for way, load in (("registered", lambda: reg.register_nfs_sensor("mixed", folder)),
                          ("copied", lambda: copying._ingest_bare_parquets("mixed", f"{folder}/chunk_0"))):
            assert load() == 2
            table = spark.table(reg._full("mixed"))
            found = [r.width for r in table.selectExpr("n", "width").orderBy("n").collect()]
            expect(found == values and len(table.columns) == 2,
                   f"the files hold {values}, the {way} table {table.schema.simpleString()} shows {found}")


@pytest.mark.parametrize("other", [
    column(pa.float64(), 0.5), column(pa.string(), "a"), column(pa.int16(), 1),
], ids=["double", "string", "smallint"])      # Iceberg fails on declared 16-bit files below a bigint
def test_registration_refuses_files_that_one_table_cannot_hold(iceberg, tmp_path, other):
    from nvidia_ingestion.register_bronze import BronzeRegistrar

    spark, cfg = iceberg
    chunk = tmp_path / "sensor/chunk_0"
    chunk.mkdir(parents=True)
    pq.write_table(pa.table(column(pa.int64(), 1)), chunk / "a.parquet")
    reg = BronzeRegistrar(spark, cfg)
    assert reg.register_nfs_sensor("mixed", "sensor") == 1
    pq.write_table(pa.table(other), chunk / "odd file.parquet")
    with pytest.raises(ValueError, match="mixed: column 'v'.*bigint.*a.parquet.*odd file.parquet"):
        reg.register_nfs_sensor("mixed", "sensor")
    expect([r.v for r in spark.table(reg._full("mixed")).collect()] == [1],
           "the table registered before must stay as it was")


def test_registration_names_a_file_that_keeps_a_list_column_from_being_read(iceberg, tmp_path, capsys):
    # A clip without a single list: pandas stores the column as int. The other columns of
    # such a table are in use today, so it is registered, and the message says what is not.
    from nvidia_ingestion.ingest_bronze import NvidiaBronzeIngester
    from nvidia_ingestion.register_bronze import BronzeRegistrar

    spark, cfg = iceberg
    chunk = tmp_path / "sensor/chunk_0"
    chunk.mkdir(parents=True)
    pq.write_table(pa.table({**column(pa.null(), None), "n": [1]}), chunk / "a.parquet")
    pq.write_table(pa.table({**column(pa.list_(pa.float64()), [0.5]), "n": [2]}), chunk / "b.parquet")
    reg = BronzeRegistrar(spark, cfg)
    assert reg.register_nfs_sensor("mixed", "sensor") == 2
    table = spark.table(reg._full("mixed"))
    said = [line for line in capsys.readouterr().out.splitlines() if "[WARN]" in line]
    expect(sorted(r.n for r in table.select("n").collect()) == [1, 2]
           and table.schema["v"].dataType.simpleString() == "array<double>"
           and len(said) == 1 and "'v'" in said[0] and "a.parquet" in said[0],
           f"{table.schema.simpleString()}: {said}")
    # a copy has no such column
    assert NvidiaBronzeIngester(spark, cfg)._ingest_bare_parquets("copied", "sensor/chunk_0") == 2
    rows = sorted((r.n, r.v) for r in spark.table(reg._full("copied")).collect())
    expect(rows == [(1, None), (2, [0.5])] and "[WARN]" not in capsys.readouterr().out, f"copied: {rows}")


def test_materialized_load_never_changes_a_value(materializing, tmp_path):
    # Spark casts what is appended to the type of the stored column, and 0.5 became 0 there.
    spark, target, load, seen, clips, branches = materializing

    def values():
        return sorted(r.x for r in spark.table(target).collect())

    egomotion_archive(tmp_path, 0, ["clip-a"], {"timestamp": [0, 1], "x": [1, 2]})
    assert load() == 2
    egomotion_archive(tmp_path, 1, ["clip-b"], {"timestamp": [0, 1], "x": [0.5, 1.0]})
    with pytest.raises(ValueError, match=r"column 'x' holds bigint.*clip_id='clip-b', x=0\.5"):
        load()
        expect(False, f"values 1, 2, 0.5, 1.0 were stored as {values()}")
    expect(values() == [1, 2] and branches() == {"main"}, f"after the refused load: {values()}")
    egomotion_archive(tmp_path, 1, ["clip-b"], {"timestamp": [0, 1], "x": [3.0, None]})
    assert load() == 4
    expect(sorted(map(str, (r.x for r in spark.table(target).collect()))) == ["1", "2", "3", "None"],
           "whole numbers stored as floating point fit an integer column")


def test_materialized_load_takes_the_layout_of_every_batch(materializing, tmp_path):
    spark, target, load, seen, clips, branches = materializing
    narrow = pa.array([1, 2], pa.int32())
    egomotion_archive(tmp_path, 0, ["clip-a"], {"timestamp": [0, 1], "x": narrow})
    egomotion_archive(tmp_path, 1, ["clip-b"], {"timestamp": [0, 1], "x": [2**40, 3]})
    for before in (0, 4):
        assert load() == 4
        expect(seen == [before] * 2 and sorted(r.x for r in spark.table(target).collect()) == [1, 2, 3, 2**40],
               f"readers saw {seen} rows during the load, then {spark.table(target).collect()}")

    egomotion_archive(tmp_path, 1, ["clip-b"], {"timestamp": [0, 1], "x": narrow, "note": ["n", "m"]})
    egomotion_archive(tmp_path, 2, ["clip-c"], {"timestamp": [0, 1], "x": narrow})
    assert load() == 6
    notes = sorted((r.clip_id, r.note or "") for r in spark.table(target).collect())
    expect(seen == [4, 4, 4] and notes == [("clip-a", "")] * 2 + [("clip-b", "m"), ("clip-b", "n")]
           + [("clip-c", "")] * 2, f"readers saw {seen} rows during the load, then {notes}")


@pytest.mark.parametrize("index", ["clip_id", None, "row-numbers"])
# The metadata files of the dataset are written by pandas with clip_id as the index, which
# pandas takes out of the columns again when it reads them
def test_metadata_keeps_the_index_that_holds_clip_ids(iceberg, tmp_path, index):
    pd = pytest.importorskip("pandas")
    from nvidia_ingestion.ingest_bronze import NvidiaBronzeIngester

    spark, cfg = iceberg
    frame = pd.DataFrame({"clip_id": ["a", "b", "c"], "chunk": [0, 0, 1]})
    if index == "clip_id":
        frame = frame.set_index("clip_id")
    elif index:
        frame = frame[frame.chunk == 0]           # rows 0 and 1, whose numbers pandas stores
        frame.index = [7, 9]
    (tmp_path / "metadata").mkdir()
    for name in ("clip_index", "metadata/data_collection"):
        frame.to_parquet(tmp_path / f"{name}.parquet")
    ingester = NvidiaBronzeIngester(spark, cfg)
    ingester.ingest_clip_index()
    ingester.ingest_metadata()
    for name in ("clip_index", "data_collection"):
        table = spark.table(ingester._full(name))
        expect(sorted(table.columns) == ["chunk", "clip_id"]
               and [r.clip_id for r in table.orderBy("clip_id").collect()] == ["a", "b", "c"][:len(frame)],
               f"{name}: {table.collect()}")
