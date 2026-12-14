#!/bin/sh
# run.sh OUTDIR SCRIPT PROMPTS [CONTEXT_WINDOW] : one ACP session of the current build against the mock.
OUT=$1; SCRIPT=$2; PROMPTS=$3; WINDOW=$4; KIT=${KIT:-/work/.hopt-kit}
rm -rf "$OUT"; mkdir -p "$OUT"; rm -rf /tmp/proj; cp -r ${KIT}/proj /tmp/proj
export HOME=/tmp/hopt-home; rm -rf $HOME; mkdir -p "$HOME/.qwen"
GEN=""; [ -n "$WINDOW" ] && GEN=",\"generationConfig\":{\"contextWindowSize\":$WINDOW}"
cat > "$HOME/.qwen/settings.json" <<EOS
{"security":{"auth":{"selectedType":"anthropic"}},"model":{"name":"$MODEL"$GEN},"tools":{"approvalMode":"yolo"},"telemetry":{"enabled":false},"privacy":{"usageStatisticsEnabled":false},"general":{"disableAutoUpdate":true}}
EOS
OUT=$OUT SCRIPT=$SCRIPT PORT=8787 node ${KIT}/mock.mjs > "$OUT/mock.log" 2>&1 &
MPID=$!
sleep 1
export ANTHROPIC_BASE_URL=http://127.0.0.1:8787 ANTHROPIC_API_KEY=sk-test QWEN_CODE_SUPPRESS_YOLO_WARNING=1
timeout 600 node ${KIT}/acp-driver.mjs "$PROMPTS" > "$OUT/driver.log" 2>&1 || echo "driver exit $?"
sleep 3; kill $MPID
echo "$(ls "$OUT" | grep -c '^req-[0-9]*\.json$') requests"; cut -f2 "$OUT/kinds.tsv" | sed 's/-[0-9]*$//' | sort | uniq -c
