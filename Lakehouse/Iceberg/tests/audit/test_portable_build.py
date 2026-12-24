"""The portable copy of the demo wall replaces an earlier copy, and never anybody's other files."""
import json
import shutil
import subprocess
import sys

import pytest

from .contracts import LAKEHOUSE, expect


@pytest.fixture
def wall(tmp_path):
    """A repository with the wall's own files and a library of two extracted clips."""
    source = tmp_path / "repo" / "demo_wall"
    for part in ("css", "js", "assets"):
        shutil.copytree(LAKEHOUSE / "demo_wall" / part, source / part,
                        ignore=shutil.ignore_patterns("clips", "media"))
    for name in ("build_portable.py", "index.html"):
        shutil.copy2(LAKEHOUSE / "demo_wall" / name, source / name)
    clips = source / "assets" / "clips"
    clips.mkdir()
    for clip in ("a", "b"):
        (clips / f"{clip}.jpg").write_bytes(b"frame")
        (clips / f"{clip}.bin").write_bytes(b"cloud")
    (clips / "manifest.json").write_text(json.dumps({"clips": [{"id": "a"}, {"id": "b"}]}))
    return source


def _build(wall, *args):
    return subprocess.run([sys.executable, str(wall / "build_portable.py"), *map(str, args)],
                          cwd=wall.parent, capture_output=True, text=True, timeout=60)


def _files(folder):
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _is_build(folder):
    return all((folder / name).is_file() for name in (
        "index.html", "js/app.js", "assets/clips/manifest.js", "assets/clips/a.cloud.js", "README_PORTABLE.txt"))


def test_portable_build_never_deletes_other_files(wall, tmp_path):
    """--out names a folder that the build empties first, so one with other files in it must be refused."""
    documents = tmp_path / "documents"
    (documents / "thesis").mkdir(parents=True)
    (documents / "thesis" / "chapter.tex").write_text("years of work")
    website = tmp_path / "website"               # same names as a build, but none of its README
    (website / "css").mkdir(parents=True)
    (website / "index.html").write_text("my page")
    (website / "css" / "style.css").write_text("my style")
    stick = tmp_path / "stick"                   # a copy of the wall next to other files
    expect(_build(wall, "--no-extract", "--out", stick).returncode == 0, "a new folder is refused")
    (stick / "photos").mkdir()
    (stick / "photos" / "me.jpg").write_bytes(b"me")
    single = tmp_path / "notes.txt"
    single.write_text("a file")

    for target in (documents, website, stick, wall):
        before = _files(target)
        run = _build(wall, "--no-extract", "--out", target)
        expect(_files(target) == before, f"{target.name}: the build deleted or changed files that are not its own")
        expect(run.returncode != 0 and str(target) in run.stderr and "--out" in run.stderr
               and "Traceback" not in run.stderr, f"{target.name}: not refused with a message: {run.stderr!r}")
    run = _build(wall, "--no-extract", "--out", single)
    expect(run.returncode != 0 and single.read_text() == "a file" and "Traceback" not in run.stderr,
           f"a file as output folder: {run.stderr!r}")


def test_portable_build_replaces_an_earlier_build(wall, tmp_path):
    """A new, an empty and an earlier build's folder are fine, and so is the default one, whatever is in it."""
    new, empty, default = tmp_path / "new", tmp_path / "empty", wall.parent / "demo_wall_portable"
    empty.mkdir()
    default.mkdir()
    (default / "leftover.txt").write_text("x")
    for target, args in ((new, ("--out", new)), (empty, ("--out", empty)), (default, ())):
        for attempt in ("first", "second"):
            run = _build(wall, "--no-extract", *args)
            expect(run.returncode == 0 and _is_build(target), f"{target.name}, {attempt} build: {run.stderr!r}")
            (target / "assets" / "clips" / "old.jpg").write_bytes(b"a clip that the library no longer has")
        _build(wall, "--no-extract", *args)
        expect(not (target / "assets" / "clips" / "old.jpg").exists(), f"{target.name}: kept a file of the earlier build")
    expect(not (default / "leftover.txt").exists(), "the default folder is not replaced")


def test_interrupted_portable_build_can_be_repeated(wall, tmp_path):
    """A build that stops half-way leaves a folder that the next one still recognises as a build."""
    target = tmp_path / "wall"
    script = wall / "js" / "app.js"
    for state in ("in a new folder", "over a complete build"):
        script.rename(wall / "app.js")           # the copying stops at this file
        expect(_build(wall, "--no-extract", "--out", target).returncode != 0, "the build did not stop")
        (wall / "app.js").rename(script)
        run = _build(wall, "--no-extract", "--out", target)
        expect(run.returncode == 0 and _is_build(target), f"interrupted {state}, then refused: {run.stderr!r}")


def test_portable_build_refuses_before_it_extracts(wall, tmp_path):
    """Extracting more clips takes hours, so a folder that cannot be used is reported before it starts."""
    documents = tmp_path / "documents"
    documents.mkdir()
    (documents / "letter.txt").write_text("dear reader")
    extractor = tmp_path / "python"
    extractor.write_text(f"#!/bin/sh\ntouch '{tmp_path}/extracted'\n")
    extractor.chmod(0o755)
    run = _build(wall, "--clips", "5", "--python", extractor, "--out", documents)
    expect(run.returncode != 0 and (documents / "letter.txt").exists(), f"not refused: {run.stderr!r}")
    expect(not (tmp_path / "extracted").exists(), "the extraction ran although the output folder is refused")
    expect(_build(wall, "--clips", "5", "--python", extractor).returncode == 0 and (tmp_path / "extracted").exists(),
           "the extraction does not run for a folder that can be used")
