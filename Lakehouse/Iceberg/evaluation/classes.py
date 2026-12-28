"""The classes that a result is broken down by, and what the drives in each of them say.

A suite holds what was known about each of its clips when it was built:

    situation    the kind of situation that the dataset says it shows, or what brought the clip into Gold (release_gold.py)
    condition    day, dawn_dusk or night: the scenario class (EPISODES.md), as far as it can differ within a suite. All of its
                 cases have the same serving mode, and none is augmented
    traffic      how much traffic there is and how hard it is to see: the two axes behind Gold. Both are ranks from 0 to 1
    perception   among all clips of the dataset, as the Gold release has them, and are looked at in four ranges

Each of the four is looked at alone, since hardly a drive would be left where they cross. An aspect of which nothing is known
for any clip is left out.

Classes are reported and decide nothing: they hold too few drives. Because many are looked at together, their intervals are wider
than the one of a verdict: only then are all of them right at the same time in 95% of such tables (intervals.together)."""
from __future__ import annotations

import math
import os
import sys
from typing import Dict, Iterable, List, Optional, Sequence

from intervals import CRITICAL, fewest_drives, of_values, together

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.append(_REPO)              # for nvidia_ingestion. What is used of it needs no Spark

# Each with the name that a reader sees, and what it means
ASPECTS = {"situation": ("situation", "the kind of situation it shows, or what brought it into Gold"),
           "condition": ("light", "day, dawn or dusk, night"),
           "traffic": ("traffic", "how much there is, as a rank among all clips of the dataset"),
           "perception": ("perception", "how hard it is to see, as a rank among all clips of the dataset")}
ALL, NOT_KNOWN = "all", "not known"
# Where the ranges of the two axes end. In the usual Gold, a tenth of the dataset, a clip from 0.98 on is there because of this
# axis alone, if the two have nothing to do with each other.
RANGES = ((0.50, "0-50%"), (0.90, "50-90%"), (0.98, "90-98%"), (math.inf, "98-100%"))
# In this order. Situations are in the order of the alphabet
ORDER = {"condition": ("day", "dawn_dusk", "night"), "traffic": tuple(name for _, name in RANGES)}
ORDER["perception"] = ORDER["traffic"]
# A policy that never fails in a class may still fail in more than one of ten drives of its kind if it has too few of them
SEEN = 0.10


# ── what is known about a clip ───────────────────────────────────────────────────────────

def conditions(adapter, clips: Iterable[str]) -> Dict[str, str]:
    """{clip: day, dawn_dusk or night}, without those of which nobody can tell. By the rule of the Gold scorer and of
    nvidia_gold.episode: from the sky in the pictures if somebody has measured it, else from the height of the sun."""
    from nvidia_ingestion.build_episode_tables import clip_conditions, label_files, measured_sky
    from nvidia_ingestion.daylight import condition_label, when

    clips, root = list(clips), getattr(adapter, "root", None)
    meta, sky = label_files(root) if root else (None, None)
    if meta and os.path.exists(meta):
        # NVIDIA's dataset has a file with the month and the hour, which is no time that clip_info could return
        found = clip_conditions(clips, meta, sky)
    else:
        measured, found = measured_sky(sky) if sky else {}, {}
        for clip_id in clips:
            info = adapter.clip_info(clip_id)
            try:
                date, hour = when(info.recorded_at)
            except ValueError as error:
                raise ValueError(f"{clip_id}: {error}") from error
            found[clip_id] = condition_label(hour, date and date[5:7], info.country, measured.get(clip_id), placeholder=False)
    return {clip_id: condition for clip_id, condition in found.items() if condition != "unknown"}


def of_clip(about: dict) -> Dict[str, str]:
    """{aspect: class} of a clip, from what its suite says about it."""
    def named(aspect):
        value = about.get(aspect)
        if value is None:
            return NOT_KNOWN
        return next(name for end, name in RANGES if value < end) if aspect in ("traffic", "perception") else value
    return {aspect: named(aspect) for aspect in ASPECTS}


def split(suite: dict) -> List[dict]:
    """The classes of a suite: {"aspect", "class", "position", "clips", "critical"}, first the one with all clips."""
    of = {clip_id: of_clip(about) for clip_id, about in suite["clips"].items()}
    parts = [{"aspect": ALL, "class": ALL, "position": 0, "clips": set(of)}]
    for aspect in ASPECTS:
        found: Dict[str, set] = {}
        for clip_id, names in of.items():
            found.setdefault(names[aspect], set()).add(clip_id)
        if set(found) == {NOT_KNOWN}:
            continue
        order = [*(ORDER.get(aspect) or sorted(set(found) - {NOT_KNOWN})), NOT_KNOWN]
        parts += [{"aspect": aspect, "class": name, "position": order.index(name), "clips": found[name]}
                  for name in order if name in found]
    # A class that holds every clip is the whole suite once more, with the same interval
    wide = together(sum(part["clips"] != parts[0]["clips"] for part in parts))
    return [{**part, "critical": CRITICAL if part["clips"] == parts[0]["clips"] else wide} for part in parts]


# ── from rows to drives ──────────────────────────────────────────────────────────────────

def per_case(rows: Sequence[dict], measure: str) -> Dict[str, dict]:
    """episode_id -> its drive, and the mean over the seeds. Cases that nobody can judge are not in it."""
    found: Dict[str, dict] = {}
    for row in rows:
        if row["failed"] is not None:
            found.setdefault(row["episode_id"], {"drive": row["drive_id"], "values": []})["values"].append(float(row[measure]))
    return {key: {**case, "value": sum(case["values"]) / len(case["values"])} for key, case in found.items()}


def per_drive(cases: Dict[str, dict], values: Dict[str, float]) -> List[float]:
    """The means over the cases of each drive: clips of one drive resemble each other, so together they count once."""
    drives: Dict[str, list] = {}
    for key, value in values.items():
        drives.setdefault(cases[key]["drive"], []).append(value)
    return [sum(v) / len(v) for v in drives.values()]


def rows_in(part: dict, rows: Sequence[dict]) -> List[dict]:
    return [row for row in rows if row["clip_id"] in part["clips"]]


def of_run(suite: dict, rows: Sequence[dict]) -> List[dict]:
    """How a policy does in each class: the share of failed cases and the score, averaged over drives, and their intervals.
    `few`: not a single failure in so many drives would still not say that it fails in at most one of ten."""
    out = []
    for part in split(suite):
        line = {**{k: part[k] for k in ("aspect", "class", "position")}, "drives": 0, "cases": 0,
                **{f"{measure}{end}": None for measure in ("failed", "score") for end in ("", "_low", "_high")}}
        for measure in ("failed", "score"):
            cases = per_case(rows_in(part, rows), measure)
            values = per_drive(cases, {key: case["value"] for key, case in cases.items()})
            if values:
                low, high = of_values(values, part["critical"])
                line.update({"drives": len(values), "cases": len(cases), measure: sum(values) / len(values),
                             f"{measure}_low": low, f"{measure}_high": high})
        out.append({**line, "few": line["drives"] < fewest_drives(SEEN, part["critical"])})
    return out


# ── how it is printed ────────────────────────────────────────────────────────────────────

def lines(parts: Sequence[dict], cells) -> List[str]:
    """A line for each class, under the name that its aspect has for a reader. `cells` gives the text of a class."""
    out: List[str] = []
    before: Optional[str] = None
    for part in parts:
        if part["aspect"] == ALL:
            continue
        if part["aspect"] != before:
            before = part["aspect"]
            out.append(f"  by {ASPECTS[before][0]}")
        out.append(f"    {part['class']:<13.13} {cells(part)}")
    return out
