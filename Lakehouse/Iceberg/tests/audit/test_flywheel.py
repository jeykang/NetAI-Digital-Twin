"""Once round: from the clips of a dataset over the failures of a policy to the clips that the next one is trained on."""
import json
from uuid import uuid4

import pytest

from .contracts import expect

pytest.importorskip("pyspark.sql")
pytest.importorskip("grpc")
pq = pytest.importorskip("pyarrow.parquet")
from .test_gold_any_dataset import pipeline  # noqa: E402,F401  (a fixture)


@pytest.fixture
def dataset(tmp_path, evaluation, monkeypatch):
    """Forty clips, each from a drive of its own, and nothing but an adapter and a sheet for them."""
    import adapters
    import registry
    from synthetic import SyntheticAdapter

    clips = [clip for clip in SyntheticAdapter().list_clips() if int(clip[-2:]) <= 8]

    class Adapter(SyntheticAdapter):
        name = f"d{uuid4().hex[:10]}"

        def __init__(self, root=str(tmp_path / "the data")):
            super().__init__(root)

        def list_clips(self):
            return clips

    sheet = registry.dataset("synthetic")
    monkeypatch.setattr(registry, "dataset", lambda name: {**sheet, "name": name})
    monkeypatch.setitem(adapters.ADAPTERS, Adapter.name, Adapter)
    return Adapter()


def test_what_a_policy_fails_in_comes_back_to_be_trained_on(dataset, pipeline, tmp_path, monkeypatch, capsys):  # noqa: F811
    """The way that evaluation/README.md describes. The policy only plans here: the simulator is another test's matter."""
    import failures
    import manifests
    import suites
    from nvidia_ingestion import common_tables, release_gold
    from nvidia_ingestion.edge_case_scorer import places_for_failures, signal_files
    from planning import conflict_runner

    for folder in ("FOLDER", "MANIFESTS"):
        monkeypatch.setattr(suites, folder, str(tmp_path / folder.lower()))
    monkeypatch.setattr(release_gold, "build_spark_session", lambda *_a, **_k: pipeline.spark)
    monkeypatch.setattr(release_gold, "dataset_config", lambda *_a, **_k: pipeline.config)

    def released(name):
        release_gold.main(["make", name, "--dataset", dataset.name, "--out", str(tmp_path / "releases")])
        path = str(tmp_path / "releases" / dataset.name / f"{name}.json")
        release = suites.load_release(path)
        return path, release, {clip["clip_id"]: clip for clip in release["clips"]}

    def built(name, path, *how):
        suites.main(["build", name, "--release", path, "--level", "open_loop", *how])
        return suites.load(name)

    common_tables.run(dataset.name, dataset.root)
    conflict_runner.main(["--dataset", dataset.name, "--root", dataset.root])
    pipeline.run("bronze", "silver", "gold", top_pct=20.0)
    path, first, before = released("first")
    expect((first["covered"], first["failures"]) == (40, 0) and all(clip["failed_by"] is None for clip in before.values()), f"{first}")

    gate = built("gate", path, "--clips", "gold", "--draw", "4")
    discovery = built("discovery", path, "--clips", "all", "--draw", "20", "--discovery")
    failures.main(["discovery", "--policy", "constant_velocity", "--root", dataset.root, "--runs", str(tmp_path / "runs")])
    pipeline.run("gold", top_pct=20.0, failures_pct=30.0)
    path, second, now = released("second")

    signal = ".failures/discovery--constant_velocity.parquet"
    expect(set(second["signals"]) - set(first["signals"]) == {signal} and second["signals"] == signal_files(dataset.root), f"{second['signals']}")
    found = {row["clip_id"]: row for row in pq.read_table(f"{dataset.root}/{signal}").to_pylist()}
    expect(set(found) == set(discovery["clips"]), f"{set(found)}")
    failed = {clip: row["failed_us"] for clip, row in found.items() if row["failed"]}
    expect({clip: about["failed_by"] for clip, about in now.items()} == {
        clip: {"constant_velocity": failed[clip]} if clip in failed else None for clip in now}, f"{now}")
    expect({clip: (about["difficulty"], about["peak_us"]) for clip, about in now.items()} == {
        clip: (about["difficulty"], about["peak_us"]) for clip, about in before.items()} and second["threshold"] == first["threshold"], "a score has changed")
    hardest = {clip for clip, about in before.items() if about["gold"]}
    waiting = sorted(set(failed) - hardest, key=lambda clip: found[clip]["position"])
    places = places_for_failures(len(hardest), 30.0)
    expect(0 < places < len(waiting) and set(failed) & hardest, f"test setup: {places} places, {waiting}, {hardest}")
    came_in = set(waiting[:places])
    expect({clip for clip, about in now.items() if about["gold"]} == hardest | came_in, f"{now}")
    expect({clip for clip, about in now.items() if about["why"] == "failure"} == came_in and second["failures"] == places, f"{now}")
    in_view = {row.clip_id for row in pipeline.table("gold", "Clip").select("clip_id").collect()}
    expect(in_view == hardest | came_in, f"the views: {in_view}")

    # nobody is judged by what was found, and the next policy may be trained on it
    later = built("later", path, "--clips", "all")
    expect(set(later["clips"]) == set(dataset.list_clips()) - set(discovery["clips"]), f"{list(later['clips'])}")
    manifests.main(["build", "train", "--release", path, "--clips", "gold", "--reserve", "0", "--give-up", "later"])
    manifests.main(["export", "train", "--out", str(tmp_path / "lists")])
    rows = {row["clip_id"]: row for row in pq.read_table(tmp_path / "lists" / "train.parquet").to_pylist()}
    expect(set(rows) == (hardest | came_in) - set(gate["clips"]) and came_in <= set(rows), f"{sorted(rows)}")
    expect({clip: (row["why"], dict(row["failed_by"])) for clip, row in rows.items() if clip in came_in} == {
        clip: ("failure", {"constant_velocity": failed[clip]}) for clip in came_in}, f"{rows}")
    expect((tmp_path / "lists" / "train.txt").read_text().split() == list(rows) and "[release] second: " in capsys.readouterr().out, "the list")
    expect(json.loads((tmp_path / "releases" / dataset.name / "first.json").read_text()) == first, "the first release has changed")
