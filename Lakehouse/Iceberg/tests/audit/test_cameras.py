"""The images of one camera as another one would take them (evaluation/cameras.py): the lenses, the view that is put together,
what a policy gets of it, and what is stored."""
import dataclasses
import math
import pickle
import types

import pytest

from . import recording
from .contracts import expect

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")
pytest.importorskip("yaml")
replace = dataclasses.replace

AHEAD = (-0.5, 0.5, -0.5, 0.5)              # the rotation of a camera that looks straight ahead
NUPLAN = (-0.356123, 0.172545, -0.05231, 0.0, 0.0, 0.0, -0.00213, 0.000464)
LENSES = {
    "plain": ("pinhole", 900.0, ()), "radial": ("pinhole", 1545.0, NUPLAN), "rational": ("pinhole", 900.0, (0.1, 0.02, 0.003, 0.09, 0.01, 0.002)),
    "prism": ("pinhole", 900.0, (-0.1, 0.01, 0, 0, 0, 0, 1e-3, 2e-3, 1e-3, -5e-4, 2e-3, 3e-4)), "fisheye": ("fisheye", 800.0, (0.02, -0.01, 0.003, -0.0005)),
    "ftheta": ("ftheta", 940.0, (0.001, 0.007, -0.043, 0.016))}


def _camera(model="pinhole", f=900.0, k=(), **other):
    from scenario import Camera

    return Camera(**{"name": "camera", "width": 1920, "height": 1080, "fx": f, "fy": 0.99 * f, "cx": 955.0, "cy": 545.0, "position": (1.5, 0.2, 1.4),
                     "rotation": AHEAD, "model": model, "distortion": k, **other})


def _smaller(c, times=4):
    """The same camera with fewer pixels, which makes a test faster."""
    return replace(c, width=c.width // times, height=c.height // times, fx=c.fx / times, fy=c.fy / times,
                   cx=(c.cx + 0.5) / times - 0.5, cy=(c.cy + 0.5) / times - 0.5)


@pytest.fixture
def sets(evaluation):
    """{name of a set: {name: camera}}, in a quarter of the size."""
    import registry

    return {name: {k: _smaller(c) for k, c in registry.camera_set(name).items()} for name in ("nvidia", "nuplan")}


# ── lenses ───────────────────────────────────────────────────────────────────────────────


def _directions(most_deg, n=2000):
    rng = np.random.default_rng(1)
    off, around = np.radians(rng.uniform(0, most_deg, n)), rng.uniform(-math.pi, math.pi, n)
    return np.stack([np.sin(off) * np.cos(around), np.sin(off) * np.sin(around), np.cos(off)], 1) * rng.uniform(1, 60, (n, 1))


@pytest.mark.parametrize("lens", LENSES)
def test_a_lens_shows_things_where_its_authors_say(evaluation, lens):
    """OpenCV for the first two models, and for NVIDIA's its own formula (ray2pixel of
    github.com/NVlabs/physical_ai_av): a polynomial of the angle to the axis is the distance from the principal point."""
    import cameras

    model, f, k = LENSES[lens]
    c, seen = _camera(model, f, k), _directions({"fisheye": 85, "ftheta": 65}.get(model, 38))
    matrix, nowhere = np.array([[c.fx, 0.0, c.cx], [0.0, c.fy, c.cy], [0.0, 0.0, 1.0]]), np.zeros(3)
    if model == "ftheta":
        far = np.polynomial.polynomial.polyval(np.arccos(seen[:, 2] / np.linalg.norm(seen, axis=1)), [0.0, 1.0, *k])
        theirs = (c.cx, c.cy) + far[:, None] * seen[:, :2] / np.hypot(*seen[:, :2].T)[:, None] * (c.fx, c.fy)
    elif model == "fisheye":
        theirs = cv2.fisheye.projectPoints(seen[None], nowhere, nowhere, matrix, np.array(k))[0][0]
    else:
        k = [*k, *[0.0] * 12][:12]
        theirs = cv2.projectPoints(seen, nowhere, nowhere, matrix, np.array([*k[:2], *k[6:8], *k[2:6], *k[8:]]))[0][:, 0]
    ours = cameras.pixels(c, seen)
    expect(np.abs(ours - theirs).max() < 1e-6, f"{lens}: {ours[:3]} and {theirs[:3]}")


@pytest.mark.parametrize("lens", LENSES)
def test_a_pixel_shows_what_it_looks_at(evaluation, lens):
    import cameras

    c = _camera(*LENSES[lens])
    looks = cameras.rays(c, every=8)
    expect(looks.shape == (135, 240, 3) and np.abs(np.linalg.norm(looks, axis=-1) - 1).max() < 1e-9, f"{looks.shape}")
    at = cameras.pixels(c, looks)
    expect(np.abs(at - np.stack(np.meshgrid(np.arange(4, 1920, 8), np.arange(4, 1080, 8)), -1)).max() < 1e-3, f"{lens}: {at[0, :3]}")


def test_every_lens_of_every_set_can_be_turned_round(evaluation):
    import cameras
    import registry

    for name in registry.names("cameras"):
        for c in registry.camera_set(name).values():
            off = cameras.pixels(c, cameras.rays(c, every=40)) - np.stack(np.meshgrid(np.arange(20, c.width, 40), np.arange(20, c.height, 40)), -1)
            expect(np.abs(off).max() < 1e-3, f"{name}: {c.name} is {np.abs(off).max()} pixels off")


def test_what_a_lens_does_not_show_is_no_number(evaluation):
    """Beyond that, a formula would put what is out of sight into the image: behind the camera, or where the polynomial turns back."""
    import cameras

    def seen(c, *degrees):
        off = np.radians(degrees)
        return np.isfinite(cameras.pixels(c, np.stack([np.sin(off), 0 * off, np.cos(off)], 1))).all(1).tolist()

    expect(seen(_camera(), 0, 80, 91, 180) == [True, True, False, False], "a flat image shows nothing behind it")
    expect(seen(_camera(k=(-0.3,)), 0, 40, 50) == [True, True, False], "r - 0.3 r^3 turns back at 46.5 degrees")
    expect(seen(_camera("fisheye", 400.0), 0, 95, 170) == [True, True, True], "a fisheye may see behind itself")
    expect(seen(_camera("fisheye", 400.0, (0.0, 0.0, 0.0, 0.0, 1.5)), 0, 85, 87) == [True, True, False], "1.5 radians are its largest angle")
    expect(seen(_camera("ftheta", 940.0, (0.0, -0.2)), 0, 70, 80) == [True, True, False], "a - 0.2 a^3 turns back at 74 degrees")
    dark = cameras.rays(_camera("fisheye", 400.0, (0.0, 0.0, 0.0, 0.0, 1.5)), every=8)
    expect(np.isnan(dark[0, 0]).all() and np.isfinite(dark[67, 120]).all(), "the corners of its image are dark")
    with pytest.raises(ValueError, match="camera: a lens of the model 'kannala' is not known here, only pinhole, fisheye, ftheta"):
        cameras.pixels(_camera("kannala"), np.array([[0.0, 0.0, 1.0]]))


def test_how_much_a_camera_sees_and_where_it_looks(evaluation):
    import cameras
    from frames import heading, turned

    square = {"cx": 959.5, "width": 1920}
    for c, view in ((_camera(f=960.0, **square), 90), (_camera("fisheye", 960 / math.radians(100), **square), 200), (_camera("ftheta", 960 / math.radians(60), **square), 120),
                    (_camera("fisheye", 400.0, (0.0, 0.0, 0.0, 0.0, math.radians(85)), **square), 170)):
        expect(abs(cameras.view_deg(c) - view) < 0.5, f"{c.model}: {cameras.view_deg(c)} and not {view} degrees")
    for left in (0, 60, -130, 179):
        got = cameras.looks_deg(_camera(rotation=turned(heading(math.radians(left)), AHEAD)))
        expect(abs(got - left) < 1e-6, f"{got} and not {left} degrees to the left")


def test_a_lens_given_as_polynomials_is_read_as_it_is_meant(evaluation):
    """NVIDIA gives one from the angle to pixels, and one back. Either will do."""
    import cameras

    size, middle = (1920, 1080), (930.0, 557.0)
    there = [0.0, 1571.0, 97.0, -255.0, 151.0, 98.0]
    camera = cameras.ftheta("rear", *size, *middle, (2.0, 1.0, 1.1), AHEAD, to_pixels=there)
    expect((camera.model, camera.fx, camera.fy, camera.position) == ("ftheta", 1571.0, 1571.0, (2.0, 1.0, 1.1)), f"{camera}")
    seen = _directions(36)
    angle = np.arctan2(np.hypot(*seen[:, :2].T), seen[:, 2])
    far = np.polynomial.polynomial.polyval(angle, there)
    expect(np.abs(np.linalg.norm(cameras.pixels(camera, seen) - middle, axis=1) - far).max() < 1e-6, "the way there")
    # The way back as a polynomial of the pixels, as exactly as one of the fourth degree can say it.
    back = np.linalg.lstsq(np.stack([far ** n for n in range(1, 5)], 1), angle, rcond=None)[0]
    exact = np.abs(np.stack([far ** n for n in range(1, 5)], 1) @ back - angle).max() * 1571
    for given in ({"to_angle": [0.0, *back]}, {"to_pixels": (), "to_angle": [0.0, *back]}):
        found = cameras.pixels(cameras.ftheta("rear", *size, *middle, (2.0, 1.0, 1.1), AHEAD, **given), seen)
        expect(np.abs(found - cameras.pixels(camera, seen)).max() < exact + 0.5, f"the way back is {np.abs(found - cameras.pixels(camera, seen)).max()} pixels off")
    # One that does not begin at zero is followed where the image is.
    found = np.linalg.norm(cameras.pixels(cameras.ftheta("rear", *size, *middle, (2.0, 1.0, 1.1), AHEAD, to_pixels=[2.0, *there[1:]]), seen) - middle, axis=1)
    expect(np.abs(found - far - 2.0)[angle > 0.1].max() < 0.5, f"{np.abs(found - far - 2.0)[angle > 0.1].max()} pixels off")
    for wrong in ({"to_pixels": [1.0, 1571.0, -2000.0]}, {"to_angle": [0.0, 1e-3, -1e-6]}):
        with pytest.raises(ValueError, match="rear: the polynomial of its lens turns back within the image"):
            cameras.ftheta("rear", *size, *middle, (2.0, 1.0, 1.1), AHEAD, **wrong)


# ── one view out of others ───────────────────────────────────────────────────────────────


# The camera whose view is made, and those that it is made from, the most important one first
MADE = {
    "straight on": (("nuplan", "cam_f0"), [("nvidia", "camera_front_wide_120fov")]),
    "to the left": (("nuplan", "cam_l0"), [("nvidia", "camera_cross_left_120fov"), ("nvidia", "camera_front_wide_120fov")]),
    "to the rear": (("nuplan", "cam_b0"), [("nvidia", "camera_rear_left_70fov"), ("nvidia", "camera_rear_right_70fov"), ("nvidia", "camera_rear_tele_30fov")]),
    "a wider one": (("nvidia", "camera_front_wide_120fov"), [("nuplan", "cam_f0"), ("nuplan", "cam_l0"), ("nuplan", "cam_r0")])}


def _scene(clip="bend-03", at=90):
    """draw(camera, with road users or without) of one moment."""
    import stand_in
    from synthetic import SyntheticAdapter

    sc = SyntheticAdapter().load(clip)
    e = sc.ego[at]
    boxes = [b for track in sc.agents.values() for b in track if b.t_us == e.t_us]
    return lambda camera, users=(): stand_in.draw(camera, (e.x, e.y, e.z), (e.qx, e.qy, e.qz, e.qw), sc.road_edges, boxes if users else ())


def _differ(a, b):
    return np.abs(a.astype(int) - b).max(2) > 60


@pytest.mark.parametrize("name", MADE)
def test_a_view_is_what_the_camera_itself_would_show(sets, name):
    """On a flat road everything has to be in its place, although the cameras sit elsewhere. If the images were only turned,
    it would not be."""
    import cameras

    (which, own), there = MADE[name]
    own, there, draw = sets[which][own], [sets[k][n] for k, n in there], _scene()
    view = cameras.View(own, there)
    seen = cameras.View(own, there)([np.full((c.height, c.width, 3), 255, np.uint8) for c in there]).any(2)
    expect(abs(seen.mean() - view.covered) < 1e-6 and view.covered > (0.55 if which == "nvidia" else 0.98), f"{view.covered}")
    want, got = draw(own), view([draw(c) for c in there])
    turned = cameras.View(own, [replace(c, position=own.position) for c in there])([draw(c) for c in there])
    off, off_if_turned = _differ(want, got)[seen].mean(), _differ(want, turned)[seen].mean()
    expect(off < 0.011 and off_if_turned > 2 * off, f"{off:.2%} of the pixels are wrong, and {off_if_turned:.2%} if it is only turned")
    expect(not got[~seen].any(), "what no camera sees is not black")


def test_what_stands_on_the_road_is_where_it_stands(sets):
    """Its lower edge is on the road, so it is in its place. Its top is not, but closer than if the image were only turned."""
    import cameras
    import stand_in

    own, there, draw = sets["nuplan"]["cam_f0"], sets["nvidia"]["camera_front_wide_120fov"], _scene("lead-02", 80)

    def box(image):
        rows, columns = np.nonzero((np.abs(image.astype(int) - stand_in.ACTOR) < 60).all(2))
        return np.array([rows.max(), columns.min(), columns.max(), rows.min()])

    want, image = box(draw(own, True)), draw(there, True)
    got, turned = (box(cameras.View(own, [c])([image])) for c in (there, replace(there, position=own.position)))
    expect(np.abs(got - want)[:3].max() <= 1, f"bottom, left, right and top at {got}, not at {want}")
    expect(0 < want[3] - got[3] <= abs(want[3] - turned[3]) + 1 and abs(turned[0] - want[0]) > 3, f"{want} {got} {turned}")


@pytest.mark.parametrize("name", MADE)
def test_there_and_back_an_image_is_the_same_where_they_overlap(sets, name):
    import cameras

    (which, own), there = MADE[name]
    own, there = sets[which][own], sets[there[0][0]][there[0][1]]
    rough = cv2.GaussianBlur(np.random.default_rng(2).normal(size=(there.height, there.width, 3)), (0, 0), 6.0)
    image = np.clip(128 + 60 * rough / rough.std(), 1, 255).astype(np.uint8)
    out, back = cameras.View(own, [there]), cameras.View(there, [own])
    white = back([out([np.full_like(image, 255)])]).min(2) == 255         # what was seen on both ways
    again = back([out([image])])
    off = np.abs(again.astype(int) - image)[white]
    expect(white.mean() > 0.04 and off.mean() < 3 and np.percentile(off, 99) < 12, f"{white.mean():.1%} is seen twice, off by {off.mean():.2f}, 99 of 100 by at most {np.percentile(off, 99)}")
    askew = cameras.View(there, [replace(own, cx=own.cx + 4)])([out([image])])
    expect(np.abs(askew.astype(int) - image)[white].mean() > 3 * off.mean(), "four pixels to the side would not be noticed")


def test_the_camera_that_sees_most_comes_first_and_the_others_fill_up(evaluation):
    import cameras
    import registry

    nuplan, nvidia = registry.camera_set("nuplan"), registry.camera_set("nvidia")

    def made(own, there):
        return [(part.source, round(part.share, 2)) for part in cameras.parts(own, list(there))]

    expect(made(nuplan["cam_l0"], nvidia.values()) == [("camera_cross_left_120fov", 0.88), ("camera_front_wide_120fov", 0.12)], f"{made(nuplan['cam_l0'], nvidia.values())}")
    expect(made(nuplan["cam_f0"], nvidia.values()) == [("camera_front_wide_120fov", 1.0)], "one is enough")
    # The wide camera covers all of it, and the one with the long lens all but a rim, with four times as many pixels.
    tele = replace(nvidia["camera_front_tele_30fov"], position=(1.7, 0.0, 1.6))
    for there in (nvidia.values(), reversed(nvidia.values())):
        most, rim = cameras.parts(tele, list(there))
        expect((most.source, rim.source) == ("camera_front_tele_30fov", "camera_front_wide_120fov") and most.share > 0.99 and abs(most.finer - 1) < 0.05, f"{most} {rim}")
    part, = cameras.parts(tele, [nvidia["camera_front_wide_120fov"]])
    expect(part.share == 1.0 and 0.2 < part.finer < 0.3, f"{part}")
    expect(cameras.parts(nuplan["cam_b0"], [nvidia["camera_front_wide_120fov"]]) == [], "it looks the other way")


def test_a_view_of_nothing_is_black(evaluation):
    import cameras

    own = _smaller(_camera(), 8)
    view = cameras.View(own, [])
    expect(view.covered == 0.0 and view([]).shape == (135, 240, 3) and not view([]).any(), f"{view.covered}")


def test_a_much_finer_image_does_not_flicker(evaluation):
    """Every fourth pixel of a fine pattern would show another pattern. So the image is made smaller first, and that must
    not move anything."""
    import cameras

    fine = _camera(f=2400.0, width=1200, height=900, cx=600.0, cy=450.0)
    own = replace(fine, name="own", width=300, height=225, fx=600.0, fy=594.0, cx=149.5, cy=112.0)
    view, (rows, columns) = cameras.View(own, [fine]), np.indices((900, 1200))
    pattern = np.repeat(((rows + columns) % 2 * 255).astype(np.uint8)[..., None], 3, 2)
    got = view([pattern])[5:-5, 5:-5]
    expect(abs(got.mean() - 127.5) < 2 and got.std() < 5, f"grey is {got.mean():.0f}, give or take {got.std():.0f}")
    got = view([np.stack([columns % 240, rows % 240, 0 * rows], -1).astype(np.uint8)])[5:-5, 5:-5].astype(int)
    rows, columns = np.indices((225, 300))[:, 5:-5, 5:-5]
    for k, place in enumerate((4 * columns + 2, 4 * rows + 2)):          # what pixel of the fine image each one looks at
        inside = np.abs(place % 240 - 120) < 100
        off = (got[..., k] - place % 240)[inside]
        expect(np.abs(off.mean()) < 0.6, f"it is moved by {off.mean():.2f} pixels of the fine image")


def test_what_does_not_fit_together_is_refused(evaluation):
    import cameras

    own, there = _smaller(_camera(), 8), _smaller(_camera(name="there", f=500.0), 8)
    with pytest.raises(ValueError, match="an image of there is 480 x 270, its calibration is for 240 x 135"):
        cameras.View(own, [there])([np.zeros((270, 480, 3), np.uint8)])
    with pytest.raises(ValueError, match="camera sits -0.3 m above the road: positions are counted from there"):
        cameras.View(replace(own, position=(1.5, 0.0, -0.3)), [there])


# ── what a policy gets ───────────────────────────────────────────────────────────────────


class Sensors:
    """A camera that is all red and one that is all green, whose value says how old the image is. The second one takes its
    images a moment earlier."""

    def __init__(self, cameras, now_us=5_000_000, without=()):
        self.cameras, self.now_us, self.without = cameras, now_us, without

    def available(self):
        return list(self.cameras)

    def frame_times(self, camera, t_us):
        if max(t_us) > self.now_us:
            raise ValueError("this has not happened yet")
        return [] if camera in self.without else [t // 100_000 * 100_000 - 30_000 * [*self.cameras].index(camera) for t in t_us]

    def frames(self, camera, t_us):
        out, (k, c) = [], next((k, c) for k, c in enumerate(self.cameras.values()) if c.name == camera)
        for t in self.frame_times(camera, t_us):
            image = np.zeros((c.height, c.width, 3), np.uint8)
            image[..., k] = 200 - (self.now_us - t) // 100_000
            out.append(image)
        return out

    def lidar(self, t_us):
        return f"the sweep before {t_us}"


class Looks:
    """A policy that keeps what it is given."""
    name, needs_scenario, model = "looks", False, "its network"

    def plan(self, obs, *recording):
        self.obs, self.recording = obs, recording
        return [(1.0, 0.0)] * obs.n_steps


@pytest.fixture
def seen(sets):
    """seen(own cameras, those of the clip, sources, ...) -> (the wrapped policy, what it was given)"""
    import cameras
    from scenario import EgoState, Observation

    def look(own, there, sources, idle=(), **sensors):
        policy = cameras.OwnCameras(Looks(), own, sources, idle)
        policy.plan(Observation("clip", "", 5_000_000, [EgoState(5_000_000, 0.0, 0.0, 0.0, 5.0, 0.0)], {}, 4.9, 1.9, horizon_s=2.0, dt_s=0.5,
                                cameras=there, sensors=Sensors(there, **sensors)))
        return policy, policy.policy.obs
    return look


def test_a_policy_sees_through_its_own_cameras(sets, seen):
    own = {"cam_l0": sets["nuplan"]["cam_l0"]}
    there = {k: sets["nvidia"][k] for k in ("camera_cross_left_120fov", "camera_front_wide_120fov")}
    policy, obs = seen(own, there, {"cam_l0": list(there)})
    expect(obs.cameras == own and obs.sensors.available() == ["cam_l0"], f"{obs.cameras}")
    now, before = obs.sensors.frames("cam_l0", [5_000_000, 4_500_000])
    # Most of it is from the left camera, the right part from the one ahead, and a corner from neither.
    expect(now.shape == (270, 480, 3) and list(now[135, 100]) == [200, 0, 0] and list(now[135, -5]) == [0, 200, 0], f"{now[135, 100]} {now[135, -5]}")
    expect(list(before[135, 100]) == [195, 0, 0] and list(before[135, -5]) == [0, 195, 0], "images of half a second ago")
    expect(policy.covered == pytest.approx((now.any(2)).mean()) and 0.98 < policy.covered < 1.0, f"{policy.covered}")
    expect(obs.sensors.frame_times("cam_l0", [4_950_000]) == [4_900_000], "most of it is from then, the rest is 30 ms older")
    expect(obs.sensors.lidar(4_950_000) == "the sweep before 4950000", "lidar is that of the dataset")
    with pytest.raises(ValueError, match="this has not happened yet"):
        obs.sensors.frames("cam_l0", [5_000_001])
    with pytest.raises(LookupError, match=r"camera_front_wide_120fov is not among the cameras of the policy: \['cam_l0'\]"):
        obs.sensors.frames("camera_front_wide_120fov", [5_000_000])


def test_images_that_are_missing_are_not_made_up(sets, seen):
    from policies import NoPlan

    own = {"cam_l0": sets["nuplan"]["cam_l0"]}
    there = {k: sets["nvidia"][k] for k in ("camera_cross_left_120fov", "camera_front_wide_120fov")}
    _, obs = seen(own, there, {"cam_l0": list(there)}, without=list(there))
    expect(list(obs.sensors.frames("cam_l0", [5_000_000])) == [], "there is none, as for any other camera")
    _, obs = seen(own, there, {"cam_l0": list(there)}, without=["camera_front_wide_120fov"])
    with pytest.raises(ValueError, match="cam_l0 is made from several cameras, and camera_front_wide_120fov has no images at"):
        obs.sensors.frames("cam_l0", [5_000_000])
    with pytest.raises(NoPlan, match="trained with another camera than camera_cross_left_120fov, and without the calibration") as error:
        seen(own, {}, {"cam_l0": list(there)})
    expect(error.value.reason == "no_images", "a case without images, and no failure of the policy")
    # One of two is not described: what the other one covers is not enough.
    rear = {"camera_rear_tele_30fov": sets["nvidia"]["camera_rear_tele_30fov"]}
    with pytest.raises(NoPlan, match="the cameras of this clip cover 19% of what cam_b0 would show") as error:
        seen({"cam_b0": sets["nuplan"]["cam_b0"]}, rear, {"cam_b0": ["camera_rear_left_70fov", *rear]})
    expect(error.value.reason == "no_images", f"{error.value.reason}")


def test_a_camera_that_the_policy_does_not_drive_by_may_be_black(sets, seen):
    from policies import NoPlan

    own = {k: sets["nuplan"][k] for k in ("cam_f0", "cam_b0")}
    there = {"camera_front_wide_120fov": sets["nvidia"]["camera_front_wide_120fov"]}
    sources = {"cam_f0": list(there), "cam_b0": []}
    policy, obs = seen(own, there, sources, idle=["cam_b0"])
    expect(policy.covered == 1.0 and not obs.sensors.frames("cam_b0", [5_000_000, 4_000_000])[1].any(), f"{policy.covered}")
    expect(obs.sensors.frame_times("cam_b0", [4_950_000]) == [4_950_000], "a black image is from any time")
    with pytest.raises(NoPlan, match="cover 0% of what cam_b0 would show"):
        seen(own, there, sources)
    # The dataset has a camera for it, but this clip has no calibration of that one.
    policy, obs = seen(own, there, {**sources, "cam_b0": ["camera_rear_tele_30fov"]}, idle=["cam_b0"])
    expect(policy.covered == 1.0 and not obs.sensors.frames("cam_b0", [5_000_000])[0].any(), f"{policy.covered}")
    policy, _ = seen(own, there, sources, idle=list(own))
    expect(policy.covered == 1.0, "nothing is missing for a policy that drives by none of them")


def test_the_waivers_of_a_sheet_say_which_cameras_may_be_black(evaluation):
    import registry

    sheet, data = registry.policy("diffusiondrive"), registry.dataset("nvidia")
    for waived, idle in (({}, set()), ({"input cam_l0": "it asks for it and does not use it"}, {"cam_l0"}), ({"input": "why"}, {"cam_l0", "cam_f0", "cam_r0"})):
        sheet["waived"] = waived
        policy = registry.with_own_cameras(Looks(), sheet, registry.match(sheet, data, "open_loop")["converted"])
        expect(policy.idle == idle and policy.sources["cam_l0"] == ("camera_cross_left_120fov", "camera_front_wide_120fov"), f"{waived}: {policy.idle}")


def test_a_wrapped_policy_is_still_the_policy(sets, seen):
    """Who asks for its weights, its name or its network gets them, also in another process."""
    import cameras
    from scenario import EgoState, Observation

    policy = cameras.OwnCameras(Looks(), {"cam_f0": sets["nuplan"]["cam_f0"]}, {"cam_f0": ["camera_front_wide_120fov"]})
    for one in (policy, pickle.loads(pickle.dumps(policy))):
        expect((one.name, one.model, one.needs_sensors, one.needs_scenario, one.covered) == ("looks", "its network", True, False, None), f"{one}")
        expect(getattr(one, "checkpoint", "none") == "none", "what it does not have is missing")
    # A decision without images: what that means, only the policy knows. The recording is passed on.
    policy.covered = 0.7
    policy.plan(Observation("clip", "", 0, [EgoState(0, 0.0, 0.0, 0.0, 5.0, 0.0)], {}, 4.9, 1.9, horizon_s=2.0, dt_s=0.5), "the recording")
    expect(policy.policy.obs.sensors is None and policy.policy.recording == ("the recording",) and policy.covered is None, f"{policy.covered}")
    there = {"camera_front_wide_120fov": sets["nvidia"]["camera_front_wide_120fov"]}
    policy.plan(Observation("clip", "", 0, [EgoState(0, 0.0, 0.0, 0.0, 5.0, 0.0)], {}, 4.9, 1.9, horizon_s=2.0, dt_s=0.5, cameras=there,
                            sensors=Sensors(there)), "another recording")
    expect(policy.policy.recording == ("another recording",) and policy.covered == 1.0, f"{policy.policy.recording} {policy.covered}")


def test_an_adapter_may_give_the_numbers_of_a_camera_as_lists(sets, seen):
    """Views are remembered by their cameras, and lists cannot be looked up."""
    there = sets["nvidia"]["camera_front_wide_120fov"]
    lists = replace(there, **{k: list(getattr(there, k)) for k in ("position", "rotation", "distortion")})
    expect(lists == there and hash(lists) == hash(there), f"{lists}")
    policy, _ = seen({"cam_f0": sets["nuplan"]["cam_f0"]}, {there.name: lists}, {"cam_f0": [there.name]})
    expect(policy.covered == 1.0, f"{policy.covered}")


# ── the way to a score ───────────────────────────────────────────────────────────────────


class Taken:
    """The images as they are, only in the size of the policy's camera: what a policy gets without a conversion. It is told
    how they were taken, but a trained network has no use for that."""
    name, needs_sensors = "taken", True

    def __init__(self, policy, own, source):
        self.policy, self.own, self.source = policy, own, source

    def plan(self, obs):
        own, source = self.own, obs.cameras[self.source]
        x, y = own.width / source.width, own.height / source.height

        def frames(camera, t_us):
            return [cv2.resize(image, (own.width, own.height)) for image in obs.sensors.frames(source.name, t_us)]
        larger = replace(source, name=own.name, width=own.width, height=own.height, fx=x * source.fx, fy=y * source.fy,
                         cx=x * (source.cx + 0.5) - 0.5, cy=y * (source.cy + 0.5) - 0.5)
        return self.policy.plan(replace(obs, cameras={own.name: larger}, sensors=types.SimpleNamespace(frames=frames)))


def test_a_policy_that_knows_one_camera_drives_by_converted_images_and_by_no_others(evaluation):
    import evaluator
    import registry
    import stand_in
    from policies import Way
    from synthetic import SyntheticAdapter

    sheet, data, off = registry.policy("image_follower_nuplan"), registry.dataset("synthetic"), {}
    converted = registry.match(sheet, data, "open_loop")["converted"]
    own = registry.camera_set("nuplan")["cam_f0"]
    policies = {"any camera": stand_in.ImageFollower(), "converted": registry.with_own_cameras(stand_in.NuplanFollower(), sheet, converted),
                "as they are": Taken(stand_in.NuplanFollower(), own, "camera_front"), "larger": Taken(stand_in.ImageFollower(), own, "camera_front")}
    for clip in ("bend-01", "bend-02", "bend-06"):
        sc = SyntheticAdapter().load(clip)
        way = Way(sc.route)
        for t0 in evaluator.decision_times(sc, horizon_s=4.0):
            for name, policy in policies.items():
                row = evaluator.score_decision(policy, sc, max(e.t_us for e in sc.ego if e.t_us <= t0), horizon_s=2.0, dt_s=0.5)
                expect(row["covered"] == (1.0 if name == "converted" else None), f"{name}: {row}")
                e = sc.ego_at(row["t0_us"])
                for x, y in row["plan"] or [(0.0, 99.0)]:
                    at = e.x + math.cos(e.yaw) * x - math.sin(e.yaw) * y, e.y + math.sin(e.yaw) * x + math.cos(e.yaw) * y
                    off[name] = max(off.get(name, 0.0), abs(way.locate(*at)[1]))
    expect(max(off["any camera"], off["larger"], off["converted"]) < 0.3 and off["as they are"] > 0.6, f"metres beside the middle of the lane: {off}")


def test_a_clip_whose_own_calibration_differs_is_converted_with_that(evaluation):
    """The set of the dataset only says beforehand what is possible. Vehicles are not all alike."""
    import cameras
    import evaluator
    import registry
    import stand_in
    from frames import heading, turned
    from policies import Way
    from synthetic import FRONT, SyntheticAdapter

    other = replace(FRONT, fx=290.0, fy=290.0, position=(1.2, 0.3, 1.8), rotation=turned(heading(math.radians(4.0)), FRONT.rotation))
    sc = SyntheticAdapter().load("bend-01")
    e = sc.ego[80]
    boxes = [b for track in sc.agents.values() for b in track if b.t_us == e.t_us]

    class Reader:
        def __init__(self, clip_id, now_us):
            pass

        def frame_times(self, camera, t_us):
            return list(t_us)

        def frames(self, camera, t_us):
            return [stand_in.draw(other, (e.x, e.y, 0.0), heading(e.yaw), sc.road_edges, boxes) for _ in t_us]

    sheet = registry.policy("image_follower_nuplan")
    sources = registry.match(sheet, registry.dataset("synthetic"), "open_loop")["converted"]
    off = []
    for change in ({}, {"cameras": {other.name: other}, "sensor_factory": Reader}, {"sensor_factory": Reader}):
        policy = registry.with_own_cameras(stand_in.NuplanFollower(), sheet, sources)
        expect(isinstance(policy, cameras.OwnCameras), "it is not wrapped")
        plan = evaluator.score_decision(policy, replace(sc, **change), e.t_us, horizon_s=2.0, dt_s=0.5)["plan"]
        c, s = math.cos(e.yaw), math.sin(e.yaw)
        off.append(max(abs(Way(sc.route).locate(e.x + c * x - s * y, e.y + s * x + c * y)[1]) for x, y in plan))
    expect(max(off[:2]) < 0.1 and off[2] > 0.4, f"metres beside the middle of the lane: as always, with its own calibration, with the usual one: {off}")


class Through(recording.Recording):
    """The recording seen through other cameras: every image is a converted one."""

    def __init__(self, own, seen=lambda camera: camera):
        self.own, self.seen = own, seen

    def load(self, clip_id):
        return replace(super().load(clip_id), cameras={self.own.name: self.own}, sensor_factory=self.sensor_reader)

    def sensor_reader(self, clip_id, max_t_us):
        import cameras

        theirs = recording._drive(clip_id).cameras["camera_front"]
        reader = super().sensor_reader(clip_id, max_t_us)
        views = cameras._Views(reader, {self.own.name: cameras.view_of(self.own, (self.seen(theirs),))})
        reader = types.SimpleNamespace(available=views.available, frame_times=views.frame_times, frames=views.frames, lidar=views.lidar)
        return reader


@pytest.mark.parametrize("mistake", [None, "half a metre too high", "turned by four degrees"])
def test_converted_images_pass_the_input_check(evaluation, mistake):
    """That one was made for the cameras of datasets, without a thought of converted images. It finds the motion of the
    vehicle in them, as well as the height of the camera above the road."""
    import check_dataset
    from frames import heading, turned
    from scenario import Camera

    own = Camera("own", 480, 270, 330.0, 330.0, 239.5, 134.5, (1.9, 0.0, 1.8), turned(heading(math.radians(3.0)), AHEAD), "pinhole", (-0.2, 0.05))
    wrong = {None: lambda c: c, "half a metre too high": lambda c: replace(c, position=(*c.position[:2], c.position[2] + 0.5)),
             "turned by four degrees": lambda c: replace(c, rotation=turned(heading(math.radians(4.0)), c.rotation))}[mistake]
    sheet = {**recording.SHEET, "cameras": {"own": {**recording.SHEET["cameras"]["camera_front"], "view_deg": 74}}}
    out = check_dataset.check(Through(own, wrong), sheet, clips=recording.CLIPS[:4], sensors=["own"])
    failed = {f["check"]: f["text"] for f in out["findings"] if f["answer"] == "failed"}
    answers = {f["check"]: f["answer"] for f in out["findings"]}
    if mistake is None:
        expect(not failed and answers["camera own"] == answers["calibration of own"] == "passed", f"{out['findings']}")
    else:
        expect(list(failed) == ["calibration of own"], f"{mistake}: {out['findings']}")


def test_a_run_says_what_was_converted(evaluation, tmp_path, capsys):
    import json

    import run_suite
    import suites
    from synthetic import SyntheticAdapter

    suite = suites.build(SyntheticAdapter(), "few", "open_loop", ["bend-01", "lead-01"])
    runs = {}
    for policy in ("image_follower_nuplan", "image_follower"):
        done = runs[policy] = run_suite.run(suite, policy, runs=str(tmp_path))
        with open(f"{done['folder']}/run.json", encoding="utf-8") as fh:
            stored = json.load(fh)
        expect(done["complete"] and stored["converted"] == done["converted"], f"{stored['converted']}")
        expect("camera camera_front" in stored["checks"]["dataset"]["answers"], f"the images that are used are looked at: {stored['checks']['dataset']}")
        run_suite.report([done])
        runs[policy]["said"] = capsys.readouterr().out
    done = runs["image_follower_nuplan"]
    view = done["converted"]["cam_f0"]
    expect(view["covered"] == 1.0 and [part["camera"] for part in view["from"]] == ["camera_front"], f"{view}")
    expect({r["covered"] for r in done["rows"]} == {1.0} and all(r["status"] == "scored" for r in done["rows"]), f"{done['rows'][0]}")
    expect("adapted: cam_f0 is made from camera_front (covers 100% of it, 0.2 times as sharp)" in done["said"], done["said"])
    expect("input cam_f0" in done["checks"]["policy"]["answers"], f"{done['checks']['policy']}")
    plain = runs["image_follower"]
    expect(plain["converted"] == {} and {r["covered"] for r in plain["rows"]} == {None} and "adapted" not in plain["said"], plain["said"])
    for a, b in zip(sorted(done["rows"], key=lambda r: r["episode_id"]), sorted(plain["rows"], key=lambda r: r["episode_id"])):
        expect(abs(a["score"] - b["score"]) < 0.03, f"{a['episode_id']}: {a['score']} with converted images, {b['score']} without")


def test_the_older_runner_converts_as_well(evaluation, monkeypatch, capsys):
    """run_eval.py takes a class. If that has a sheet, it gets what the sheet says, and if not, the images as they are."""
    import cameras
    import run_eval
    import stand_in
    from adapters import get_adapter

    adapter = get_adapter("synthetic")
    policy = run_eval.load_policy("stand_in:NuplanFollower", adapter)
    expect(isinstance(policy, cameras.OwnCameras) and policy.sources == {"cam_f0": ("camera_front",)}, f"{policy}")
    expect("[eval] image_follower_nuplan runs adapted: cam_f0 is made from camera_front" in capsys.readouterr().out, "it does not say so")
    expect(type(run_eval.load_policy("stand_in:ImageFollower", adapter)) is stand_in.ImageFollower, "it already has its camera")
    monkeypatch.setattr(stand_in.NuplanFollower, "name", "nobody")
    expect(type(run_eval.load_policy("stand_in:NuplanFollower", adapter)) is stand_in.NuplanFollower, "it has no sheet")
    monkeypatch.undo()
    elsewhere = types.SimpleNamespace(name="elsewhere")
    monkeypatch.setattr("sys.path", [str(recording.__file__), *__import__("sys").path])
    expect(type(run_eval.load_policy("constant_velocity", elsewhere)).__name__ == "ConstantVelocity", "a dataset without a sheet")
