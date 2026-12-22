"""Stage the batch to the cluster: upload each clip, trim its AGENT WINDOW (window_start
from the manifest) to 121 frames via the SIF's ffmpeg, upload specs + sbatch, submit.
Run with the conda python (has paramiko).

Staging again CONTINUES a batch. cosmos_batch.sbatch skips every variant whose
output.mp4 exists, so a job that ran out of time picks up where it stopped, and the
finished videos (about 8 GPU-minutes each) stay. A finished output is discarded only
when what it was generated from has changed since: another clip, window or spec under
the same name. Staging records that per variant in batch_stamps/ on the cluster.

    python stage_batch.py            # continue: keep what is finished
    python stage_batch.py --fresh    # discard every output and log, generate all again
"""
import argparse, glob, hashlib, json, os, shlex, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

HERE = os.path.dirname(os.path.abspath(__file__))
H = "/scratch/autodr_test/aug_test"


def input_stamp(entry, spec_path):
    """Fingerprint of everything one variant's output is generated from: the source
    clip, the window trimmed out of it, and the spec (prompt and controls)."""
    with open(spec_path, "rb") as fh:
        spec = hashlib.sha256(fh.read()).hexdigest()
    basis = json.dumps([entry["clip"], entry["window_start"], entry["fps"], spec])
    return hashlib.sha256(basis.encode()).hexdigest()


def reconcile_script(man, specs_dir, home=H, fresh=False):
    """Shell script, run on the cluster before the job is submitted, that settles which
    finished outputs the job may skip. Prints one line per finished variant:
      KEPT <name>       generated from the inputs staged now
      CHANGED <name>    generated from other inputs: removed, will be generated again
      UNTRACKED <name>  finished before stamps existed: kept, it cannot be checked
    """
    lines = [f"cd {shlex.quote(home)}"]
    if fresh:
        lines.append("rm -rf batch_out batch_stamps batch_*.out batch_*.err")
    lines.append("mkdir -p batch_stamps")
    for e in man:
        name = shlex.quote(f"{e['short']}_{e['cond']}")
        stamp = input_stamp(e, os.path.join(specs_dir, f"{e['short']}_{e['cond']}.json"))
        lines.append(
            f"if [ -f batch_out/{name}/output.mp4 ]; then "
            f"if [ ! -f batch_stamps/{name} ]; then echo UNTRACKED {name}; "
            f"elif [ \"$(cat batch_stamps/{name})\" != {stamp} ]; then "
            f"rm -rf batch_out/{name}; echo CHANGED {name}; "
            f"else echo KEPT {name}; fi; fi; "
            f"echo {stamp} > batch_stamps/{name}")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fresh", action="store_true",
                    help="discard every finished output and job log on the cluster and "
                         "generate the whole batch again (default: keep finished outputs)")
    a = ap.parse_args(argv)
    import cluster

    man = json.load(open(f"{HERE}/batch_manifest.json"))
    # the job generates every spec it finds: leave none behind from an earlier selection
    cluster.run(f"mkdir -p {H}/batch_inputs_full {H}/batch_inputs {H}/batch_specs "
                f"&& rm -f {H}/batch_specs/*.json")
    for e in man:
        cluster.put(e["local_mp4"], f"{H}/batch_inputs_full/{e['short']}.mp4")
    for f in glob.glob(f"{HERE}/batch_specs/*.json"):
        cluster.put(f, f"{H}/batch_specs/{os.path.basename(f)}")
    cluster.put(f"{HERE}/../cosmos_batch.sbatch", f"{H}/cosmos_batch.sbatch")
    print(f"uploaded {len(man)} clips + specs")

    # trim each clip's agent window (start = window_start/fps seconds) to 121 frames
    lines = ["S=/scratch/autodr_test"]
    for e in man:
        ss = e["window_start"] / max(1.0, e["fps"])
        lines.append(
            f"singularity exec -B $S:$S $S/cosmos_transfer1.sif ffmpeg -y -ss {ss:.3f} "
            f"-i {H}/batch_inputs_full/{e['short']}.mp4 -frames:v 121 "
            f"{H}/batch_inputs/{e['short']}_121.mp4 >/dev/null 2>&1 "
            f"&& echo trimmed {e['short']}@{ss:.1f}s || echo TRIMFAIL {e['short']}")
    out, _ = cluster.run("\n".join(lines), timeout=600)
    print(out.strip())

    out, err = cluster.run(reconcile_script(man, f"{HERE}/batch_specs", fresh=a.fresh))
    state = {"KEPT": [], "CHANGED": [], "UNTRACKED": []}
    for line in out.splitlines():
        word, _, name = line.partition(" ")
        if word in state:
            state[word].append(name)
    if err.strip():
        print(f"[stderr] {err.strip()}")
    if a.fresh:
        print("--fresh: every earlier output and log was removed")
    print(f"finished outputs kept: {len(state['KEPT']) + len(state['UNTRACKED'])}; "
          f"removed because their inputs changed: {len(state['CHANGED'])} {state['CHANGED'] or ''}")
    if state["UNTRACKED"]:
        print(f"{len(state['UNTRACKED'])} of the kept outputs were finished before inputs were "
              f"tracked and could not be checked: {state['UNTRACKED']}. If the selection, the "
              f"windows or the prompts changed since they were generated, stage with --fresh.")

    out2, _ = cluster.run(f"cd {H} && sbatch cosmos_batch.sbatch")
    print(out2.strip())


if __name__ == "__main__":
    main()
