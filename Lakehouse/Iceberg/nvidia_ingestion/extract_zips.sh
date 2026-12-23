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
# Interrupting the script is therefore safe: run it again and it continues. While it is
# still running, a second start for the same directories stops with an error.
#
# Files of withdrawn clips are never unpacked and do not count as missing. The ids come
# from withdrawn.py: the tracked withdrawn_clips.csv and the lists that audit_local_copy
# wrote to <dataset>/.withdrawn.
#   - Clips on the tracked list: the zip is deleted all the same, and their files are gone
#     with it. Copy an archive elsewhere first if you still need them.
#   - Clips that only the audit's list names: the zip is kept. That list is as good as the
#     clip_index.parquet it was made from; with an index older than the archives, it names
#     good clips. With the right index, run the audit again and then this script with
#     EXTRACT_TRUST_AUDIT=1: it deletes the zips with files of clips that are still listed.
# Files of withdrawn clips that are already in a chunk directory stay there
# (audit_local_copy --apply removes them).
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

# Never two runs in one directory, by this script or by extract_remaining.sh: the second
# would clear what the first has just unpacked. The lock is a file beside the archives, so
# two runs meet there whichever way they came. It lasts as long as any process of the run,
# however that ends.
while IFS= read -r dir; do
    lock="$dir/.extraction.lock"
    state=1
    if { (umask 0; : >> "$lock") && exec {fd}>> "$lock"; } 2>/dev/null; then      # for every user
        state=0
        flock -n -E 75 "$fd" || state=$?
    fi
    if [ "$state" -eq 75 ]; then
        echo "ERROR: Another extraction is running in $dir ($lock is locked). Nothing was extracted."
        exit 1
    elif [ "$state" -ne 0 ]; then
        echo "WARNING: Cannot lock $lock. Make sure that no other extraction runs in that directory."
    fi
done < <(echo "$ZIPS" | sed 's#/[^/]*$##' | LC_ALL=C sort -u)
# Without what another run has finished since the list was made
ZIPS=$(while IFS= read -r zip; do if [ -e "$zip" ]; then echo "$zip"; fi; done <<< "$ZIPS")
if [ -z "$ZIPS" ]; then
    echo "Another extraction has just finished: nothing left to extract."
    exit 0
fi
TOTAL=$(echo "$ZIPS" | wc -l)
echo "Found $TOTAL zip archives to extract"

# The ids of the withdrawn clips, one per line. Without them nothing is touched: the
# files that an audit removed would come back.
WITHDRAWN_IDS="$(mktemp)"
KEPT_ZIPS="$(mktemp)"
trap 'rm -f "$WITHDRAWN_IDS" "$KEPT_ZIPS"' EXIT
if ! python3 "$HERE/withdrawn.py" "$SRC" > "$WITHDRAWN_IDS" || [ ! -s "$WITHDRAWN_IDS" ]; then
    echo "ERROR: Cannot read the list of withdrawn clips (python3 $HERE/withdrawn.py). Nothing was extracted."
    exit 1
fi
echo "Files of the $(wc -l < "$WITHDRAWN_IDS") withdrawn clips are not unpacked"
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

# Read such lines and print "<files> <bytes> <files left out> <in doubt>". Left out, and not
# in the first two numbers, are the files of withdrawn clips: their base name starts with
# "<clip id>.". In doubt are those of them whose clip only the audit's list names. The lines
# after that are the arguments that make unzip skip them. Prints nothing at all when the ids
# cannot be read.
tally() {
    awk '
        BEGIN {
            while ((getline line < ENVIRON["WITHDRAWN_IDS"]) > 0) {
                split(line, field, "\t")        # clip id, and "local" when only an audit names it
                ids[field[1]] = field[2]
                known = 1
            }
        }
        {
            path = id = substr($0, length($1) + 2)
            sub(/.*\//, "", id)
            folder = (id == path) ? "" : "*/"
            while (sub(/\.[^.]*$/, "", id)) {       # cut at every dot, from the last to the first
                if (id in ids) {
                    left_out++
                    if (ids[id] != "") in_doubt++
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
            printf "%d %.0f %d %d\n", files, bytes, left_out, in_doubt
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

# Delete a zip whose files are all in place. If files were left out only because of the
# audit's list, the zip is the one place that still has them: it is kept.
remove_zip() {    # zip  files_in_doubt
    if [ "$2" -gt 0 ] && [ "${EXTRACT_TRUST_AUDIT:-}" != 1 ]; then
        echo "[KEPT] $1 — holds $2 files of clips that only the audit's list names"
        echo "$1" >> "$KEPT_ZIPS"
    else
        rm -f "$1"
    fi
}

extract_one() {
    local zip="$1"
    local dir base out_dir tmp_dir files bytes left_out in_doubt skip want have note=""
    dir="$(dirname "$zip")"
    base="$(basename "$zip" .zip)"
    out_dir="${dir}/${base}"
    tmp_dir="${dir}/.${base}.extracting"

    { read -r files bytes left_out in_doubt; mapfile -t skip; } < <(archive_files "$zip" | tally)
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
        echo "[DONE] $base — nothing to unpack$note"
        remove_zip "$zip" "$in_doubt"
        return 0
    fi

    if [ -d "$out_dir" ] && [ -n "$(ls -A "$out_dir" 2>/dev/null)" ]; then
        # The zip is still here, so nothing has confirmed this directory yet:
        # an interrupted run leaves exactly this.
        if [ "$(tree_totals "$out_dir")" = "$want" ]; then
            echo "[DONE] $base — already complete ($files files)$note"
            remove_zip "$zip" "$in_doubt"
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
        remove_zip "$zip" "$in_doubt"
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
    if ! mv -T "$tmp_dir" "$out_dir"; then      # replaces an empty directory, and no other
        echo "[FAIL-MOVE] $base — extracted copy kept at $tmp_dir, zip kept"
        return 1
    fi
    # Once more in its place: where nothing can be locked, another run may have cleared the
    # directory between the check and the move.
    have="$(tree_totals "$out_dir")"
    if [ "$have" != "$want" ]; then
        echo "[FAIL-VERIFY] $base — archive has $want (files bytes), directory has $have; zip kept"
        return 1
    fi
    echo "[DONE] $base → $files files$note"
    # Remove zip after verified extraction to free space
    remove_zip "$zip" "$in_doubt"
}
export -f extract_one archive_files tally tree_totals owner_access discard remove_zip
export LOG WITHDRAWN_IDS KEPT_ZIPS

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
if [ -s "$KEPT_ZIPS" ]; then
    echo "$(wc -l < "$KEPT_ZIPS") zips were kept ([KEPT] above) although their other files are unpacked: they hold files of"
    echo "clips that are only on the list of audit_local_copy. That list names good clips when clip_index.parquet"
    echo "is older than the archives. Make sure that this file belongs to the release that you downloaded, and run"
    echo "the audit again. After that, this script unpacks the clips that are no longer listed. Started with"
    echo "EXTRACT_TRUST_AUDIT=1, it also deletes the zips with files of clips that still are."
fi
if [ "$FAILED" -ne 0 ]; then
    echo "Some archives were NOT extracted (see the [FAIL...] lines above); their zips were kept."
    exit 1
fi
