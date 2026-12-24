"""Safety layer for the Cosmos augmentation batch (camera-only YOLO; the consumer's modality).

1. find_agent_window(mp4): pick the 121-frame window with the MOST agents, so the
   augmentation target actually contains agents to obscure + gives a valid difficulty
   baseline (the naive first-121-frame trim is often empty). The window is judged on
   the frames the gate will compare (GATE_IDXS), not on one frame somewhere in it.
2. hallucination_gate(day_mp4, aug_mp4): reject an augmented clip that GAINS detections
   vs the original — added unlabeled agents (Cosmos hallucination) make obstacle.offline
   labels invalid. See memory cosmos-aug-hallucination. An original without detections
   at the compared frames gets the verdict `no_baseline`, not a pass or a reject.

Both reuse one YOLO model. Run under the alpamayo venv (ultralytics + cv2).
"""
import numpy as np, cv2
from ultralytics import YOLO

AD = [0, 1, 2, 3, 5, 7, 9, 11]   # person,bicycle,car,motorcycle,bus,truck,traffic light,stop sign
WIN = 121
GATE_IDXS = (30, 60, 90)         # frames of the 121-frame window that the gate compares
_model = None


def _yolo():
    global _model
    if _model is None:
        _model = YOLO("yolov8n.pt")
    return _model


def _ndet(frame, thr=0.3):
    r = _yolo().predict(frame, conf=0.05, classes=AD, verbose=False, device="cpu")
    c = r[0].boxes.conf.cpu().numpy()
    c = c[c > thr]
    return int(len(c)), (float(c.mean()) if len(c) else 0.0)


def _grab(cap, idx):
    """Frame `idx` as OpenCV decodes it, None if it cannot be decoded. Its channel order
    (B, G, R) is the one ultralytics expects of a numpy image."""
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(idx)); ok, f = cap.read()
    return f if ok else None


def find_agent_window(mp4, win=WIN, samples=12, gate_idxs=GATE_IDXS, proposals=3):
    """Return (start_frame, agents, fps) for the win-frame window that gives the gate the
    best baseline.

    `samples` frames spread over the clip propose windows (each centred on a busy frame,
    clamped to the clip). A proposal is then judged on the frames the hallucination gate
    will compare, start + gate_idxs: `agents` is the mean number of detections there, the
    same number the gate later reports as `day_ndet`. Judging the window by the one frame
    that proposed it is not enough: clamped to the start or end of the clip, that frame
    sits at the window's edge, seconds away from every frame the gate looks at.

    Returns (0, 0, fps) when no window has a detection at the gate frames.
    """
    cap = cv2.VideoCapture(mp4)
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)); fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    if n <= 0:
        cap.release(); return 0, 0, fps
    counts = {}

    def count(i):                # detections at frame i, None if it cannot be decoded
        if i not in counts:
            f = _grab(cap, i)
            counts[i] = _ndet(f)[0] if f is not None else None
        return counts[i]

    sampled = [i for i in sorted({int(x) for x in np.linspace(0, max(0, n - 1), samples)})
               if count(i) is not None]
    best_start, best_agents, tried = 0, 0.0, set()
    for centre in sorted(sampled, key=lambda i: (-counts[i], i))[:proposals]:
        if counts[centre] <= 0:
            break                # no sampled frame left with anything in it
        start = max(0, min(max(0, n - win), centre - win // 2))
        if start in tried:
            continue
        tried.add(start)
        at_gate = [count(start + k) for k in gate_idxs]
        if any(c is None for c in at_gate):
            continue             # the gate could not read this window either
        agents = float(np.mean(at_gate))
        if agents > best_agents:
            best_start, best_agents = start, agents
    cap.release()
    return best_start, round(best_agents, 2), fps


def _frames_at(mp4, idxs):
    cap = cv2.VideoCapture(mp4); out = []
    for i in idxs:
        f = _grab(cap, i)
        if f is not None:
            out.append(f)
    cap.release(); return out


def hallucination_gate(day_mp4, aug_mp4, idxs=GATE_IDXS, tol=0.34):
    """Compare detections in the (trimmed) original vs the augmented clip on matched
    frames. PASS if the augmentation did not ADD agents (aug_ndet - day_ndet <= tol).
    tol allows ~1/3 frame of slack (one spurious det in one of 3 frames).

    `verdict` is the outcome to act on:
      keep           no agents added, and harder (lower confidence or fewer detections)
      hallucination  agents added
      not_harder     no agents added, but not harder either
      no_baseline    the original shows no detections at these frames, so there is
                     nothing to compare against: neither of the two failures above can
                     be concluded, and the clip is not kept
      unreadable     a matched frame could not be decoded
    `passed` and `harder` are both False unless the comparison could be made.
    """
    day_frames = _frames_at(day_mp4, idxs)
    aug_frames = _frames_at(aug_mp4, idxs)
    if len(idxs) == 0 or len(day_frames) != len(idxs) or len(aug_frames) != len(idxs):
        return {"day_ndet": 0.0, "aug_ndet": 0.0, "added": 0.0, "day_conf": 0.0,
                "aug_conf": 0.0, "harder": False, "passed": False, "verdict": "unreadable",
                "reason": "could not decode all matched frames"}
    dn, dc = np.mean([_ndet(frame) for frame in day_frames], axis=0)
    an, ac = np.mean([_ndet(frame) for frame in aug_frames], axis=0)
    result = {"day_ndet": round(float(dn), 2), "aug_ndet": round(float(an), 2),
              "added": round(float(an - dn), 2), "day_conf": round(float(dc), 3),
              "aug_conf": round(float(ac), 3)}
    if dn <= 0:
        result.update(harder=False, passed=False, verdict="no_baseline",
                      reason="the original shows no detections at the compared frames")
        return result
    harder, passed = bool(ac < dc or an < dn), bool((an - dn) <= tol)
    result.update(harder=harder, passed=passed,
                  verdict="hallucination" if not passed else ("keep" if harder else "not_harder"))
    return result
