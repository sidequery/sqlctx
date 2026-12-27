#!/usr/bin/env bash
# Reuse identical assets after an interrupted upload. Check all collisions
# before uploading anything, and never overwrite an existing asset.
set -euo pipefail
tag=$1
shift
assets=$(gh api "repos/$GH_REPO/releases/tags/$tag" --jq '.assets')
missing=()
for file in "$@"; do
    [[ -f "$file" ]] || { echo "Missing release asset: $file" >&2; exit 1; }
    digest=$(jq -er --arg name "${file##*/}" '
        map(select(.name == $name)) |
        if length == 0 then "missing" else .[0].digest end
    ' <<<"$assets")
    if [[ "$digest" == missing ]]; then
        missing+=("$file")
    elif [[ "$digest" != "sha256:$(shasum -a 256 "$file" | cut -d " " -f 1)" ]]; then
        echo "Release asset differs: $file" >&2
        exit 1
    fi
done
if (( ${#missing[@]} )); then
    gh release upload "$tag" "${missing[@]}"
fi
