#!/usr/bin/env bash
set -euo pipefail

chart="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
rendered="$(mktemp -d)"
trap 'rm -rf "$rendered"' EXIT
base=("$chart" -f "$chart/tests/values.yaml" --strict)

helm lint "${base[@]}"
helm lint "${base[@]}" -f "$chart/tests/enabled.yaml"
helm template smoke "$chart" -f "$chart/tests/values.yaml" > "$rendered/default.yaml"
helm template smoke "$chart" -f "$chart/tests/values.yaml" -f "$chart/tests/enabled.yaml" \
    > "$rendered/enabled.yaml"
if helm template smoke "$chart" -f "$chart/tests/values.yaml" \
    --set mcp.tokensSecret.name=invalid > "$rendered/invalid.log" 2>&1; then
    echo "Expected mixed OIDC and token authentication to fail" >&2
    exit 1
fi
grep -Fq 'must configure only one of tokensSecret and oidcSecret' "$rendered/invalid.log"
python3 "$chart/tests/assert_render.py" "$rendered/default.yaml" "$rendered/enabled.yaml"
