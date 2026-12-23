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
# Files of withdrawn clips are never unpacked and do not count as missing. The ids come
# from withdrawn.py: the tracked withdrawn_clips.csv and the lists that audit_local_copy
# wrote to <dataset>/.withdrawn. The zip is deleted all the same, and these files are
# gone with it: copy an archive elsewhere first if you still need them. Files of such
# clips that are already in a chunk directory stay there (audit_local_copy --apply
# removes them).
#
# Label archives (labels/obstacle.offline) stay zipped: the programs that use these
# labels open the zip.
#
# Usage (inside spark-iceberg container, as uid 1000:1007):
#   bash nvidia_ingestion/extract_zips.sh [SOURCE_DIR]
#
# Default source: /mnt/netai-e2e/nvidia-physicalai-av-subset
# Needs unzip and python3 (standard library only).

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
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

# The archives to unpack. Not the label archives, and nothing in hidden directories
# (.quarantine holds what was put aside).
archives() {
    find -H "$SRC" -mindepth 1 \( -name '.*' -o -name 'obstacle.offline*' \) -prune -o -name '*.zip' -print
}

LABEL_ZIPS=$(find -H "$SRC" -name 'obstacle.offline*.zip' | wc -l)
if [ "$LABEL_ZIPS" -gt 0 ]; then
    echo "Leaving $LABEL_ZIPS label archives (labels/obstacle.offline) zipped: the programs that use them open the zip"
fi

ZIPS=$(archives | sort)
if [ -z "$ZIPS" ]; then
    echo "No zip archives under $SRC: nothing to extract."
    exit 0
fi
TOTAL=$(echo "$ZIPS" | wc -l)
echo "Found $TOTAL zip archives to extract"

# The ids of the withdrawn clips, one per line. Without them nothing is touched: the
# files that an audit removed would come back.
WITHDRAWN_IDS="$(mktemp)"
trap 'rm -f "$WITHDRAWN_IDS"' EXIT
if ! python3 "$HERE/withdrawn.py" "$SRC" > "$WITHDRAWN_IDS" || [ ! -s "$WITHDRAWN_IDS" ]; then
    echo "ERROR: Cannot read the list of withdrawn clips (python3 $HERE/withdrawn.py). Nothing was extracted."
    exit 1
fi
echo "Files of the $(wc -l < "$WITHDRAWN_IDS") withdrawn clips are not unpacked; they are gone once their zip is deleted"
echo ""

# Check available space — each zip is stored uncompressed so we need ~same space again
USED_KB=$(du -skD "$SRC" 2>/dev/null | awk '{print $1}')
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

# "<bytes> <path>" for every file in an archive, from its listing. Entry lines start with
# a length, a date and a time; directory entries (names ending in "/") are not printed.
archive_files() {
    unzip -l "$1" 2>>"$LOG" | awk '
        $1 ~ /^[0-9]+$/ && $2 ~ /^[0-9][0-9][0-9]?[0-9]?-[0-9][0-9]-[0-9][0-9][0-9]?[0-9]?$/ && $0 !~ /\/$/ {
            match($0, /[0-9][0-9]:[0-9][0-9]/)
            print $1, substr($0, RSTART + RLENGTH + 3)
        }'
}

# Read such lines and print "<files> <bytes> <files left out>". Left out, and not in the
# first two numbers, are the files of withdrawn clips: their base name starts with
# "<clip id>.". The lines after that are the arguments that make unzip skip them.
# Prints nothing at all when the ids cannot be read.
tally() {
    awk '
        BEGIN { while ((getline id < ENVIRON["WITHDRAWN_IDS"]) > 0) { ids[id]; known = 1 } }
        {
            path = id = substr($0, length($1) + 2)
            sub(/.*\//, "", id)
            folder = (id == path) ? "" : "*/"
            while (sub(/\.[^.]*$/, "", id)) {       # cut at every dot, from the last to the first
                if (id in ids) {
                    left_out++
                    gsub(/[][*?\\]/, "\\\\&", id)   # unzip takes its argument for a pattern
                    skip[folder id ".*"]
                    next
                }
            }
            files++
            bytes += $1
        }
        END {
            if (!known) exit 1
            printf "%d %.0f %d\n", files, bytes, left_out
            if (left_out) print "-x"
            for (pattern in skip) print pattern
        }'
}

# "<files> <bytes>" on disk under a directory, without the files of withdrawn clips.
tree_totals() {
    find -H "$1" -type f -printf '%s %P\n' 2>/dev/null | tally | awk 'NR == 1 { print $1, $2 }'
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
    local dir base out_dir tmp_dir files bytes left_out skip want have note=""
    dir="$(dirname "$zip")"
    base="$(basename "$zip" .zip)"
    out_dir="${dir}/${base}"
    tmp_dir="${dir}/.${base}.extracting"

    { read -r files bytes left_out; mapfile -t skip; } < <(archive_files "$zip" | tally)
    if [ -z "$files" ]; then
        echo "[FAIL] $zip — cannot read the list of withdrawn clips; zip kept"
        return 1
    fi
    want="$files $bytes"
    if [ "$files" -eq 0 ] && [ "$left_out" -eq 0 ]; then
        echo "[FAIL] $zip — cannot list the archive (see $LOG); zip kept"
        return 1
    fi
    if [ "$left_out" -gt 0 ]; then
        note=" ($left_out files of withdrawn clips left out)"
    fi
    if [ "$files" -eq 0 ]; then     # nothing but files of withdrawn clips
        if [ "$(tree_totals "$out_dir")" != "$want" ]; then
            echo "[FAIL-VERIFY] $base — the directory holds files that are not in the archive$note; zip kept"
            return 1
        fi
        echo "[DONE] $base — nothing to unpack$note, zip removed"
        rm -f "$zip"
        return 0
    fi

    if [ -d "$out_dir" ] && [ -n "$(ls -A "$out_dir" 2>/dev/null)" ]; then
        # The zip is still here, so nothing has confirmed this directory yet:
        # an interrupted run leaves exactly this.
        if [ "$(tree_totals "$out_dir")" = "$want" ]; then
            echo "[DONE] $base — already complete ($files files), zip removed$note"
            rm -f "$zip"
            return 0
        fi
        echo "[RESUME] $base — directory is incomplete, extracting the rest"
        owner_access "$out_dir"
        if ! unzip -q -o "$zip" -d "$out_dir" "${skip[@]}" 2>>"$LOG"; then
            echo "[FAIL] $zip — see $LOG; zip kept"
            return 1
        fi
        owner_access "$out_dir"
        have="$(tree_totals "$out_dir")"
        if [ "$have" != "$want" ]; then
            echo "[FAIL-VERIFY] $base — archive has $want (files bytes), directory has $have; zip kept"
            return 1
        fi
        echo "[DONE] $base → $files files (completed)$note"
        rm -f "$zip"
        return 0
    fi

    discard "$tmp_dir"              # what a killed run left behind
    mkdir -p "$tmp_dir"
    if ! unzip -q -o "$zip" -d "$tmp_dir" "${skip[@]}" 2>>"$LOG"; then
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
    echo "[DONE] $base → $files files$note"
    # Remove zip after verified extraction to free space
    rm -f "$zip"
}
export -f extract_one archive_files tally tree_totals owner_access discard
export LOG WITHDRAWN_IDS

T0=$(date +%s)
FAILED=0
echo "$ZIPS" | xargs -P "$PARALLEL" -I{} bash -c 'extract_one "$@"' _ {} || FAILED=1

T1=$(date +%s)
ELAPSED=$(( T1 - T0 ))
echo ""
echo "======================================================================"
echo "Extraction complete in ${ELAPSED}s ($(( ELAPSED / 60 )) min)"
echo "Remaining zips: $(archives | wc -l)"
echo "Label archives left zipped on purpose: $LABEL_ZIPS"
echo "Extracted parquets: $(find -H "$SRC" -name "*.parquet" -not -path '*.extracting/*' | wc -l)"
echo "======================================================================"
if [ "$FAILED" -ne 0 ]; then
    echo "Some archives were NOT extracted (see the [FAIL...] lines above); their zips were kept."
    exit 1
fi
