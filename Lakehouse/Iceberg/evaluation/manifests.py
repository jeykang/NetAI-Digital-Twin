#!/usr/bin/env python3
"""A training manifest is a fixed list of clips for training a policy; no suite judges policies on any clip in it.

    python manifests.py build train-2027-01 --release ../user_data/releases/nvidia/2027-01.json --clips gold
    python manifests.py check                                   # do manifests and suites still keep apart?
    python manifests.py export train-2027-01 --out /tmp         # the list, for the training code
    python manifests.py record alpamayo --dataset nvidia --clips trained_on.txt      # what a policy has already been trained on

How a policy drives in a training clip does not show how it drives elsewhere. No drive may serve both training and judging, and both
sides enforce this:

  * A manifest leaves out every clip whose drive belongs to a suite of the dataset. Discovery suites do not count: nobody is judged by
    them, and the clips in which they find failures are for training (failures.py).
  * A new suite leaves out every clip whose drive belongs to a manifest (suites.py).
  * A policy's sheet names its training manifests (`manifests`). A run reports how many clips of its suite the policy knows from those
    manifests, and gates and comparisons reject any suite with known clips (registered.fair).

`record` saves the training clips of a policy from elsewhere in the same form, without blocking those clips from new suites.

A manifest also leaves out:

  * One drive in five (`--reserve`) for later suites, chosen by hashing the drive's name, so that every manifest leaves out the same
    drives. Without this reserve, a dataset that does not grow would soon have no unseen clips left for a retrained policy.
  * Clips that the publisher of the dataset does not count as training data (ClipInfo.split).
  * What `--without` names: suites stored elsewhere, or files with clip ids, such as a partner's test clips.
  * Clips missing from the dataset here, such as withdrawn ones.

When a suite has finished its work, `--give-up` releases it for training. The manifest records this, and any policy trained with that
manifest can no longer be judged by that suite.

Clips are tracked by id. Augmented clips keep the id of their source (cosmos_augmentation/) and count as the same clip. Nothing here
detects another drive passing through the same place, nor the same drive appearing in another dataset.

A manifest is never edited; a different list requires a new manifest with a new name.
"""
from __future__ import annotations

import argparse
import collections
import os
import sys
from typing import Dict, List, Optional, Sequence, Tuple

import suites
from suites import MANIFEST, RESERVE, SuiteError, kept_back

REASONS = {"absent": "not in the dataset here", "suite": "from drives in suites", "without": "from drives named by --without",
           "publisher": "not for training, says the publisher", "reserve": "kept back for later suites"}       # not to take a clip
NO_DRIVES = ("the dataset does not say which clips are from one drive. The clips of the suites themselves are left out, but others from "
             "the same drives may be in here")
OF_RELEASE = {"gold": "bool", "why": "string", "difficulty": "float64", "traffic": "float64", "perception": "float64", "peak_us": "int64",
              "failed_by": "map"}       # policy -> when it failed there
COLUMNS = {**{name: "string" for name in ("manifest", "manifest_sha256", "dataset", "clip_id", "drive_id", "condition")}, **OF_RELEASE}


def _frozen(adapter, name: str, title: str, clips: Dict[str, dict], **more) -> dict:
    manifest = {"name": name, "title": title, "dataset": adapter.name, **more, "clips": {
        clip_id: {"drive": adapter.clip_info(clip_id).drive_id or clip_id, **about} for clip_id, about in clips.items()}}
    manifest["left_out"] = manifest.pop("left_out")         # the longest lists come last
    return {**manifest, "sha256": suites._hash(manifest)}


def build(adapter, name: str, clips, *, title: str = "", release: Optional[dict] = None, without: Sequence[str] = (),
          give_up: Sequence[str] = (), reserve: float = RESERVE, draw: Optional[int] = None) -> dict:
    """Choose the clips of a manifest. Deterministic: the same clips and suites give the same manifest.

    `clips`, `release`, `without` and `draw` are those of suites.build. `give_up` names suites whose clips may be used for training."""
    if not 0 <= reserve < 1:
        raise SuiteError(f"a share of {reserve:g} of all drives cannot be kept back")
    if draw is not None and draw < 1:
        raise SuiteError(f"{draw} clips cannot be drawn")
    listed, chosen, about = suites.chosen_from(clips, release)
    there = {suite["name"]: suite for suite in map(suites.load, suites.names()) if suite["dataset"] == adapter.name}
    if set(give_up) - set(there):
        raise SuiteError(f"{sorted(set(give_up) - set(there))} cannot be given up: the suites of {adapter.name} are {sorted(there)}")
    judged = [(suites.drives_of(adapter, suite), called) for called, suite in there.items()
              if called not in give_up and not suites.for_discovery(suite)]
    named = [suites.taken(adapter, other)[:2] for other in without]
    here = set(adapter.list_clips())

    def stays_out(clip_id: str) -> Optional[Tuple[str, List[str]]]:
        """(reason, which suites, files or part of the dataset it is about)"""
        names, info = suites.goes_by(adapter, clip_id), adapter.clip_info(clip_id)
        if clip_id not in here:
            return "absent", []
        for reason, lists in (("suite", judged), ("without", named)):
            found = [called for drives, called in lists if not drives.isdisjoint(names)]
            if found:
                return reason, found
        if info.split and "train" not in info.split.lower():
            return "publisher", [info.split]
        return ("reserve", []) if kept_back(info.drive_id or clip_id, reserve) else None

    why = {clip_id: stays_out(clip_id) for clip_id in listed}
    left = [clip_id for clip_id in listed if why[clip_id] is None]
    left_out = [{"clip_id": clip_id, "reason": why[clip_id][0], "detail": why[clip_id][1]} for clip_id in listed if why[clip_id]]
    if not left or draw and len(left) < draw:
        raise SuiteError(f"{len(left) or 'none'} of {chosen} {'is' if len(left) < 2 else 'are'} left for training"
                         f"{f', not {draw:,}' if draw else ''}. Left out: {_reasons(left_out) or 'nothing'}" + (
                             ". A suite that has done its work can be given up (--give-up)" if any(x["reason"] == "suite" for x in left_out) else ""))
    left = suites._at_random(adapter, left)[:draw] if draw else left
    light = suites.lights(adapter, left)
    known = {clip_id: {"condition": light.get(clip_id), **{k: about.get(clip_id, {}).get(k) for k in OF_RELEASE}} for clip_id in left}
    return _frozen(
        adapter, name, title, {clip_id: {k: v for k, v in of_clip.items() if v is not None} for clip_id, of_clip in known.items()}, recorded=False,
        **({"release": release["release"], "release_sha256": release["sha256"]} if release else {}),
        chosen=(f"{draw:,} drawn from " if draw else "all ") + chosen, reserve=reserve,
        suites={called: there[called]["sha256"] for _, called in judged}, given_up={called: there[called]["sha256"] for called in give_up},
        **({"note": NO_DRIVES} if any(adapter.clip_info(clip_id).drive_id is None for clip_id in left) else {}), left_out=left_out)


def record(adapter, name: str, clips: Sequence[str], *, title: str = "") -> dict:
    """What a policy has already been trained on, as its publisher lists it. Nothing is left out, and nobody is meant to train with it."""
    listed, chosen, _ = suites.chosen_from(clips)
    if not listed:
        raise SuiteError("no clip is listed")
    return _frozen(adapter, name, title, {clip_id: {} for clip_id in listed}, recorded=True, chosen=chosen, reserve=0, suites={},
                   given_up={}, left_out=[])


# ── a manifest and the suites ────────────────────────────────────────────────────────────

def shared(adapter, suite: dict, manifest: dict) -> List[str]:
    """The clips of a suite whose drives are in a manifest."""
    drives = suites.drives_of(adapter, manifest)
    return [clip_id for clip_id, clip in suite["clips"].items()
            if not drives.isdisjoint(suites.goes_by(adapter, clip_id, clip["drive"]))]


def meets(adapter, manifest: dict) -> Dict[str, List[str]]:
    """{suite: its clips whose drives are in this manifest}, without discovery suites and those that were given up for it."""
    there = [suite for suite in map(suites.load, suites.names()) if suite["dataset"] == manifest["dataset"]
             and not suites.for_discovery(suite) and manifest["given_up"].get(suite["name"]) != suite["sha256"]]
    return {suite["name"]: clips for suite in there for clips in (shared(adapter, suite, manifest),) if clips}


def _where(met: Dict[str, List[str]]) -> str:
    return ", ".join(f"the suite {name} ({', '.join(clips[:3])}{f' and {len(clips) - 3:,} more' if len(clips) > 3 else ''})"
                     for name, clips in met.items())


def apart(adapter, manifest: dict):
    """SuiteError if a suite that judges policies has a clip from a drive in this manifest. A record of what was trained on elsewhere may
    have some."""
    met = {} if manifest["recorded"] else meets(adapter, manifest)
    if met:
        raise SuiteError(f"{manifest['name']} is for training and shares drives with {_where(met)}. No policy that is trained with it can be "
                         "judged there. If nothing has been trained with it yet, build another manifest. Otherwise build another suite: "
                         "suites.py leaves out what is in a manifest")


def known(adapter, suite: dict, sheet: dict) -> Optional[str]:
    """How much of a suite the policy with this sheet was trained on, in words that go on from "it was", or None."""
    found = {}
    for name in sheet["manifests"].get(suite["dataset"], []):
        try:
            manifest = suites.load(name, MANIFEST)
        except SuiteError as error:
            raise SuiteError(f"{sheet['name']} was trained with {name}, says its sheet, and nobody can tell what it knows of "
                             f"{suite['name']}: {error}") from error
        if manifest["dataset"] != suite["dataset"]:
            raise SuiteError(f"{sheet['name']} was trained with {name} on {suite['dataset']}, says its sheet, but that is a "
                             f"{MANIFEST} of {manifest['dataset']}")
        clips = shared(adapter, suite, manifest)
        if clips:
            found[name] = clips
    n = len({clip_id for clips in found.values() for clip_id in clips})
    return (f"trained on {n:,} of the {len(suite['clips']):,} clips in {suite['name']}, or on others from the same drives "
            f"(training manifest{'s' if len(found) > 1 else ''} {', '.join(found)})") if found else None


# ── the command line ─────────────────────────────────────────────────────────────────────

def _reasons(left_out: Sequence[dict]) -> str:
    """Why clips were left out, with their number for each reason and for each suite or file."""
    found, details = collections.Counter(), collections.defaultdict(collections.Counter)
    for clip in left_out:
        found[clip["reason"]] += 1
        details[clip["reason"]].update(clip["detail"])
    return ", ".join(f"{n:,} x {REASONS[reason]}" + (
        f" ({', '.join(f'{what}: {k:,}' for what, k in details[reason].most_common())})" if details[reason] else "")
        for reason, n in found.most_common())


def _count(manifest: dict) -> str:
    drives = {clip["drive"] for clip in manifest["clips"].values()}
    return "\n  ".join(filter(None, [
        f"{manifest['name']}: {len(manifest['clips']):,} clips from {len(drives):,} drives, "
        f"{'which a policy was trained on' if manifest['recorded'] else 'for training'}, {manifest['dataset']}, sha256 {manifest['sha256'][:12]}",
        manifest.get("release") and f"from the Gold release {manifest['release']} (sha256 {manifest['release_sha256'][:12]})",
        manifest["chosen"],
        manifest["left_out"] and f"left out: {_reasons(manifest['left_out'])}",
        manifest["given_up"] and f"given up for training: {', '.join(manifest['given_up'])}. No policy that is trained with this can be judged by "
                                 f"{'it' if len(manifest['given_up']) == 1 else 'them'} any more",
        manifest.get("note")]))


def _absent(adapter, manifest: dict) -> str:
    n = len(set(manifest["clips"]) - set(adapter.list_clips()))
    return f"\n  {n:,} of its {len(manifest['clips']):,} clips {'is' if n == 1 else 'are'} not in the dataset here" if n else ""


def export(adapter, manifest: dict, folder: str) -> List[str]:
    """Write <name>.txt, a clip per line, and <name>.parquet, a row per clip with what is known about it. Returns the clips that are not in
    the dataset here any more, and therefore in neither."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    apart(adapter, manifest)
    here = set(adapter.list_clips())
    clips = {clip_id: about for clip_id, about in manifest["clips"].items() if clip_id in here}
    if not clips:
        raise SuiteError(f"none of the {len(manifest['clips']):,} clips of {manifest['name']} is in the dataset here")
    rows = [{**about, "manifest": manifest["name"], "manifest_sha256": manifest["sha256"], "dataset": manifest["dataset"], "clip_id": clip_id,
             "drive_id": about["drive"], "failed_by": list(about.get("failed_by", {}).items()) or None} for clip_id, about in clips.items()]
    schema = pa.schema([(name, pa.map_(pa.string(), pa.int64()) if kind == "map" else pa.type_for_alias(kind)) for name, kind in COLUMNS.items()])
    os.makedirs(folder, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), os.path.join(folder, f"{manifest['name']}.parquet"))
    with open(os.path.join(folder, f"{manifest['name']}.txt"), "w", encoding="utf-8") as fh:
        fh.writelines(f"{clip_id}\n" for clip_id in clips)
    return [clip_id for clip_id in manifest["clips"] if clip_id not in here]


def main(arguments: Optional[Sequence[str]] = None):
    from adapters import ADAPTERS, get_adapter

    def several(text: str) -> List[str]:
        return list(filter(None, text.split(",")))

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    does = ap.add_subparsers(dest="what", required=True)
    b = does.add_parser("build", help="choose the clips and write manifests/<name>.json")
    b.add_argument("name")
    data = b.add_mutually_exclusive_group(required=True)
    data.add_argument("--dataset", choices=sorted(ADAPTERS))
    data.add_argument("--release", help="a Gold release, as a file of nvidia_ingestion/release_gold.py. It names the dataset")
    b.add_argument("--clips", required=True, help="clip ids with commas between them, a file with one in each line, or 'all'. "
                   "With a release also 'gold', or 'control' for its clips that are not in Gold")
    b.add_argument("--draw", type=int, help="take this many of those that are left, at random")
    b.add_argument("--without", type=several, default=[], help="also leave out the drives of these suites and training manifests, or of the "
                   "clips listed in these files (with commas between them)")
    b.add_argument("--give-up", type=several, default=[], help="suites whose clips may be used for training (with commas between them)")
    b.add_argument("--reserve", type=float, default=RESERVE, help="share of all drives that is kept back for later suites (%(default)s)")
    b.add_argument("--title", default="", help="what it is for, in a few words")
    r = does.add_parser("record", help="write down what a policy has already been trained on, as its publisher lists it")
    r.add_argument("name")
    r.add_argument("--dataset", required=True, choices=sorted(ADAPTERS))
    r.add_argument("--clips", required=True, help="a file with a clip id in each line, or ids with commas between them")
    r.add_argument("--title", default="", help="whose list it is, in a few words")
    c = does.add_parser("check", help="compare the manifests with their hashes and with the suites")
    c.add_argument("names", nargs="*")
    e = does.add_parser("export", help="write <name>.txt, a clip per line, and <name>.parquet, a row per clip")
    e.add_argument("name")
    e.add_argument("--out", required=True, help="folder")
    a = ap.parse_args(arguments)
    try:
        if a.what == "build":
            release = suites.load_release(a.release) if a.release else None
            adapter = get_adapter(release["dataset"] if release else a.dataset)
            manifest = build(adapter, a.name, suites.asked(adapter, a.clips, release), title=a.title, release=release, without=a.without,
                             give_up=a.give_up, reserve=a.reserve, draw=a.draw)
            print(f"{_count(manifest)}\nwrote {suites.save(manifest)}")
        elif a.what == "record":
            adapter = get_adapter(a.dataset)
            manifest = record(adapter, a.name, suites.asked(adapter, a.clips), title=a.title)
            print(f"{_count(manifest)}{_absent(adapter, manifest)}\nwrote {suites.save(manifest)}")
        elif a.what == "check":
            wrong, names = [], a.names or suites.names(MANIFEST)
            if not names:
                print(f"there is no {MANIFEST}")
            for name in names:
                manifest = suites.load(name, MANIFEST)
                adapter = get_adapter(manifest["dataset"])
                print(_count(manifest) + _absent(adapter, manifest))
                met = meets(adapter, manifest)
                print(f"  shares drives with {_where(met)}" if met else
                      "  shares no drive with a suite that judges policies" + (" and was not given up for it" if manifest["given_up"] else ""))
                try:
                    apart(adapter, manifest)
                except SuiteError as error:
                    wrong.append(str(error))
            if wrong:
                raise SuiteError("\n".join(wrong))
        else:
            manifest = suites.load(a.name, MANIFEST)
            adapter = get_adapter(manifest["dataset"])
            gone = export(adapter, manifest, a.out)
            print(_count(manifest) + _absent(adapter, manifest) + (", and not in what was written" if gone else ""))
    except SuiteError as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
