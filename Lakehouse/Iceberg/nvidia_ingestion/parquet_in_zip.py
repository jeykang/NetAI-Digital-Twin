"""Reads Parquet files that lie in a ZIP archive."""
from __future__ import annotations

import shutil
import zipfile
from typing import Optional, Sequence, Union

import pyarrow as pa
import pyarrow.parquet as pq


def read_from_zip(archive: zipfile.ZipFile, member: Union[str, zipfile.ZipInfo],
                  columns: Optional[Sequence[str]] = None) -> pa.Table:
    """The table in one member of the archive. A column that is not there is an error.

    Do not put the member into a BytesIO and that into read_table(): 2 to 7% of the processes that ended soon
    after it were aborted, with their work done and the exit code 134 ("terminate called without an active
    exception"; PyArrow 24 to 27, Python 3.12). Probably one of Arrow's threads still holds the BytesIO and
    gives it back when the interpreter is already going down. When Arrow reads from memory of its own, as here,
    none of 1,500 processes was aborted. An open file and pandas.read_parquet(path), which opens one, have the
    same problem; pq.read_table(path) does not."""
    own = pa.BufferOutputStream()
    with archive.open(member) as packed:
        shutil.copyfileobj(packed, own)
    return pq.read_table(pa.BufferReader(own.getvalue()), columns=columns)
