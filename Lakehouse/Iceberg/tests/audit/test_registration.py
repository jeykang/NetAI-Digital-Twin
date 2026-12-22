import errno
import io
import os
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
