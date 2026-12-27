#!/usr/bin/env bash
# Run the bounded models and require each negative control to fail as specified.
set -euo pipefail
formal=$(cd "$(dirname "$0")/../formal" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
jar=${TLA2TOOLS_JAR:-"$scratch/tla2tools.jar"}
if [[ $jar != /* ]]; then jar="$PWD/$jar"; fi
if [[ -z ${TLA2TOOLS_JAR:-} ]]; then
    # Upstream replaces the v1.8.0 asset on master builds. Use the fixed v1.7.4 release.
    curl -fsSL --retry 3 -o "$jar" https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar
fi
echo "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88  $jar" | shasum -a 256 -c -
image=eclipse-temurin@sha256:5d7689f47d670aca766b9503a70bccc2d73b4eb9221ae8f714ae958313c4ce70
cd "$formal"

check() {
    local config=$1 module=${1%%.*} expected status=0
    expected=$(sed -n '1s/^\\\* EXPECT: //p' "$config")
    if [[ $config == *.*.cfg && -z $expected || $config == "$module.cfg" && -n $expected ]]; then
        echo "Invalid counterexample declaration in $config" >&2
        return 1
    fi
    echo "Checking $config"
    # TLC writes its state graph and any counterexample files only in RAM.
    docker run --rm --network none --read-only --tmpfs /tmp \
        -v "$PWD:/formal:ro" -v "$jar:/tlc.jar:ro" -w /tmp "$image" \
        sh -ec 'cp /formal/*.tla /formal/*.cfg .
                exec java -XX:+UseParallelGC -Xmx768m -cp /tlc.jar tlc2.TLC -workers 1 -cleanup -config "$1" "$2"' \
        tlc "$config" "$module" >"$scratch/log" 2>&1 || status=$?
    if [[ -n $expected && $status == 12 ]] && grep -Fq "Error: Invariant $expected is violated." "$scratch/log"; then
        echo "Reproduced $expected violation"
        if [[ ${TLA_TRACE:-0} == 1 ]]; then cat "$scratch/log"; fi
    elif [[ -z $expected && $status == 0 ]] && grep -Fq 'Model checking completed. No error has been found.' "$scratch/log"; then
        grep -E '^[0-9,]+ states generated|^Finished in' "$scratch/log"
    else
        cat "$scratch/log" >&2
        return 1
    fi
}

if (( $# == 0 )); then
    set -- *.tla
fi
for model in "$@"; do
    module=${model%.tla}
    check "$module.cfg"
    controls=("$module".*.cfg)
    if [[ ! -f ${controls[0]} ]]; then
        echo "Missing negative control for $module" >&2
        exit 1
    fi
    for config in "${controls[@]}"; do check "$config"; done
done
