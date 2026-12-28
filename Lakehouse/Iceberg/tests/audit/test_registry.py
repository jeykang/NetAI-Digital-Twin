"""The sheets of policies and datasets (registry.py), and what follows from setting one against the other."""
import ast
import copy
import dataclasses
import datetime
import math

import pytest

from .contracts import LAKEHOUSE, expect

EVALUATION = LAKEHOUSE / "evaluation"


@pytest.fixture
def registry(evaluation):
    pytest.importorskip("numpy")            # the adapters need it
    import registry

    return registry


def _classes(path):
    """{class: (what `name` it gives itself, whether it plans)} of a module, without importing it."""
    found = {}
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.ClassDef):
            name = [ast.literal_eval(n.value) for n in node.body if isinstance(n, ast.Assign)
                    and getattr(n.targets[0], "id", None) == "name" and isinstance(n.value, ast.Constant)]
            bases = [b.id for b in node.bases if isinstance(b, ast.Name)]
            plans = any(isinstance(n, ast.FunctionDef) and n.name == "plan" for n in node.body) or any(
                found.get(b, (None, False))[1] for b in bases)
            found[node.name] = (name[0] if name else None, plans)
    return found


def _constants(path):
    """The names that a module gives to plain values, without importing it."""
    found = {}
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Assign):
            try:
                value = ast.literal_eval(node.value)
            except ValueError:
                continue
            names = node.targets[0].elts if isinstance(node.targets[0], ast.Tuple) else [node.targets[0]]
            found.update(zip([n.id for n in names], value if len(names) > 1 else [value]))
    return found


# ── the sheets agree with the code ────────────────────────────────────────


def test_every_policy_has_a_sheet_that_points_to_it(registry):
    here = {}
    for path in [EVALUATION / "policies.py", EVALUATION / "stand_in.py", *EVALUATION.glob("policy_*.py")]:
        for cls, (name, plans) in _classes(path).items():
            if name and plans and cls != "Policy" and not cls.startswith("_"):      # not what others derive from
                here[name] = f"{path.stem}:{cls}"
    sheets = {n: registry.policy(n) for n in registry.names("policies")}
    built = {n for n, sheet in sheets.items() if sheet["code"]}
    expect(here.keys() == built, f"these policies and these sheets do not go together: {here.keys() ^ built}")
    for name, code in here.items():
        expect(sheets[name]["code"] == code, f"the sheet of {name} points to {sheets[name]['code']}, not {code}")


def test_the_built_in_policies_have_what_their_sheets_say(registry):
    import policies

    for name in policies.BUILTIN:
        cls, sheet = policies.BUILTIN[name], registry.policy(name)
        expect(sheet["code"] == f"policies:{cls.__name__}", f"{name} is {cls}")
        expect(sheet["needs"]["recording"] == cls.needs_scenario, f"{name}: does it get the recorded future?")
        expect(bool(sheet["needs"]["cameras"]) == cls.needs_sensors, f"{name}: does it look at images?")


@pytest.mark.parametrize("name, module, cameras, images, every_s", [
    ("vavam", "policy_vavam", lambda c: [c["CAMERA"]], lambda c: c["N_FRAMES"], lambda c: c["FRAME_DT_US"]),
    ("diffusiondrive", "policy_diffusiondrive", lambda c: [c["CAM_L"], c["CAM_F"], c["CAM_R"]], lambda c: 1, None),
    ("alpamayo_1_5", "policy_alpamayo", lambda c: [n for n, _ in c["CAMERAS"]], lambda c: 4,
     lambda c: c["HISTORY_DT_US"]),
    ("alpamayo_r1", "policy_alpamayo", lambda c: [n for n, _ in c["CAMERAS"]], lambda c: 4,
     lambda c: c["HISTORY_DT_US"]),
    ("alpamayo2_super", "policy_alpamayo", lambda c: [n for n, _ in c["A2_CAMERAS"]], lambda c: c["A2_FRAMES"],
     lambda c: c["HISTORY_DT_US"]),
])
def test_a_learned_policy_is_sent_the_images_its_code_asks_for(registry, name, module, cameras, images, every_s):
    constants = _constants(EVALUATION / f"{module}.py")
    sent = registry.images(registry.policy(name))
    expect([camera for camera, _, _ in sent] == cameras(constants), f"{name} is sent {sent}")
    expect({n for _, n, _ in sent} == {images(constants)}, f"{name} is sent {sent}")
    if every_s:
        expect({round(1e6 * dt) for _, _, dt in sent} == {every_s(constants)}, f"{name} is sent {sent}")


def test_the_synthetic_dataset_has_what_its_sheet_says(registry):
    from adapters import get_adapter

    sheet, adapter = registry.dataset("synthetic"), get_adapter("synthetic")
    sc = adapter.load(adapter.list_clips()[0])
    expect([bool(sc.agents), bool(sc.route), bool(sc.road_edges)] ==
           [sheet[k] for k in ("tracks", "route", "road_edges")], "the sheet and the scenario do not agree")
    expect(set(sc.cameras) == set(sheet["cameras"]), f"cameras {sc.cameras}")
    expect(registry.camera_set(sheet["camera_set"]) == sc.cameras, f"registry/cameras/ and the scenario: {sc.cameras}")
    for camera in sc.cameras.values():
        told = sheet["cameras"][camera.name]
        view = 2 * math.degrees(math.atan(camera.width / 2 / camera.fx))
        expect((camera.width, camera.height) == (told["width"], told["height"]), f"{camera} against {told}")
        expect(abs(view - told["view_deg"]) < 1, f"{camera.name} sees {view} degrees")


def test_the_nvidia_dataset_has_the_cameras_its_sheet_says(registry):
    from adapters import NvidiaAdapter

    sheet = registry.dataset("nvidia")
    expect(sheet["name"] == NvidiaAdapter.name, "the short name leads to the sheet")
    expect(set(sheet["cameras"]) == set(NvidiaAdapter.CAMERAS) == set(registry.camera_set(sheet["camera_set"])), f"cameras {sorted(sheet['cameras'])}")
    for name, camera in sheet["cameras"].items():
        expect(name.endswith(f"_{camera['view_deg']}fov"), f"{name} sees {camera['view_deg']} degrees")
        for word in ("rear", "left", "right"):
            expect((word in name) == (word in camera["looks"]), f"{name} looks {camera['looks']}")
    expect(not (sheet["route"] or sheet["road_edges"] or sheet["map"]), "the dataset has none of these")
    expect(isinstance(sheet["licence"]["until"], datetime.date), "the end of the licence is a date")


def test_every_adapter_has_a_sheet(registry):
    from adapters import ADAPTERS

    expect({cls.name for cls in ADAPTERS.values()} == set(registry.names("datasets")), registry.names("datasets"))


def test_the_table_in_the_readme_is_up_to_date(registry):
    text = (EVALUATION / "registry" / "README.md").read_text()
    expect(text == registry.readme(), "run: python registry.py table")
    for name in registry.names("policies"):
        expect(text.count(f"| `{name}` |") == len(registry.names("datasets")), f"{name} is in every table")


@pytest.mark.parametrize("form, fields", [("policy-form.yaml", "POLICY"), ("dataset-form.yaml", "DATASET"), ("camera-form.yaml", "CAMERAS")])
def test_the_blank_forms_can_be_filled_in(registry, form, fields):
    yaml = pytest.importorskip("yaml")
    fields = getattr(registry, fields)
    sheet = yaml.safe_load((EVALUATION / "registry" / form).read_text())
    registry._filled(sheet, fields, form)
    # `text` of a dataset: no adapter supplies any yet
    expect(sheet.keys() | {"text"} == fields.keys() | {"text"}, f"left out: {fields.keys() - sheet.keys()}")
    if "needs" in fields:
        expect(sheet["needs"].keys() == fields["needs"][0].keys(), f"needs: {sorted(sheet['needs'])}")
    if fields is registry.CAMERAS:
        camera, = sheet["cameras"].values()
        expect(camera.keys() == fields["cameras"][0]["*"].keys(), f"a camera: {sorted(camera)}")


# ── what is refused ──────────────────────────────────────────────────────


def test_a_policy_without_a_sheet_is_refused(registry):
    with pytest.raises(registry.SheetError, match="'nobody' has no sheet.*route_idm.*policy-form.yaml"):
        registry.policy("nobody")
    with pytest.raises(registry.SheetError, match="'nowhere' has no sheet.*synthetic.*dataset-form.yaml"):
        registry.dataset("nowhere")
    with pytest.raises(registry.SheetError, match="has no sheet"):
        registry.policy("../policies/vavam")
    with pytest.raises(registry.SheetError, match="'none' has no sheet in registry/cameras/.*nuplan.*camera-form.yaml"):
        registry.camera_set("none")


GOOD = """
name: mine
title: a policy
code: mine:Mine
needs: {images: photographs, cameras: {front: {looks: front, view_deg: 90, images: 2, every_s: 0.5}}}
returns: {horizon_s: 3.0, step_s: 0.5}
"""


@pytest.fixture
def folder(registry, tmp_path, monkeypatch):
    """A registry of our own: `write(text)` makes the sheet of the policy `mine` in it."""
    for kind in ("policies", "datasets", "cameras"):
        (tmp_path / kind).mkdir()
    monkeypatch.setattr(registry, "SHEETS", str(tmp_path))
    return lambda text, name="mine", kind="policies": (tmp_path / kind / f"{name}.yaml").write_text(text)


def test_what_a_sheet_leaves_out_gets_its_usual_value(registry, folder):
    folder(GOOD + "adapted:\nseen:\n")
    sheet = registry.policy("mine")
    expect(sheet["needs"]["lidar"] is False and sheet["needs"]["route"] is False, sheet["needs"])
    expect(sheet["adapted"] == [] and sheet["seen"] == {} and sheet["seeded"] is None, sheet)
    expect(sheet["licence"] == {"code": None, "weights": None}, sheet["licence"])
    expect(sheet["closed_loop"] == {"horizon_s": 3.0, "step_s": 0.5}, "closed loop asks for what it returns")


@pytest.mark.parametrize("old, new, problem", [
    ("title:", "titel:", "no field is called .'titel'."),
    ("title: a policy\n", "", "'title' is missing"),
    ("name: mine", "name: yours", "is about 'yours'"),
    ("images: photographs", "images: pictures", "'pictures' is not 'photographs' or 'drawings'"),
    ("images: photographs, ", "", "belong together"),
    ("looks: front", "looks: ahead", "'ahead' is not 'front'"),
    ("images: 2", "images: two", "needs.cameras.front.images: 'two' is not int"),
    ("needs: {", "needs: {lidar: null, ", "needs.lidar: None is not bool"),
    ("needs: {", "needs: {lidar: 1, ", "needs.lidar: 1 is not bool"),
    ("horizon_s: 3.0", "horizon_s: true", "returns.horizon_s: True is not int or float"),
    ("returns: {horizon_s: 3.0, step_s: 0.5}", "returns: 3.0", "3.0 is no table"),
    ("returns: {horizon_s: 3.0, step_s: 0.5}", "returns:", "'returns' is missing"),
    ("returns:", "closed_loop: {horizon_s: 4.0, step_s: 0.5}\nreturns:", "closed_loop: mine plans 3 s ahead"),
    ("title: a policy", "title: a policy\nadapted: is told nothing", "is no list"),
])
def test_a_sheet_that_is_not_filled_in_properly_is_refused(registry, folder, old, new, problem):
    expect(GOOD.count(old) >= 1, f"{old!r} is in the sheet")
    folder(GOOD.replace(old, new, 1))
    with pytest.raises(registry.SheetError, match=problem):
        registry.policy("mine")


SET = """
name: own
title: one camera
above_road_m: 0.5
cameras:
  front: {width: 1000, height: 500, fx: 500.0, fy: 500.0, cx: 499.5, cy: 249.5, position: [1.5, 0.0, 0.9], rotation: [-0.5, 0.5, -0.5, 0.5]}
"""
SEEN = GOOD.replace("images: photographs,", "images: photographs, camera_set: own,")


def test_a_camera_set_gives_places_above_the_road(registry, folder):
    from scenario import Camera

    folder(SET, "own", "cameras")
    expect(registry.camera_set("own") == {"front": Camera("front", 1000, 500, 500.0, 500.0, 499.5, 249.5, (1.5, 0.0, 1.4), (-0.5, 0.5, -0.5, 0.5))},
           f"{registry.camera_set('own')}")
    folder(SEEN)
    expect(registry.policy("mine")["needs"]["camera_set"] == "own", "sheet and set agree")


@pytest.mark.parametrize("old, new, problem", [
    ("position: [1.5, 0.0, 0.9]", "position: [1.5, 0.9]", "`position` is x, y, z"),
    ("rotation: [-0.5, 0.5, -0.5, 0.5]", "rotation: [-0.5, 0.5, -0.5]", "a unit quaternion"),
    ("rotation: [-0.5, 0.5, -0.5, 0.5]", "rotation: [-0.5, 0.5, -0.5, 0.6]", "a unit quaternion"),
    ("width: 1000", "model: kannala, width: 1000", "'kannala' is not known, only pinhole, fisheye, ftheta"),
    ("above_road_m: 0.5\n", "above_road_m: -0.9\n", "front is not above the road"), ("fx: 500.0, ", "", "'fx' is missing"),
    ("position: [1.5, 0.0, 0.9]", "position: [1.5, left, 0.9]", "'left' is not int or float"), ("name: own", "name: other", "is about 'other'")])
def test_a_camera_set_that_cannot_be_right_is_refused(registry, folder, old, new, problem):
    expect(SET.count(old) == 1, f"{old!r} is in the set")
    folder(SET.replace(old, new), "own", "cameras")
    folder(SEEN)
    for read in (lambda: registry.camera_set("own"), lambda: registry.policy("mine")):
        with pytest.raises(registry.SheetError, match=problem):
            read()


@pytest.mark.parametrize("old, new, problem", [
    ("view_deg: 90", "view_deg: 72", "front looks front and sees 72°. In its set it looks 0° to the left and sees 90°"),
    ("looks: front", "looks: rear", "looks rear and sees 90°"), ("{front: {", "{side: {", "cameras/own.yaml has no side, only front"),
    ("camera_set: own", "camera_set: theirs", "'theirs' has no sheet")])
def test_a_sheet_that_contradicts_its_camera_set_is_refused(registry, folder, old, new, problem):
    folder(SET, "own", "cameras")
    folder(SEEN.replace(old, new))
    with pytest.raises(registry.SheetError, match=problem):
        registry.policy("mine")


def test_the_size_of_a_dataset_s_images_is_that_of_its_camera_set(registry, folder):
    folder(SET, "own", "cameras")
    sheet = "name: ours\ntitle: ours\nlicence: {name: MIT}\nimages: photographs\ncamera_set: own\ncameras: {front: {looks: front, view_deg: 90, width: 1000, height: 500, hz: 10}}\n"
    folder(sheet, "ours", "datasets")
    expect(registry.dataset("ours")["cameras"]["front"]["width"] == 1000, "they agree")
    folder(sheet.replace("height: 500", "height: 600"), "ours", "datasets")
    with pytest.raises(registry.SheetError, match="front has 1000 x 600 pixels, in its set 1000 x 500"):
        registry.dataset("ours")


def test_a_camera_set_can_be_written_from_an_adapter(registry, folder, monkeypatch, capsys):
    """That of the clip which is most like the others, and not the first one."""
    import adapters
    from synthetic import FRONT, SyntheticAdapter

    class Shifted(SyntheticAdapter):
        """Every camera sits a little further to the left than that of the clip before, but one is a metre off."""
        def list_clips(self):
            return super().list_clips()[:5]

        def load(self, clip_id):
            k = self.list_clips().index(clip_id)
            camera = dataclasses.replace(FRONT, position=(1.6, (1.0, 0.0, 0.01, 0.02, 0.03)[k], 1.5), distortion=(k / 10,))
            return dataclasses.replace(super().load(clip_id), cameras={camera.name: camera})

    monkeypatch.setitem(adapters.ADAPTERS, "synthetic", Shifted)
    monkeypatch.setattr("sys.argv", ["registry.py", "cameras", "--dataset", "synthetic"])
    registry.main()
    folder(capsys.readouterr().out, "synthetic", "cameras")
    found, clips = registry.camera_set("synthetic")["camera_front"], Shifted().list_clips()
    expect(found == Shifted().load(clips[3]).cameras["camera_front"], f"{found}")
    monkeypatch.setattr(Shifted, "load", lambda self, clip_id: dataclasses.replace(SyntheticAdapter.load(self, clip_id), cameras={}))
    with pytest.raises(SystemExit, match="none of 9 clips of synthetic comes with a calibration"):
        registry.main()


# ── what runs where ──────────────────────────────────────────────────────


@pytest.fixture
def sheets(registry):
    return lambda p, d: (copy.deepcopy(registry.policy(p)), copy.deepcopy(registry.dataset(d)))


def _says(match, answer, *parts):
    text = "; ".join(match["reasons"])
    expect(match["answer"] == answer and all(part in text for part in parts), match)


def test_policies_by_rule_run_wherever_their_inputs_are(registry, sheets):
    for level in ("open_loop", "closed_loop_tracks", "closed_loop_images"):
        _says(registry.match(*sheets("route_idm", "synthetic"), level), registry.RUNS)
        expect(not registry.match(*sheets("route_idm", "synthetic"), level)["remarks"], "it has the route of the dataset")
    _says(registry.match(*sheets("route_idm", "nvidia"), "open_loop"), registry.CANNOT, "no route")
    _says(registry.match(*sheets("reactive_idm", "nvidia"), "closed_loop_tracks"), registry.RUNS)
    _says(registry.match(*sheets("reactive_idm", "nvidia"), "closed_loop_images"), registry.CANNOT, "can draw")


def test_in_closed_loop_the_recorded_path_is_a_route(registry, sheets):
    """The simulator makes one of it for every dataset. Whoever reads a result is told."""
    p, d = sheets("route_idm", "nvidia")
    found = registry.match(p, d, "closed_loop_tracks")
    _says(found, registry.RUNS)
    expect(found["remarks"] == ["its route is the path of the recorded driver, since the dataset has none"], f"{found['remarks']}")
    _says(registry.match(p, {**d, "renderer": "stand_in:Renderer"}, "closed_loop_images"), registry.RUNS)
    expect(not registry.match(*sheets("reactive_idm", "nvidia"), "closed_loop_tracks")["remarks"], "it follows no route")
    p["needs"]["map"] = True
    found = registry.match(p, d, "closed_loop_tracks")
    _says(found, registry.CANNOT, "the dataset has no map")
    expect("route" not in "; ".join(found["reasons"]) and not found["remarks"], f"{found}")


def test_a_policy_that_looks_needs_images_of_the_kind_it_knows(registry, sheets):
    _says(registry.match(*sheets("image_follower", "synthetic"), "open_loop"), registry.RUNS)
    _says(registry.match(*sheets("image_follower", "synthetic"), "closed_loop_images"), registry.RUNS)
    _says(registry.match(*sheets("image_follower", "synthetic"), "closed_loop_tracks"), registry.CANNOT, "by images")
    _says(registry.match(*sheets("image_follower", "nvidia"), "open_loop"), registry.CANNOT,
          "knows drawings, not photographs")
    _says(registry.match(*sheets("alpamayo_1_5", "nvidia"), "open_loop"), registry.RUNS)
    p, d = sheets("alpamayo_1_5", "nvidia")
    d.update(images=None, cameras={})
    _says(registry.match(p, d, "open_loop"), registry.CANNOT, "no images")


def test_without_a_camera_set_every_camera_has_to_be_there_and_to_see_as_much(registry, sheets):
    p, d = sheets("alpamayo_1_5", "nvidia")
    p["needs"]["camera_set"] = None
    match = registry.match(p, d, "open_loop")
    expect((match["answer"], match["converted"], match["sensors"]) == (registry.RUNS, {}, [*p["needs"]["cameras"]]), f"it gets them as they are: {match}")
    d["cameras"].pop("camera_front_tele_30fov")
    _says(registry.match(p, d, "open_loop"), registry.CANNOT,
          "does not say which", "camera_front_wide_120fov, 120° for camera_front_tele_30fov, 30°")
    d["cameras"].pop("camera_cross_left_120fov")
    _says(registry.match(p, d, "open_loop"), registry.CANNOT, "no camera looks front left")
    p, d = sheets("alpamayo_1_5", "nvidia")
    p["needs"]["camera_set"] = None
    d["cameras"]["camera_front_wide_120fov"]["view_deg"] = 100
    _says(registry.match(p, d, "open_loop"), registry.CANNOT, "camera_front_wide_120fov, 100°")


def test_images_are_converted_to_the_cameras_that_a_policy_was_trained_with(registry, sheets):
    p, d = sheets("vavam", "nvidia")
    match = registry.match(p, d, "open_loop")
    _says(match, registry.ADAPTED, "cam_f0 is made from camera_front_wide_120fov (covers 100% of it, 0.6 times as sharp)")
    part, = match["converted"]["cam_f0"]["from"]
    expect(match["converted"].keys() == {"cam_f0"} and match["sensors"] == ["camera_front_wide_120fov"], f"{match}")
    # In the middle, the policy's lens has 1545 pixels for what is one to one from the axis, and the dataset's 945.
    expect(match["converted"]["cam_f0"]["covered"] == part["share"] == 1.0 and abs(part["finer"] - 945 / 1545) < 0.05, f"{part}")
    match = registry.match(*sheets("diffusiondrive", "nvidia"), "open_loop")
    made = {name: [part["camera"] for part in view["from"]] for name, view in match["converted"].items()}
    expect(made == {"cam_l0": ["camera_cross_left_120fov", "camera_front_wide_120fov"], "cam_f0": ["camera_front_wide_120fov"],
                    "cam_r0": ["camera_cross_right_120fov", "camera_front_wide_120fov"]}, f"{made}")
    expect(match["sensors"] == ["camera_cross_left_120fov", "camera_front_wide_120fov", "camera_cross_right_120fov", "lidar"], f"{match['sensors']}")
    for view in match["converted"].values():
        expect(abs(sum(part["share"] for part in view["from"]) - view["covered"]) < 1e-3, f"{view}")
    # The same dataset for a policy that was trained with these cameras: nothing is done.
    match = registry.match(*sheets("alpamayo_1_5", "nvidia"), "open_loop")
    expect(match["converted"] == {} and match["reasons"] == [], f"{match}")
    p, d = sheets("vavam", "nvidia")
    d["camera_set"] = None
    _says(registry.match(p, d, "open_loop"), registry.CANNOT, "those of the dataset are not described in registry/cameras/")


def test_a_dataset_has_to_cover_half_of_a_view(registry, sheets):
    p, d = sheets("alpamayo_1_5", "nvidia")
    d.update(camera_set="nuplan", cameras={name: {"looks": looks, "view_deg": 72, "width": 1920, "height": 1080, "hz": 10}
                                           for name, looks in (("cam_l0", "front left"), ("cam_f0", "front"), ("cam_r0", "front right"))})
    match = registry.match(p, d, "open_loop")
    _says(match, registry.CANNOT, "cover 30% of camera_cross_left_120fov, which looks front left", "30% of camera_cross_right_120fov")
    expect("of camera_front_" not in "; ".join(match["reasons"]) and match["converted"] == {} and match["sensors"] == [], f"{match}")
    # Black images are good enough for a camera that the policy does not drive by.
    p, d = sheets("alpamayo2_super", "nvidia")
    for name in ("camera_rear_tele_30fov", "camera_rear_left_70fov", "camera_rear_right_70fov"):
        d["cameras"].pop(name)
        p["needs"]["cameras"] = {k: v for k, v in p["needs"]["cameras"].items() if k in d["cameras"] or k == "camera_rear_tele_30fov"}
    _says(registry.match(p, d, "open_loop"), registry.ADAPTED, "camera_rear_tele_30fov is black: no camera of the dataset looks there")
    p["waived"] = {}
    _says(registry.match(p, d, "open_loop"), registry.CANNOT, "cover 0% of camera_rear_tele_30fov")


def test_a_camera_that_the_dataset_lacks_is_made_from_the_others(registry, sheets):
    p, d = sheets("alpamayo_1_5", "nvidia")
    d["cameras"].pop("camera_front_tele_30fov")
    match = registry.match(p, d, "open_loop")
    expect(match["answer"] == registry.ADAPTED and match["reasons"] == [
        "camera_front_tele_30fov is made from camera_front_wide_120fov (covers 100% of it, 0.3 times as sharp)"], f"{match}")
    expect("camera_front_tele_30fov" not in match["sensors"] and registry.own_cameras(p, d) == "nvidia", f"{match}")
    d["cameras"].pop("camera_cross_left_120fov")
    _says(registry.match(p, d, "open_loop"), registry.CANNOT, "of camera_cross_left_120fov, which looks front left")


def test_in_a_simulator_the_vehicle_has_the_policy_s_cameras(registry, sheets):
    p, d = sheets("image_follower_nuplan", "synthetic")
    match = registry.match(p, d, "closed_loop_images")
    expect((match["answer"], match["reasons"], match["converted"]) == (registry.RUNS, [], {}), f"nothing has to be converted: {match}")
    expect(registry.own_cameras(p, d) == "nuplan" and registry.own_cameras(*sheets("image_follower", "synthetic")) is None, "which cameras it is given")
    _says(registry.match(p, d, "open_loop"), registry.ADAPTED, "cam_f0 is made from camera_front (covers 100% of it, 0.2 times as sharp)")


def test_a_camera_can_be_too_slow_for_a_policy(registry, sheets):
    p, d = sheets("alpamayo_1_5", "nvidia")
    d["cameras"]["camera_front_wide_120fov"]["hz"] = 2
    _says(registry.match(p, d, "open_loop"), registry.CANNOT, "camera_front_wide_120fov has an image every 0.5 s")
    p, d = sheets("vavam", "nvidia")                    # needs one every 0.5 s
    d["cameras"]["camera_front_wide_120fov"]["hz"] = 2
    _says(registry.match(p, d, "open_loop"), registry.ADAPTED)
    d["cameras"]["camera_front_wide_120fov"]["hz"] = 1
    _says(registry.match(p, d, "open_loop"), registry.CANNOT, "camera_front_wide_120fov has an image every 1 s, not every 0.5 s")


def test_lidar_comes_from_the_dataset_and_not_from_the_simulator(registry, sheets):
    p, d = sheets("diffusiondrive", "nvidia")
    _says(registry.match(p, d, "open_loop"), registry.ADAPTED, "straight on", "cam_l0 is made from")
    _says(registry.match(p, d, "closed_loop_images"), registry.CANNOT, "simulator has no lidar")
    d["lidar"] = False
    _says(registry.match(p, d, "open_loop"), registry.CANNOT, "dataset has no lidar")


def test_without_boxes_or_a_bridge_nothing_runs(registry, sheets):
    p, d = sheets("constant_velocity", "synthetic")
    d["tracks"] = False
    for level in registry.LEVELS:
        _says(registry.match(p, d, level), registry.CANNOT, "no drive can be scored")
        _says(registry.match(*sheets("ltf", "nvidia"), level), registry.CANNOT, "no bridge")


def test_what_a_policy_may_have_seen_is_said(registry, sheets):
    expect(registry.match(*sheets("alpamayo_1_5", "nvidia"), "open_loop")["remarks"], "its model card lists the dataset")
    expect(not registry.match(*sheets("alpamayo_1_5", "synthetic"), "open_loop")["remarks"], "nobody knows these clips")
    expect(not registry.match(*sheets("vavam", "nvidia"), "open_loop")["remarks"], "it was trained on others")


@pytest.mark.parametrize("name, horizon_s, step_s, problem", [
    ("vavam", 3.0, 0.5, None), ("vavam", 2.0, 1.0, None), ("vavam", 4.0, 0.5, "plans 3 s ahead, not 4 s"),
    ("vavam", 3.0, 0.1, "0.5 s apart"), ("vavam", 3.0, 0.7, "0.5 s apart"), ("vavam", 3.0, 0.25, "0.5 s apart"),
    ("alpamayo_1_5", 6.4, 0.1, None), ("alpamayo_1_5", 4.0, 0.3, None), ("alpamayo_1_5", 6.5, 0.1, "6.4 s"),
    ("constant_velocity", 60.0, 0.01, None)])
def test_a_plan_can_only_be_as_long_and_as_fine_as_the_policy_makes_it(registry, name, horizon_s, step_s, problem):
    said = registry.cannot_plan(registry.policy(name), horizon_s, step_s)
    expect(said is None if problem is None else problem in (said or ""), said)


def test_the_fingerprint_follows_what_is_acted_on(registry, folder, tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "HERE", str(tmp_path))
    (tmp_path / "mine.py").write_text("class Mine: pass\n")
    folder(GOOD)
    first = registry.fingerprint(registry.policy("mine"))
    folder(GOOD.replace("title: a policy", "title: the same policy") + "notes: any\nlicence: {code: MIT}\n")
    expect(registry.fingerprint(registry.policy("mine")) == first, "a note changes nothing")
    seen = {first}
    for old, new in (("images: 2", "images: 3"), ("step_s: 0.5", "step_s: 0.25"), ("code: mine:Mine", "code: mine:Yours"),
                     ("returns:", "closed_loop: {horizon_s: 2.0, step_s: 0.5}\nreturns:")):
        folder(GOOD.replace(old, new))
        seen.add(registry.fingerprint(registry.policy("mine")))
    folder(GOOD)
    (tmp_path / "mine.py").write_text("class Mine: 1\n")
    seen.add(registry.fingerprint(registry.policy("mine")))
    folder(SEEN)
    for text in (SET, SET.replace("cx: 499.5", "cx: 510.0"), SET.replace("above_road_m: 0.5", "above_road_m: 0.6")):
        folder(text, "own", "cameras")
        seen.add(registry.fingerprint(registry.policy("mine")))
    expect(len(seen) == 9, f"{len(seen) - 1} of 8 changes were noticed")
    folder(SET.replace("cx: 499.5", "cx: 499.50") + "notes: any\n", "own", "cameras")
    expect(registry.fingerprint(registry.policy("mine")) in seen, "a note on its cameras changes nothing")


def test_the_command_says_what_runs_and_why_not(registry, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["registry.py", "check", "--dataset", "nvidia", "--policy", "vavam"])
    registry.main()
    out = capsys.readouterr().out
    expect("licence ends on 2027-01-09" in out and "runs adapted" in out and "it drives by images" in out, out)
    monkeypatch.setattr("sys.argv", ["registry.py", "check", "--policy", "nobody"])
    with pytest.raises(SystemExit, match="has no sheet"):
        registry.main()


def test_a_server_can_be_started_by_the_name_of_a_sheet(registry):
    pytest.importorskip("grpc_tools")
    import evaluator
    import policies
    import policy_client
    from adapters import get_adapter

    adapter = get_adapter("synthetic")
    sc = adapter.load(adapter.list_clips()[0])
    t0 = evaluator.decision_times(sc, False, 4.0)[0]
    with policy_client.served("constant_turn_rate", wait_s=60) as address:
        remote = evaluator.score_decision(policy_client.RemotePolicy("constant_turn_rate", address), sc, t0)
    direct = evaluator.score_decision(policies.ConstantTurnRate(), sc, t0)
    expect(remote["status"] == "scored" and abs(remote["mf_pdms"] - direct["mf_pdms"]) < 1e-6, (remote, direct))
