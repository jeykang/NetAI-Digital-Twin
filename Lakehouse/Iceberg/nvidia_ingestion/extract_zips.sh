#!/usr/bin/env bash
# Extract all zip archives in the Nvidia PhysicalAI dataset in-place.
# Since the zips are STORED (uncompressed), this is just a copy of bytes
# with no decompression overhead.  After extraction, parquet files are
# directly accessible on NFS without ratarmount FUSE mounts.
#
# A chunk directory is trusted only once it holds every file of its archive:
#   - an archive is extracted into a hidden directory next to it
#     (.<chunk>.extracting, which registration and Spark do not list) and moved
#     to <chunk>/ only after its file count and byte total match the archive;
#   - a <chunk>/ directory that already exists while its zip is still there (an
#     earlier run was interrupted) is checked the same way, and completed from
#     the zip if anything is missing;
#   - the zip is deleted only after that check has passed.
# Interrupting the script is therefore safe: run it again and it continues.
#
# Usage (inside spark-iceberg container, as uid 1000:1007):
#   bash nvidia_ingestion/extract_zips.sh [SOURCE_DIR]
#
# Default source: /mnt/netai-e2e/nvidia-physicalai-av-subset

set -euo pipefail

SRC="${1:-/mnt/netai-e2e/nvidia-physicalai-av-subset}"
LOG="${EXTRACT_LOG:-/tmp/extract_zips_$(date +%Y%m%d_%H%M%S).log}"
PARALLEL="${EXTRACT_PARALLEL:-4}"   # parallel unzip processes

echo "======================================================================"
echo "ZIP EXTRACTION — Nvidia PhysicalAI AV dataset"
echo "  Source: $SRC"
echo "  Parallel workers: $PARALLEL"
echo "  Log: $LOG"
echo "======================================================================"
echo ""

# Verify source exists
if [ ! -d "$SRC" ]; then
    echo "ERROR: Source directory not found: $SRC"
    exit 1
fi

# Find all zip files
ZIPS=$(find "$SRC" -name "*.zip" | sort)
if [ -z "$ZIPS" ]; then
    echo "No zip archives under $SRC: nothing to extract."
    exit 0
fi
TOTAL=$(echo "$ZIPS" | wc -l)
echo "Found $TOTAL zip archives to extract"
echo ""

# Check available space — each zip is stored uncompressed so we need ~same space again
USED_KB=$(du -sk "$SRC" 2>/dev/null | awk '{print $1}')
AVAIL_KB=$(df -k "$SRC" 2>/dev/null | awk 'NR==2{print $4}')
echo "Dataset size: $(( USED_KB / 1048576 )) GB"
echo "Available:    $(( AVAIL_KB / 1048576 )) GB"
echo ""
if [ "$AVAIL_KB" -lt "$USED_KB" ]; then
    echo "WARNING: Available space (${AVAIL_KB} KB) may be less than needed (${USED_KB} KB)"
    echo "         Since zips are STORED, extraction is approximately 1:1 in size."
    echo "         Press Ctrl+C within 10s to abort, or wait to proceed..."
    sleep 10
fi

# "<files> <bytes>" of the archive's members, from its listing. Entry lines start
# with a length and a date; directory entries (names ending in "/") are not counted.
archive_totals() {
    unzip -l "$1" 2>>"$LOG" | awk '
        $1 ~ /^[0-9]+$/ && $2 ~ /^[0-9][0-9][0-9]?[0-9]?-[0-9][0-9]-[0-9][0-9][0-9]?[0-9]?$/ && $0 !~ /\/$/ { n++; s += $1 }
        END { printf "%d %.0f\n", n, s }'
}

# "<files> <bytes>" of what is on disk under a directory.
tree_totals() {
    find "$1" -type f -printf '%s\n' 2>/dev/null | awk '{ n++; s += $1 } END { printf "%d %.0f\n", n, s }'
}

# Give the owner access to everything under a directory. An archive can store a
# directory without its owner's search or write bit (Python's zipfile does, for an
# entry written from a bare ZipInfo). unzip applies those bits once the files are
# out, and the user who extracted them can then neither count nor remove them.
owner_access() {
    if [ -e "$1" ]; then
        chmod -R u+rwX "$1" 2>>"$LOG" || true
    fi
}

# Remove a temporary directory, whatever permissions an archive left in it.
discard() {
    owner_access "$1"
    rm -rf "$1"
}

extract_one() {
    local zip="$1"
    local dir base out_dir tmp_dir want have
    dir="$(dirname "$zip")"
    base="$(basename "$zip" .zip)"
    out_dir="${dir}/${base}"
    tmp_dir="${dir}/.${base}.extracting"

    want="$(archive_totals "$zip")"
    if [ "${want%% *}" -eq 0 ]; then
        echo "[FAIL] $zip — cannot list the archive (see $LOG); zip kept"
        return 1
    fi

    if [ -d "$out_dir" ] && [ -n "$(ls -A "$out_dir" 2>/dev/null)" ]; then
        # The zip is still here, so nothing has confirmed this directory yet:
        # an interrupted run leaves exactly this.
        if [ "$(tree_totals "$out_dir")" = "$want" ]; then
            echo "[DONE] $base — already complete (${want%% *} files), zip removed"
            rm -f "$zip"
            return 0
        fi
        echo "[RESUME] $base — directory is incomplete, extracting the rest"
        owner_access "$out_dir"
        if ! unzip -q -o "$zip" -d "$out_dir" 2>>"$LOG"; then
            echo "[FAIL] $zip — see $LOG; zip kept"
            return 1
        fi
        owner_access "$out_dir"
        have="$(tree_totals "$out_dir")"
        if [ "$have" != "$want" ]; then
            echo "[FAIL-VERIFY] $base — archive has $want (files bytes), directory has $have; zip kept"
            return 1
        fi
        echo "[DONE] $base → ${want%% *} files (completed)"
        rm -f "$zip"
        return 0
    fi

    discard "$tmp_dir"              # what a killed run left behind
    mkdir -p "$tmp_dir"
    if ! unzip -q -o "$zip" -d "$tmp_dir" 2>>"$LOG"; then
        echo "[FAIL] $zip — see $LOG; zip kept"
        discard "$tmp_dir"
        return 1
    fi
    owner_access "$tmp_dir"
    have="$(tree_totals "$tmp_dir")"
    if [ "$have" != "$want" ]; then
        echo "[FAIL-VERIFY] $base — archive has $want (files bytes), extracted $have; zip kept"
        discard "$tmp_dir"
        return 1
    fi
    if [ -d "$out_dir" ]; then
        rmdir "$out_dir"            # only ever an empty directory here
    fi
    if ! mv "$tmp_dir" "$out_dir"; then
        echo "[FAIL-MOVE] $base — extracted copy kept at $tmp_dir, zip kept"
        return 1
    fi
    echo "[DONE] $base → ${want%% *} files"
    # Remove zip after verified extraction to free space
    rm -f "$zip"
}
export -f extract_one archive_totals tree_totals owner_access discard
export LOG

T0=$(date +%s)
FAILED=0
echo "$ZIPS" | xargs -P "$PARALLEL" -I{} bash -c 'extract_one "$@"' _ {} || FAILED=1

T1=$(date +%s)
ELAPSED=$(( T1 - T0 ))
echo ""
echo "======================================================================"
echo "Extraction complete in ${ELAPSED}s ($(( ELAPSED / 60 )) min)"
echo "Remaining zips: $(find "$SRC" -name "*.zip" | wc -l)"
echo "Extracted parquets: $(find "$SRC" -name "*.parquet" -not -path '*.extracting/*' | wc -l)"
echo "======================================================================"
if [ "$FAILED" -ne 0 ]; then
    echo "Some archives were NOT extracted (see the [FAIL...] lines above); their zips were kept."
    exit 1
fi
