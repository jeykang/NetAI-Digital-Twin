#!/usr/bin/env bash
# Launch the BEVFusion cascade perception run over the metadata-preselected
# cohort, sharded one container per GPU. Resumable: re-running this script
# continues from the existing shard parquets.
#
#   ./run_cascade.sh [cohort.csv]      # cohort.csv: a file in bevfusion/cohort/
#   N=20 THR=0.05 ./run_cascade.sh     # frames per clip, score threshold (defaults)
#   ./run_cascade.sh --no-resume       # score every clip again
#
# Clips whose stored score was made with another camera/lidar pairing, N or THR are
# scored again, the others are skipped. Shards from before the runner paired the
# streams by timestamp are therefore scored again completely, once (~39 s per clip
# and GPU). --no-resume is for changes the runner cannot see in the file, such as
# another checkpoint; if such a run is interrupted, start it with --no-resume again.
# Either way a stored row stays until the new one exists, and `docker logs
# bevfusion_cascade_0` (and _1) says at the end how many older ones are left.
#
# Output: <NFS>/.perception_bevfusion/bevfusion_shard_NN_of_02.parquet
# (kept separate from the retired YOLO scorer's .perception/ — see §12).
# Gold reads <NFS>/.perception: when both containers are done, copy the shards there
# (the command is printed at the end) and run Gold scoring again. Until then Gold keeps
# the scores of the earlier run, without a message.
#
# Clips withdrawn upstream (nvidia_ingestion/withdrawn_clips.csv) and clips that
# nvidia_ingestion.audit_local_copy listed under <NFS>/.withdrawn are not read.
# The image has to contain the current runner.py: rebuild it after pulling.
set -u
cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1          # -> Lakehouse/Iceberg
ROOT="$PWD"
COHORT="$ROOT/bevfusion/cohort/cascade_cohort.csv"
RESUME=--resume
for arg in "$@"; do
  case "$arg" in
    --resume|--no-resume) RESUME="$arg" ;;
    -*) echo "unknown option $arg; usage: $0 [--no-resume] [cohort.csv]" >&2; exit 2 ;;
    ?*) COHORT="$arg" ;;
  esac
done
N="${N:-20}"
THR="${THR:-0.05}"
OUTDIR=/mnt/netai-e2e/nvidia-physicalai-av-subset/.perception_bevfusion
CFG=/workspace/mmdetection3d/projects/BEVFusion/configs/bevfusion_lidar-cam_voxel0075_second_secfpn_8xb4-cyclic-20e_nus-3d.py
CKPT=/workspace/checkpoints/bevfusion_lidar-cam_spconv2.pth

run_shard () {  # $1=device  $2=shard_id
  docker run -d --name "bevfusion_cascade_$2" --runtime=nvidia --gpus "device=$1" \
    -v "$ROOT/netai-e2e:/mnt/netai-e2e" \
    -v "$ROOT/bevfusion/checkpoints:/workspace/checkpoints:ro" \
    -v "$ROOT/bevfusion/cohort:/work/cohort:ro" \
    -v "$ROOT/nvidia_ingestion/withdrawn_clips.csv:/work/withdrawn_clips.csv:ro" \
    --entrypoint bash netai/bevfusion-runner:latest -c "
      setpriv --reuid=1000 --regid=1007 --clear-groups env HOME=/tmp \
        python /workspace/runner.py \
          --clip-list /work/cohort/$(basename "$COHORT") \
          --config $CFG --checkpoint $CKPT \
          --frames-per-clip $N --score-thr $THR \
          --shard-id $2 --n-shards 2 $RESUME \
          --exclude-list /work/withdrawn_clips.csv \
          --output-dir $OUTDIR \
          --nfs-root /mnt/netai-e2e/nvidia-physicalai-av-subset 2>&1
    "
}

# remove any prior cascade containers (resume picks up their parquet output)
docker rm -f bevfusion_cascade_0 bevfusion_cascade_1 >/dev/null 2>&1 || true
run_shard 0 0
run_shard 1 1
echo "launched cascade shards:"; docker ps --filter name=bevfusion_cascade --format '{{.Names}} {{.Status}}'
NFS="$ROOT/netai-e2e/nvidia-physicalai-av-subset"
echo "Gold does not see the new scores yet. When both containers are done, copy them to where it reads them,"
echo "and run Gold scoring again:"
printf '  mkdir -p %q && cp %q/bevfusion_shard_*_of_02.parquet %q\n' \
  "$NFS/.perception" "$NFS/.perception_bevfusion" "$NFS/.perception/"
