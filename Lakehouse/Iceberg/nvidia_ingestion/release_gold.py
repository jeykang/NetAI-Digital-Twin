"""Give Gold, as it is now, a name that a suite, a result or a verdict can cite.

Gold moves: every scoring run ranks all clips anew, replaces clip_scores and rebuilds the views. A
release stays as it was made. It belongs to one dataset, because Gold is a top share of the dataset's
own clips, and is kept in the Gold layer of that dataset:

    clip_scores     gets a tag with the name of the release. Later runs replace the table, and
                    expire_snapshots deletes what they replaced, but never a state with a tag:
                    SELECT * FROM <gold>.clip_scores VERSION AS OF '<release>'
    release_clip    a row for each clip that could have been chosen: whether it is in Gold, its
                    difficulty, the two axes behind it, what brought it in (`why`), when the
                    traffic ahead of it is heaviest, and which driving policies failed in it and
                    when (`failed_by`)
    release         a row for each release: from which scores, by which axis, top share and threshold,
                    out of how many clips, with hashes of the signal files and of the whole release

`why` is `traffic` or `perception` if that axis alone was enough, `either` if each axis alone was enough,
`both` if the two were needed together, and `failure` if the clip was not among the hardest and got one of
the places for clips in which a policy failed (evaluation/failures.py).

The row in `release` comes last, so a release that has one is complete. If a run was stopped, the same
command finishes it, with the scores that the tag holds. A release is never edited, and its name is not
used again.

`make` also writes the release to /user_data/releases/<dataset>/<release>.json. On the host,
evaluation/suites.py makes suites of that file (evaluation/README.md, "Suites of Gold"). `export` writes
it again.

    python -m nvidia_ingestion.release_gold make 2027-01
    python -m nvidia_ingestion.release_gold export 2027-01 --dataset synthetic
"""
import argparse
import collections
import hashlib
import json
import os
import re
import time

from pyspark.sql import functions as F

from .config import NvidiaPipelineConfig, add_dataset_options, build_spark_session, dataset_config
from .edge_case_scorer import ABOUT
from .table_updates import frame, land

RELEASE = {"release": "string", "dataset": "string", "snapshot_id": "bigint", "backend": "string", "axis": "string",
           "top_pct": "double", "threshold": "double", "scored": "bigint", "covered": "bigint", "gold": "bigint",
           "failures_pct": "double", "failures": "bigint",
           "scored_at": "string", "released_at": "string", "signals": "map<string,string>", "code": "map<string,string>",
           "sha256": "string"}
CLIP = {"release": "string", "clip_id": "string", "gold": "boolean", "difficulty": "double", "traffic": "double",
        "perception": "double", "why": "string", "peak_us": "bigint", "failed_by": "map<string,bigint>"}
FAILURE = "failure"
OF_FAILURES = frozenset({"failures_pct", "failures", "failed_by"})      # Gold did not know of failures before 2026-12-29
FOLDER = "/user_data/releases"


class ReleaseError(RuntimeError):
    """There is no such release, or it cannot be made, or it is not what it was."""


def digest(release: dict) -> str:
    """Hash of a release with its clips. evaluation/provenance.py: text_hash gives the same."""
    content = {key: value for key, value in release.items() if key != "sha256"}
    return hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def why(traffic, perception, threshold):
    """What brought a clip into Gold. Its difficulty is 1 - (1 - traffic) * (1 - perception), so an axis is
    enough if it reaches the threshold while the other one is zero. None if there are no axes."""
    if traffic is None or perception is None:
        return None
    alone = [name for name, value in (("traffic", traffic), ("perception", perception)) if 1.0 - (1.0 - value) >= threshold]
    return "either" if len(alone) == 2 else alone[0] if alone else "both"


def _as_made(release: dict) -> dict:
    """The release without the columns about failures, if it is from scores of the time before them. Its hash does not know them."""
    if release.get("failures_pct") is not None:
        return release
    known = {key: value for key, value in release.items() if key not in OF_FAILURES}
    return {**known, "clips": [{key: value for key, value in clip.items() if key not in OF_FAILURES} for clip in release["clips"]]}


def _gold(config: NvidiaPipelineConfig) -> str:
    return f"{config.spark_catalog_name}.{config.nvidia.namespace_gold}"


def _listed(spark, config, name):
    """The row of a release, or None."""
    table = f"{_gold(config)}.release"
    return spark.table(table).where(F.col("release") == name).first() if spark.catalog.tableExists(table) else None


def _clips(spark, scores, snapshot, about):
    """The clips that this selection was made from, in the order of their ids."""
    table = spark.sql(f"SELECT * FROM {scores} VERSION AS OF {snapshot} WHERE sensor_covered")

    def column(name, alias):
        return (F.col(name) if name in table.columns else F.lit(None)).alias(alias)

    rows = table.select(
        "clip_id", "scored_at", column(about["column"], "difficulty"), column("behavioral_axis", "traffic"),
        column(f"perceptual_{about['axis']}_axis", "perception"),
        *(column(name, name) for name in ("peak_us", "failed_by", "gold_for_failure"))).collect()
    clips = []
    for row in sorted(rows, key=lambda r: r.clip_id):
        # as the Gold views have it
        hard = None not in (row.difficulty, about["threshold"]) and row.difficulty >= max(about["threshold"], 0)
        clips.append({"clip_id": row.clip_id, "gold": hard or bool(row.gold_for_failure), "difficulty": row.difficulty,
                      "traffic": row.traffic, "perception": row.perception, "peak_us": row.peak_us, "failed_by": row.failed_by,
                      "why": why(row.traffic, row.perception, about["threshold"]) if hard else FAILURE if row.gold_for_failure else None})
    return clips, max((row.scored_at for row in rows), default=None)


def make(spark, config: NvidiaPipelineConfig, name: str) -> dict:
    """Release the Gold of the last scoring run. Returns the release with its clips."""
    scores, option = f"{_gold(config)}.clip_scores", config.nvidia.dataset_option
    # It is the name of a file, too, and VERSION AS OF takes a number for the id of a snapshot
    if not re.fullmatch(r"(?!\d+$)[a-z0-9][a-z0-9._-]{0,63}", name) or name == "main":
        raise ReleaseError(f"{name!r} cannot be the name of a release. Take up to 64 of a-z, 0-9, '.', '_' and '-', not only "
                           "digits, and begin with one of the first two")
    there = _listed(spark, config, name)
    if there:
        raise ReleaseError(f"{name} was released on {there.released_at}. A release is never edited: choose another name, "
                           f"or write its file again with `python -m nvidia_ingestion.release_gold export {name}{option}`")
    score_again = f"Run `python -m nvidia_ingestion.pipeline --gold{config.nvidia.options}` first"
    if not spark.catalog.tableExists(scores):
        raise ReleaseError(f"there is no {scores}, so no Gold to release. {score_again}")
    refs = {row.name: row for row in spark.sql(f"SELECT * FROM {scores}.refs").collect()}
    begun = refs.get(name)
    if begun and begun.type != "TAG":
        raise ReleaseError(f"{scores} has a branch called {name}: choose another name")
    snapshot = (begun or refs["main"]).snapshot_id
    summary = spark.sql(f"SELECT summary['{ABOUT}'] AS about FROM {scores}.snapshots WHERE snapshot_id = {snapshot}").first()
    if summary.about is None:
        raise ReleaseError(f"the scores {'under the tag ' + name if begun else 'in ' + scores} do not say how Gold was chosen "
                           "from them. Either they are from before releases existed, or something has changed the table "
                           + ("since: choose another name" if begun else f"since. {score_again}"))
    about = json.loads(summary.about)
    clips, scored_at = _clips(spark, scores, snapshot, about)
    counts = len(clips), sum(clip["gold"] for clip in clips)
    if counts != (about["covered"], about["gold"]):
        raise ReleaseError(f"{scores} has {counts[0]:,} covered clips and {counts[1]:,} of them in Gold, but its scoring run "
                           f"counted {about['covered']:,} and {about['gold']:,}. {score_again}")
    if not about["gold"]:
        raise ReleaseError(f"no clip of {scores} is in Gold: there is nothing to release")
    if begun:
        print(f"[release] {name} was begun and not finished. It is finished with the scores under its tag, of {scored_at}")
    else:
        spark.sql(f"ALTER TABLE {scores} CREATE TAG `{name}` AS OF VERSION {snapshot}")
    release = _as_made({**{key: about.get(key) for key in RELEASE}, "release": name, "snapshot_id": snapshot, "scored_at": scored_at,
                        "released_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "clips": clips})
    release["sha256"] = digest(release)
    land(spark, f"{_gold(config)}.release_clip", frame(spark, [{**clip, "release": name} for clip in clips], CLIP), "release")
    land(spark, f"{_gold(config)}.release", frame(spark, [release], RELEASE), "release")
    return read(spark, config, name)        # as it is stored, and so as `export` gives it


def read(spark, config: NvidiaPipelineConfig, name: str) -> dict:
    """A release with its clips, from the tables. ReleaseError if somebody has changed them."""
    row = _listed(spark, config, name)
    if row is None:
        raise ReleaseError(f"{_gold(config)}.release has no {name}")
    clips = spark.table(f"{_gold(config)}.release_clip").where(F.col("release") == name).drop("release").collect()
    release = _as_made({**row.asDict(), "clips": sorted((clip.asDict() for clip in clips), key=lambda clip: clip["clip_id"])})
    if digest(release) != release["sha256"]:
        raise ReleaseError(f"{name} is not what it was when it was made: its rows in {_gold(config)}.release and release_clip "
                           "do not match its hash")
    return release


def write(release: dict, folder: str) -> str:
    """Write a release as a file, for the programs on the host. A file that is there already stays as it is."""
    path = os.path.join(folder, release["dataset"], f"{release['release']}.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            if digest(json.load(fh)) != release["sha256"]:
                raise ReleaseError(f"{path} is there and holds another release. Move it away first")
        return path
    os.makedirs(os.path.dirname(path), exist_ok=True)
    head = {key: value for key, value in release.items() if key != "clips"}
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        fh.write(json.dumps(head, indent=1)[:-2] + ',\n "clips": [\n  '
                 + ",\n  ".join(json.dumps(clip) for clip in release["clips"]) + "\n ]\n}\n")
    os.replace(path + ".tmp", path)
    return path


def described(release: dict) -> str:
    gold = [clip for clip in release["clips"] if clip["gold"]]
    causes = collections.Counter(clip["why"] for clip in gold if clip["why"])
    failed = collections.Counter(policy for clip in gold for policy in clip.get("failed_by") or ())
    return (f"[release] {release['release']}: {release['gold']:,} of {release['covered']:,} clips of {release['dataset']} are in "
            f"Gold (top {release['top_pct']:g}%, {release['axis']}, threshold {release['threshold']:.4f})"
            + ("; because of " + ", ".join(f"{cause} {n:,}" for cause, n in causes.most_common()) if causes else "")
            + f". {sum(clip['peak_us'] is not None for clip in gold):,} of them have a moment with the heaviest traffic. "
            + (f"Policies failed in some of them: {', '.join(f'{policy} in {n:,}' for policy, n in failed.most_common())}. " if failed else "")
            + f"sha256 {release['sha256'][:12]}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("what", choices=("make", "export"), help="release Gold as it is now, or write the file of a release again")
    parser.add_argument("name", help="of the release, for example 2027-01")
    parser.add_argument("--out", default=FOLDER, help="folder for the file (default: %(default)s)")
    add_dataset_options(parser, files=False)
    options = parser.parse_args(argv)
    config = dataset_config(options.dataset, files=False)
    spark = build_spark_session(config, app_name=f"{config.nvidia.dataset}-release")
    try:
        release = (make if options.what == "make" else read)(spark, config, options.name)
        print(described(release))
        print(f"  written to {write(release, options.out)}")
    except ReleaseError as error:
        raise SystemExit(str(error)) from error
    except OSError as error:
        raise SystemExit(f"{options.name} is released, but its file could not be written: {error}. Write it to another folder "
                         f"with `python -m nvidia_ingestion.release_gold export {options.name}{config.nvidia.dataset_option} "
                         "--out FOLDER`") from error
    finally:
        spark.stop()


if __name__ == "__main__":
    main()
