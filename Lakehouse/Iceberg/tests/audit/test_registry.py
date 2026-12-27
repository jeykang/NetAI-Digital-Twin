"""The sheets of policies and datasets (registry.py), and what follows from setting one against the other."""
import ast
import copy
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
    for camera in sc.cameras.values():
        told = sheet["cameras"][camera.name]
        view = 2 * math.degrees(math.atan(camera.width / 2 / camera.fx))
        expect((camera.width, camera.height) == (told["width"], told["height"]), f"{camera} against {told}")
        expect(abs(view - told["view_deg"]) < 1, f"{camera.name} sees {view} degrees")


def test_the_nvidia_dataset_has_the_cameras_its_sheet_says(registry):
    from adapters import NvidiaAdapter

    sheet = registry.dataset("nvidia")
    expect(sheet["name"] == NvidiaAdapter.name, "the short name leads to the sheet")
    expect(set(sheet["cameras"]) == set(NvidiaAdapter.CAMERAS), f"cameras {sorted(sheet['cameras'])}")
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


@pytest.mark.parametrize("form, fields", [("policy-form.yaml", "POLICY"), ("dataset-form.yaml", "DATASET")])
def test_the_blank_forms_can_be_filled_in(registry, form, fields):
    yaml = pytest.importorskip("yaml")
    fields = getattr(registry, fields)
    sheet = yaml.safe_load((EVALUATION / "registry" / form).read_text())
    registry._filled(sheet, fields, form)
    # `text` of a dataset: no adapter supplies any yet
    expect(sheet.keys() | {"text"} == fields.keys() | {"text"}, f"left out: {fields.keys() - sheet.keys()}")
    if "needs" in fields:
        expect(sheet["needs"].keys() == fields["needs"][0].keys(), f"needs: {sorted(sheet['needs'])}")


# ── what is refused ──────────────────────────────────────────────────────


def test_a_policy_without_a_sheet_is_refused(registry):
    with pytest.raises(registry.SheetError, match="'nobody' has no sheet.*route_idm.*policy-form.yaml"):
        registry.policy("nobody")
    with pytest.raises(registry.SheetError, match="'nowhere' has no sheet.*synthetic.*dataset-form.yaml"):
        registry.dataset("nowhere")
    with pytest.raises(registry.SheetError, match="has no sheet"):
        registry.policy("../policies/vavam")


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
    (tmp_path / "policies").mkdir()
    (tmp_path / "datasets").mkdir()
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
    _says(registry.match(*sheets("route_idm", "nvidia"), "open_loop"), registry.CANNOT, "no route")
    _says(registry.match(*sheets("reactive_idm", "nvidia"), "closed_loop_tracks"), registry.RUNS)
    _says(registry.match(*sheets("reactive_idm", "nvidia"), "closed_loop_images"), registry.CANNOT, "can draw")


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


def test_every_camera_has_to_be_there_and_to_see_as_much(registry, sheets):
    p, d = sheets("alpamayo_1_5", "nvidia")
    d["cameras"].pop("camera_front_tele_30fov")
    _says(registry.match(p, d, "open_loop"), registry.CANNOT,
          "re-projected", "camera_front_wide_120fov, 120° for camera_front_tele_30fov, 30°")
    d["cameras"].pop("camera_cross_left_120fov")
    _says(registry.match(p, d, "open_loop"), registry.CANNOT, "no camera looks front left")
    p, d = sheets("vavam", "nvidia")
    d["cameras"]["camera_front_wide_120fov"]["view_deg"] = 100
    _says(registry.match(p, d, "open_loop"), registry.CANNOT, "camera_front_wide_120fov, 100°")


def test_a_camera_can_be_too_slow_for_a_policy(registry, sheets):
    p, d = sheets("alpamayo_1_5", "nvidia")
    d["cameras"]["camera_front_wide_120fov"]["hz"] = 2
    _says(registry.match(p, d, "open_loop"), registry.CANNOT, "camera_front_wide_120fov has an image every 0.5 s")
    p, d = sheets("vavam", "nvidia")                    # needs one every 0.5 s
    d["cameras"]["camera_front_wide_120fov"]["hz"] = 2
    _says(registry.match(p, d, "open_loop"), registry.ADAPTED)


def test_lidar_comes_from_the_dataset_and_not_from_the_simulator(registry, sheets):
    p, d = sheets("diffusiondrive", "nvidia")
    _says(registry.match(p, d, "open_loop"), registry.ADAPTED, "straight on", "crops")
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
    expect(len(seen) == 6, f"{len(seen) - 1} of 5 changes were noticed")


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
