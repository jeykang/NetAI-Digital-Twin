"""No policy is judged by what it was trained on."""
import json
import os
import types

import pytest

from .contracts import expect
from .test_suites import _release, adapter, folders  # noqa: F401

pytest.importorskip("grpc")
pytest.importorskip("numpy")
pytest.importorskip("pyarrow")
yaml = pytest.importorskip("yaml")


class Drives:
    """The synthetic clips, as if x-01 to x-04 were from one drive, x-05 to x-08 from the next one, and x-09 to x-12 from a third.
    `parts` says in which part of the dataset its publisher has put a clip, `gone` which clips have been withdrawn."""
    name = "synthetic"

    def __init__(self, adapter, known=True, parts=(), gone=()):  # noqa: F811
        self.adapter, self.known, self.parts, self.gone = adapter, known, dict(parts), set(gone)

    def list_clips(self):
        return [clip_id for clip_id in self.adapter.list_clips() if clip_id not in self.gone]

    def load(self, clip_id):
        return self.adapter.load(clip_id)

    def clip_info(self, clip_id):
        from scenario import ClipInfo

        return ClipInfo(drive_id=of_drive(clip_id) if self.known else None, split=self.parts.get(clip_id))


def of_drive(clip_id):
    kind, n = clip_id.split("-")
    return f"{kind}, drive {(int(n) - 1) // 4}"


def judged(data, name, clips):
    """A suite of these clips, stored."""
    import suites

    suite = suites.build(data, name, "closed_loop_tracks", clips)
    suites.save(suite)
    return suite


def why(manifest):
    return {x["clip_id"]: (x["reason"], *x["detail"]) for x in manifest["left_out"]}


# ── what stays out ───────────────────────────────────────────────────────────────────────

def test_training_and_judging_keep_apart_in_the_repository(evaluation):
    import manifests
    import suites
    from adapters import get_adapter

    for name in suites.names(suites.MANIFEST):
        manifest = suites.load(name, suites.MANIFEST)
        manifests.apart(get_adapter(manifest["dataset"]), manifest)


def test_a_drive_serves_training_or_judging(adapter, folders, monkeypatch, capsys):  # noqa: F811
    """In whichever order suites and manifests are built, and with all of its clips, also those that are not in the suite."""
    import adapters
    import manifests
    import suites

    drives = Drives(adapter)
    clips = drives.list_clips()
    judged(drives, "one", ["lead-02", "bend-07"])
    judged(drives, "two", ["lead-03", "standing-12"])
    manifest = manifests.build(drives, "train", clips, reserve=0)
    out = why(manifest)
    expect({of_drive(clip) for clip in out} == {"lead, drive 0", "bend, drive 1", "standing, drive 2"} and len(out) == 12, f"{out}")
    expect(out["lead-04"] == ("suite", "one", "two") and out["bend-05"] == ("suite", "one") and out["standing-12"] == ("suite", "two"), f"{out}")
    expect(list(manifest["clips"]) == [clip for clip in clips if clip not in out], "the others, in the order of the list")
    expect(set(manifest["suites"]) == {"one", "two"} and manifest["given_up"] == {} and not manifest["recorded"], f"{manifest['suites']}")
    suites.save(manifest)
    manifests.apart(drives, manifest)

    # a suite that comes later takes what is left, without being told
    monkeypatch.setitem(adapters.ADAPTERS, "synthetic", lambda: drives)
    build = ["build", "three", "--dataset", "synthetic", "--level", "closed_loop_tracks", "--clips"]
    suites.main([*build, "all"])
    said = capsys.readouterr().out
    three = suites.load("three")
    expect(set(three["clips"]) == set(out) and "12 of them from other drives than train" in said, said)
    manifests.apart(drives, manifest)
    with pytest.raises(SystemExit, match="no clip is left for four: all 2 listed clips, 0 of them from other drives than train"):
        suites.main([*[x if x != "three" else "four" for x in build], "lead-06,bend-01"])

    # nor is it overlooked that somebody has built one in another way
    judged(drives, "four", ["lead-05", "bend-08"])
    with pytest.raises(suites.SuiteError, match=r"train is for training and shares drives with the suite four \(lead-05\). No policy "):
        manifests.apart(drives, manifest)
    with pytest.raises(SystemExit, match="shares drives with the suite four"):
        manifests.main(["check"])
    with pytest.raises(SystemExit, match="shares drives with the suite four"):
        manifests.main(["export", "train", "--out", str(folders / "out")])
    expect(not (folders / "out").exists(), "nobody trains with that list")


@pytest.mark.parametrize("then, now", [(False, True), (True, False)])
def test_a_drive_is_recognized_by_every_name_that_it_ever_had(adapter, folders, then, now):  # noqa: F811
    """A dataset can say later which clips are from one drive, or no longer. The clips of a suite itself are always recognized, the others
    of their drives once these are known."""
    import manifests
    import suites

    data = Drives(adapter, known=then)
    suite = judged(data, "one", ["lead-02", "bend-07"])
    old = manifests.build(data, "old", ["standing-01", "standing-02"], reserve=0)
    data.known = now
    known = {"lead-01", "lead-02", "lead-03", "lead-04", "bend-05", "bend-06", "bend-07", "bend-08"} if now else {"lead-02", "bend-07"}
    manifest = manifests.build(data, "train", data.list_clips(), reserve=0)
    expect(set(why(manifest)) == known, f"{why(manifest)}")
    expect(("note" in manifest) is not now and ("note" in old) is not then, "whoever trains with it has to know")
    expect(manifests.shared(data, suite, {**manifest, "clips": {"lead-02": {"drive": "lead-02"}}}) == ["lead-02"], "one clip, two names")
    beside = {**old, "clips": {"lead-01": {"drive": of_drive("lead-01") if then else "lead-01"}}}
    expect(manifests.shared(data, suite, beside) == ["lead-02"], "both were made when the drives were known, or they are known now")
    # the same for a new suite, a listed file, and a policy that was trained with an older manifest
    suites.save(old)
    listed = folders / "listed.txt"
    listed.write_text("standing-02\n")
    for other in ("old", str(listed)):
        rest = suites.build(data, "two", "closed_loop_tracks", ["standing-01", "standing-02", "standing-03", "standing-05"], without=[other])
        gone = {"standing-01", "standing-02", "standing-03"} if now else {"standing-01", "standing-02"} if other == "old" else {"standing-02"}
        expect(set(rest["clips"]) == {"standing-01", "standing-02", "standing-03", "standing-05"} - gone, f"{other}: {list(rest['clips'])}")
    met = manifests.shared(data, judged(data, "three", ["standing-01", "standing-03", "standing-05"]), old)
    expect(met == (["standing-01", "standing-03"] if now else ["standing-01"]), f"{met}")


def test_some_drives_are_kept_back_from_every_manifest(adapter, folders):  # noqa: F811
    """They are for later suites. A policy that was trained with any manifest must not know them."""
    import manifests
    import suites

    names = [f"drive {k}" for k in range(20_000)]
    back = {share: {name for name in names if manifests.kept_back(name, share)} for share in (0.0, 0.1, 0.2, 0.5)}
    expect(not back[0.0] and back[0.1] < back[0.2] < back[0.5], "with a smaller share it is some of the same")
    for share, some in back.items():
        expect(abs(len(some) / len(names) - share) < 0.011, f"{len(some)} of {len(names)} are not {share:.0%}")
    # A suite draws clips in the order of a hash. If that were the same one, the first suites would use up what is kept back
    each = types.SimpleNamespace(clip_info=lambda clip_id: types.SimpleNamespace(drive_id=None))
    first = suites._at_random(each, names)[:4000]
    expect(abs(len(back[0.2] & set(first)) / 4000 - 0.2) < 0.02, f"{len(back[0.2] & set(first))} of the first 4000 drawn")

    drives = Drives(adapter)
    clips = drives.list_clips()
    usual, half, none = (manifests.build(drives, "train", clips, **how) for how in ({}, {"reserve": 0.5}, {"reserve": 0}))
    kept = {of_drive(clip) for clip in why(usual)}
    expect(kept == {name for name in map(of_drive, clips) if manifests.kept_back(name, 0.2)} and 0 < len(kept) < 15, f"{kept}")
    expect(set(why(usual).values()) == {("reserve",)} and not kept & {of_drive(clip) for clip in usual["clips"]}, "whole drives")
    expect(set(usual["clips"]) > set(half["clips"]) and set(none["clips"]) == set(clips), "more are kept back, or none")
    expect((usual["reserve"], half["reserve"], none["reserve"]) == (0.2, 0.5, 0), "the manifest says how many")
    # the same ones whatever else is asked for
    one = next(clip for clip in clips if of_drive(clip) not in kept)
    judged(drives, "one", [one])
    for how in ({}, {"draw": 5}, {"give_up": ["one"]}):
        some = {of_drive(clip) for clip in manifests.build(drives, "train", clips, **how)["clips"]}
        expect(some and not some & kept, f"{how}: {some & kept}")
    for share in (1, 1.5, -0.1):
        with pytest.raises(suites.SuiteError, match="cannot be kept back"):
            manifests.build(drives, "train", clips, reserve=share)


def test_what_the_publisher_keeps_for_testing_is_not_for_training(adapter, folders):  # noqa: F811
    import manifests

    parts = {"lead-01": "train", "lead-02": "val", "lead-03": "test", "lead-04": "Training", "lead-05": "alpasim", "lead-06": "mini_train", "lead-07": None}
    manifest = manifests.build(Drives(adapter, parts=parts), "train", list(parts), reserve=0)
    expect(list(manifest["clips"]) == ["lead-01", "lead-04", "lead-06", "lead-07"], f"{list(manifest['clips'])}")
    expect(why(manifest) == {"lead-02": ("publisher", "val"), "lead-03": ("publisher", "test"), "lead-05": ("publisher", "alpasim")}, f"{why(manifest)}")
    expect("3 x not for training, says the publisher (val: 1, test: 1, alpasim: 1)" in manifests._count(manifest), manifests._count(manifest))


def test_whatever_else_is_named_stays_out(adapter, folders):  # noqa: F811
    """Files with clip ids, another manifest, a suite in another place. Two files with the same name are two files."""
    import manifests
    import suites

    drives = Drives(adapter)
    files = [folders / name / "theirs.txt" for name in ("a", "b")]
    for file, clip in zip(files, ("lead-01", "bend-01")):
        file.parent.mkdir()
        file.write_text(f"{clip},test\n")
    suites.save(manifests.build(drives, "before", ["crossing-01"], reserve=0))
    elsewhere = suites.save(suites.build(drives, "far", "open_loop", ["braking-01"]), str(folders / "c"))
    manifest = manifests.build(drives, "train", drives.list_clips(), reserve=0, without=[*map(str, files), "before", elsewhere])
    expect({of_drive(clip): reason for clip, reason in why(manifest).items()} == {
        "lead, drive 0": ("without", "theirs.txt"), "bend, drive 0": ("without", "theirs.txt"), "crossing, drive 0": ("without", "before"),
        "braking, drive 0": ("without", "far")}, f"{why(manifest)}")
    expect("16 x from drives named by --without (theirs.txt: 8, far: 4, before: 4)" in manifests._count(manifest), manifests._count(manifest))
    with pytest.raises(suites.SuiteError, match="there is no suite or training manifest 'nowhere.txt', only .'before'."):
        manifests.build(drives, "train", drives.list_clips(), without=["nowhere.txt"])


def test_a_suite_is_given_up_by_name(adapter, folders):  # noqa: F811
    """One that has done its work. The clips of the others stay out all the same."""
    import manifests
    import suites

    drives = Drives(adapter)
    judged(drives, "gate", ["lead-01", "bend-01"])
    done = judged(drives, "discovery", ["lead-02", "standing-05"])
    clips = drives.list_clips()
    manifest = manifests.build(drives, "train", clips, reserve=0, give_up=["discovery"])
    expect({of_drive(clip) for clip in why(manifest)} == {"lead, drive 0", "bend, drive 0"}, f"{why(manifest)}")
    expect(manifest["given_up"] == {"discovery": done["sha256"]} and set(manifest["suites"]) == {"gate"}, f"{manifest['given_up']}")
    expect("given up for training: discovery. No policy that is trained with this can be judged by it any more" in manifests._count(manifest),
           manifests._count(manifest))
    manifests.apart(drives, manifest)
    # that holds for this suite, not for another one that gets its name
    (folders / "suites" / "discovery.json").unlink()
    judged(drives, "discovery", ["standing-06"])
    with pytest.raises(suites.SuiteError, match="shares drives with the suite discovery"):
        manifests.apart(drives, manifest)
    with pytest.raises(suites.SuiteError, match=r"\['far'\] cannot be given up: the suites of synthetic are \['discovery', 'gate'\]"):
        manifests.build(drives, "train", clips, give_up=["far", "gate"])
    judged(drives, "everything", clips)
    with pytest.raises(suites.SuiteError, match=r"none of 60 listed clips is left for training. Left out: 60 x from drives in suites \(everything: 60, "
                                                r"gate: 8, discovery: 4\). A suite that has done its work can be given up"):
        manifests.build(drives, "train", clips)


def test_suites_of_another_dataset_are_no_concern(adapter, folders):  # noqa: F811
    import manifests
    import suites

    other = {**suites.build(adapter, "other", "open_loop", ["lead-01"]), "dataset": "another"}
    suites.save({**other, "sha256": suites._hash(other)})
    manifest = manifests.build(adapter, "train", ["lead-01"], reserve=0)
    expect(list(manifest["clips"]) == ["lead-01"] and manifest["suites"] == {} and not manifests.meets(adapter, manifest), f"{manifest}")
    with pytest.raises(suites.SuiteError, match="'other'. cannot be given up: the suites of synthetic are "):
        manifests.build(adapter, "train", ["lead-01"], give_up=["other"])
    theirs = {**manifest, "name": "theirs", "dataset": "another"}
    suites.save({**theirs, "sha256": suites._hash(theirs)})
    expect(suites.handed_out("synthetic") == [] and suites.handed_out("another") == ["theirs"], "each dataset has its own")
    with pytest.raises(suites.SuiteError, match="theirs is a training manifest of another, not of synthetic"):
        suites.build(adapter, "one", "open_loop", ["lead-01"], without=["theirs"])


# ── the file ─────────────────────────────────────────────────────────────────────────────

def test_a_manifest_is_frozen_and_its_name_stands_for_nothing_else(adapter, folders):  # noqa: F811
    import manifests
    import suites

    clips = adapter.list_clips()[:20]
    judged(adapter, "one", ["bend-01"])
    first = manifests.build(adapter, "train", clips)
    path = suites.save(first)
    expect(suites.load("train", suites.MANIFEST) == suites.load(path, None) == first and suites.save(first) == path, "it does not come back")
    expect(manifests.build(adapter, "train", clips) == first and path == str(folders / "manifests" / "train.json"), "the same clips, another manifest")
    text = open(path).read()
    for old, new in (('"lead-01": {', '"bend-01": {'), ('"recorded": false', '"recorded": true'), ('"given_up": {}', '"given_up": {"one": "x"}')):
        expect(text.count(old) == 1, old)
        with open(path, "w") as fh:
            fh.write(text.replace(old, new))
        with pytest.raises(suites.SuiteError, match="has been edited.*Build a training manifest with another name"):
            suites.load("train", suites.MANIFEST)
    with open(path, "w") as fh:
        fh.write(text)
    with pytest.raises(suites.SuiteError, match="has other clips. A training manifest is never edited"):
        suites.save(manifests.build(adapter, "train", clips[:-1]))
    # one name, one thing: `--without train` has to mean the same tomorrow
    with pytest.raises(suites.SuiteError, match="a training manifest is called train already"):
        judged(adapter, "train", ["bend-02"])
    with pytest.raises(suites.SuiteError, match="a suite is called one already"):
        suites.save(manifests.build(adapter, "one", clips))
    expect(suites.names() == ["one"] and suites.names(suites.MANIFEST) == ["train"] and suites.names(None) == ["one", "train"], f"{suites.names(None)}")
    for name, what, says in (("train", suites.SUITE, "there is no suite 'train', only .'one'."), ("one", suites.MANIFEST, "no training manifest 'one'"),
                             (path, suites.SUITE, "is a training manifest, not a suite"), (suites.save(suites.load("one")), suites.MANIFEST, "is a suite, not a")):
        with pytest.raises(suites.SuiteError, match=says):
            suites.load(name, what)


def test_a_manifest_says_what_the_release_knows_about_its_clips(adapter, folders):  # noqa: F811
    import manifests
    import suites

    gold = {f"lead-{k:02d}": 11_000_000 + k for k in range(1, 13)}
    release = _release(gold, {f"bend-{k:02d}": None for k in range(1, 13)})
    judged(adapter, "one", ["lead-01"])
    manifest = manifests.build(adapter, "train", "gold", release=release, reserve=0, title="the first one")
    expect(list(manifest["clips"]) == sorted(gold)[1:] and manifest["title"] == "the first one", f"{list(manifest['clips'])}")
    expect((manifest["release"], manifest["release_sha256"], manifest["chosen"]) == ("2027-01", release["sha256"], "all 12 clips in Gold"), f"{manifest}")
    expect(manifest["clips"]["lead-02"] == {"drive": "lead-02", "gold": True, "why": "traffic", "difficulty": 0.9, "traffic": 0.9, "perception": 0.1,
                                            "peak_us": 11_000_002}, f"{manifest['clips']['lead-02']}")
    others = manifests.build(adapter, "others", "control", release=release, reserve=0)
    expect(len(others["clips"]) == 12 and others["clips"]["bend-01"]["gold"] is False and "peak_us" not in others["clips"]["bend-01"], f"{others['clips']}")
    expect(others["chosen"] == "all 12 clips outside Gold" and "release" not in manifests.build(adapter, "listed", ["lead-02"], reserve=0), "from a list")

    # some of them: the same ones every time, and one of each drive first
    drives = Drives(adapter)
    drawn = manifests.build(drives, "train", "all", release=release, reserve=0, draw=6)
    expect(len({of_drive(clip) for clip in drawn["clips"]}) == 5 and drawn["chosen"] == "6 drawn from 24 clips of the release", f"{list(drawn['clips'])}")
    more = manifests.build(drives, "train", "all", release=release, reserve=0, draw=9)
    expect(list(more["clips"])[:6] == list(drawn["clips"]) and set(why(drawn)) == {"lead-01", "lead-02", "lead-03", "lead-04"}, f"{list(more['clips'])}")
    for how, says in (({"draw": 21}, r"20 of 24 clips of the release are left for training, not 21. Left out: 4 x from drives in suites \(one: 4\)"),
                      ({"draw": 0}, "0 clips cannot be drawn")):
        with pytest.raises(suites.SuiteError, match=says):
            manifests.build(drives, "train", "all", release=release, reserve=0, **how)
    with pytest.raises(suites.SuiteError, match="a clip is listed twice"):
        manifests.build(adapter, "train", ["lead-02", "lead-02"])


def test_the_light_is_in_it_if_the_dataset_says_when_and_where(adapter, folders):  # noqa: F811
    import manifests
    import suites
    from scenario import ClipInfo

    class Dated(Drives):
        when = "2027-06-21T13:00:00"

        def clip_info(self, clip_id):
            return ClipInfo(recorded_at=self.when if clip_id == "lead-01" else None, country="Germany")

    dated = Dated(adapter)
    manifest = manifests.build(dated, "train", ["lead-01", "lead-02"], reserve=0)
    expect(manifest["clips"] == {"lead-01": {"drive": "lead-01", "condition": "day"}, "lead-02": {"drive": "lead-02"}}, f"{manifest['clips']}")
    dated.when = "noon"
    with pytest.raises(suites.SuiteError, match="lead-01: "):
        manifests.build(dated, "train", ["lead-01", "lead-02"], reserve=0)


def test_the_training_code_gets_what_is_still_there(adapter, folders):  # noqa: F811
    """Clips are withdrawn now and then. The manifest stays as it is, but nobody is told to train on them."""
    pq = pytest.importorskip("pyarrow.parquet")
    import manifests
    import selection
    import suites

    data = Drives(adapter, gone=["lead-02", "standing-01"])
    release = _release({"lead-01": None, "lead-02": 11_000_000, "lead-03": None, "standing-01": 12_000_000, "standing-02": None})
    manifest = manifests.build(data, "train", "gold", release=release, reserve=0)
    expect(why(manifest) == {"lead-02": ("absent",), "standing-01": ("absent",)} and "2 x not in the dataset here" in manifests._count(manifest), f"{why(manifest)}")
    expect(manifests.export(data, manifest, str(folders / "out")) == [], "all of them are there")
    table = pq.read_table(folders / "out" / "train.parquet")
    expect({name: str(kind).split(" ('")[0] for name, kind in zip(table.schema.names, table.schema.types)} == {
        **dict.fromkeys(("manifest", "manifest_sha256", "dataset", "clip_id", "drive_id", "condition", "why"), "string"), "gold": "bool",
        **dict.fromkeys(("difficulty", "traffic", "perception"), "double"), "peak_us": "int64", "failed_by": "map<string, int64"}, f"a column without a value has a type, too: {table.schema}")
    expect(table.to_pylist()[1] == {"manifest": "train", "manifest_sha256": manifest["sha256"], "dataset": "synthetic", "clip_id": "lead-03",
                                    "drive_id": "lead, drive 0", "condition": None, "gold": True, "why": "traffic", "difficulty": 0.9, "traffic": 0.9,
                                    "perception": 0.1, "peak_us": None, "failed_by": None}, f"{table.to_pylist()[1]}")
    # materialize.py copies the files of these clips. It reads both
    text, parquet = str(folders / "out" / "train.txt"), str(folders / "out" / "train.parquet")
    for files in ((text, None), (None, parquet)):
        asked = types.SimpleNamespace(clips_file=files[0], clips_from_parquet=files[1], rank_col=None, top_frac=None, limit=None)
        expect(selection.select_clips(asked) == ["lead-01", "lead-03", "standing-02"], f"{files}")

    data.gone.add("lead-03")
    expect(manifests.export(data, manifest, str(folders / "out")) == ["lead-03"], "it has been withdrawn since")
    expect(open(text).read() == "lead-01\nstanding-02\n" and pq.read_table(parquet)["clip_id"].to_pylist() == ["lead-01", "standing-02"], "it is left out")
    data.gone.update(data.adapter.list_clips())
    with pytest.raises(suites.SuiteError, match="none of the 3 clips of train is in the dataset here"):
        manifests.export(data, manifest, str(folders / "out"))
    with pytest.raises(suites.SuiteError, match="none of 5 clips in Gold is left for training. Left out: 5 x not in the dataset here$"):
        manifests.build(data, "train", "gold", release=release)


def test_the_commands_say_what_they_did(folders, capsys, monkeypatch):
    import adapters
    import manifests
    import suites

    path, listed = folders / "2027-01.json", folders / "trained_on.txt"
    path.write_text(json.dumps(_release({f"lead-{k:02d}": None for k in range(1, 13)}, {"bend-01": None})))
    listed.write_text("lead-01\nlead-11\nsomewhere-else\n")

    def said(program, *arguments):
        program.main(list(map(str, arguments)))
        return capsys.readouterr().out

    expect(said(manifests, "check") == "there is no training manifest\n", "silence would sound like good news")
    said(suites, "build", "gate", "--release", path, "--level", "closed_loop_tracks", "--clips", "lead-01,lead-02")
    said(suites, "build", "found", "--release", path, "--level", "closed_loop_tracks", "--clips", "lead-03")
    out = said(manifests, "build", "train", "--release", path, "--clips", "gold", "--give-up", "found", "--without", listed, "--reserve", "0", "--title", "first")
    sha, title = (suites.load("train", suites.MANIFEST)[k] for k in ("sha256", "title"))
    expect(title == "first", title)
    expect(out == f"train: 9 clips from 9 drives, for training, synthetic, sha256 {sha[:12]}\n"
                  f"  from the Gold release 2027-01 (sha256 {json.loads(path.read_text())['sha256'][:12]})\n  all 12 clips in Gold\n"
                  "  left out: 2 x from drives in suites (gate: 2), 1 x from drives named by --without (trained_on.txt: 1)\n"
                  "  given up for training: found. No policy that is trained with this can be judged by it any more\n"
                  f"wrote {folders / 'manifests' / 'train.json'}\n", out)
    out = said(manifests, "build", "few", "--dataset", "synthetic", "--clips", "all", "--draw", 4)
    expect("few: 4 clips from 4 drives" in out and "4 drawn from 60 listed clips" in out and "x kept back for later suites" in out, out)

    # what somebody else has trained on is only written down. It keeps no clip from anybody
    out = said(manifests, "record", "theirs", "--dataset", "synthetic", "--clips", listed, "--title", "as they say")
    expect("theirs: 3 clips from 3 drives, which a policy was trained on, synthetic" in out and "3 listed clips" in out, out)
    expect("1 of its 3 clips is not in the dataset here\nwrote " in out, f"so that a wrong list is noticed: {out}")
    theirs = suites.load("theirs", suites.MANIFEST)
    expect(theirs["title"] == "as they say" and theirs["recorded"] and list(theirs["clips"]) == ["lead-01", "lead-11", "somewhere-else"] and theirs["left_out"] == [], f"{theirs}")
    expect(sorted(suites.handed_out("synthetic")) == ["few", "train"], f"{suites.handed_out('synthetic')}")
    out = said(manifests, "check")
    expect("theirs: 3 clips" in out and "1 of its 3 clips is not in the dataset here\n  shares drives with the suite gate (lead-01)" in out, out)
    expect("train: 9 clips" in out and "shares no drive with a suite that judges policies and was not given up for it\n" in out, out)
    out = said(manifests, "check", "few")
    expect("few: 4 clips" in out and "shares no drive with a suite that judges policies\n" in out and "train" not in out.replace("for training", ""), out)
    # but a suite can be built without it
    out = said(suites, "build", "fresh", "--release", path, "--level", "closed_loop_tracks", "--clips", "lead-01,lead-02,lead-11", "--without", "theirs,train")
    expect("all 3 listed clips, 1 of them from other drives than theirs, train, few" in out, out)

    out = said(manifests, "export", "train", "--out", folders / "out")
    expect(len((folders / "out" / "train.txt").read_text().split()) == 9 and "train: 9 clips" in out and "not in" not in out, out)
    monkeypatch.setitem(adapters.ADAPTERS, "synthetic", lambda: Drives(adapters.SyntheticAdapter(), known=False, gone=["lead-04"]))
    out = said(manifests, "export", "train", "--out", folders / "out")
    expect("1 of its 9 clips is not in the dataset here, and not in what was written" in out, out)
    listed.write_text("")
    for wrong, says in ((["record", "empty", "--dataset", "synthetic", "--clips", listed], "no clip is listed"),
                        (["build", "train", "--release", path, "--clips", "gold"], "exists and has other clips"),
                        (["build", "no", "--dataset", "synthetic", "--clips", "gold"], "'gold' is no list of clips|none of 1 listed clips is left"),
                        (["export", "gate", "--out", folders], "there is no training manifest 'gate'")):
        with pytest.raises(SystemExit, match=says):
            manifests.main(list(map(str, wrong)))


# ── the policies that were trained with it ───────────────────────────────────────────────

@pytest.fixture
def trained(folders, monkeypatch):
    """`trained(name, manifests)`: from now on, the sheet of this policy says that it was trained with these. The sheets are copies."""
    import shutil

    import registry

    shutil.copytree(registry.SHEETS, folders / "registry")
    monkeypatch.setattr(registry, "SHEETS", str(folders / "registry"))

    def write(name, manifests, trained_on=("something",)):
        path = folders / "registry" / "policies" / f"{name}.yaml"
        sheet = {**yaml.safe_load(path.read_text()), "trained_on": list(trained_on), "manifests": manifests}
        path.write_text(yaml.safe_dump(sheet))
        return registry.policy(name)
    return write


def test_a_sheet_names_the_manifests_of_a_policy(trained):
    import registry

    before = registry.fingerprint(registry.policy("route_idm"))
    sheet = trained("route_idm", {"synthetic": ["train", "theirs"], "nvidia_physicalai_av": []})
    expect(sheet["manifests"] == {"synthetic": ["train", "theirs"], "nvidia_physicalai_av": []}, f"{sheet['manifests']}")
    expect(registry.fingerprint(sheet) == before, "to learn what a policy was trained on does not make it another one")
    expect(registry.policy("constant_velocity")["manifests"] == {}, "most were trained with none")
    for wrong, says in (({"nvidia": ["train"]}, r"route_idm.yaml, manifests: there is no dataset \['nvidia'\], only \['nvidia_physicalai_av', 'synthetic'\]"),
                        ({"synthetic": "train"}, "'train' is no list"), (["train"], "is no table"), ({"synthetic": [1]}, "1 is not str")):
        with pytest.raises(registry.SheetError, match=says):
            trained("route_idm", wrong)
    with pytest.raises(registry.SheetError, match="names training manifests, and `trained_on` says that it was not trained"):
        trained("route_idm", {"synthetic": ["train"]}, trained_on=())


def test_a_run_says_how_much_of_its_suite_the_policy_knows(adapter, folders, trained, monkeypatch):  # noqa: F811
    import evaluator
    import manifests
    import run_suite
    import suites

    suite = suites.build(adapter, "three", "open_loop", ["lead-01", "bend-01", "standing-01"])
    suites.save(suite)
    suites.save(manifests.build(adapter, "train", ["lead-01", "lead-02"], reserve=0, give_up=["three"]))
    suites.save(manifests.record(adapter, "theirs", ["bend-01", "lead-01", "crossing-01"]))
    suites.save(manifests.build(adapter, "elsewhere", ["crossing-02"], reserve=0))

    def told():
        done = run_suite.run(suite, "constant_velocity", runs=str(folders / "runs"))
        with open(os.path.join(done["folder"], "run.json")) as fh:
            expect(json.load(fh)["remarks"] == done["remarks"], "what is stored is not what is said")
        return done["run_id"], [remark for remark in done["remarks"] if "trained on" in remark]

    first, remarks = told()
    expect(remarks == [], f"it was trained with nothing: {remarks}")
    # Somebody finds out later. That is no other run, and nothing has to be scored again, but whoever reads it is told
    monkeypatch.setattr(evaluator, "score_decision", lambda *a, **k: pytest.fail("it runs again"))
    for names, says in ((["elsewhere"], None), (["elsewhere", "train"], "1 of the 3 clips in three, or on others from the same drives (training manifest train)"),
                        (["train", "theirs", "elsewhere"],
                         "2 of the 3 clips in three, or on others from the same drives (training manifests train, theirs)")):
        trained("constant_velocity", {"synthetic": names, "nvidia_physicalai_av": ["not here"]})
        again, remarks = told()
        expect(again == first and remarks == ([f"trained on {says}. How it does there says little about other clips"] if says else []), f"{names}: {remarks}")
    trained("constant_velocity", {"synthetic": ["train", "lost"]})
    with pytest.raises(suites.SuiteError, match="constant_velocity was trained with lost, says its sheet, and nobody can tell what it knows of three: "
                                                "there is no training manifest 'lost'"):
        told()
    foreign = {**manifests.build(adapter, "foreign", ["lead-01"], reserve=0, give_up=["three"]), "dataset": "another"}
    suites.save({**foreign, "sha256": suites._hash(foreign)})
    trained("constant_velocity", {"synthetic": ["foreign"]})
    with pytest.raises(suites.SuiteError, match="trained with foreign on synthetic, says its sheet, but that is a training manifest of another"):
        told()


def test_no_verdict_rests_on_what_a_policy_was_trained_on(adapter, folders, trained):  # noqa: F811
    """Neither for the new policy nor for the old one, neither in the suite nor in the screen or the control."""
    import compare_suites
    import gate
    import manifests
    import suites

    clips = {"busy": [f"braking-{k:02d}" for k in range(1, 5)], "quiet": [f"lead-{k:02d}" for k in range(1, 5)], "screen": ["bend-01", "bend-02"]}
    for name, some in clips.items():
        suites.save(suites.build(adapter, name, "open_loop" if name == "screen" else "closed_loop_tracks", some))
    for name, some in clips.items():
        suites.save(manifests.record(adapter, f"of-{name}", [*some[:1], "standing-01"]))
    suites.save(manifests.build(adapter, "fair", ["standing-01"], reserve=0))

    def asked(program, **terms):
        path = folders / "mine.yaml"
        path.write_text(yaml.safe_dump({"name": "mine", "suite": "busy", **terms}))
        return program.load(str(path))

    def question(program):
        return asked(gate, baseline="constant_velocity", candidate="route_idm", screen="screen", margin={"failed": 0.1, "score": 0.05}) \
            if program is gate else asked(compare_suites, control="quiet", policy="route_idm", margin=0.1)

    for policy, manifest, program, says in (
            ("route_idm", "of-busy", gate, "route_idm was trained on 1 of the 4 clips in busy, or on others from the same drives .training manifest of-busy.. So "),
            ("route_idm", "of-screen", gate, "route_idm was trained on 1 of the 2 clips in screen"),
            ("constant_velocity", "of-busy", gate, "constant_velocity was trained on 1 of the 4 clips in busy"),
            ("constant_velocity", "of-screen", gate, "constant_velocity was trained on 1 of the 2 clips in screen"),
            ("route_idm", "of-busy", compare_suites, "route_idm was trained on 1 of the 4 clips in busy"),
            ("route_idm", "of-quiet", compare_suites, "route_idm was trained on 1 of the 4 clips in quiet")):
        trained(policy, {"synthetic": ["fair", manifest]})
        with pytest.raises(compare_suites.registered.TermsError, match=f"mine.yaml: {says}"):
            question(program)
        trained(policy, {"synthetic": ["fair"]})
        expect(question(program)["name"] == "mine", f"{policy} knows nothing of it")
    trained("route_idm", {"synthetic": ["of-quiet"]})
    expect(question(gate)["name"] == "mine", "that suite has no part in the question")
