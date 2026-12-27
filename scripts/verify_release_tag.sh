#!/usr/bin/env bash
# Verify the source before publishing to any registry. A GitHub release also
# requires the version tag to exist, including when dispatched from main.
set -euo pipefail
cd "$(dirname "$0")/.."
case "$1" in
    runtime) manifest=sqlctx-rs/Cargo.toml; prefix=rust-runtime-v ;;
    wheels) manifest=sqlctx-rs/pyproject.toml; prefix=sqlctx-rs-v ;;
    *) exit 1 ;;
esac
version=$(sed -n 's/^version = "\(.*\)"/\1/p' "$manifest" | head -n 1)
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "Invalid version in $manifest" >&2; exit 1; }
tag="$prefix$version"

verify_ref() {
    git fetch --no-tags --depth=1 origin "$1"
    if [[ $(git rev-parse 'FETCH_HEAD^{commit}') != "$GITHUB_SHA" ]]; then
        echo "$1 does not point to built commit $GITHUB_SHA" >&2
        exit 1
    fi
}

case "$GITHUB_REF" in
    refs/heads/main)
        verify_ref refs/heads/main
        if [[ "${CREATE_GITHUB_RELEASE:-false}" == true ]]; then verify_ref "refs/tags/$tag"; fi
        ;;
    "refs/tags/$tag") verify_ref "$GITHUB_REF" ;;
    *) echo "Publish from main or the matching $tag tag" >&2; exit 1 ;;
esac
echo "tag=$tag" >> "$GITHUB_OUTPUT"
