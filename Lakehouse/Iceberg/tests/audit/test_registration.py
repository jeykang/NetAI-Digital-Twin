import errno
import io
import os
import tempfile
import zipfile
from pathlib import Path

import pytest

from .contracts import expect, known_issue

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")


def write_sample(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table({"sample": [value]}), path)


@pytest.mark.parametrize(
    "interrupt", [False, True], ids=["complete", "retry-after-short-write"]
)
@known_issue("C01")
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


@pytest.mark.parametrize(
    "mode", ["camera-history", "interrupted-camera-history", "full-ingest-current"]
)
@known_issue("M01")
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


@pytest.mark.parametrize("case", ["stubs", "append-fault", "camera-suffix"])
@known_issue("M02")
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

        def inspect_import(table, uri):
            seen.extend(
                p.name for p in Path(uri.removeprefix("file://")).glob("*.parquet")
            )
            return len(seen)

        monkeypatch.setattr(reg, "_register", inspect_import)
        reg.register_fuse_sensor(
            "camera", "sensor", ".timestamps.parquet", str(tmp_path)
        )
        expect(seen == ["a.timestamps.parquet"], f"timestamp table selected {seen}")
    else:
        from types import SimpleNamespace

        write_sample(chunk / "first.parquet", 7)
        broken = tmp_path / "sensor/chunk_1/second.parquet"
        write_sample(broken, 8)
        broken.write_bytes(b"truncated during copy")
        visits = []

        def import_chunk(table, uri):
            path = Path(uri.removeprefix("file://"))
            visits.append(path.name)
            return pq.read_table(path).num_rows

        monkeypatch.setattr(reg, "_register", import_chunk)
        monkeypatch.setattr(reg, "_append_files", import_chunk)
        reg.spark = SimpleNamespace(table=lambda _: SimpleNamespace(count=lambda: 1))
        try:
            count = reg.register_nfs_sensor("sensor", "sensor")
        except pa.ArrowInvalid:
            return
        assert visits == ["chunk_0", "chunk_1"], (
            "both read boundaries should be exercised"
        )
        expect(
            count <= 0,
            f"reported {count} rows as a successful registration after I/O failure",
        )


@known_issue("M06")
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
