#!/usr/bin/env python3
"""Which policy can run on which dataset, and if not, why.

Every policy and every dataset has a sheet, a YAML file in registry/. A policy's says what it has to
be given and what it returns, a dataset's what its adapter supplies. Everything here follows from
setting one against the other:

    python registry.py check                            # every policy on every dataset
    python registry.py check --dataset synthetic --policy vavam
    python registry.py table                            # writes the table in registry/README.md

For a new policy or dataset, fill in registry/policy-form.yaml or registry/dataset-form.yaml. The
suite runner and the gate take no policy without a sheet: a number is worth little when nobody can
look up what the policy was given.
"""
from __future__ import annotations

import argparse
import datetime
import glob
import os
from typing import Dict, List, Optional

import provenance

HERE = os.path.dirname(os.path.abspath(__file__))
SHEETS = os.path.join(HERE, "registry")
LEVELS = {"open_loop": "open loop", "closed_loop_tracks": "closed loop on tracks",
          "closed_loop_images": "closed loop with images"}
RUNS, ADAPTED, CANNOT = "runs", "runs adapted", "cannot run"

# The form of a sheet: field -> (what it may be, its value when it is left out). A tuple lists what
# is allowed, a dict describes the fields in it, {"*": ...} those of every entry of a table.
NEEDED = object()               # in the place of a value: the field cannot be left out
NUMBER, TEXT = (int, float), (str, None)
LOOKS = tuple(f"{end}{side}" for end in ("front", "rear") for side in ("", " left", " right"))
IMAGES = ("photographs", "drawings", None)
LICENCE = {"code": (TEXT, None), "weights": (TEXT, None)}
POLICY = {
    "name": (str, NEEDED), "title": (str, NEEDED), "code": (TEXT, NEEDED),
    "needs": ({
        "images": (IMAGES, None),
        "cameras": ({"*": {"looks": (LOOKS, NEEDED), "view_deg": ((*NUMBER, None), NEEDED),
                           "images": (int, NEEDED), "every_s": (NUMBER, NEEDED)}}, {}),
        "motion": (bool, False), "lidar": (bool, False), "tracks": (bool, False), "route": (bool, False),
        "map": (bool, False), "text": (bool, False), "recording": (bool, False)}, NEEDED),
    "adapted": ([str], []),
    "returns": ({"horizon_s": ((*NUMBER, None), NEEDED), "step_s": ((*NUMBER, None), NEEDED)}, NEEDED),
    "closed_loop": ({"horizon_s": (NUMBER, NEEDED), "step_s": (NUMBER, NEEDED)}, None),
    "seeded": ((bool, None), None),
    "runs_on": ({"gpu_gb": ((*NUMBER, None), None), "python": (TEXT, None), "torch": (TEXT, None),
                 "arm": (TEXT, None)}, {}),
    "trained_on": ([str], []), "seen": ({"*": str}, {}), "waived": ({"*": str}, {}), "licence": (LICENCE, {}),
    "sources": ([str], []), "notes": (TEXT, None)}
DATASET = {
    "name": (str, NEEDED), "title": (str, NEEDED), "images": (IMAGES, None),
    "cameras": ({"*": {"looks": (LOOKS, NEEDED), "view_deg": (NUMBER, NEEDED), "width": (int, NEEDED),
                       "height": (int, NEEDED), "hz": (NUMBER, NEEDED)}}, {}),
    "lidar": (bool, False), "tracks": (bool, False), "route": (bool, False), "road_edges": (bool, False),
    "map": (bool, False), "text": (bool, False), "renderer": (TEXT, None), "waived": ({"*": str}, {}),
    "licence": ({"name": (TEXT, None), "until": ((datetime.date, None), None)}, NEEDED),
    "sources": ([str], []), "notes": (TEXT, None)}
# What a policy with a sheet that leaves it open is asked for in closed loop.
CLOSED_LOOP = {"horizon_s": 4.0, "step_s": 0.1}
WORDS = {"route": "route", "map": "map", "text": "instructions in words"}


class SheetError(ValueError):
    """A sheet is missing or not filled in as its form asks."""


def _filled(value, form, where: str):
    """`value` with every field of the form, or SheetError saying what is wrong with it."""
    if isinstance(form, dict):
        if not isinstance(value, dict):
            raise SheetError(f"{where}: {value!r} is no table")
        if "*" in form:
            return {k: _filled(v, form["*"], f"{where}.{k}") for k, v in value.items()}
        if set(value) - set(form):
            raise SheetError(f"{where}: no field is called {sorted(map(str, set(value) - set(form)))}; "
                             f"there are {sorted(form)}")
        out = {}
        for key, (kind, default) in form.items():
            left_out = value.get(key) is None and (key not in value or isinstance(kind, (dict, list)))
            if left_out and default is NEEDED:
                raise SheetError(f"{where}: {key!r} is missing")
            if left_out and default is None:
                out[key] = None
            else:
                out[key] = _filled(default if left_out else value[key], kind, f"{where}.{key}")
        return out
    if isinstance(form, list):
        if not isinstance(value, list):
            raise SheetError(f"{where}: {value!r} is no list")
        return [_filled(v, form[0], f"{where}[{i}]") for i, v in enumerate(value)]
    allowed = form if isinstance(form, tuple) else (form,)
    if not any(type(value) is one if isinstance(one, type) else value == one for one in allowed):
        raise SheetError(f"{where}: {value!r} is not " +
                         " or ".join(one.__name__ if isinstance(one, type) else repr(one) for one in allowed))
    return value


def names(folder: str) -> List[str]:
    """Those with a sheet in "policies" or "datasets"."""
    return sorted(os.path.basename(f)[:-len(".yaml")] for f in glob.glob(os.path.join(SHEETS, folder, "*.yaml")))


def _sheet(folder: str, name: str, form: dict) -> dict:
    import yaml

    if name not in names(folder):
        form_file = {"policies": "policy-form.yaml", "datasets": "dataset-form.yaml"}[folder]
        raise SheetError(f"{name!r} has no sheet in registry/{folder}/. There are {names(folder)}; "
                         f"registry/{form_file} is the form for a new one")
    with open(os.path.join(SHEETS, folder, f"{name}.yaml"), encoding="utf-8") as fh:
        sheet = _filled(yaml.safe_load(fh), form, f"registry/{folder}/{name}.yaml")
    if sheet["name"] != name:
        raise SheetError(f"registry/{folder}/{name}.yaml is about {sheet['name']!r}")
    return sheet


def policy(name: str) -> dict:
    sheet = _sheet("policies", name, POLICY)
    if bool(sheet["needs"]["cameras"]) != bool(sheet["needs"]["images"]):
        raise SheetError(f"registry/policies/{name}.yaml: `cameras` and `images` belong together")
    if sheet["closed_loop"] is None:
        sheet["closed_loop"] = {k: sheet["returns"][k] or usual for k, usual in CLOSED_LOOP.items()}
    problem = cannot_plan(sheet, **sheet["closed_loop"])
    if problem:
        raise SheetError(f"registry/policies/{name}.yaml, closed_loop: {problem}")
    return sheet


def dataset(name: str) -> dict:
    from adapters import ADAPTERS       # knows short names as well

    return _sheet("datasets", ADAPTERS[name].name if name in ADAPTERS else name, DATASET)


def images(sheet: dict) -> List[tuple]:
    """What policy_client.RemotePolicy has to send along: (camera, number of images, seconds apart)."""
    return [(name, c["images"], c["every_s"]) for name, c in sheet["needs"]["cameras"].items()]


def fingerprint(sheet: dict) -> str:
    """Hash of what decides how this policy drives here, apart from its weights: its own code, and the
    part of its sheet that is acted on. Runs from before and after a change are different runs."""
    code = os.path.join(HERE, str(sheet["code"]).split(":")[0].replace(".", os.sep) + ".py")
    return provenance.text_hash([sheet[k] for k in ("code", "needs", "returns", "closed_loop")] +
                                [provenance.file_hash(code) if os.path.exists(code) else None])


def cannot_plan(sheet: dict, horizon_s: float, step_s: float) -> Optional[str]:
    """Why this policy has no plan of that length, or none with points that far apart."""
    furthest, step = sheet["returns"]["horizon_s"], sheet["returns"]["step_s"]
    if furthest is not None and horizon_s > furthest + 1e-9:
        return f"{sheet['name']} plans {furthest:g} s ahead, not {horizon_s:g} s"
    if step is not None and (step_s < step - 1e-9 or abs(step_s / step - round(step_s / step)) > 1e-6):
        return f"the points of {sheet['name']} are {step:g} s apart, which cannot give one every {step_s:g} s"
    return None


def match(p: dict, d: dict, level: str) -> dict:
    """{"answer": RUNS, ADAPTED or CANNOT, "reasons": what is adapted, or why it cannot run, the most
    important one first, "remarks": what to keep in mind when reading a result}"""
    needs, cannot = p["needs"], []
    if p["code"] is None:
        cannot.append("there is no bridge to it yet")
    if not d["tracks"]:
        cannot.append("without boxes of the other road users no drive can be scored")
    if needs["cameras"] and level == "closed_loop_tracks":
        cannot.append("it drives by images")
    if level == "closed_loop_images" and not d["renderer"]:
        cannot.append("nothing here can draw this dataset's scenes yet")
    if needs["cameras"] and level != "closed_loop_tracks":
        if d["images"] == needs["images"]:
            cannot += _cameras(needs["cameras"], d["cameras"])
        else:
            cannot.append(f"it knows {needs['images']}, not {d['images']}" if d["images"] else
                          "the dataset has no images")
    if needs["lidar"] and level != "open_loop":
        cannot.append("the simulator has no lidar")
    elif needs["lidar"] and not d["lidar"]:
        cannot.append("the dataset has no lidar")
    cannot += [f"the dataset has no {what}" for key, what in WORDS.items() if needs[key] and not d[key]]
    remarks = [text for name, text in p["seen"].items() if name == d["name"]]
    if cannot:
        return {"answer": CANNOT, "reasons": cannot, "remarks": remarks}
    return {"answer": ADAPTED if p["adapted"] else RUNS, "reasons": list(p["adapted"]), "remarks": remarks}


def _cameras(expected: Dict[str, dict], there: Dict[str, dict]) -> List[str]:
    """What is wrong with the cameras that a policy expects."""
    absent, others, slow = [], [], []
    for name, c in expected.items():
        found = there.get(name)
        if found and found["looks"] == c["looks"] and c["view_deg"] in (None, found["view_deg"]):
            if c["images"] > 1 and c["every_s"] < 1 / found["hz"] - 1e-6:
                slow.append(f"{name} has an image every {1 / found['hz']:g} s, not every {c['every_s']:g} s")
            continue
        wide = "" if c["view_deg"] is None else f", {c['view_deg']:g}\u00b0"
        instead = [f"{n}, {o['view_deg']:g}\u00b0" for n, o in there.items() if o["looks"] == c["looks"]]
        if instead:
            others.append(f"{instead[0]} for {name}{wide}")
        else:
            absent.append(f"{c['looks']} ({name}{wide})")
    return ([f"no camera looks {', '.join(absent)}"] if absent else []) + (
        [f"images would have to be re-projected, which is not built yet: {'; '.join(others)}"] if others else []) + slow


def table() -> str:
    """The answers for all sheets, as Markdown, each with its first reason. Rules come before learned
    policies."""
    parts, sheets = [], sorted(map(policy, names("policies")), key=lambda p: (bool(p["trained_on"]), p["name"]))
    for d in map(dataset, names("datasets")):
        parts += [f"### {d['title'][0].upper()}{d['title'][1:]}", "",
                  "| policy | " + " | ".join(LEVELS.values()) + " |", "|---" * (len(LEVELS) + 1) + "|"]
        for p in sheets:
            cells = [match(p, d, level) for level in LEVELS]
            parts.append(f"| `{p['name']}` | " + " | ".join(
                c["answer"] + (f": {'; '.join(c['reasons']) if c['answer'] == ADAPTED else c['reasons'][0]}"
                               if c["reasons"] else "") for c in cells) + " |")
        parts.append("")
    return "\n".join(parts)


BEGIN, END = "<!-- table: written by registry.py -->", "<!-- end of the table -->"


def readme() -> str:
    """registry/README.md with the table as it has to be."""
    with open(os.path.join(SHEETS, "README.md"), encoding="utf-8") as fh:
        text = fh.read()
    before, rest = text.split(BEGIN)
    return f"{before}{BEGIN}\n\n{table()}\n{END}{rest.split(END)[1]}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=["check", "table"])
    ap.add_argument("--dataset", action="append")
    ap.add_argument("--policy", action="append")
    a = ap.parse_args()
    try:
        if a.what == "table":
            text = readme()
            with open(os.path.join(SHEETS, "README.md"), "w", encoding="utf-8") as fh:
                fh.write(text)
            return
        sheets = [policy(name) for name in a.policy or names("policies")]
        for d in [dataset(name) for name in a.dataset or names("datasets")]:
            until = d["licence"]["until"]
            print(f"{d['name']}: {d['title']}" + (f"\n  its licence ends on {until}" if until else ""))
            for p in sheets:
                print(f"\n  {p['name']}: {p['title']}")
                for level, title in LEVELS.items():
                    m = match(p, d, level)
                    print(f"    {title + ':':26s}{m['answer']}" + "".join(f"\n{'':30s}{r}" for r in m["reasons"]))
                for remark in m["remarks"]:
                    print(f"    note: {remark}")
            print()
    except SheetError as error:
        raise SystemExit(str(error))


if __name__ == "__main__":
    main()
