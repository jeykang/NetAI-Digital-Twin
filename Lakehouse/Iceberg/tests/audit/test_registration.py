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
