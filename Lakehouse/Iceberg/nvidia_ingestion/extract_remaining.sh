#!/usr/bin/env bash
# Extract remaining (broken) zip archives by extracting to local /tmp first,
# then moving to NFS. This avoids NFS concurrent read+write contention
# that causes spurious "disk full" errors.
#
# Deletes zip after successful extraction + move.
#
# "Remaining" means every zip whose chunk directory does not hold exactly the
# archive's files: no directory, an empty one, or one that an interrupted run left
# half-filled. A zip is deleted only once the directory matches the archive in
# file count and bytes.
#
# Files of withdrawn clips are never unpacked and do not count as missing. The ids come
# from withdrawn.py: the tracked withdrawn_clips.csv and the lists that audit_local_copy
# wrote to <dataset>/.withdrawn.
#   - Clips on the tracked list: the zip is deleted all the same, and their files are gone
#     with it. Copy an archive elsewhere first if you still need them.
#   - Clips that only the audit's list names: the zip is kept. That list is as good as the
#     clip_index.parquet it was made from; with an index older than the archives, it names
#     good clips. With the right index, run the audit again and then extract_zips.sh with
#     EXTRACT_TRUST_AUDIT=1: it deletes the zips with files of clips that are still listed.
# Files of withdrawn clips that are already in a chunk directory stay there
# (audit_local_copy --apply removes them).
#
# Label archives (labels/obstacle.offline) stay zipped: the programs that use these
# labels open the zip.
#
# Usage: extract_remaining.sh [SOURCE_DIR]      (needs unzip and python3)

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="${1:-/home/netai/jeykang/NetAI-Digital-Twin/Lakehouse/Iceberg/netai-e2e/nvidia-physicalai-av-subset}"
PARALLEL="${EXTRACT_PARALLEL:-2}"
LOCAL_TMP="${EXTRACT_STAGING:-/tmp/extract_staging}"

echo "======================================================================"
echo "ZIP EXTRACTION (local staging) — remaining broken chunks"
echo "  Source: $SRC"
echo "  Parallel workers: $PARALLEL"
echo "  Local staging: $LOCAL_TMP"
echo "======================================================================"

if [ ! -d "$SRC" ]; then
    echo "ERROR: Source directory not found: $SRC"
    exit 1
fi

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

mkdir -p "$LOCAL_TMP"

# The archives to unpack. Not the label archives, and nothing in hidden directories
# (.quarantine holds what was put aside).
archives() {
    find -H "$SRC" -mindepth 1 \( -name '.*' -o -name 'obstacle.offline*' \) -prune -o -name '*.zip' -print
}

LABEL_ZIPS=$(find -H "$SRC" -name 'obstacle.offline*.zip' 2>/dev/null | wc -l) || true
if [ "$LABEL_ZIPS" -gt 0 ]; then
    echo "Leaving $LABEL_ZIPS label archives (labels/obstacle.offline) zipped: the programs that use them open the zip"
fi

# "<bytes> <path>" for every file in an archive, from its listing. Entry lines start with
# a length, a date and a time; directory entries (names ending in "/") are not printed.
archive_files() {
    unzip -l "$1" 2>/dev/null | awk '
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

# Remove a directory tree, whatever permissions an archive left in it. An archive
# can store a directory without its owner's search or write bit (Python's zipfile
# does, for an entry written from a bare ZipInfo); unzip applies those bits once the
# files are out, and the user who extracted them can then neither count nor remove
# them.
owner_access() {
    if [ -e "$1" ]; then
        chmod -R u+rwX "$1" 2>/dev/null || true
    fi
}
discard() {
    owner_access "$1"
    rm -rf "$1" 2>/dev/null
}

# Does the chunk directory hold exactly what its archive lists?
is_complete() {    # zip  out_dir
    local files bytes left_out _
    read -r files bytes left_out _ < <(archive_files "$1" | tally)
    [ -n "$files" ] && [ "$files $left_out" != "0 0" ] \
        && [ -d "$2" ] && [ "$(tree_totals "$2")" = "$files $bytes" ]
}

# Move a staged directory into place. One that is there already is filled up, not
# replaced: files of withdrawn clips can be in it, and they stay.
move_in() {    # staged  out_dir
    if [ -d "$2" ]; then
        cp -Rf --preserve=timestamps "$1/." "$2/" && discard "$1"
    else
        mv -T "$1" "$2"
    fi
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
    local dir base out_dir local_out files bytes left_out in_doubt skip want foreign note=""
    dir="$(dirname "$zip")"
    base="$(basename "$zip" .zip)"
    out_dir="${dir}/${base}"

    # Skip only what is verifiably complete (the zip is still here, so nothing has
    # confirmed the directory yet; a half-filled one is extracted again)
    if is_complete "$zip" "$out_dir"; then
        echo "[SKIP] $base (complete)"
        return 0
    fi

    { read -r files bytes left_out in_doubt; mapfile -t skip; } < <(archive_files "$zip" | tally)
    if [ -z "$files" ]; then
        echo "[FAIL] $base (cannot read the list of withdrawn clips; zip kept)"
        return 1
    fi
    want="$files $bytes"
    if [ "$left_out" -gt 0 ]; then
        note=" ($left_out files of withdrawn clips left out)"
    fi
    if [ "$files" -eq 0 ] && [ "$left_out" -gt 0 ]; then     # nothing but files of withdrawn clips
        if [ "$(tree_totals "$out_dir")" != "$want" ]; then
            echo "[FAIL-FOREIGN] $base (holds files that are not in the archive; left as it is, zip kept)"
            return 1
        fi
        echo "[DONE] $base → nothing to unpack$note"
        remove_zip "$zip" "$in_doubt"
        return 0
    fi

    # Extract to local disk first
    local_out="$LOCAL_TMP/$base"
    discard "$local_out" || true
    mkdir -p "$local_out"

    if unzip -q -o "$zip" -d "$local_out" "${skip[@]}" 2>/dev/null; then
        owner_access "$local_out"
        if [ "$(tree_totals "$local_out")" != "$want" ]; then
            echo "[FAIL-VERIFY] $base (archive has $want (files bytes), staged $(tree_totals "$local_out"); zip kept)"
            discard "$local_out" || true
            return 1
        fi

        # A directory with files that are neither in the archive nor of a withdrawn clip
        # (tally then counts 0 files) can never match the archive: leave it alone.
        if [ -d "$out_dir" ]; then
            owner_access "$out_dir"     # an earlier run can have left it unsearchable
            foreign="$(cd "$out_dir" && find . -type f | while IFS= read -r f; do
                [ -e "$local_out/$f" ] || [[ "$(tally <<< "0 $f")" == "0 "* ]] || { echo "$f"; break; }; done)"
            if [ -n "$foreign" ]; then
                echo "[FAIL-FOREIGN] $base (holds files that are not in the archive, e.g. $foreign; left as it is, zip kept)"
                discard "$local_out" || true
                return 1
            fi
        fi

        # Move to NFS. If that fails (e.g. quota exceeded), keep staging
        # and the zip so the extraction can be retried.
        if ! move_in "$local_out" "$out_dir" 2>&1; then
            echo "[FAIL-MOVE] $base (staging kept at $local_out, zip kept)"
            return 1
        fi

        # Verify the destination against the archive before deleting the zip
        if [ "$(tree_totals "$out_dir")" != "$want" ]; then
            echo "[FAIL-VERIFY] $base (archive has $want (files bytes), moved $(tree_totals "$out_dir"); zip kept)"
            return 1
        fi

        echo "[DONE] $base → $files files$note"
        remove_zip "$zip" "$in_doubt"
    else
        echo "[FAIL] $base"
        discard "$local_out" || true
        return 1
    fi
}
export -f extract_one archive_files tally tree_totals is_complete owner_access discard move_in remove_zip
export LOCAL_TMP WITHDRAWN_IDS KEPT_ZIPS

# Find the zips whose chunk directory is missing, empty or incomplete
FAILED=0
if ! ALL_ZIPS="$(archives | sort)"; then
    echo "[FAIL] Some directories under $SRC could not be searched for zips (see above)"
    FAILED=1
fi
# Never two runs in one directory, by this script or by extract_zips.sh: the second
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
done < <(grep . <<< "$ALL_ZIPS" | sed 's#/[^/]*$##' | LC_ALL=C sort -u)

ZIPS=""
while IFS= read -r zip; do
    if [ ! -e "$zip" ]; then        # another run has finished it since the list was made
        continue
    fi
    base="$(basename "$zip" .zip)"
    dir="$(dirname "$zip")"
    if ! is_complete "$zip" "${dir}/${base}"; then
        ZIPS="$ZIPS
$zip"
    fi
done < <(grep . <<< "$ALL_ZIPS")

TOTAL=$(echo "$ZIPS" | grep -c . || true)
echo "Found $TOTAL zips needing extraction"
echo ""

if [ "$TOTAL" -eq 0 ]; then
    if [ "$FAILED" -eq 0 ]; then
        echo "All zips already extracted!"
    fi
    exit "$FAILED"
fi

T0=$(date +%s)
echo "$ZIPS" | grep . | xargs -P "$PARALLEL" -I{} bash -c 'extract_one "$@"' _ {} || FAILED=1

T1=$(date +%s)
ELAPSED=$(( T1 - T0 ))
echo ""
echo "======================================================================"
echo "Extraction complete in ${ELAPSED}s ($(( ELAPSED / 60 )) min)"
echo "Remaining zips: $(archives | wc -l)"
echo "Label archives left zipped on purpose: $LABEL_ZIPS"
echo "======================================================================"

# Keep LOCAL_TMP so that any [FAIL-MOVE]/[FAIL-VERIFY] staging dirs remain
# recoverable. Remove only if empty.
rmdir "$LOCAL_TMP" 2>/dev/null || echo "Staging retained: $(ls "$LOCAL_TMP" 2>/dev/null | wc -l) dirs in $LOCAL_TMP"
if [ -s "$KEPT_ZIPS" ]; then
    echo "$(wc -l < "$KEPT_ZIPS") zips were kept ([KEPT] above) although their other files are unpacked: they hold files of"
    echo "clips that are only on the list of audit_local_copy. That list names good clips when clip_index.parquet"
    echo "is older than the archives. Make sure that this file belongs to the release that you downloaded, and run"
    echo "the audit again. After that, extract_zips.sh unpacks the clips that are no longer listed. Started with"
    echo "EXTRACT_TRUST_AUDIT=1, it also deletes the zips with files of clips that still are."
fi
if [ "$FAILED" -ne 0 ]; then
    echo "Some archives were NOT extracted (see the [FAIL...] lines above); their zips were kept."
    exit 1
fi
