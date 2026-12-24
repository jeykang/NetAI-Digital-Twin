"""Smoke test: run DiffusionDrive (NAVSIM/Transfuser) on ONE PhysicalAI clip.

Builds the 3 features the model consumes directly — stitched forward camera
(1024x256), lidar BEV histogram (1x256x256 over [-32,32]m), 8-dim status
(cmd4 + vel2 + accel2) — bypassing the NAVSIM Scene/data pipeline. Lidar BEV is
the transfer-robust input (geometry, not appearance) that motivated this planner.

Goal: non-empty multimodal plan (20 trajectory modes + mode scores). Of the calibration
only the mounting of the lidar is needed (Transfuser uses raw stitched image + BEV raster,
no projection matrices) — a key reason this should transfer better than SparseDrive.
"""
import argparse, glob, math, os
import cv2, numpy as np, torch

CKPT = "ckpt/diffusiondrive_navsim_88p1.pth"
# nuScenes/NAVSIM forward triplet -> PhysicalAI 120-fov forward cameras
CAM_L, CAM_F, CAM_R = ("camera_cross_left_120fov", "camera_front_wide_120fov",
                       "camera_cross_right_120fov")
LIDAR = "lidar_top_360fov"
# Raised when a clip gets other inputs than before; runner.py scores such clips again.
#   2  camera, lidar and egomotion are taken at the same time, the cloud and the motion
#      are given in the vehicle's frame
INPUTS_VERSION = 2
LMINX = LMINY = -32.0
LMAXX = LMAXY = 32.0
SPLIT_H = 0.2
MAXH = 100.0
HISTMAX = 5.0
BEV = 256


def _file(root, pattern, what):
    m = glob.glob(f"{root}/{pattern}")
    if not m:
        raise SystemExit(f"missing {what}")
    return m[0]


def _video(root, clip, sensor):
    return _file(root, f"camera/{sensor}/*/{clip}.{sensor}.mp4", sensor)


def frame_times(mp4):
    """[(capture time in us, frame index), ...] of a video, from the file next to it."""
    import pyarrow.parquet as pq
    sidecar = mp4[:-len("mp4")] + "timestamps.parquet"
    if not os.path.exists(sidecar):
        raise SystemExit("missing camera timestamps")
    d = pq.read_table(sidecar, columns=["timestamp", "frame_index"]).to_pydict()
    return sorted(zip(d["timestamp"], d["frame_index"]))


def scene_time(root, clip, idx_frac=0.5):
    """When the front frame at this fraction of the video was taken (us).

    All inputs are taken at this time, not at the same fraction of their own files: the
    egomotion goes on after the end of the video, so its middle row is seconds later.
    """
    times = frame_times(_video(root, clip, CAM_F))
    return times[int(len(times) * idx_frac)][0]


def load_native(mp4, t_us):
    """The last frame taken by t_us, native HxWx3 RGB."""
    taken = [i for t, i in frame_times(mp4) if t <= t_us]
    if not taken:
        raise RuntimeError(f"no frame by {t_us} us in {mp4}")
    cap = cv2.VideoCapture(mp4)
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(taken[-1]))
    ok, f = cap.read(); cap.release()
    if not ok:
        raise RuntimeError(f"read fail {mp4}")
    return cv2.cvtColor(f, cv2.COLOR_BGR2RGB)


def camera_feature(root, clip, t_us):
    l, f, r = (load_native(_video(root, clip, sensor), t_us) for sensor in (CAM_L, CAM_F, CAM_R))
    # NAVSIM crops for 1920x1080: L/R [28:-28, 416:-416], F [28:-28]
    l = l[28:-28, 416:-416]; f = f[28:-28]; r = r[28:-28, 416:-416]
    stitched = np.concatenate([l, f, r], axis=1)         # (1024, 4096, 3)
    stitched = cv2.resize(stitched, (1024, 256))
    return torch.from_numpy(stitched.transpose(2, 0, 1)).float() / 255.0  # (3,256,1024)


def lidar_points(root, clip, t_us):
    """The last sweep that had ended by t_us, in the vehicle's frame: x forward and y left of
    the rear axle, z up from the ground. The file has it in the lidar's own frame, whose
    origin is on the roof."""
    import DracoPy, pyarrow.parquet as pq
    path = _file(root, f"lidar/{LIDAR}/*/{clip}.{LIDAR}.parquet", "lidar")
    sweeps = pq.read_table(path, columns=["spin_end_timestamp", "draco_encoded_pointcloud"])
    ended = [(t, i) for i, t in enumerate(sweeps.column("spin_end_timestamp").to_pylist())
             if t is not None and t <= t_us]
    if not ended:
        raise RuntimeError(f"no sweep by {t_us} us in {path}")
    pts = np.asarray(DracoPy.decode(
        sweeps.column("draco_encoded_pointcloud")[max(ended)[1]].as_py()).points, np.float64)

    chunk = os.path.basename(os.path.dirname(path)).rsplit("_", 1)[1]
    mounts = _file(root, f"calibration/sensor_extrinsics/sensor_extrinsics.chunk_{chunk}.parquet",
                   "sensor_extrinsics")
    m = next((r for r in pq.read_table(mounts).to_pylist()
              if r["clip_id"] == clip and r["sensor_name"] == LIDAR), None)
    if m is None:
        raise SystemExit("missing lidar extrinsics")
    q = np.array([m["qx"], m["qy"], m["qz"], m["qw"]], np.float64)
    q /= np.linalg.norm(q)
    t = 2.0 * np.cross(q[:3], pts)                        # rotation by a unit quaternion
    pts = pts + q[3] * t + np.cross(q[:3], t) + np.array([m["x"], m["y"], m["z"]], np.float64)
    return pts.astype(np.float32)


def lidar_feature(root, clip, t_us):
    pts = lidar_points(root, clip, t_us)
    x, y, z = pts[:, 0], pts[:, 1], pts[:, 2]
    m_above = (z > SPLIT_H) & (z < MAXH)                  # SPLIT_H: height above the ground
    hist, _, _ = np.histogram2d(
        x[m_above], y[m_above], bins=BEV,
        range=[[LMINX, LMAXX], [LMINY, LMAXY]])
    hist = np.clip(hist, 0, HISTMAX) / HISTMAX
    return torch.from_numpy(hist[None].astype(np.float32))           # (1,256,256)


def ego_track(root, clip):
    """The clip's egomotion rows in time order. Position, velocity and acceleration are all
    in the world frame."""
    import pyarrow.parquet as pq
    path = _file(root, f"labels/egomotion/*/{clip}.egomotion.parquet", "egomotion")
    rows = pq.read_table(path, columns=["timestamp", "x", "y", "qx", "qy", "qz", "qw",
                                        "vx", "vy", "ax", "ay"]).to_pylist()
    return sorted(rows, key=lambda r: r["timestamp"])


def at_time(track, t_us):
    return min(track, key=lambda r: abs(r["timestamp"] - t_us))


def to_vehicle(row, x, y):
    """A world-frame vector as (forward, left) of the vehicle in this egomotion row."""
    yaw = math.atan2(2 * (row["qw"] * row["qz"] + row["qx"] * row["qy"]),
                     1 - 2 * (row["qy"] ** 2 + row["qz"] ** 2))
    c, s = math.cos(yaw), math.sin(yaw)
    return c * x + s * y, -s * x + c * y


def status_feature(root, clip, t_us):
    r = at_time(ego_track(root, clip), t_us)
    cmd = [0.0, 1.0, 0.0, 0.0]                            # default: straight (NAVSIM 4-dim)
    return torch.tensor(cmd + [*to_vehicle(r, r["vx"], r["vy"]), *to_vehicle(r, r["ax"], r["ay"])],
                        dtype=torch.float32)


def features(root, clip, idx_frac=0.5):
    """The three inputs of the model, all at the time of one front frame."""
    t_us = scene_time(root, clip, idx_frac)
    return {"camera_feature": camera_feature(root, clip, t_us),
            "lidar_feature": lidar_feature(root, clip, t_us),
            "status_feature": status_feature(root, clip, t_us)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--clip-id", required=True)
    ap.add_argument("--nfs-root", default="/mnt/netai-e2e/nvidia-physicalai-av-subset")
    args = ap.parse_args()

    # Extract the 20-mode trajectory anchor from the checkpoint (the configured
    # path is the author's machine; load_state_dict overwrites it anyway).
    sd = torch.load(CKPT, map_location="cpu")["state_dict"]
    sd = {k.replace("agent.", ""): v for k, v in sd.items()}
    anchor = sd["_transfuser_model._trajectory_head.plan_anchor"].cpu().numpy()
    np.save("/tmp/plan_anchor.npy", anchor)
    print(f">>> anchor {anchor.shape} -> /tmp/plan_anchor.npy", flush=True)

    from navsim.agents.diffusiondrive.transfuser_config import TransfuserConfig
    from navsim.agents.diffusiondrive.transfuser_agent import TransfuserAgent
    cfg = TransfuserConfig()
    cfg.plan_anchor_path = "/tmp/plan_anchor.npy"
    print(">>> loading agent ...", flush=True)
    agent = TransfuserAgent(cfg, lr=1e-4, checkpoint_path=CKPT)
    agent.eval().cuda()

    feats = {k: v[None].cuda() for k, v in features(args.nfs_root, args.clip_id).items()}
    # Hook the multimodal refinement head to capture the 20-mode distribution
    # (poses_reg [b,20,8,3], poses_cls [b,20]) — not exposed in the output dict.
    cap = {}
    for mod in agent.modules():
        if type(mod).__name__ == "DiffMotionPlanningRefinementModule":
            mod.register_forward_hook(
                lambda m, i, o: cap.update(reg=o[0].detach(), cls=o[1].detach()))

    print(">>> running inference ...", flush=True)
    with torch.no_grad():
        out = agent.forward(feats)

    traj = out["trajectory"][0].float().cpu().numpy()    # (8,3) final plan
    endpt = float(np.hypot(traj[-1, 0], traj[-1, 1]))
    line = f"  final_plan endpoint={endpt:.1f}m"
    if "cls" in cap:
        cls = cap["cls"][0].float().cpu()                # (20,)
        reg = cap["reg"][0].float().cpu().numpy()        # (20,8,3)
        p = torch.softmax(cls, dim=-1).numpy()
        ent = float(-(p * np.log(p + 1e-9)).sum() / np.log(len(p)))
        ends = reg[:, -1, :2]                             # 20 mode endpoints
        spread = float(np.sqrt(((ends - ends.mean(0)) ** 2).sum(1).mean()))
        line += f"  mode_entropy={ent:.3f}  mode_spread={spread:.2f}m  n_modes={len(p)}"
    print(line, flush=True)
    print(">>> DIFFUSIONDRIVE ONE-CLIP OK")


if __name__ == "__main__":
    main()
