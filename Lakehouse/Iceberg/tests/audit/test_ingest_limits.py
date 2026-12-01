import io
import os
import shutil
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from .contracts import expect, known_issue


@pytest.mark.parametrize("limit", ["clips-per-archive", "calibration-chunks"])
@known_issue("M13")
def test_ingest_limits_have_the_documented_scope(iceberg, tmp_path, monkeypatch, limit):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    from nvidia_ingestion import ingest_bronze
    from pyspark.sql.readwriter import DataFrameReader

    spark, cfg = iceberg
    ego = tmp_path / "labels/egomotion"
    cal = tmp_path / "calibration/camera_intrinsics"
    ego.mkdir(parents=True)
    cal.mkdir(parents=True)
    for i in range(2):
        data = pa.table({"sample": [i]})
        buffer = io.BytesIO()
        pq.write_table(data, buffer)
        with zipfile.ZipFile(ego / f"{i}.zip", "w") as archive:
            archive.writestr(f"clip{i}.egomotion.parquet", buffer.getvalue())
        pq.write_table(data, cal / f"{i}.parquet")
    if limit == "calibration-chunks":
        cfg.nvidia.max_zip_chunks = 1
        count = ingest_bronze.NvidiaBronzeIngester(spark, cfg).ingest_calibration()[
            "camera_intrinsics"
        ]
        expect(count == 1, f"read {count} calibration rows from a one-chunk request")
        return
    cfg.nvidia.max_zip_chunks = 0
    cfg.nvidia.max_clips_per_chunk = 1
    # Confine the legacy fixed staging directory to this test at the filesystem
    # and Spark-reader boundaries. ZIP selection, Arrow, Spark and Iceberg run normally.
    staging = "/tmp/_bronze_staging_egomotion"

    def local(path):
        p = Path(path)
        return (
            str(tmp_path / "staging" / p.relative_to(staging))
            if p.is_relative_to(staging)
            else path
        )

    path_api = SimpleNamespace(**vars(os.path))
    path_api.exists = lambda p: os.path.exists(local(p))
    path_api.join = lambda *parts: local(os.path.join(*parts))
    monkeypatch.setattr(
        ingest_bronze,
        "os",
        SimpleNamespace(path=path_api, makedirs=lambda p: os.makedirs(local(p))),
    )
    remove = shutil.rmtree
    monkeypatch.setattr(
        shutil, "rmtree", lambda p, *a, **kw: remove(local(p), *a, **kw)
    )
    parquet = DataFrameReader.parquet

    def read_staged(reader, *paths, **kwargs):
        paths = [
            Path(local(p[7:])).as_uri() if p == f"file://{staging}" else p
            for p in paths
        ]
        return parquet(reader, *paths, **kwargs)

    monkeypatch.setattr(DataFrameReader, "parquet", read_staged)
    count = ingest_bronze.NvidiaBronzeIngester(spark, cfg).ingest_egomotion()
    expect(count == 2, f"one record from each of two archives produced {count} records")
