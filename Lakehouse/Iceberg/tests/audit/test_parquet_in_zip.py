"""Parquet files are read out of ZIP archives without a trap: a process that has done its work ends with 0."""
import io
import re
import zipfile

import pytest

from .contracts import LAKEHOUSE, expect

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")


def test_a_table_from_an_archive_is_the_one_in_the_file(tmp_path):
    from nvidia_ingestion.parquet_in_zip import read_from_zip

    pd = pytest.importorskip("pandas")
    tables = {
        "indexed.parquet": pa.Table.from_pandas(pd.DataFrame({"clip_id": ["a", "b"], "x": [1.0, None]}).set_index("clip_id")),
        "nested.parquet": pa.table({"cloud": [b"xx", None], "ids": [[1, 2], []], "kind": pa.array(["a", "a"]).dictionary_encode()}),
        "empty.parquet": pa.table({"x": pa.array([], pa.float32())}),
        "long.parquet": pa.table({"t": range(5000), "x": [i / 7 for i in range(5000)]})}
    path = tmp_path / "chunk.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, table in tables.items():
            pq.write_table(table, tmp_path / name, row_group_size=1000)
            archive.write(tmp_path / name, name)
    with zipfile.ZipFile(path) as archive:
        for name in tables:
            for member in (name, archive.getinfo(name)):
                expect(read_from_zip(archive, member).equals(pq.read_table(tmp_path / name), check_metadata=True), f"{name} has changed")
        some = read_from_zip(archive, "long.parquet", ["x"])
        expect(some.column_names == ["x"] and some.num_rows == 5000, f"{some.schema}")
        with pytest.raises(pa.ArrowInvalid, match="gone"):
            read_from_zip(archive, "long.parquet", ["x", "gone"])

    broken = bytearray(path.read_bytes())
    broken[broken.find(b"nested.parquet") + 60] ^= 0xFF
    with zipfile.ZipFile(io.BytesIO(broken)) as archive, pytest.raises((zipfile.BadZipFile, zipfile.zlib.error)):
        read_from_zip(archive, "nested.parquet")


def test_nobody_hands_arrow_a_python_file():
    """What that does shows in a few of a hundred processes only, so look for it in the programs. The scripts of past
    experiments in planning/ are left as they were."""
    programs = [*LAKEHOUSE.glob("evaluation/*.py"), *LAKEHOUSE.glob("nvidia_ingestion/*.py"), *LAKEHOUSE.glob("planning/*_runner.py")]
    found = [f"{path.relative_to(LAKEHOUSE)}: {match.group()}" for path in programs for match in
             re.finditer(r"\b(read_table|ParquetFile|ParquetDataset)\((io\.BytesIO|open|fh?|fp|handle|buf)\b|BufferReader\((?!own\.getvalue)",
                         path.read_text())]
    expect(len(programs) > 60 and not found, f"{found}")
