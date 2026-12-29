#!/usr/bin/env python3
"""Which policy can run on which dataset, and if not, why.

Every policy and every dataset has a sheet, a YAML file in registry/. A policy's says what it has to
be given and what it returns, a dataset's what its adapter supplies. Everything here follows from
setting one against the other:

    python registry.py check                            # every policy on every dataset
    python registry.py check --dataset synthetic --policy vavam
    python registry.py table                            # writes the table in registry/README.md

Which cameras they mean, a sheet says with a camera set, a file in registry/cameras/. If the policy names another
one than the dataset, it gets its images converted (cameras.py). A set for a dataset can be written from its adapter:

    python registry.py cameras --dataset my_dataset > registry/cameras/my_dataset.yaml

For a new policy or dataset, fill in registry/policy-form.yaml or registry/dataset-form.yaml. The
suite runner, the gate and the comparison of suites take no policy without a sheet: a number is worth
little when nobody can look up what the policy was given.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime
import glob
import math
import os
from typing import Dict, List, Optional, Tuple

import provenance
from findings import covers
from scenario import Camera

HERE = os.path.dirname(os.path.abspath(__file__))
SHEETS = os.path.join(HERE, "registry")
LEVELS = {"open_loop": "open loop", "closed_loop_tracks": "closed loop on tracks",
          "closed_loop_images": "closed loop with images"}
RUNS, ADAPTED, CANNOT = "runs", "runs adapted", "cannot run"

# The form of a sheet: field -> (what it may be, its value when it is left out). A tuple lists what
# is allowed, a dict describes the fields in it, {"*": ...} those of every entry of a table.
NEEDED = object()               # in the place of a value: the field cannot be left out
NUMBER, TEXT = (int, float), (str, None)
LOOKS_DEG = {"front": 0, "front left": 60, "front right": -60, "rear": 180, "rear left": 130, "rear right": -130}      # to the left
LOOKS = tuple(LOOKS_DEG)
IMAGES = ("photographs", "drawings", None)
LICENCE = {"code": (TEXT, None), "weights": (TEXT, None)}
POLICY = {
    "name": (str, NEEDED), "title": (str, NEEDED), "code": (TEXT, NEEDED),
    "needs": ({
        "images": (IMAGES, None), "camera_set": (TEXT, None),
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
    "trained_on": ([str], []), "manifests": ({"*": [str]}, {}), "seen": ({"*": str}, {}), "waived": ({"*": str}, {}), "licence": (LICENCE, {}),
    "sources": ([str], []), "notes": (TEXT, None)}
DATASET = {
    "name": (str, NEEDED), "title": (str, NEEDED), "images": (IMAGES, None), "camera_set": (TEXT, None),
    "cameras": ({"*": {"looks": (LOOKS, NEEDED), "view_deg": (NUMBER, NEEDED), "width": (int, NEEDED),
                       "height": (int, NEEDED), "hz": (NUMBER, NEEDED)}}, {}),
    "lidar": (bool, False), "tracks": (bool, False), "route": (bool, False), "road_edges": (bool, False),
    "map": (bool, False), "text": (bool, False), "renderer": (TEXT, None), "waived": ({"*": str}, {}),
    "licence": ({"name": (TEXT, None), "until": ((datetime.date, None), None)}, NEEDED),
    "sources": ([str], []), "notes": (TEXT, None)}
CAMERAS = {
    "name": (str, NEEDED), "title": (str, NEEDED), "above_road_m": (NUMBER, 0.0),
    "cameras": ({"*": {"width": (int, NEEDED), "height": (int, NEEDED), "model": (str, "pinhole"), "fx": (NUMBER, NEEDED), "fy": (NUMBER, NEEDED),
                       "cx": (NUMBER, NEEDED), "cy": (NUMBER, NEEDED), "distortion": ([NUMBER], []), "position": ([NUMBER], NEEDED),
                       "rotation": ([NUMBER], NEEDED)}}, NEEDED),
    "licence": (TEXT, None), "sources": ([str], []), "notes": (TEXT, None)}
FORMS = {"policies": "policy-form.yaml", "datasets": "dataset-form.yaml", "cameras": "camera-form.yaml"}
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
    """Those with a sheet in "policies" or "datasets", or the sets in "cameras"."""
    if not os.path.isdir(os.path.join(SHEETS, folder)):         # then a policy would silently get the wrong images
        raise SheetError(f"{os.path.join(SHEETS, folder)} is missing. Copy the folder registry/ as well where you copy evaluation/*.py")
    return sorted(os.path.basename(f)[:-len(".yaml")] for f in glob.glob(os.path.join(SHEETS, folder, "*.yaml")))


def _sheet(folder: str, name: str, form: dict) -> dict:
    import yaml

    if name not in names(folder):
        raise SheetError(f"{name!r} has no sheet in registry/{folder}/. There are {names(folder)}; "
                         f"registry/{FORMS[folder]} is the form for a new one")
    with open(os.path.join(SHEETS, folder, f"{name}.yaml"), encoding="utf-8") as fh:
        sheet = _filled(yaml.safe_load(fh), form, f"registry/{folder}/{name}.yaml")
    if sheet["name"] != name:
        raise SheetError(f"registry/{folder}/{name}.yaml is about {sheet['name']!r}")
    return sheet


def policy(name: str) -> dict:
    sheet = _sheet("policies", name, POLICY)
    if bool(sheet["needs"]["cameras"]) != bool(sheet["needs"]["images"]):
        raise SheetError(f"registry/policies/{name}.yaml: `cameras` and `images` belong together")
    unknown = set(sheet["manifests"]) - set(names("datasets"))
    if unknown:                         # nobody would ever look at these manifests
        raise SheetError(f"registry/policies/{name}.yaml, manifests: there is no dataset {sorted(map(str, unknown))}, only {names('datasets')}")
    if sheet["manifests"] and not sheet["trained_on"]:
        raise SheetError(f"registry/policies/{name}.yaml names training manifests, and `trained_on` says that it was not trained")
    _agrees(sheet["needs"], f"registry/policies/{name}.yaml")
    if sheet["closed_loop"] is None:
        sheet["closed_loop"] = {k: sheet["returns"][k] or usual for k, usual in CLOSED_LOOP.items()}
    problem = cannot_plan(sheet, **sheet["closed_loop"])
    if problem:
        raise SheetError(f"registry/policies/{name}.yaml, closed_loop: {problem}")
    return sheet


def dataset(name: str) -> dict:
    from adapters import ADAPTERS       # knows short names as well

    sheet = _sheet("datasets", ADAPTERS[name].name if name in ADAPTERS else name, DATASET)
    _agrees(sheet, f"registry/datasets/{sheet['name']}.yaml")
    return sheet


def camera_set(name: str) -> Dict[str, Camera]:
    """The cameras of a set, with their places counted from the road."""
    from cameras import LENSES

    sheet, out = _sheet("cameras", name, CAMERAS), {}
    for camera, c in sheet["cameras"].items():
        where, turn = f"registry/cameras/{name}.yaml: {camera}", c["rotation"]
        if len(c["position"]) != 3 or len(turn) != 4 or abs(math.hypot(*turn) - 1) > 1e-3:
            raise SheetError(f"{where}: `position` is x, y, z and `rotation` a unit quaternion x, y, z, w")
        if c["model"] not in LENSES:
            raise SheetError(f"{where}: a lens of the model {c['model']!r} is not known, only {', '.join(LENSES)}")
        x, y, z = c["position"]
        if not z + sheet["above_road_m"] > 0:
            raise SheetError(f"{where} is not above the road. How high is the place that positions are counted from (`above_road_m`)?")
        out[camera] = Camera(camera, c["width"], c["height"], *(float(c[k]) for k in ("fx", "fy", "cx", "cy")), (float(x), float(y), z + sheet["above_road_m"]),
                             tuple(v / math.hypot(*turn) for v in turn), c["model"], tuple(map(float, c["distortion"])))
    return out


def _agrees(sheet: dict, where: str):
    """SheetError if a sheet describes a camera in another way than the set that it names."""
    from cameras import looks_deg, view_deg

    if sheet["camera_set"] is None:
        return
    there = camera_set(sheet["camera_set"])
    for name, c in sheet["cameras"].items():
        if name not in there:
            raise SheetError(f"{where}: registry/cameras/{sheet['camera_set']}.yaml has no {name}, only {', '.join(there)}")
        camera = there[name]
        looks, view = looks_deg(camera), view_deg(camera)
        if abs((looks - LOOKS_DEG[c["looks"]] + 180) % 360 - 180) > 45 or abs(view - (c["view_deg"] or view)) > 5:
            sees = "" if c["view_deg"] is None else f" and sees {c['view_deg']}\u00b0"
            raise SheetError(f"{where}: {name} looks {c['looks']}{sees}. In its set it looks {looks:.0f}\u00b0 to the left and sees {view:.0f}\u00b0")
        if (c.get("width", camera.width), c.get("height", camera.height)) != (camera.width, camera.height):
            raise SheetError(f"{where}: {name} has {c['width']} x {c['height']} pixels, in its set {camera.width} x {camera.height}")


def images(sheet: dict) -> List[tuple]:
    """What policy_client.RemotePolicy has to send along: (camera, number of images, seconds apart)."""
    return [(name, c["images"], c["every_s"]) for name, c in sheet["needs"]["cameras"].items()]


def fingerprint(sheet: dict) -> str:
    """Hash of what decides how this policy drives here, apart from its weights: its own code, the part of
    its sheet that is acted on, and its cameras. Runs from before and after a change are different runs."""
    code, needs = os.path.join(HERE, str(sheet["code"]).split(":")[0].replace(".", os.sep) + ".py"), sheet["needs"]
    own = camera_set(needs["camera_set"]) if needs["camera_set"] else {}
    return provenance.text_hash([sheet[k] for k in ("code", "needs", "returns", "closed_loop")] +
                                [provenance.file_hash(code) if os.path.exists(code) else None] +
                                [dataclasses.asdict(own[name]) for name in needs["cameras"] if own])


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
    important one first, "remarks": what to keep in mind when reading a result, "converted": which cameras of the policy
    get converted images, and what of (_converted), "sensors": what is read of the dataset for that}"""
    needs, cannot, converted = p["needs"], [], {}
    if p["code"] is None:
        cannot.append("there is no bridge to it yet")
    if not d["tracks"]:
        cannot.append("without boxes of the other road users no drive can be scored")
    if needs["cameras"] and level == "closed_loop_tracks":
        cannot.append("it drives by images")
    if level == "closed_loop_images" and not d["renderer"]:
        cannot.append("nothing here can draw this dataset's scenes yet")
    if needs["cameras"] and level != "closed_loop_tracks":
        if d["images"] != needs["images"]:
            cannot.append(f"it knows {needs['images']}, not {d['images']}" if d["images"] else
                          "the dataset has no images")
        elif not own_cameras(p, d):
            cannot += _named(needs["cameras"], d["cameras"])
        elif level == "open_loop":
            problems, converted = _converted(p, d)
            cannot += problems
    if needs["lidar"] and level != "open_loop":
        cannot.append("the simulator has no lidar")
    elif needs["lidar"] and not d["lidar"]:
        cannot.append("the dataset has no lidar")
    # In closed loop, the simulator makes a route of the path of the recorded driver (alpasim_scene.py)
    recorded = needs["route"] and not d["route"] and level != "open_loop"
    cannot += [f"the dataset has no {what}" for key, what in WORDS.items() if needs[key] and not d[key] and not (recorded and key == "route")]
    remarks = [text for name, text in p["seen"].items() if name == d["name"]]
    if cannot:
        return {"answer": CANNOT, "reasons": cannot, "remarks": remarks, "converted": {}, "sensors": []}
    if recorded:
        remarks.append("its route is the path of the recorded driver, since the dataset has none")
    same = needs["camera_set"] == d["camera_set"]
    adapted = [*(_made_from(name, view) for name, view in converted.items()
                 if not (same and [part["camera"] for part in view["from"]] == [name])), *p["adapted"]]
    seen = [part["camera"] for view in converted.values() for part in view["from"]] if own_cameras(p, d) else needs["cameras"]
    return {"answer": ADAPTED if adapted else RUNS, "reasons": adapted, "remarks": remarks, "converted": converted,
            "sensors": [*dict.fromkeys(seen), *(["lidar"] if needs["lidar"] else [])]}


def own_cameras(p: dict, d: dict) -> Optional[str]:
    """The camera set of the policy, if the dataset has other cameras or lacks one of these. In open loop its images are
    converted then, and in closed loop the simulated vehicle carries the policy's cameras."""
    needs = p["needs"]
    there = needs["camera_set"] == d["camera_set"] and all(name in d["cameras"] for name in needs["cameras"])
    return None if there else needs["camera_set"]


def _slow(name: str, c: dict, found: dict) -> List[str]:
    if c["images"] > 1 and c["every_s"] < 1 / found["hz"] - 1e-6:
        return [f"{name} has an image every {1 / found['hz']:g} s, not every {c['every_s']:g} s"]
    return []


def _named(expected: Dict[str, dict], there: Dict[str, dict]) -> List[str]:
    """What is wrong with the cameras of a dataset, for a policy that gets them as they are."""
    absent, others, slow = [], [], []
    for name, c in expected.items():
        found = there.get(name)
        if found and found["looks"] == c["looks"] and c["view_deg"] in (None, found["view_deg"]):
            slow += _slow(name, c, found)
            continue
        wide = "" if c["view_deg"] is None else f", {c['view_deg']:g}\u00b0"
        instead = [f"{n}, {o['view_deg']:g}\u00b0" for n, o in there.items() if o["looks"] == c["looks"]]
        if instead:
            others.append(f"{instead[0]} for {name}{wide}")
        else:
            absent.append(f"{c['looks']} ({name}{wide})")
    return ([f"no camera looks {', '.join(absent)}"] if absent else []) + (
        [f"it knows other cameras ({'; '.join(others)}), and its sheet does not say which, so that images could be converted (camera_set)"]
        if others else []) + slow


def _idle(p: dict) -> List[str]:
    """Cameras that the package of a policy asks for although it does not drive by them: its sheet waives the question."""
    return [name for name in p["needs"]["cameras"] if any(covers(waiver, f"input {name}") for waiver in p["waived"])]


def _converted(p: dict, d: dict) -> Tuple[List[str], Dict[str, dict]]:
    """(what stands in the way, {camera of the policy: {"covered": share of its view, "from": the cameras of the dataset that
    it is made from, each with its `share` of the view and how many times `finer` its pixels are}}). This is for cameras as
    in the two sets. A clip can have others, so the share is computed again for every clip."""
    import cameras

    if d["camera_set"] is None:
        return ["it knows other cameras, and those of the dataset are not described in registry/cameras/, so that images could be converted"], {}
    own, there = camera_set(p["needs"]["camera_set"]), camera_set(d["camera_set"])
    problems, converted = [], {}
    for name, c in p["needs"]["cameras"].items():
        parts = cameras.parts(own[name], [there[n] for n in d["cameras"]])
        covered = round(sum(part.share for part in parts), 4)
        converted[name] = {"covered": covered, "from": [
            {"camera": part.source, "share": round(part.share, 4), "finer": round(part.finer, 3)} for part in parts]}
        if covered < cameras.LEAST and name not in _idle(p):
            problems.append(f"the dataset's cameras cover {covered:.0%} of {name}, which looks {c['looks']}")
        for part in parts:
            problems += _slow(part.source, c, d["cameras"][part.source])
    return list(dict.fromkeys(problems)), converted


def _made_from(name: str, view: dict) -> str:
    """What is done to the images of a camera of the policy, in words."""
    if not view["from"]:
        return f"{name} is black: no camera of the dataset looks there"
    finer = view["from"][0]["finer"]
    return (f"{name} is made from {' and '.join(part['camera'] for part in view['from'])} (covers {view['covered']:.0%} of it" +
            (f", {finer:.1g} times as sharp)" if finer < 0.95 else ")"))


def with_own_cameras(policy, p: dict, converted: Dict[str, dict]):
    """The policy, or if its images have to be `converted` (match), one that sees through its own cameras."""
    if not converted:
        return policy
    from cameras import OwnCameras

    own = camera_set(p["needs"]["camera_set"])
    return OwnCameras(policy, {name: own[name] for name in converted},
                      {name: [part["camera"] for part in view["from"]] for name, view in converted.items()}, _idle(p))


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


def described(adapter, n: int = 9) -> str:
    """A camera set of a dataset as text, from the calibration that its adapter gives: that of the clip that is most like
    the others among `n` from all over the dataset."""
    import numpy as np
    import yaml

    import check_dataset
    from frames import rotation

    clips = {clip: sc.cameras for clip, sc in ((c, adapter.load(c)) for c in check_dataset.chosen(adapter.list_clips(), n)) if sc and sc.cameras}
    if not clips:
        raise SheetError(f"none of {n} clips of {adapter.name} comes with a calibration of its cameras")
    most = max((sorted(cameras) for cameras in clips.values()), key=len)
    clips = {clip: cameras for clip, cameras in clips.items() if sorted(cameras) == most}
    numbers = np.array([[v for name in most for c in (cameras[name],) for v in (
        *c.position, *rotation(*c.rotation).ravel(), c.fx / c.width, c.fy / c.width, c.cx / c.width, c.cy / c.width)] for cameras in clips.values()])
    clip = list(clips)[int(np.abs(numbers - np.median(numbers, 0)).sum(1).argmin())]
    return yaml.safe_dump({"name": adapter.name, "title": f"cameras of {adapter.name}", "cameras": {name: {
        **{k: getattr(c, k) for k in ("width", "height", "model")}, **{k: round(float(getattr(c, k)), 4) for k in ("fx", "fy", "cx", "cy")},
        **{k: [float(f"{v:.7g}") for v in getattr(c, k)] for k in ("distortion", "position", "rotation")}} for name, c in clips[clip].items()},
        "licence": None, "sources": [], "notes": f"As in {clip}, which is most like the other {len(clips) - 1} of {len(clips)} clips from all over the dataset."},
        sort_keys=False, default_flow_style=None, width=150)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=["check", "table", "cameras"])
    ap.add_argument("--dataset", action="append")
    ap.add_argument("--policy", action="append")
    a = ap.parse_args()
    try:
        if a.what == "cameras":
            from adapters import get_adapter

            for name in a.dataset or ap.error("cameras: of which --dataset?"):
                print(described(get_adapter(name)), end="")
            return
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
