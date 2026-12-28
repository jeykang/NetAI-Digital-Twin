#!/usr/bin/env python3
"""What it takes to repeat a run: the code, the weights and the machine, read when the run starts.

Every result names these three. A commit alone is not enough: a run can start from files that
were never committed, or on a machine that got a copy without its git history. So the code that
decides a score is also hashed as it is on disk (`code()`), and the weights by what is in them
(`weights()`), not by what the file is called.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import time
from typing import Iterable, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
# The modules that decide what a policy is given and what its answer is worth. A change in any of
# them can change a score, so scores from before and after it belong to different runs. A policy
# with a module of its own (policy_*.py) is hashed with that policy (registry.py).
SCORING_CODE = ("adapters.py", "alpasim_drive.py", "alpasim_scene.py", "cameras.py", "closed_loop.py", "evaluator.py",
                "frames.py", "metrics.py", "policies.py", "policy_client.py", "policy_server.py",
                "protocol.py", "scenario.py", "stand_in.py", "synthetic.py")


def file_hash(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def text_hash(value) -> str:
    """Hash of a JSON value that does not depend on how it was written down."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(text.encode()).hexdigest()


def tree_hash(paths: Iterable[str]) -> str:
    """One hash for files and folders. It covers names and contents, not where they lie."""
    entries = []
    for path in paths:
        if os.path.isfile(path):
            entries.append((os.path.basename(path), _content(path)))
            continue
        if not os.path.isdir(path):
            raise FileNotFoundError(path)
        for folder, _, names in os.walk(path):
            entries += [(os.path.relpath(os.path.join(folder, n), path), _content(os.path.join(folder, n)))
                        for n in names]
    return text_hash(sorted(entries))


def _content(path: str) -> str:
    """Hash of a file. Hugging Face's cache names large files by theirs: those need no reading."""
    stored = os.path.basename(os.path.realpath(path))
    return stored if re.fullmatch(r"[0-9a-f]{64}", stored) else file_hash(path)


def weights(policy) -> dict:
    """{"files": [...], "sha256": ...} of what a policy object loaded, {} for one without weights.

    A policy says it with `checkpoint_files` (files or folders), or with `default_model`, the name
    of a model in the local Hugging Face cache."""
    files = [str(f) for f in getattr(policy, "checkpoint_files", None) or ()]
    model = getattr(policy, "default_model", None)
    if not files and model:
        try:
            from huggingface_hub import snapshot_download
            files = [snapshot_download(model, local_files_only=True)]
        except Exception as error:
            return {"files": [model], "sha256": None, "problem": f"{type(error).__name__}: {error}"[:300]}
    return {"files": files, "sha256": tree_hash(files)} if files else {}


def _git(*arguments) -> Optional[str]:
    try:
        return subprocess.run(["git", "-C", HERE, *arguments], capture_output=True, text=True,
                              check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def commit() -> Optional[str]:
    """The commit the evaluation code is from, with "-dirty" when files here differ from it.
    None where there is no git history, in a container for example."""
    sha = _git("rev-parse", "HEAD")
    if sha is None:
        return None
    return sha + ("-dirty" if _git("status", "--porcelain", "--untracked-files=no", "--", HERE) else "")


def code() -> dict:
    present = [name for name in SCORING_CODE if os.path.exists(os.path.join(HERE, name))]
    return {"code_sha": commit(),
            "code_sha256": tree_hash(os.path.join(HERE, name) for name in present)}


def machine() -> dict:
    """The machine a run was made on. `machine` is the short form for a result row: the same
    weights can give slightly different plans on another processor or GPU."""
    cpu = None
    try:
        with open("/proc/cpuinfo") as fh:
            cpu = next((line.split(":", 1)[1].strip() for line in fh if line.startswith("model name")), None)
    except OSError:
        pass
    gpus = []
    try:
        listed = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                                capture_output=True, text=True, check=True, timeout=20)
        gpus = [line.strip() for line in listed.stdout.splitlines() if line.strip()]
    except (OSError, subprocess.SubprocessError):
        pass
    return {"machine": " + ".join([platform.machine(), *sorted(set(gpus))]), "host": platform.node(),
            "arch": platform.machine(), "cpu": cpu, "gpus": gpus, "cpu_count": os.cpu_count(),
            "system": platform.platform(), "python": platform.python_version()}


def memory() -> dict:
    """The most memory that this process has taken so far, in GB. What PyTorch has reserved on the GPUs counts as
    theirs; on a machine where processor and GPU share it, both are parts of the same."""
    import resource

    most, torch = {"ram_gb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6, 2)}, sys.modules.get("torch")
    try:
        if torch and torch.cuda.is_available():
            most["gpu_gb"] = round(sum(torch.cuda.max_memory_reserved(i) for i in range(torch.cuda.device_count())) / 1e9, 2)
    except Exception as error:              # says nothing about the policy
        most["problem"] = f"{type(error).__name__}: {error}"[:200]
    return most


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
