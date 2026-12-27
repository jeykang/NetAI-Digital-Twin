#!/usr/bin/env bash
# Installs the parts of AlpaSim that closed_loop.py uses into a Python of their own: the runtime,
# the controller and the metrics. No GPU, no Docker and no account needed; on x86 and on ARM.
#
#   alpasim/install_runtime.sh ~/alpasim-runtime
#   export ALPASIM_PYTHON=~/alpasim-runtime/venv/bin/python
#
# Needs git, uv (https://docs.astral.sh/uv) and Rust (https://rustup.rs), which builds AlpaSim's
# geometry. setup_local.sh is for something else: whole runs with NVIDIA's renderer.
#
# PyTorch is only there because a library of AlpaSim's imports it. The build for CPUs comes from
# download.pytorch.org; with TORCH_BACKEND=none it comes from PyPI, which is several gigabytes on x86.
set -euo pipefail
[ $# -eq 1 ] || { grep '^#' "$0" | sed 's/^# \{0,1\}//' | tail -n +2; exit 2; }
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p "$1" && cd "$1"
export PATH="$PATH:$HOME/.cargo/bin:$HOME/.local/bin"
for tool in git uv cargo; do
  command -v "$tool" > /dev/null || { echo "$tool is missing" >&2; exit 1; }
done

# The version that closed_loop.py was written for, and the one of trajdata that it was tried with.
alpasim="$(sed -n 's/^ALPASIM_COMMIT = "\([0-9a-f]\{40\}\)".*/\1/p' "$here/../alpasim_scene.py")"
trajdata=64b4baec4c70361e8ab03d72325ffa62df02a22c
fetch() {                                       # one commit, without history and without large files
  [ -d "$2/.git" ] || { git init -q "$2" && git -C "$2" remote add origin "$1"; }
  [ "$(git -C "$2" rev-parse -q --verify HEAD || true)" = "$3" ] && return
  GIT_LFS_SKIP_SMUDGE=1 git -C "$2" fetch -q --depth 1 origin "$3"
  GIT_LFS_SKIP_SMUDGE=1 git -C "$2" checkout -q --detach FETCH_HEAD
}
fetch https://github.com/NVlabs/alpasim alpasim "$alpasim"
fetch https://github.com/NVlabs/trajdata trajdata "$trajdata"

[ -x venv/bin/python ] || uv venv -q --python 3.12 venv
export VIRTUAL_ENV="$PWD/venv"
uv pip install -q -r "$here/runtime-requirements.txt"
torch=torch==2.16.0
case "${TORCH_BACKEND:-cpu}" in
  none) uv pip install -q "$torch" ;;
  *) uv pip install -q --torch-backend "${TORCH_BACKEND:-cpu}" "$torch" ;;
esac
uv pip install -q --no-deps ./alpasim/src/utils_rs
uv pip install -q --no-deps ./trajdata ./alpasim/src/{grpc,plugins,utils,eval,runtime}
# From the clone: the package that it builds of itself leaves out the controllers.
uv pip install -q --no-deps -e ./alpasim/src/controller

venv/bin/python "$here/../alpasim_drive.py" --version
echo "export ALPASIM_PYTHON=$PWD/venv/bin/python"
