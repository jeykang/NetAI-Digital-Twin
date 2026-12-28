"""Stand-ins for PyTorch and for the networks behind three wrappers (evaluation/policy_*.py).

The wrappers prepare what a network is given, and that is where the errors of June were made. The weights are not needed
to find such an error. Each network here plans sensibly from what the real one is given, in the form in which the real
one is given it, and from nothing else."""
import contextlib
import math
import sys
import types


def torch(monkeypatch):
    """The part of PyTorch that the wrappers use, on top of numpy."""
    import numpy as np

    class Tensor(np.ndarray):
        def to(self, where):
            return self if isinstance(where, str) else self.astype(where)

        def float(self):
            return self.astype(np.float32)

        def flatten(self, first, last):
            return self.reshape(*self.shape[:first], -1, *self.shape[last + 1:])

        def permute(self, *axes):
            return self.transpose(*axes)

        def unsqueeze(self, axis):
            return np.expand_dims(self, axis).view(Tensor)

        def cpu(self):
            return self

        def numpy(self):
            return np.asarray(self)

        detach = cpu

    def of(value, dtype=None, device=None):
        return np.array(value, dtype).view(Tensor)

    torch = types.ModuleType("torch")
    torch.float32 = torch.bfloat16 = np.float32
    torch.int64 = torch.long = np.int64
    torch.from_numpy, torch.tensor, torch.stack = lambda a: a.view(Tensor), of, lambda parts: np.stack(parts).view(Tensor)
    torch.zeros = lambda *shape: np.zeros(shape, np.float32).view(Tensor)
    torch.manual_seed = lambda seed: None
    torch.no_grad = contextlib.nullcontext
    torch.autocast = lambda *a, **k: contextlib.nullcontext()
    torch.amp = types.SimpleNamespace(autocast=torch.autocast)
    torch.cuda = types.SimpleNamespace(manual_seed_all=lambda seed: None, empty_cache=lambda: None, is_available=lambda: False)
    torch.Tensor = Tensor                   # SciPy asks for it as soon as there is a module of this name
    monkeypatch.setitem(sys.modules, "torch", torch)
    resize = types.ModuleType("functional")
    resize.resize = lambda x, size, antialias=None: x[:, :, np.arange(size[0]) * x.shape[2] // size[0]][
        :, :, :, np.arange(size[1]) * x.shape[3] // size[1]]
    module, name = resize, "torchvision.transforms.v2.functional"
    while name:
        monkeypatch.setitem(sys.modules, name, module)
        name, _, last = name.rpartition(".")
        module = types.SimpleNamespace(**{last: module})
    return torch


def _drive(speed, bend, free, step_s, steps, aside=0.0):
    """(x, y) of a car that goes on with this speed and bend, and stops within `free` metres. `aside` moves the end of the
    plan a little: what a network has seen shows in it, whether it matters or not."""
    x = y = yaw = 0.0
    slows, out = (speed ** 2 / (2 * max(free, 0.5)) if free < math.inf else 0.0), []
    for k in range(steps * 10):
        going = max(0.0, speed - slows * step_s / 10)
        moved, speed = (speed + going) / 2 * step_s / 10, going
        yaw += bend * moved
        x, y = x + moved * math.cos(yaw), y + moved * math.sin(yaw)
        if k % 10 == 9:
            out.append((x, y + aside * (k + 1) / (steps * 10)))
    return out


# ── DiffusionDrive ───────────────────────────────────────────────────────────────────────


def diffusiondrive(monkeypatch):
    """The wrapper, with a network that takes speed and bend from the status, and stops for what the raster of the lidar shows
    ahead."""
    import numpy as np

    stub = torch(monkeypatch)
    import policy_diffusiondrive as module

    def forward(given):
        image, raster, status = given["camera_feature"][0], given["lidar_feature"][0, 0], given["status_feature"][0]
        assert image.shape == (3, 256, 1024) and raster.shape == (256, 256) and status.shape == (8,)
        assert list(status[:4]) == [0, 1, 0, 0]
        ahead = np.nonzero(raster[128 + 20:, 124:132].any(1))[0]          # 4 cells per metre, the vehicle in the middle
        speed, sideways = float(status[4]), float(status[7])
        plan = _drive(speed, sideways / max(speed, 1.0) ** 2, 5.0 + ahead[0] / 4 - 6.0 if len(ahead) else math.inf, 0.5, 8,
                      0.05 * float(image.mean()))
        return {"trajectory": stub.tensor([[(*p, 0.0) for p in plan]])}

    policy = object.__new__(module.DiffusionDrivePolicy)
    policy._np, policy._torch, policy.device, policy.agent = np, stub, "cpu", types.SimpleNamespace(forward=forward)
    return policy


# ── VaVAM ────────────────────────────────────────────────────────────────────────────────


def vavam(monkeypatch):
    """The wrapper, with a network that knows the world only from eight images, and goes on at 5 m/s."""
    import numpy as np

    stub = torch(monkeypatch)
    import policy_vavam as module

    def encode(images):
        assert images.shape == (8, 3, 288, 512) and images.dtype == np.float32 and -1 <= images.min() <= images.max() <= 1
        return (1000 * images.mean(1)[:, 8::16, 8::16]).astype(np.int64)

    def plan(tokens, command, dtype):
        assert tokens.shape == (1, 8, 18, 32) and command.tolist() == [[module.COMMAND_STRAIGHT]]
        seen = tokens[0].reshape(8, -1).mean(1)
        return stub.tensor([[_drive(5.0, 0.0, math.inf, 0.5, 6, 1e-4 * float(seen @ np.arange(1, 9)))]])

    policy = object.__new__(module.VaVAMPolicy)
    policy._torch, policy.device, policy.enc, policy.vam = stub, "cpu", encode, plan
    return policy


# ── Alpamayo ─────────────────────────────────────────────────────────────────────────────


def _alpamayo(stub, history, turns, images):
    """Goes on as the history says, which ends at (0, 0, 0)."""
    import numpy as np

    past = np.asarray(history)[0, 0]
    assert past.shape == (16, 3) and np.abs(past[-1]).max() < 1e-6
    speed, turn = float(np.linalg.norm(past[-1] - past[-2])) / 0.1, np.asarray(turns)[0, 0, -4]
    yaw = -math.atan2(turn[1, 0], turn[0, 0])           # how far it has turned in the last 0.3 s
    seen = np.asarray(images).reshape(len(images), -1)[:, ::997].mean(1)
    plan = _drive(speed, yaw / max(0.3 * speed, 0.1), math.inf, 0.1, 64, 1e-4 * float(seen @ np.arange(1, len(images) + 1)))
    return stub.tensor([[[[(*p, 0.0) for p in plan]]]])


def alpamayo(monkeypatch):
    """Alpamayo 1.5: four images of each of four cameras, and 1.6 s of motion."""
    stub = torch(monkeypatch)
    import policy_alpamayo as module

    def sample(data, **how):
        assert data["tokenized_data"].shape[:2] == (16, 3)
        return _alpamayo(stub, data["ego_history_xyz"], data["ego_history_rot"], data["tokenized_data"]), None, None

    policy = object.__new__(module.AlpamayoPolicy)
    policy._torch, policy.device = stub, "cpu"
    policy.model = types.SimpleNamespace(sample_trajectories_from_data_with_vlm_rollout=sample)
    policy.processor = types.SimpleNamespace(apply_chat_template=lambda message, **how: message)
    policy._helper = types.SimpleNamespace(to_device=lambda data, device: data, create_message=lambda frames, **how: frames)
    return policy


def alpamayo2(monkeypatch):
    """Alpamayo 2: seven cameras have to be there, and the profile for driving leaves one of them out
    (DRIVING_SIX_CAMERA_FOUR_FRAME in src/alpamayo2_super/input_profiles.py of github.com/NVlabs/alpamayo2)."""
    import numpy as np

    stub = torch(monkeypatch)
    import policy_alpamayo as module

    def select(data, task):
        assert task == "trajectory" and data["camera_names"] == [name for name, _ in module.A2_CAMERAS]
        used = [k for k, number in enumerate(data["camera_indices"]) if number != 4]
        return {**data, "image_frames": data["image_frames"][np.array(used)]}

    profiles, package = types.ModuleType("alpamayo2_super.input_profiles"), types.ModuleType("alpamayo2_super")
    profiles.select_task_input = select
    monkeypatch.setitem(sys.modules, "alpamayo2_super", package)
    monkeypatch.setitem(sys.modules, "alpamayo2_super.input_profiles", profiles)

    def sample(data, **how):
        images = data["image_frames"]
        assert images.shape[:3] == (6, 4, 3)
        return _alpamayo(stub, data["ego_history_xyz"], data["ego_history_rot"], images.reshape(24, *images.shape[2:])), None, None, None

    policy = object.__new__(module.Alpamayo2Policy)
    policy._torch, policy.device = stub, "cpu"
    policy.model = types.SimpleNamespace(sample_trajectories_from_data=sample, config=None, tokenizer=None)
    policy._helper = types.SimpleNamespace(to_device=lambda data, device: data, prepare_model_inputs=lambda data, *a: data)
    return policy
