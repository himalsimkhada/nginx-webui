#!/usr/bin/env bash
#
# Integration test: build the image, run it (it contains a real nginx), and
# drive the API the way the webui portal does, including real `nginx -t`
# runs. Needs Docker, curl and python3. CI runs it; it also runs locally:
#
#   tests/integration/run.sh            # build the image, then test it
#   IMAGE=my/tag SKIP_BUILD=1 tests/integration/run.sh

set -euo pipefail
cd "$(dirname "$0")/../.."

IMAGE="${IMAGE:-nginx-webui:ci}"
NAME="nginx-webui-ci"
PORT="${PORT:-18400}"
TOKEN="$(openssl rand -hex 32)"
BASE="http://127.0.0.1:$PORT"
API="$BASE/api/v1"
VERSION="$(sed -n 's/^VERSION = "\([^"]*\)".*/\1/p' app.py)"

pass() { printf '  ok   %s\n' "$*"; }
# On GitHub Actions, also report a failure as an error annotation: those are
# readable on the run page (and through the API) without downloading logs.
annotate() {
  [ "${GITHUB_ACTIONS:-}" = "true" ] || return 0
  python3 -c 'import sys; t, m = sys.argv[1], sys.argv[2][-3500:]
enc = lambda s: s.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
print("::error title=%s::%s" % (enc(t).replace(":", "%3A").replace(",", "%2C"), enc(m)))' "$1" "$2"
}
fail() { printf '  FAIL %s\n' "$*" >&2; annotate "integration test failed" "$*"; exit 1; }
# A command that fails outside fail() (set -e) is reported with its line.
trap 'annotate "integration test failed" "line $LINENO: $BASH_COMMAND"' ERR

cleanup() {
  local rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "--- container logs" >&2
    docker logs "$NAME" >&2 2>&1 || true
    annotate "nginx-webui container log" "$(docker logs --tail 40 "$NAME" 2>&1 || echo 'no container')"
  fi
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  exit "$rc"
}
trap cleanup EXIT

# call METHOD PATH [JSON] -> prints the body, sets CODE
call() {
  local method="$1" url="$2" body="${3:-}" out
  out="$(mktemp)"
  if [ -n "$body" ]; then
    CODE="$(curl -s -o "$out" -w '%{http_code}' -X "$method" -H "Authorization: Bearer $TOKEN" \
      -H 'Content-Type: application/json' --data "$body" "$url")"
  else
    CODE="$(curl -s -o "$out" -w '%{http_code}' -X "$method" -H "Authorization: Bearer $TOKEN" "$url")"
  fi
  BODY="$(cat "$out")"
  rm -f "$out"
}

# field EXPR: evaluate a Python expression on the JSON body as `d`
field() { python3 -c "import json,sys; d=json.loads(sys.argv[1]); print($1)" "$BODY"; }

expect_code() { [ "$CODE" = "$1" ] || fail "$2: expected HTTP $1, got $CODE: $BODY"; pass "$2"; }

if [ -z "${SKIP_BUILD:-}" ]; then
  echo "==> Building $IMAGE"
  docker build -q -t "$IMAGE" . >/dev/null
fi

echo "==> Starting $IMAGE"
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" -p "127.0.0.1:$PORT:8400" -e API_TOKEN="$TOKEN" "$IMAGE" >/dev/null
for _ in $(seq 1 30); do
  curl -fs "$BASE/healthz" >/dev/null 2>&1 && break
  sleep 1
done
curl -fs "$BASE/healthz" >/dev/null || fail "API did not come up"
pass "healthz answers"

echo "==> Auth and identity"
CODE="$(curl -s -o /dev/null -w '%{http_code}' "$API/info")"
expect_code 401 "no token is refused"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer wrong-$TOKEN" "$API/info")"
expect_code 401 "wrong token is refused"
call GET "$API/info"
expect_code 200 "info with the token"
[ "$(field 'd["data"]["type"]')" = "nginx" ] || fail "info type: $BODY"
[ "$(field 'd["data"]["version"]')" = "$VERSION" ] || fail "info version is not $VERSION: $BODY"
[ "$(field 'd["data"]["api_version"]')" = "1" ] || fail "info api_version: $BODY"
pass "info reports nginx $VERSION, API v1"
call GET "$BASE/api/sites"
expect_code 200 "unversioned /api alias still works"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" "$BASE/metrics")"
expect_code 200 "metrics with the token"

echo "==> Sites against the real nginx"
call POST "$API/check"
expect_code 200 "nginx -t on the stock config"
[ "$(field 'd["data"]["valid"]')" = "True" ] || fail "stock config not valid: $BODY"

call POST "$API/site" '{"name": "ci-site", "domain": "ci.example.test", "upstream": "http://127.0.0.1:9000"}'
expect_code 200 "create a reverse-proxy site"
call POST "$API/site/ci-site/toggle"
[ "$(field 'd["data"]["enabled"]')" = "True" ] || fail "site not enabled: $BODY"
pass "enable it"
call POST "$API/check"
[ "$(field 'd["data"]["valid"]')" = "True" ] || fail "nginx -t rejects the generated site: $BODY"
pass "nginx -t accepts the generated site"

call PUT "$API/site/ci-broken" '{"content": "server { this_is_not_a_directive; }"}'
expect_code 200 "write a broken site"
call POST "$API/site/ci-broken/toggle"
[ "$(field 'd["data"]["enabled"]')" = "True" ] || fail "broken site not enabled: $BODY"
call POST "$API/check"
[ "$(field 'd["data"]["valid"]')" = "False" ] || fail "nginx -t accepted a broken site: $BODY"
pass "nginx -t catches the broken site"
call DELETE "$API/site/ci-broken"
expect_code 200 "delete the broken site"
call POST "$API/check"
[ "$(field 'd["data"]["valid"]')" = "True" ] || fail "config still broken after delete: $BODY"
pass "config valid again"

echo "==> Parallel writes"
codes="$(seq 1 10 | xargs -P 10 -I{} curl -s -o /dev/null -w '%{http_code}\n' -X PUT \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  --data '{"content": "server { listen 8081; }"}' "$API/site/par{}.test" | sort | uniq -c)"
[ "$(echo "$codes" | awk '{print $2}')" = "200" ] || fail "parallel writes: $codes"
call GET "$API/sites"
[ "$(field 'sum(1 for s in d["data"] if s["name"].startswith("par"))')" = "10" ] || fail "not all parallel sites saved: $BODY"
pass "10 parallel writes, all saved"

echo "All nginx-webui integration checks passed."
