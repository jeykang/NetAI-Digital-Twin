"""Smoke test: run SparseDrive open-loop on ONE PhysicalAI clip frame.

Bypasses the nuScenes .pkl data pipeline — builds the input dict the model's
simple_test() consumes directly (img, timestamp, projection_mat, image_wh,
ego_status, gt_ego_fut_cmd, img_metas[T_global]).

Goal: get a non-empty planning output (ego future trajectory + mode scores) for
one (6-cam + ego_status) input. Calibration is placeholder (nuScenes-style
ring); we accept domain shift — only a relative difficulty signal is needed.
"""
import argparse, glob, math, os
import cv2, numpy as np, torch
from mmcv import Config
from mmcv.runner import load_checkpoint

CFG = "projects/configs/sparsedrive_small_stage2.py"
CKPT = "ckpt/sparsedrive_stage2.pth"
H, W = 256, 704
MEAN = np.array([123.675, 116.28, 103.53], np.float32)
STD = np.array([58.395, 57.12, 57.375], np.float32)
# nuScenes cam order -> PhysicalAI sensors (rear_left substitutes rear-center)
CAM_ORDER = [
    ("CAM_FRONT", "camera_front_wide_120fov", 0.0),
    ("CAM_FRONT_RIGHT", "camera_cross_right_120fov", -55.0),
    ("CAM_FRONT_LEFT", "camera_cross_left_120fov", 55.0),
    ("CAM_BACK", "camera_rear_left_70fov", 180.0),
    ("CAM_BACK_LEFT", "camera_rear_left_70fov", 110.0),
    ("CAM_BACK_RIGHT", "camera_rear_right_70fov", -110.0),
]


def load_frame(mp4, idx_frac=0.5):
    cap = cv2.VideoCapture(mp4)
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(n * idx_frac))
    ok, f = cap.read(); cap.release()
    if not ok:
        raise RuntimeError(f"read fail {mp4}")
    f = cv2.resize(f, (W, H)).astype(np.float32)          # BGR
    f = f[:, :, ::-1]                                       # to_rgb=True
    f = (f - MEAN) / STD
    return f.transpose(2, 0, 1)                             # CHW


def placeholder_projection():
    """6 plausible ring lidar2img (intrinsic @ lidar2cam). Geometry approximate."""
    K = np.eye(4, dtype=np.float32); K[0, 0] = K[1, 1] = 512.0; K[0, 2] = W / 2; K[1, 2] = H / 2
    mats = []
    for _name, _sensor, yaw in CAM_ORDER:
        th = math.radians(yaw)
        # ego(x fwd, y left, z up) -> cam(x right, y down, z fwd)
        Rz = np.array([[math.cos(th), math.sin(th), 0],
                       [-math.sin(th), math.cos(th), 0],
                       [0, 0, 1]], np.float32)
        ego2camaxes = np.array([[0, -1, 0], [0, 0, -1], [1, 0, 0]], np.float32)
        l2c = np.eye(4, dtype=np.float32); l2c[:3, :3] = ego2camaxes @ Rz
        mats.append(K @ l2c)
    return np.stack(mats).astype(np.float32)


def frame_time(mp4, idx_frac=0.5):
    """When the frame that load_frame returns was taken (us), from the file next to the video."""
    import pyarrow.parquet as pq
    d = pq.read_table(mp4[:-len("mp4")] + "timestamps.parquet",
                      columns=["timestamp", "frame_index"]).to_pydict()
    return sorted(zip(d["frame_index"], d["timestamp"]))[int(len(d["timestamp"]) * idx_frac)][1]


def build_ego_status(ego_parquet, t_us):
    """Ego status and command at t_us, the time of the images. The middle row of the
    egomotion is no substitute: the file goes on after the end of the video."""
    import pyarrow.parquet as pq
    rows = sorted(pq.read_table(ego_parquet, columns=[
        "timestamp", "x", "y", "qx", "qy", "qz", "qw", "vx", "vy", "vz",
        "ax", "ay", "az", "curvature"]).to_pylist(), key=lambda r: r["timestamp"])
    at = lambda t: min(rows, key=lambda r: abs(r["timestamp"] - t))
    r = at(t_us)
    # velocity and acceleration are recorded in the world frame, the model wants the vehicle's
    yaw = math.atan2(2 * (r["qw"] * r["qz"] + r["qx"] * r["qy"]),
                     1 - 2 * (r["qy"] ** 2 + r["qz"] ** 2))
    c, s = math.cos(yaw), math.sin(yaw)
    turn = lambda x, y: (c * x + s * y, -s * x + c * y)      # -> forward, left
    yaw_rate = math.hypot(r["vx"], r["vy"]) * r["curvature"]  # wz ~ v * curvature
    ego_status = np.array([*turn(r["ax"], r["ay"]), r["az"],  # accel
                           0.0, 0.0, yaw_rate,                # rotation_rate
                           *turn(r["vx"], r["vy"]), r["vz"],  # velocity
                           0.0], np.float32)                  # steering (unknown)
    # nav command from where the car is 3 s later, as in SparseDrive's nuscenes_converter.py:
    # right, left or straight on, a turn from 2 m to the side
    ahead = at(t_us + 3_000_000)
    left = turn(ahead["x"] - r["x"], ahead["y"] - r["y"])[1]
    cmd = [1, 0, 0] if left <= -2 else ([0, 1, 0] if left >= 2 else [0, 0, 1])
    return ego_status, np.array(cmd, np.float32), r["timestamp"] / 1e6


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--clip-id", required=True)
    ap.add_argument("--nfs-root", default="/mnt/netai-e2e/nvidia-physicalai-av-subset")
    args = ap.parse_args()

    print(">>> loading model ...", flush=True)
    cfg = Config.fromfile(CFG)
    import importlib
    importlib.import_module(cfg.get("plugin_dir", "projects/mmdet3d_plugin/").rstrip("/").replace("/", "."))
    from mmdet.models import build_detector
    model = build_detector(cfg.model, test_cfg=cfg.get("test_cfg"))
    load_checkpoint(model, CKPT, map_location="cpu")
    model.cuda().eval()

    root = args.nfs_root
    imgs, videos = [], []
    for _name, sensor, _yaw in CAM_ORDER:
        m = glob.glob(f"{root}/camera/{sensor}/*/{args.clip_id}.{sensor}.mp4")
        if not m:
            print(f"  MISSING {sensor}"); raise SystemExit(2)
        videos.append(m[0]); imgs.append(load_frame(m[0]))
    egop = glob.glob(f"{root}/labels/egomotion/*/{args.clip_id}.egomotion.parquet")
    if not egop:
        print("  MISSING egomotion"); raise SystemExit(2)
    ego_status, cmd, t = build_ego_status(egop[0], frame_time(videos[0]))   # the front camera
    print(f"  ego_status={np.round(ego_status,3)} cmd={cmd}", flush=True)

    dev = "cuda:0"
    img = torch.from_numpy(np.stack(imgs)[None]).float().to(dev)        # (1,6,3,H,W)
    data = dict(
        timestamp=torch.tensor([t], dtype=torch.float64).to(dev),
        projection_mat=torch.from_numpy(placeholder_projection()[None]).to(dev),
        image_wh=torch.tensor([[[W, H]] * 6], dtype=torch.float32).to(dev),
        ego_status=torch.from_numpy(ego_status[None]).to(dev),
        gt_ego_fut_cmd=torch.from_numpy(cmd[None]).to(dev),
        img_metas=[{"T_global": np.eye(4, dtype=np.float32),
                    "T_global_inv": np.eye(4, dtype=np.float32),
                    "timestamp": t}],
        T_global_inv=torch.from_numpy(np.eye(4, dtype=np.float32)[None]).to(dev),
    )
    print(">>> running inference ...", flush=True)
    with torch.no_grad():
        out = model(img, **data)
    r = out[0]["img_bbox"]
    print(">>> SMOKE TEST result keys:", list(r.keys()), flush=True)

    # Difficulty signal: planning-mode uncertainty for the issued command.
    # planning_score is (n_cmd=3, n_mode=6); softmax over modes -> entropy
    # (normalized by log(6)). High entropy = planner can't commit = hard scene.
    ps = r["planning_score"].float().cpu()
    cmd_idx = int(cmd.argmax())
    probs = torch.softmax(ps[cmd_idx], dim=-1).numpy()
    ent = float(-(probs * np.log(probs + 1e-9)).sum() / np.log(len(probs)))
    fp = r["final_planning"].float().cpu().numpy()   # (6,2) chosen ego future
    print(f"  cmd={cmd_idx} mode_probs={np.round(probs,3)}")
    print(f"  >>> planning_uncertainty(norm entropy) = {ent:.3f}")
    print(f"  final_planning endpoint (m) = {np.round(fp[-1],2)}  n_det={len(r['scores_3d'])}")
    print(">>> SPARSEDRIVE ONE-CLIP OK")


if __name__ == "__main__":
    main()
