#!/bin/sh
# build.sh PATCH... : reset core sources to the commit, apply the given patches, rebuild packages/core.
set -e
cd /work && git checkout -q -- packages/core/src
for p in "$@"; do git apply "$p"; done
git diff --stat -- packages/core/src | tail -1
cd packages/core && NODE_OPTIONS=--max-old-space-size=5000 PATH=/work/node_modules/.bin:$PATH node ../../scripts/build_package.js > /tmp/build-core.log 2>&1 || { tail -20 /tmp/build-core.log; exit 1; }
echo built
