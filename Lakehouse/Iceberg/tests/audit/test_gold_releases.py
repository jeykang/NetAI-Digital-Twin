"""A Gold release stays what it was, whatever happens to Gold afterwards."""
import contextlib
import json
import subprocess
import types
from pathlib import Path

import pytest

from .contracts import LAKEHOUSE, expect

pytest.importorskip("pyspark.sql")
from .test_gold_any_dataset import CLIPS, dataset, pipeline  # noqa: E402,F401  (fixtures)

AXES = {        # the clip: rank of its traffic, rank of its perception, moment with the heaviest traffic
    "busy": (0.95, 0.1, 9_000_000), "dark": (0.1, 0.95, None), "busy-and-dark": (0.95, 0.92, 4_000_000),
    "a-bit-of-both": (0.7, 0.7, 12_000_000), **{f"easy-{i}": (0.05 * i, 0.1, None) for i in range(6)}}


@pytest.fixture
def gold(view_catalog, tmp_path, monkeypatch):
    """Gold of a dataset called `town`, whose scores a test sets, and the release program."""
    from nvidia_ingestion import release_gold
    from nvidia_ingestion.edge_case_scorer import SCORE_SCHEMA, EdgeCaseScorer, MetadataBackend

    spark, config = view_catalog
    config.nvidia.dataset = "town"
    where = f"{config.spark_catalog_name}.{config.nvidia.namespace_gold}"
    spark.createDataFrame([(clip,) for clip in AXES], "clip_id string").writeTo(
        f"{config.spark_catalog_name}.{config.nvidia.namespace_silver}.Clip").using("iceberg").create()

    def score(axes=AXES, top_pct=30.0, uncovered=(), when="2027-01-02T03:04:05", axis="camera", failures=(), **how):
        rows = []           # with the lidar, the clips that are hard to see are the easy ones, and the other way round
        for clip, (traffic, perception, peak) in axes.items():
            camera, lidar = (1 - (1 - traffic) * (1 - seen) for seen in (perception, 1 - perception))
            rows.append((clip, camera, camera, lidar, camera, None, "metadata", "{}", when, clip not in uncovered,
                         traffic, perception, 1 - perception, peak))
        scorer = EdgeCaseScorer(spark, config, MetadataBackend())
        scorer.signals, scorer.failures = {".conflict/a.parquet": "0" * 64}, dict(failures)
        return scorer.build_gold_subset(spark.createDataFrame(rows, SCORE_SCHEMA), top_pct=top_pct, gold_axis=axis, **how)

    def rows(table, **only):
        found = [row.asDict() for row in spark.table(f"{where}.{table}").collect()]
        return [row for row in found if all(row[key] == value for key, value in only.items())]

    def forget():
        catalog, namespace = where.split(".")
        spark.sql(f"CALL {catalog}.system.expire_snapshots(table => '{namespace}.clip_scores', "
                  "older_than => TIMESTAMP '2099-01-01 00:00:00', retain_last => 1)")
        spark.catalog.refreshTable(f"{where}.clip_scores")

    def command(*arguments):
        monkeypatch.setattr(release_gold, "build_spark_session", lambda *_a, **_k: spark)
        monkeypatch.setattr(release_gold, "dataset_config", lambda *_a, **_k: config)
        monkeypatch.setattr(spark, "stop", lambda: None)
        release_gold.main([*arguments, "--dataset", "town", "--out", str(tmp_path / "out")])

    def refused(name, what=release_gold.make):
        with pytest.raises(release_gold.ReleaseError) as refusal:
            what(spark, config, name)
        return str(refusal.value)

    def clips():
        return {row["clip_id"] for row in rows("Clip")}

    return types.SimpleNamespace(
        spark=spark, config=config, where=where, scores=f"{where}.clip_scores", score=score, rows=rows, clips=clips, forget=forget,
        command=command, refused=refused, make=lambda name: release_gold.make(spark, config, name),
        read=lambda name: release_gold.read(spark, config, name), out=tmp_path / "out" / "town")


HARDEST = {"busy", "dark", "busy-and-dark", "a-bit-of-both"}


def test_a_release_keeps_its_clips_when_gold_moves_on(gold):
    gold.score()
    expect(gold.clips() == HARDEST, f"test setup: {gold.clips()}")
    first = gold.make("2027-01")
    old = {row["clip_id"]: row for row in gold.rows("clip_scores")}

    gold.score({clip: (1 - traffic, 0.5, 1) for clip, (traffic, *_) in AXES.items()}, top_pct=50.0, when="2027-02-02T00:00:00")
    gold.forget()
    now = gold.clips()
    expect("easy-0" in now and "busy" not in now, f"test setup: {now}")
    expect(gold.spark.table(f"{gold.scores}.snapshots").count() <= 3, "test setup: no snapshot has expired")
    expect(gold.read("2027-01") == first, "another release than before")
    expect({clip["clip_id"] for clip in first["clips"] if clip["gold"]} == HARDEST, f"{first['clips']}")
    under_tag = gold.spark.sql(f"SELECT * FROM {gold.scores} VERSION AS OF '2027-01'").collect()
    expect({row.clip_id: row.asDict() for row in under_tag} == old, "the scores that the release was made from")

    second = gold.make("2027-02")
    expect({clip["clip_id"] for clip in second["clips"] if clip["gold"]} == now, f"{second['clips']}")
    expect(gold.read("2027-01") == first and gold.read("2027-02") == second, "a release has changed another")
    expect((first["scored_at"], second["scored_at"]) == ("2027-01-02T03:04:05", "2027-02-02T00:00:00"), "when they were scored")
    expect(sorted(row["release"] for row in gold.rows("release")) == ["2027-01", "2027-02"], f"{gold.rows('release')}")


def test_a_release_says_where_its_clips_come_from(gold):
    from nvidia_ingestion.edge_case_scorer import scoring_code

    gold.score(uncovered=["easy-5"], top_pct=40)        # a whole number, which the table stores as 40.0
    release = gold.make("a")
    clips = {clip["clip_id"]: clip for clip in release["clips"]}
    expect(list(clips) == sorted(set(AXES) - {"easy-5"}), f"a clip without a signal could not have been chosen: {list(clips)}")
    expect({clip: about["why"] for clip, about in clips.items() if about["gold"]} == {
        "busy": "traffic", "dark": "perception", "busy-and-dark": "either", "a-bit-of-both": "both"}, f"{clips}")
    expect(all(about["why"] is None for clip, about in clips.items() if clip not in HARDEST), "a reason without being in Gold")
    expect({clip: (about["traffic"], about["perception"], about["peak_us"]) for clip, about in clips.items()}
           == {clip: AXES[clip] for clip in clips}, f"{clips}")
    snapshot = gold.spark.sql(f"SELECT snapshot_id FROM {gold.scores}.refs WHERE name = 'main'").first().snapshot_id
    expect({key: release[key] for key in ("release", "dataset", "snapshot_id", "backend", "axis", "top_pct", "scored", "covered",
                                          "gold", "signals", "code")} == {
        "release": "a", "dataset": "town", "snapshot_id": snapshot, "backend": "metadata", "axis": "camera", "top_pct": 40.0,
        "scored": 10, "covered": 9, "gold": 4, "signals": {".conflict/a.parquet": "0" * 64}, "code": scoring_code()}, f"{release}")
    expect(release["threshold"] == min(about["difficulty"] for about in clips.values() if about["gold"]), f"{release['threshold']}")

    gold.score(axis="lidar")
    release = gold.make("b")
    clips = {clip["clip_id"]: clip for clip in release["clips"]}
    expect(release["axis"] == "lidar" and {clip: about["perception"] for clip, about in clips.items()}
           == {clip: 1 - perception for clip, (_, perception, _) in AXES.items()}, f"{clips}")
    expect({clip for clip, about in clips.items() if about["gold"]} == gold.clips() != HARDEST, f"{gold.clips()}")


def test_failures_never_get_more_than_their_share_of_gold():
    from fractions import Fraction

    from nvidia_ingestion.edge_case_scorer import places_for_failures

    for hardest in (1, 8, 9, 10, 90, 99, 997, 3_174, 35_773):
        for pct in (0, 0.3, 0.5, 5, 10, 30, 50, 90, 98.6, 99.9):
            places = places_for_failures(hardest, pct)
            for more, fits in ((0, True), (1, False)):
                share = Fraction(100 * (places + more), hardest + places + more)
                expect((share <= Fraction(str(pct))) == fits, f"{places} + {more} places beside {hardest} are {float(share):.3f}%, not {pct}%")
    expect([places_for_failures(*x) for x in ((3_174, 10), (90, 10), (89, 10), (0, 10))] == [352, 10, 9, 0], "of 3,174, 90, 89 and none")
    for pct in (100, -1, float("nan"), 250):
        with pytest.raises(ValueError, match="of Gold: it takes a number from 0 to below 100"):
            places_for_failures(10, pct)


def test_a_share_for_failures_that_is_none_is_refused_before_anything_is_scored(monkeypatch):
    """Nobody should wait for the scores to learn it."""
    from nvidia_ingestion import edge_case_scorer

    monkeypatch.setattr(edge_case_scorer, "build_spark_session", lambda *_a, **_k: pytest.fail("Spark has been started"))
    for wrong in (100, -1, float("nan")):
        with pytest.raises(ValueError, match="of Gold: it takes a number from 0 to below 100"):
            edge_case_scorer.run_gold_scoring(failures_pct=wrong)


def test_policies_take_turns():
    """So that one that fails everywhere does not take all places."""
    from nvidia_ingestion.edge_case_scorer import failures_in_turn

    failures = {"often": dict.fromkeys(["gold", "a", "b", "c", "d"]), "seldom": {"e": 1, "b": 2, "f": None}, "never": {}}
    expect(failures_in_turn(failures, set("abcdef")) == ["a", "e", "b", "c", "f", "d"], f"{failures_in_turn(failures, set('abcdef'))}")
    expect(failures_in_turn(failures, {"d", "f"}) == ["d", "f"] and failures_in_turn({}, {"a"}) == [], "those that are left")


FOUND = {"fast": {"easy-1": 7_000_000, "easy-0": 8_000_000, "easy-5": 9_000_000},           # in the order in which they get places
         "slow": {"easy-3": 5_000_000, "busy": 6_000_000, "easy-1": None, "easy-2": 4_000_000, "somewhere-else": 1}}


def test_clips_in_which_policies_fail_get_places_of_their_own_in_gold(gold, capsys):
    """easy-5 has no signal and busy is among the hardest. So the turns go to easy-1, easy-3, easy-0 and easy-2, and two of them get places."""
    gold.score(uncovered=["easy-5"], top_pct=40.0)
    before = {row["clip_id"]: row for row in gold.rows("clip_scores")}
    expect(gold.clips() == HARDEST and all((row.pop("failed_by"), row.pop("gold_for_failure")) == (None, False) for row in before.values()), f"{before}")
    plain = gold.make("plain")
    expect((plain["failures"], plain["failures_pct"]) == (0, 10.0) and all(clip["failed_by"] is None for clip in plain["clips"]), f"{plain}")

    capsys.readouterr()
    results = gold.score(uncovered=["easy-5"], top_pct=40.0, failures=FOUND, failures_pct=40.0)
    said = capsys.readouterr().out
    expect(gold.clips() == HARDEST | {"easy-1", "easy-3"} and results["Clip"] == 6, f"{gold.clips()}")
    expect("Clips in which policies failed: 7 (fast 3, slow 5). Already in Gold: 1. Given one of the 2 places for failures (at most 40% of Gold): 2. "
           "Left without one: 2. Not among the covered clips: 2\n" in said and "Gold clips (camera): 6 (of 9 sensor-covered), 2 of them only because a policy failed there" in said, said)
    now = {row["clip_id"]: row for row in gold.rows("clip_scores")}
    of_failures = {clip: (row.pop("failed_by"), row.pop("gold_for_failure")) for clip, row in now.items()}
    expect(now == before, "a score has changed because of a failure")
    by = {"easy-0": {"fast": 8_000_000}, "easy-1": {"fast": 7_000_000, "slow": None}, "easy-2": {"slow": 4_000_000}, "easy-3": {"slow": 5_000_000},
          "easy-5": {"fast": 9_000_000}, "busy": {"slow": 6_000_000}}
    expect(of_failures == {clip: (by.get(clip), clip in ("easy-1", "easy-3")) for clip in AXES}, f"{of_failures}")

    release = gold.make("with-failures")
    clips = {clip["clip_id"]: clip for clip in release["clips"]}
    expect((release["gold"], release["failures"], release["failures_pct"], release["threshold"]) == (6, 2, 40.0, plain["threshold"]), f"{release}")
    expect({clip: about["why"] for clip, about in clips.items() if about["gold"]} == {
        "busy": "traffic", "dark": "perception", "busy-and-dark": "either", "a-bit-of-both": "both", "easy-1": "failure", "easy-3": "failure"}, f"{clips}")
    expect({clip: about["failed_by"] for clip, about in clips.items()} == {clip: by.get(clip) for clip in clips} and "easy-5" not in clips, f"{clips}")
    expect(gold.read("with-failures") == release and gold.read("plain") == plain, "a release does not come back as it was")
    gold.command("export", "with-failures")
    said = capsys.readouterr().out
    expect("6 of 9 clips of town are in Gold (top 40%" in said and "failure 2" in said and "Policies failed in some of them: slow in 3, fast in 1. " in said, said)

    # with four places, nobody is left out: neither busy, which is in Gold anyway, nor easy-5, which cannot be, takes one of them
    for pct, names in ((0.0, set()), (20.0, {"easy-1"}), (50.0, {"easy-0", "easy-1", "easy-2", "easy-3"}), (90.0, {"easy-0", "easy-1", "easy-2", "easy-3"})):
        gold.score(uncovered=["easy-5"], top_pct=40.0, failures=FOUND, failures_pct=pct)
        expect(gold.clips() == HARDEST | names, f"{pct}%: {gold.clips()}")
    expect({row["clip_id"]: row["failed_by"] for row in gold.rows("clip_scores") if row["failed_by"]} == by, "which ones failed is known in any case")
    # the lidar finds other clips hard: easy-5 is among them, and dark is not
    gold.score(axis="lidar", failures={"slow": {"easy-5": 1_000_000, "dark": 2_000_000}}, failures_pct=30.0)
    because = {clip["clip_id"]: clip["why"] for clip in gold.make("lidar")["clips"] if clip["gold"]}
    expect(gold.clips() == set(because) == {"busy", "busy-and-dark", "easy-4", "easy-5", "dark"} and because["dark"] == "failure" != because["easy-5"], f"{because}")


def test_a_release_of_the_time_before_failures_stays_what_it_was(gold):
    """Both what is in the tables already and what is made from scores of that time."""
    from nvidia_ingestion import release_gold
    from nvidia_ingestion.edge_case_scorer import ABOUT
    from nvidia_ingestion.table_updates import frame, land

    gold.score()
    new = gold.make("new")
    unknown = {"failures_pct", "failures", "failed_by"}
    old = {**{k: v for k, v in new.items() if k not in unknown}, "release": "2026-12",
           "clips": [{k: v for k, v in clip.items() if k not in unknown} for clip in new["clips"]]}
    old["sha256"] = release_gold.digest(old)
    for table in ("release", "release_clip"):
        gold.spark.sql(f"DROP TABLE {gold.where}.{table}")
    clips = [{**clip, "release": "2026-12"} for clip in old["clips"]]
    for table, rows, columns in (("release_clip", clips, release_gold.CLIP), ("release", [old], release_gold.RELEASE)):
        land(gold.spark, f"{gold.where}.{table}", frame(gold.spark, rows, {k: kind for k, kind in columns.items() if k not in unknown}), "release")
    expect(gold.read("2026-12") == old, "as that version of the program wrote it")

    scores = gold.spark.table(gold.scores).drop("failed_by", "gold_for_failure")
    about = json.loads(gold.spark.table(f"{gold.scores}.snapshots").orderBy("committed_at").collect()[-1].summary[ABOUT])
    gold.spark.createDataFrame(scores.collect(), scores.schema).writeTo(gold.scores).using("iceberg").option(
        f"snapshot-property.{ABOUT}", json.dumps({k: v for k, v in about.items() if k not in unknown})).createOrReplace()
    later = gold.make("later")
    expect(unknown.isdisjoint(later) and all(unknown.isdisjoint(clip) for clip in later["clips"]) and later["gold"] == 4, f"{later}")
    gold.score(failures=FOUND, failures_pct=40.0)
    expect(gold.make("2027-01")["failures"] == 2, "test setup")
    expect(gold.read("2026-12") == old and gold.read("later") == later, "now that the tables have columns for failures")


def test_the_code_of_a_release_can_be_found_in_git():
    from nvidia_ingestion.edge_case_scorer import scoring_code

    for name, found in scoring_code().items():
        path = LAKEHOUSE / "nvidia_ingestion" / name
        expect(subprocess.check_output(["git", "hash-object", "--no-filters", str(path)], text=True).strip() == found, name)


def test_a_release_can_be_written_for_the_host_at_any_time(gold, capsys, evaluation):
    import provenance
    import suites

    gold.score()
    gold.command("make", "2027-01")
    said, path = capsys.readouterr().out, gold.out / "2027-01.json"
    expect("4 of 10 clips of town are in Gold (top 30%, camera" in said and str(path) in said and "3 of them have a moment" in said, said)
    text, release = path.read_text(), gold.read("2027-01")
    expect(json.loads(text) == release == suites.load_release(str(path)), "the file is not what the tables hold")
    expect(provenance.text_hash({key: value for key, value in release.items() if key != "sha256"}) == release["sha256"], "hash")
    expect(sum(line.startswith('  {"clip_id"') for line in text.splitlines()) == 10, "not a line for each clip")
    gold.score({**AXES, "easy-1": (0.99, 0.99, 5)})
    gold.command("export", "2027-01")
    expect(path.read_text() == text, "written again, it is another file")
    path.unlink()
    gold.command("export", "2027-01")
    expect(path.read_text() == text, "written again, it is another file")

    # a file of another release is not overwritten, and a release does not depend on its file
    path.write_text(text.replace('"easy-1"', '"easy-7"'))
    with pytest.raises(SystemExit, match="holds another release"):
        gold.command("export", "2027-01")
    expect('"easy-7"' in path.read_text(), "it has been overwritten")
    (gold.out / "2027-02.json").mkdir()
    with pytest.raises(SystemExit, match="2027-02 is released, but its file could not be written.*export 2027-02 --dataset town --out FOLDER"):
        gold.command("make", "2027-02")
    expect(gold.read("2027-02")["gold"] == 4, "it has not been released")
    with pytest.raises(SystemExit, match="has no 2027-03"):
        gold.command("export", "2027-03")


def test_the_hash_of_a_release_is_the_one_of_the_evaluation(evaluation):
    from nvidia_ingestion.release_gold import digest
    from provenance import text_hash

    content = {"b": [1, 0.1 + 0.2, None, True], "a": {"Zürich": "東京", "x": 1e-300}, "release": "r"}
    expect(digest({**content, "sha256": "whatever"}) == text_hash(content), "the two sides hash differently")


def test_a_release_is_never_edited(gold):
    from nvidia_ingestion import release_gold

    gold.score()
    first = gold.make("2027-01")
    gold.score({clip: (1 - traffic, 0.5, 1) for clip, (traffic, *_) in AXES.items()})
    said = gold.refused("2027-01")
    expect("choose another name" in said and "export 2027-01 --dataset town" in said and gold.read("2027-01") == first, said)

    for change in ("release SET threshold = 0.5", "release_clip SET gold = NOT gold WHERE clip_id = 'busy'",
                   "release_clip SET clip_id = 'other' WHERE clip_id = 'busy'"):
        gold.make(name := f"copy-{len(change)}")
        gold.spark.sql(f"UPDATE {gold.where}.{change}" + (" AND" if "WHERE" in change else " WHERE") + f" release = '{name}'")
        expect("not what it was" in gold.refused(name, release_gold.read), f"{change}: not noticed")
    gold.make("shorter")
    gold.spark.sql(f"DELETE FROM {gold.where}.release_clip WHERE release = 'shorter' AND clip_id = 'easy-2'")
    expect("not what it was" in gold.refused("shorter", release_gold.read), "a clip is missing: not noticed")
    expect(gold.read("2027-01") == first, "the first release")


def test_what_cannot_be_released(gold):
    from nvidia_ingestion.edge_case_scorer import ABOUT

    for name in ("main", "2027", "", "a/b", "../a", "A", "ä", "a b", "-a", ".a", "a`b", "a'b", "x" * 65, "a\n"):
        expect("cannot be the name" in gold.refused(name), f"{name!r} is taken for a name")
    expect("no Gold to release" in gold.refused("a"), "there are no scores")

    # scores of an earlier version of the scorer, without a word on how Gold was chosen
    gold.spark.createDataFrame([("busy", 0.9, True)], "clip_id string, difficulty_camera double, sensor_covered boolean").writeTo(
        gold.scores).using("iceberg").create()
    expect("from before releases existed" in gold.refused("a") and "--gold --dataset town --root ..." in gold.refused("a"), "old scores")
    gold.score()
    gold.spark.sql(f"DELETE FROM {gold.scores} WHERE clip_id = 'busy'")
    expect("something has changed the table" in gold.refused("a"), "scores that somebody has changed")
    gold.score({clip: (-1.0, 0.0, None) for clip in AXES})
    expect("no clip" in gold.refused("a"), "an empty Gold")
    gold.score()
    # the views hold one clip more than the release would, as if the two had different rules
    scores = gold.spark.table(gold.scores)
    about = json.loads(gold.spark.table(f"{gold.scores}.snapshots").orderBy("committed_at").collect()[-1].summary[ABOUT])
    gold.spark.createDataFrame(scores.collect(), scores.schema).writeTo(gold.scores).using("iceberg").option(
        f"snapshot-property.{ABOUT}", json.dumps({**about, "gold": 5})).createOrReplace()
    expect("10 covered clips and 4 of them in Gold, but its scoring run counted 10 and 5" in gold.refused("a"), gold.refused("a"))
    gold.score()
    gold.spark.sql(f"ALTER TABLE {gold.scores} CREATE BRANCH work")
    expect("has a branch called work" in gold.refused("work"), "a branch is taken for a release")
    tags = [row.name for row in gold.spark.table(f"{gold.scores}.refs").collect() if row.type == "TAG"]
    expect(tags == [] and not gold.spark.catalog.tableExists(f"{gold.where}.release"), f"something was left behind: {tags}")
    gold.make("x" * 64)


@pytest.mark.parametrize("after", ["the tag", "the clips"])
def test_a_release_that_was_stopped_is_finished_with_the_same_scores(gold, monkeypatch, capsys, after):
    from nvidia_ingestion import release_gold

    gold.score()
    written = []

    def stopped(spark, table, rows, key, land=release_gold.land):
        if len(written) == ("the tag", "the clips").index(after):
            raise ConnectionError("the container was stopped")
        written.append(table)
        land(spark, table, rows, key)

    with monkeypatch.context() as m:
        m.setattr(release_gold, "land", stopped)
        with pytest.raises(ConnectionError):
            gold.make("2027-01")
    with pytest.raises(release_gold.ReleaseError, match="has no 2027-01"):
        gold.read("2027-01")
    gold.score({clip: (1 - traffic, 0.5, 1) for clip, (traffic, *_) in AXES.items()}, when="2027-02-02T00:00:00")
    gold.forget()
    capsys.readouterr()
    release = gold.make("2027-01")
    said = capsys.readouterr().out
    expect("begun and not finished" in said and "2027-01-02T03:04:05" in said, said)
    expect({clip["clip_id"] for clip in release["clips"] if clip["gold"]} == HARDEST and len(release["clips"]) == 10,
           f"it was finished with other scores: {release['clips']}")


def test_scores_of_one_model_have_no_axes(gold):
    """A per-clip backend gives one score, and so did the scorer of earlier versions."""
    from nvidia_ingestion.edge_case_scorer import DummyBackend, EdgeCaseScorer

    frame = gold.spark.createDataFrame(
        [(clip, i / 10, "dummy", "t", True) for i, clip in enumerate(AXES)],
        "clip_id string, difficulty_score double, backend string, scored_at string, sensor_covered boolean")
    EdgeCaseScorer(gold.spark, gold.config, DummyBackend()).build_gold_subset(frame, top_pct=20.0)
    release = gold.make("model")
    hardest = list(AXES)[-3:]
    expect([clip["clip_id"] for clip in release["clips"] if clip["gold"]] == hardest == sorted(gold.clips()), f"{release['clips']}")
    expect(release["axis"] == release["backend"] == "dummy" and all(
        clip[key] is None for clip in release["clips"] for key in ("traffic", "perception", "why", "peak_us")), f"{release['clips']}")


def test_a_signal_that_is_replaced_while_it_is_read_stops_scoring(spark_tables, monkeypatch):
    from nvidia_ingestion import edge_case_scorer
    from nvidia_ingestion.edge_case_scorer import EdgeCaseScorer, MetadataBackend, ScoreInputError

    from .test_medallion import _scoring_inputs

    spark, config = spark_tables
    _scoring_inputs(spark, config, [(f"clip-{i}", 12, 6, "Germany") for i in range(4)])
    scorer = EdgeCaseScorer(spark, config, MetadataBackend())
    scorer.score_all_clips()
    [(name, found)] = [(k, v) for k, v in scorer.signals.items()]
    expect(name.startswith(".conflict/part-") and len(found) == 64, f"{scorer.signals}")

    def replaced(*args, read=edge_case_scorer._load_sky_values):
        shard = Path(config.nvidia.source_path, name)
        shard.write_bytes(shard.read_bytes() + b" ")
        return read(*args)

    monkeypatch.setattr(edge_case_scorer, "_load_sky_values", replaced)
    with pytest.raises(ScoreInputError, match="replaced while it was read"):
        scorer.score_all_clips()


def test_whoever_scores_gold_can_say_how_much_of_it_is_for_failures(monkeypatch, tmp_path):
    import runpy
    import sys

    from nvidia_ingestion import edge_case_scorer, pipeline
    from nvidia_ingestion.config import FAILURES_PCT

    asked, data = [], ("--dataset", "synthetic", "--root", str(tmp_path))
    monkeypatch.setattr(edge_case_scorer, "run_gold_scoring", lambda **how: asked.append(how["failures_pct"]) or (None, {}))
    monkeypatch.setattr(pipeline, "open", lambda *_a: open(tmp_path / "report.json", "w", encoding="utf-8"), raising=False)
    for options in ((), ("--failures-pct", "0"), ("--failures-pct", "25")):
        monkeypatch.setattr(sys, "argv", ["run_gold_score.py", *data, *options])
        with pytest.raises(SystemExit) as end:
            runpy.run_module("nvidia_ingestion.run_gold_score", run_name="__main__")
        expect(end.value.code == 0, f"{end.value}")
        monkeypatch.setattr(sys, "argv", ["pipeline.py", "--gold", *data, *options])
        pipeline.main()
    expect(asked == [FAILURES_PCT, FAILURES_PCT, 0, 0, 25, 25], f"{asked}")
    expect(json.loads((tmp_path / "report.json").read_text())["stages"]["gold"]["failures_pct"] == 25, "the report does not say it")


def test_failures_are_read_from_the_folder_of_the_dataset(spark_tables, monkeypatch):
    """By both kinds of scorer, in the order in which the clips get places."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    from nvidia_ingestion import edge_case_scorer
    from nvidia_ingestion.edge_case_scorer import DummyBackend, EdgeCaseScorer, MetadataBackend, ScoreInputError

    from .test_medallion import _scoring_inputs, table_name

    spark, config = spark_tables
    _scoring_inputs(spark, config, [(f"clip-{i}", 12, 6, "Germany") for i in range(4)])
    spark.sql(f"CREATE TABLE {table_name(config, 'silver', 'Camera')} USING parquet AS SELECT 'clip-0' clip_id, 'front' camera_name")
    folder = Path(config.nvidia.source_path, ".failures")
    folder.mkdir()

    def found(name, policy, *rows):
        pq.write_table(pa.table({"policy": [policy] * len(rows), **{column: [row[k] for row in rows] for k, column in enumerate(
            ("clip_id", "failed", "position", "failed_us"))}}), folder / f"{name}.parquet")

    found("first--slow", "slow", ("clip-2", True, 1, 5), ("clip-1", False, None, None), ("clip-0", True, 0, None))
    found("second--slow", "slow", ("clip-3", True, 0, 7))
    found("first--fast", "fast", ("clip-2", True, 0, 9))
    for backend in (MetadataBackend, DummyBackend):
        scorer = EdgeCaseScorer(spark, config, backend())
        scorer.score_all_clips()
        expect({policy: list(clips.items()) for policy, clips in scorer.failures.items()} == {
            "fast": [("clip-2", 9)], "slow": [("clip-0", None), ("clip-3", 7), ("clip-2", 5)]}, f"{scorer.failures}")
        expect({name for name in scorer.signals if name.startswith(".failures/")} == {
            f".failures/{name}.parquet" for name in ("first--slow", "second--slow", "first--fast")}, f"{scorer.signals}")
    for spoil in (lambda path: path.write_bytes(b"PAR1"), lambda path: pq.write_table(pa.table({"clip_id": ["clip-0"]}), path)):
        spoil(folder / "spoiled.parquet")
        for backend in (MetadataBackend, DummyBackend):
            with pytest.raises(ScoreInputError, match="failures of driving policies: cannot read .*spoiled.parquet .*Repair or remove the file"):
                EdgeCaseScorer(spark, config, backend()).score_all_clips()
    (folder / "spoiled.parquet").unlink()

    def one_more_comes_in(*args, read=edge_case_scorer._load_failures):
        found(f"found-{len(list(folder.iterdir()))}", "slow", ("clip-1", True, 0, 7))
        return read(*args)

    monkeypatch.setattr(edge_case_scorer, "_load_failures", one_more_comes_in)
    for backend in (MetadataBackend, DummyBackend):
        with pytest.raises(ScoreInputError, match="replaced while it was read"):
            EdgeCaseScorer(spark, config, backend()).score_all_clips()


def test_from_the_clips_of_a_dataset_to_a_suite_of_its_gold(dataset, pipeline, tmp_path, evaluation, monkeypatch, capsys):  # noqa: F811
    """The way that evaluation/README.md describes, for a dataset that has only an adapter."""
    import closed_loop
    import suites
    from nvidia_ingestion import common_tables, release_gold
    from nvidia_ingestion.edge_case_scorer import signal_files
    from planning import conflict_runner

    common_tables.run(dataset.name, dataset.root)
    with contextlib.suppress(SystemExit):           # a clip that cannot be read
        conflict_runner.main(["--dataset", dataset.name, "--root", dataset.root])
    pipeline.run("bronze", "silver", "gold", top_pct=40.0)
    expect(f"release_gold make NAME --dataset {dataset.name}" in capsys.readouterr().out, "nobody says that Gold will be replaced")
    monkeypatch.setattr(release_gold, "build_spark_session", lambda *_a, **_k: pipeline.spark)
    monkeypatch.setattr(release_gold, "dataset_config", lambda *_a, **_k: pipeline.config)
    release_gold.main(["make", "first", "--dataset", dataset.name, "--out", str(tmp_path / "releases")])

    path = tmp_path / "releases" / dataset.name / "first.json"
    release = suites.load_release(str(path))
    clips = {clip["clip_id"]: clip for clip in release["clips"]}
    expect(set(release["signals"]) == {".conflict/conflict_shard_00_of_01.parquet"}
           and release["signals"] == signal_files(dataset.root), f"{release['signals']}")
    import pyarrow.parquet as pq

    loads = {row["clip_id"]: row for row in pq.ParquetFile(
        str(Path(dataset.root, *release["signals"]))).read().to_pylist()}
    expect({k: (v["traffic"], v["peak_us"]) for k, v in clips.items()}
           == {k: (loads[k]["conflict_score"], loads[k]["peak_us"]) for k in clips}, f"{clips}")
    expect(any(v["peak_us"] is None for v in clips.values()) and any(v["peak_us"] for v in clips.values()), "test setup")
    expect(all(v["difficulty"] == 1 - (1 - v["traffic"]) * (1 - v["perception"]) for v in clips.values()), "the axes make another difficulty")

    monkeypatch.setattr(suites, "FOLDER", str(tmp_path / "suites"))
    suites.main(["build", "gold-closed", "--release", str(path), "--level", "closed_loop_tracks", "--clips", "gold",
                 "--folder", suites.FOLDER])
    suite = suites.load("gold-closed")
    tried = [*suite["clips"], *(x["clip_id"] for x in suite["left_out"])]
    expect(suite["dataset"] == dataset.name and suite["release_sha256"] == release["sha256"]
           and sorted(tried) == [k for k, v in clips.items() if v["gold"]] and suite["cases"], f"{suite}")
    for case in suite["cases"]:
        peak, sc = clips[case["clip_id"]]["peak_us"], dataset.load(case["clip_id"])
        expect(case["peak_us"] == peak and (peak is None or case["takeover_us"] <= peak - 3_000_000)
               and closed_loop.not_covered(sc, case["takeover_us"], suite["history_s"], suite["drive_s"]) is None, f"{case}")
