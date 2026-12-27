#!/usr/bin/env bash
# Run the bounded models and require each negative control to fail as specified.
set -euo pipefail
formal=$(cd "$(dirname "$0")/../formal" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

# Reject orphan .cfg files that have no matching .tla module.
for cfg in "$formal"/*.cfg; do
    [[ -f $cfg ]] || continue
    owner=${cfg##*/}
    owner=${owner%%.*}
    if [[ ! -f "$formal/$owner.tla" ]]; then
        echo "Orphan config without matching module: $cfg" >&2
        exit 1
    fi
    if grep -Eq '^[[:space:]]*\\\*[[:space:]]+EXPECT(_PROPERTY)?:' < <(tail -n +2 "$cfg"); then
        echo "Counterexample declaration must occur only on the first line of $cfg" >&2
        exit 1
    fi
    # TLC reports a generic liveness failure, so a temporal control must
    # check exactly its named property. Include multiline PROPERTY lists.
    property=$(sed -n '1s/^\\\* EXPECT_PROPERTY: //p' "$cfg")
    if [[ -n $property ]] && ! awk -v expected="$property" '
        { sub(/\\\*.*/, "") }
        $1 ~ /^(PROPERTY|PROPERTIES)$/ { reading=1; $1="" }
        $1 ~ /^(SPECIFICATION|INIT|NEXT|INVARIANTS?|CONSTANTS?|CONSTRAINTS?|ACTION_CONSTRAINTS?|SYMMETRY|VIEW|CHECK_DEADLOCK|ALIAS|POSTCONDITION)$/ { reading=0 }
        reading { for (i=1; i<=NF; i++) if ($i!="") { count++; name=$i } }
        END { exit !(count == 1 && name == expected) }
    ' "$cfg"; then
        echo "Expected exactly one temporal property $property in $cfg" >&2
        exit 1
    fi
done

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
    local config=$1 module=${1%%.*} expected_inv expected_prop status=0 distinct
    expected_inv=$(sed -n '1s/^\\\* EXPECT: //p' "$config")
    expected_prop=$(sed -n '1s/^\\\* EXPECT_PROPERTY: //p' "$config")
    if [[ $config == *.*.cfg && -z $expected_inv && -z $expected_prop ]] || \
       [[ $config == "$module.cfg" && ( -n $expected_inv || -n $expected_prop ) ]]; then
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
    if [[ -n $expected_inv && $status == 12 ]] && grep -Fq "Error: Invariant $expected_inv is violated." "$scratch/log"; then
        echo "Reproduced $expected_inv violation"
        if [[ ${TLA_TRACE:-0} == 1 ]]; then cat "$scratch/log"; fi
    elif [[ -n $expected_prop && $status == 13 ]] && grep -Fq "Temporal properties were violated." "$scratch/log"; then
        echo "Reproduced temporal property $expected_prop violation"
        if [[ ${TLA_TRACE:-0} == 1 ]]; then cat "$scratch/log"; fi
    elif [[ -z $expected_inv && -z $expected_prop && $status == 0 ]] && grep -Fq 'Model checking completed. No error has been found.' "$scratch/log"; then
        distinct=$(sed -nE 's/^[0-9,]+ states generated, ([0-9,]+) distinct states found.*/\1/p' "$scratch/log" | tail -n 1 | tr -d ',')
        if [[ -z $distinct || $distinct -le 0 ]]; then
            echo "Model checking explored zero distinct states for $config" >&2
            cat "$scratch/log" >&2
            return 1
        fi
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
