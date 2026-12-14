#!/bin/sh
# Scan the release candidate without granting a scanner Docker socket access.
set -eu
image=${1:-memoramum:local}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
docker image save --output "$tmp/image.tar" "$image"
docker run --rm -v "$tmp/image.tar:/input/image.tar:ro" aquasec/trivy:0.74.0 image \
  --input /input/image.tar --no-progress --scanners vuln --severity HIGH,CRITICAL \
  --ignore-unfixed --exit-code 1 --timeout 8m
