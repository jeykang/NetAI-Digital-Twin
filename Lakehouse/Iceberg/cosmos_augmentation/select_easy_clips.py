"""Select easy daytime clips to augment + the 121-frame AGENT WINDOW of each (so the
target actually contains agents to obscure), and write per-clip depth specs with rotated
conditions (night/rain/fog).

Easy target = low behavioral_score (easy interactions). For each candidate we locate the
121-frame window that gives the hallucination gate the best baseline
(safety.find_agent_window) and keep it only if that window shows >=2 agents on average at
the frames the gate compares — the naive first-121-frame trim is often empty (agents
elsewhere in the clip). Records the window start so staging trims the right segment.

Daytime = measured, not assumed: the window is kept only if its own frames show a bright
sky (nvidia_ingestion.daylight, the same measure the Gold scorer uses). A low behavioral
score says nothing about the time of day, and the recorded hour is not a usable stand-in
(see daylight.py), so without this check a night recording could be "augmented to night"
and compared against itself as `<short>_day.mp4`.

Clips withdrawn upstream or missing from the clip index are never selected
(nvidia_ingestion.withdrawn).

Writes batch_specs/<short>_<cond>.json + batch_manifest.json (with window_start/fps).
Recipe: depth control + condition-only prompts (see make_refine_specs.PROMPTS / FINDINGS.md).

    python select_easy_clips.py [N=9] [MAX_CHECK=60]
"""
import glob, json, os, statistics, sys
import pyarrow.parquet as pq

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.append(os.path.dirname(HERE))      # for nvidia_ingestion
from make_refine_specs import PROMPTS  # noqa: E402
import safety  # noqa: E402
from nvidia_ingestion.daylight import condition_label, sky_value  # noqa: E402
from nvidia_ingestion.withdrawn import drop_withdrawn  # noqa: E402

ROOT = "netai-e2e/nvidia-physicalai-av-subset"
CONDS = ["night", "rain", "fog"]
MAX_BEHAVIORAL = 0.30
MIN_WINDOW_AGENTS = 2


def window_sky(mp4, start, idxs=safety.GATE_IDXS):
    """Median sky value (0-255) over the window's gate frames, None if none decodes."""
    values = [sky_value(frame) for frame in safety._frames_at(mp4, [start + k for k in idxs])]
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else None


def easy_candidates(root):
    """(clip_id, behavioral_score, front mp4) for the easy clips, easiest first.

    A road without anybody near the ego has the lowest scores of all, but nobody to obscure.
    Such clips are left out here, or they would use up the probes of select().
    """
    beh = pq.read_table(f"{root}/.behavioral/behavioral_shard_00_of_01.parquet").to_pydict()
    score = dict(zip(beh["clip_id"], beh["behavioral_score"]))
    # multidir: on how many of four sides of the ego there are actors within 30 m
    empty = {c for c, sides in zip(beh["clip_id"], beh.get("multidir", ())) if not sides}
    easy = sorted((c for c in score if score[c] < MAX_BEHAVIORAL and c not in empty), key=lambda c: score[c])
    out = []
    for c in drop_withdrawn(easy, root, label="augmentation candidates"):
        m = glob.glob(f"{root}/camera/camera_front_wide_120fov/*/{c}.camera_front_wide_120fov.mp4")
        if m:
            out.append((c, score[c], m[0]))
    return out


def select(candidates, n, max_check):
    """Probe up to `max_check` candidates; return (selected entries, rejection counts)."""
    sel, rejected = [], {"few agents": 0, "not daytime": 0}
    for c, b, mp4 in candidates[:max_check]:
        start, agents, fps = safety.find_agent_window(mp4)
        if agents < MIN_WINDOW_AGENTS:
            rejected["few agents"] += 1
            continue
        sky = window_sky(mp4, start)
        # footage only: with no hour, month or country the label comes from the sky alone
        if condition_label(None, None, None, sky) != "day":
            rejected["not daytime"] += 1
            continue
        sel.append({"clip": c, "short": c[:8], "behavioral": round(b, 3),
                    "window_start": int(start), "fps": round(float(fps), 3),
                    "window_agents": agents, "sky_value": round(float(sky), 1),
                    "local_mp4": mp4})
        if len(sel) >= n:
            break
    return sel, rejected


def write_batch(sel, here=HERE):
    os.makedirs(f"{here}/batch_specs", exist_ok=True)
    for f in glob.glob(f"{here}/batch_specs/*.json"):
        os.remove(f)
    for i, e in enumerate(sel):
        cond = CONDS[i % len(CONDS)]; e["cond"] = cond
        spec = {"prompt": PROMPTS[cond],
                "input_video_path": f"/scratch/autodr_test/aug_test/batch_inputs/{e['short']}_121.mp4",
                "depth": {"control_weight": 1.0}}
        json.dump(spec, open(f"{here}/batch_specs/{e['short']}_{cond}.json", "w"), indent=2)
    json.dump(sel, open(f"{here}/batch_manifest.json", "w"), indent=2)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    n = int(argv[0]) if len(argv) > 0 else 9
    max_check = int(argv[1]) if len(argv) > 1 else 60   # candidates to probe
    cands = easy_candidates(ROOT)
    print(f"probing up to {max_check} easy candidates for daytime agent windows...")
    sel, rejected = select(cands, n, max_check)
    write_batch(sel)
    print(f"selected {len(sel)} easy daytime clips with agent windows "
          f"(passed over: {rejected['few agents']} with too few agents at the gate frames, "
          f"{rejected['not daytime']} not in daylight):")
    for e in sel:
        print(f"  {e['short']}  beh={e['behavioral']}  window@frame{e['window_start']} "
              f"({e['window_agents']} agents, sky {e['sky_value']})  -> {e['cond']}")
    if len(sel) < n:
        print(f"only {len(sel)} of the {n} requested: raise MAX_CHECK (second argument) to probe more")


if __name__ == "__main__":
    main()
