#!/usr/bin/env bash
# End-to-end check of the cheap-screening options with the offline models and a local stub server.
# No API key, no network. Regenerates the committed artifact:
#   tools/cost_profiles_check.sh > docs/cost_profiles_check.txt
set -euo pipefail
cd "$(dirname "$0")/.."
PY=${PYTHON:-python3}
OUT=$(mktemp -d)
trap 'kill ${STUB:-} 2>/dev/null || true; rm -rf "$OUT"' EXIT

run() {  # show a command, then run it
  printf '\n$ python -m farhang %s\n' "${*//$OUT/\$OUT}"
  "$PY" -m farhang "$@" 2>"$OUT/stderr" >"$OUT/stdout" || { cat "$OUT/stderr" >&2; return 1; }
}
show() { sed "s|$OUT|\$OUT|g" "$OUT/stdout"; }
declare -A JOB
start() {  # start <name> <farhang args>: run in the background, so the long runs overlap
  local name=$1; shift
  "$PY" -m farhang "$@" 2>"$OUT/$name.err" >"$OUT/$name.out" &
  JOB[$name]=$!
}
finish() {  # finish <name> <farhang args>: wait for it and print the command; output is left in $OUT/<name>.out
  local name=$1; shift
  printf '\n$ python -m farhang %s\n' "${*//$OUT/\$OUT}"
  wait "${JOB[$name]}" || { cat "$OUT/$name.err" >&2; return 1; }
}

echo "# Estimates (no model is called). --circular with no cap is what 'benchmark' did before this change."
run benchmark --model oracle --profile lite --estimate; show
run benchmark --model oracle --estimate; show
run benchmark --model oracle --circular --estimate; show

lite() { echo benchmark --model "$1" --profile lite --workers 1 --out-dir "$OUT/$1-lite"; }
full() { echo benchmark --model "$1" --circular --workers 1 --out-dir "$OUT/$1-full"; }
again=(benchmark --model oracle --profile lite --workers 4 --out-dir "$OUT/again")
old=(report results/kimi-k3/results.jsonl --price 3,15)
for model in oracle random; do
  start $model-lite $(lite $model)
  start $model-full $(full $model)
done
start again "${again[@]}"
start old "${old[@]}"

echo
echo "# Real runs. 'lite' is the profile, 'full' is --circular with no cap."
for model in oracle random; do
  for kind in lite full; do
    finish $model-$kind $($kind $model)
    grep -E '^(Evaluation|Provisional score)|^\| total ' "$OUT/$model-$kind.out"
  done
done

echo
echo "# What the records say"
"$PY" - "$OUT" <<'PY'
import json, sys
from collections import Counter
out = sys.argv[1]
def load(name):
    return [json.loads(l) for l in open(f"{out}/{name}/results.jsonl", encoding="utf-8")]
for name in ("oracle-lite", "oracle-full"):
    scored = [r for r in load(name) if r["score"] is not None]
    wrong = sum(r["score"] != 1 for r in scored)
    print(f"{name}: {len(scored)} scored items, {wrong} below full marks")
    assert wrong == 0
full = [r for r in load("oracle-full")]
print("calls made by the full run:", sum(len(r["attempts"]) for r in full))
native = lambda rs: [r for r in rs if r["format"] == "mcq" and "source" not in r["metadata"]]
dist = lambda values: dict(sorted(Counter(values).items()))
items = {r["id"] for r in native(load("oracle-lite"))}
print(f"\nNative MCQ items: {len(items)}")
from farhang.data import load_items
stored = load_items("data/seed")
print("  key position as stored on disk:      ", dist("ABCDE"[i["answer"]["index"]] for i in stored if i["id"] in items))
print("  key position as shown in a lite run: ", dist(r["attempts"][0]["response"] for r in native(load("oracle-lite"))))
rnd = native(load("random-lite"))
print("  letters the random model answered:   ", dist(r["attempts"][0]["response"] for r in rnd))
chance = sum(1 / (1 + "ABCDE".index(max(c for c in "ABCDE" if f"\n{c}) " in r["attempts"][0]["prompt"]))) for r in rnd) / len(rnd)
print(f"  random model accuracy: {100 * sum(r['score'] for r in rnd) / len(rnd):.1f} (chance {100 * chance:.1f})")
always_a = sum(r["attempts"][0]["response"] == "A" for r in native(load("oracle-lite"))) / len(rnd)
print(f"  a model that always answers A would score {100 * always_a:.1f} (stored order would give it "
      f"{100 * sum(i['answer']['index'] == 0 for i in stored if i['id'] in items) / len(items):.1f})")
PY

echo
echo "# Same options, same items and option order"
finish again "${again[@]}"
"$PY" - "$OUT" <<'PY'
import json, sys
def key(name):
    return sorted((r["id"], r["attempts"][0]["shift"]) for r in map(json.loads, open(f"{sys.argv[1]}/{name}/results.jsonl", encoding="utf-8")))
assert key("oracle-lite") == key("again")
print(f"two lite runs match on {len(key('again'))} (item, rotation) pairs")
PY

echo
echo "# Resume: an interrupted lite run finishes without repeating items; a mode change is refused"
head -n 200 "$OUT/again/results.jsonl" > "$OUT/half" && cp "$OUT/half" "$OUT/again/results.jsonl"
run benchmark --model oracle --profile lite --resume --out-dir "$OUT/again"
grep '^resuming' "$OUT/stderr"
echo "records after resume: $(wc -l < "$OUT/again/results.jsonl")"
printf '\n$ python -m farhang benchmark --model oracle --profile lite --circular --resume --out-dir $OUT/again\n'
"$PY" -m farhang benchmark --model oracle --profile lite --circular --resume --out-dir "$OUT/again" 2>&1 >/dev/null \
  | grep 'cannot resume' | sed "s|$OUT|\$OUT|g" || true  # the refusal exits non-zero, which is the point

echo
echo "# Results recorded before this change still re-score"
finish old "${old[@]}"
grep -E '^(Evaluation|Provisional score|Token usage)|^\| total ' "$OUT/old.out"

echo
echo "# Token usage and cost, end to end over HTTP. The stub reports 100 input and 40 output tokens (30 reasoning)"
echo "# per call, in a last stream chunk only when asked for it."
cat > "$OUT/stub.py" <<'PY'
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
STRICT = len(sys.argv) > 2  # reject stream_options, as some servers do
USAGE = {"prompt_tokens": 100, "completion_tokens": 40, "completion_tokens_details": {"reasoning_tokens": 30}}
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if STRICT and "stream_options" in body:
            self.send_error(400); return
        chunks = [{"choices": [{"delta": {"content": "A"}, "finish_reason": "stop"}]}]
        if body.get("stream_options", {}).get("include_usage"):
            chunks.append({"choices": [], "usage": USAGE})
        self.send_response(200); self.end_headers()
        if body.get("stream"):
            out = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
        else:
            out = json.dumps({"choices": [{"message": {"content": "A"}, "finish_reason": "stop"}], "usage": USAGE})
        self.wfile.write(out.encode())
s = HTTPServer(("127.0.0.1", 0), H)
open(sys.argv[1], "w").write(str(s.server_port))
s.serve_forever()
PY
export DO_MODEL_ACCESS_KEY=stub
for case in "do:stub streaming" "openai:stub non-streaming" "do:stub server-rejects-stream_options"; do
  read -r spec label <<<"$case"
  rm -f "$OUT/port"
  if [ "$label" = server-rejects-stream_options ]; then "$PY" -I "$OUT/stub.py" "$OUT/port" strict & else "$PY" -I "$OUT/stub.py" "$OUT/port" & fi
  STUB=$!
  while [ ! -s "$OUT/port" ]; do sleep 0.2; done
  echo
  echo "## $label"
  "$PY" -m farhang benchmark --model "$spec" --base-url "http://127.0.0.1:$(cat "$OUT/port")/v1" \
    --sources blend --per-source 20 --price 3,15 --workers 1 --out-dir "$OUT/$label" >"$OUT/stdout" 2>"$OUT/stderr"
  echo "\$ python -m farhang benchmark --model $spec --base-url <stub> --sources blend --per-source 20 --price 3,15"
  sed -n '/^## Reference suite/,/^## Diagnostics/p' "$OUT/stdout" | grep -v '^## Diagnostics' | grep -E '^\| (Source|blend|total)|^Token usage|^Cost at'
  kill $STUB; wait $STUB 2>/dev/null || true
done
