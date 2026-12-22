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

set -euo pipefail

SRC="${1:-/home/netai/jeykang/NetAI-Digital-Twin/Lakehouse/Iceberg/netai-e2e/nvidia-physicalai-av-subset}"
PARALLEL="${EXTRACT_PARALLEL:-2}"
LOCAL_TMP="${EXTRACT_STAGING:-/tmp/extract_staging}"

mkdir -p "$LOCAL_TMP"

echo "======================================================================"
echo "ZIP EXTRACTION (local staging) — remaining broken chunks"
echo "  Source: $SRC"
echo "  Parallel workers: $PARALLEL"
echo "  Local staging: $LOCAL_TMP"
echo "======================================================================"

# "<files> <bytes>" of the archive's members, from its listing (directory entries
# are not counted), and of what is on disk under a directory.
archive_totals() {
    unzip -l "$1" 2>/dev/null | awk '
        $1 ~ /^[0-9]+$/ && $2 ~ /^[0-9][0-9][0-9]?[0-9]?-[0-9][0-9]-[0-9][0-9][0-9]?[0-9]?$/ && $0 !~ /\/$/ { n++; s += $1 }
        END { printf "%d %.0f\n", n, s }'
}
tree_totals() {
    find "$1" -type f -printf '%s\n' 2>/dev/null | awk '{ n++; s += $1 } END { printf "%d %.0f\n", n, s }'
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
    [ -d "$2" ] && [ "$(tree_totals "$2")" = "$(archive_totals "$1")" ] \
        && [ "$(archive_totals "$1")" != "0 0" ]
}

extract_one() {
    local zip="$1"
    local dir base out_dir local_out want foreign
    dir="$(dirname "$zip")"
    base="$(basename "$zip" .zip)"
    out_dir="${dir}/${base}"

    # Skip only what is verifiably complete (the zip is still here, so nothing has
    # confirmed the directory yet; a half-filled one is extracted again)
    if is_complete "$zip" "$out_dir"; then
        echo "[SKIP] $base (complete)"
        return 0
    fi

    # Extract to local disk first
    local_out="$LOCAL_TMP/$base"
    discard "$local_out" || true
    mkdir -p "$local_out"

    if unzip -q -o "$zip" -d "$local_out" 2>/dev/null; then
        owner_access "$local_out"
        want="$(archive_totals "$zip")"
        if [ "$(tree_totals "$local_out")" != "$want" ]; then
            echo "[FAIL-VERIFY] $base (archive has $want (files bytes), staged $(tree_totals "$local_out"); zip kept)"
            discard "$local_out" || true
            return 1
        fi

        # The staged copy replaces the directory. Anything in it that is not in the
        # archive would be lost, so such a directory is left alone.
        if [ -d "$out_dir" ]; then
            owner_access "$out_dir"     # an earlier run can have left it unsearchable
            foreign="$(cd "$out_dir" && find . -type f | while IFS= read -r f; do
                [ -e "$local_out/$f" ] || { echo "$f"; break; }; done)"
            if [ -n "$foreign" ]; then
                echo "[FAIL-FOREIGN] $base (holds files that are not in the archive, e.g. $foreign; left as it is, zip kept)"
                discard "$local_out" || true
                return 1
            fi
        fi

        # Move to NFS. If mv fails (e.g. quota exceeded), keep staging
        # and the zip so the extraction can be retried.
        rm -rf "$out_dir" 2>/dev/null || true
        if [ -e "$out_dir" ]; then
            # mv would put the staged copy INSIDE a directory that is still there
            echo "[FAIL-MOVE] $base (cannot remove the incomplete $out_dir; staging kept at $local_out, zip kept)"
            return 1
        fi
        if ! mv "$local_out" "$out_dir" 2>&1; then
            echo "[FAIL-MOVE] $base (staging kept at $local_out, zip kept)"
            return 1
        fi

        # Verify the destination against the archive before deleting the zip
        if [ "$(tree_totals "$out_dir")" != "$want" ]; then
            echo "[FAIL-VERIFY] $base (archive has $want (files bytes), moved $(tree_totals "$out_dir"); zip kept)"
            return 1
        fi

        echo "[DONE] $base → ${want%% *} files"
        rm -f "$zip"
    else
        echo "[FAIL] $base"
        discard "$local_out" || true
        return 1
    fi
}
export -f extract_one archive_totals tree_totals is_complete owner_access discard
export LOCAL_TMP

# Find the zips whose chunk directory is missing, empty or incomplete
ZIPS=""
while IFS= read -r zip; do
    base="$(basename "$zip" .zip)"
    dir="$(dirname "$zip")"
    if ! is_complete "$zip" "${dir}/${base}"; then
        ZIPS="$ZIPS
$zip"
    fi
done < <(find "$SRC" -name "*.zip" | sort)

TOTAL=$(echo "$ZIPS" | grep -c . || true)
echo "Found $TOTAL zips needing extraction"
echo ""

if [ "$TOTAL" -eq 0 ]; then
    echo "All zips already extracted!"
    exit 0
fi

T0=$(date +%s)
FAILED=0
echo "$ZIPS" | grep . | xargs -P "$PARALLEL" -I{} bash -c 'extract_one "$@"' _ {} || FAILED=1

T1=$(date +%s)
ELAPSED=$(( T1 - T0 ))
echo ""
echo "======================================================================"
echo "Extraction complete in ${ELAPSED}s ($(( ELAPSED / 60 )) min)"
echo "Remaining zips: $(find "$SRC" -name '*.zip' | wc -l)"
echo "======================================================================"

# Keep LOCAL_TMP so that any [FAIL-MOVE]/[FAIL-VERIFY] staging dirs remain
# recoverable. Remove only if empty.
rmdir "$LOCAL_TMP" 2>/dev/null || echo "Staging retained: $(ls "$LOCAL_TMP" 2>/dev/null | wc -l) dirs in $LOCAL_TMP"
if [ "$FAILED" -ne 0 ]; then
    echo "Some archives were NOT extracted (see the [FAIL...] lines above); their zips were kept."
    exit 1
fi
