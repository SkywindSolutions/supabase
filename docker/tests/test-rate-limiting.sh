#!/usr/bin/env bash
#
# Verify Kong rate limiting enforcement (task P2.1).
#
# Kong applies at most one `rate-limiting` config per request (the most specific
# scope wins), so the two dimensions are split across disjoint route sets: the
# four authenticated services carry a per-consumer instance, and every other
# route falls through to the global per-IP instance.
#
# Checks:
#   1. The per-consumer limiter advertises its quota via X-RateLimit-* headers.
#   2. The per-IP limiter advertises its quota on a route with no per-consumer
#      instance, and a caller-supplied X-Forwarded-For does not create a fresh
#      bucket (Kong reads the address Caddy appended, not the caller's value).
#   3. The per-consumer limit is enforced, and it trips at the advertised
#      threshold.
#   4. The limit is keyed per API credential: the service_role key is unaffected
#      while the anon key is throttled.
#   5. The per-IP limit is enforced, and swapping the apikey does not lift it.
#
# Usage:
#   ./test-rate-limiting.sh [--quick] [--verify-recovery]
#
#   --quick             Skip the per-IP burst (tests 1-4 only).
#   --verify-recovery   After the bursts, wait for the minute window to roll
#                       over and confirm requests are served again.
#
# Environment overrides:
#   BASE_URL       Default: https://dashboard.skywindsolutions.com
#   PROBE_PATH     Default: /rest/v1/forecast_data?select=group_id&limit=1
#   IP_PROBE_PATH  Default: /storage/v1/
#
# WARNING: this script deliberately exhausts the rate-limit buckets for the
# calling IP address and for the anon API key.  Other API clients sharing the
# source IP or the anon key may see 429s for up to a minute afterwards.  Run it
# during a quiet period.
#
# Prerequisites:
#   - Running stack with Caddy published on 443 (see docker-compose.caddy.yml)
#   - .env containing ANON_KEY and SERVICE_ROLE_KEY
#

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOCKER_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
ENV_FILE="$DOCKER_DIR/.env"

BASE_URL="${BASE_URL:-https://dashboard.skywindsolutions.com}"
# Route served by the per-consumer limiter (service-scoped instance).
PROBE_PATH="${PROBE_PATH:-/rest/v1/forecast_data?select=group_id&limit=1}"
# Route served by the per-IP limiter (global instance).  No key-auth applies, so
# no consumer is resolved and the bucket is keyed on the client address.
IP_PROBE_PATH="${IP_PROBE_PATH:-/storage/v1/}"

# Limits configured in volumes/api/kong.yml.  Update these if the plugin
# configuration changes.
PER_CONSUMER_LIMIT_MINUTE=300
PER_IP_LIMIT_MINUTE=600

# The burst phase completes in a few seconds, so the window only needs syncing
# when the current one is nearly over.
WINDOW_MIN_HEADROOM=20

QUICK=0
VERIFY_RECOVERY=0
for arg in "$@"; do
    case "$arg" in
        --quick)           QUICK=1 ;;
        --verify-recovery) VERIFY_RECOVERY=1 ;;
        -h|--help)         sed -n '2,30p' "$0"; exit 0 ;;
        *) echo "Unknown option: $arg" >&2; exit 2 ;;
    esac
done

pass=0
fail=0
skip=0

pass_msg() { pass=$((pass + 1)); echo "  PASS: $1"; }
fail_msg() { fail=$((fail + 1)); echo "  FAIL: $1"; }
skip_msg() { skip=$((skip + 1)); echo "  SKIP: $1"; }

# ---------------------------------------------------------------------------
# .env helpers
# ---------------------------------------------------------------------------

env_get() {
    [ -f "$ENV_FILE" ] || return 1
    # shellcheck disable=SC2002
    grep -E "^$1=" "$ENV_FILE" | head -1 | cut -d= -f2- \
        | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//"
}

# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
BODY_FILE="$TMP_DIR/body"
HDR_FILE="$TMP_DIR/hdr"
CODES_FILE="$TMP_DIR/codes"

LAST_CODE=""
LAST_BODY=""
LAST_HEADERS=""

# call_api [extra curl args...]
# Single request against RL_PATH with RL_APIKEY; captures status, body and
# headers in the LAST_* globals.
call_api() {
    local -a args=(-s -k --max-time 30
                   -o "$BODY_FILE" -D "$HDR_FILE" -w '%{http_code}'
                   -H "apikey: $RL_APIKEY")
    LAST_CODE="$(curl "${args[@]}" "$@" "$BASE_URL$RL_PATH" 2>/dev/null)"
    [ -z "$LAST_CODE" ] && LAST_CODE="000"
    LAST_BODY="$(cat "$BODY_FILE" 2>/dev/null)"
    LAST_HEADERS="$(cat "$HDR_FILE" 2>/dev/null)"
}

# header_value <header-name>
header_value() {
    printf '%s\n' "$LAST_HEADERS" \
        | tr -d '\r' \
        | awk -v want="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" '
            { line = tolower($0) }
            index(line, want ":") == 1 {
                sub(/^[^:]*:[ ]*/, "")
                print
                exit
            }'
}

# fast_burst <count>
# Sends <count> requests in a single curl process (connection reuse) and writes
# one status code per line to $CODES_FILE, in request order.
fast_burst() {
    local count="$1"
    local -a args=(-s -k --max-time 600 -w '%{http_code}\n' -H "apikey: $RL_APIKEY")
    local -a urls=()
    local i
    for ((i = 0; i < count; i++)); do
        urls+=(-o /dev/null "$BASE_URL$RL_PATH")
    done
    curl "${args[@]}" "${urls[@]}" > "$CODES_FILE" 2>/dev/null
}

burst_first_429() { grep -n '^429$' "$CODES_FILE" 2>/dev/null | head -1 | cut -d: -f1; }

# Wait for the rate-limit window to roll over so the burst phase starts from
# empty counters.  Kong aligns its windows to wall-clock periods, and
# RateLimit-Reset reports the seconds left in the shortest configured window, so
# this is only needed when the current window is nearly over.
sync_window() {
    call_api
    local reset; reset="$(header_value RateLimit-Reset)"
    if [ -z "$reset" ]; then
        echo "  (window headroom unknown - continuing)"
        return
    fi
    if [ "$reset" -lt "$WINDOW_MIN_HEADROOM" ] 2>/dev/null; then
        echo "  waiting $((reset + 2))s for the rate-limit window to roll over..."
        sleep $((reset + 2))
    fi
}

echo ""
echo "=== Kong rate limiting enforcement (P2.1) ==="
echo "  Per-consumer route : $BASE_URL$PROBE_PATH"
echo "  Per-IP route       : $BASE_URL$IP_PROBE_PATH"
echo "  Limits             : per-consumer ${PER_CONSUMER_LIMIT_MINUTE}/min, per-IP ${PER_IP_LIMIT_MINUTE}/min"
echo ""

ANON_KEY="$(env_get ANON_KEY || true)"
if [ -z "$ANON_KEY" ]; then
    echo "FATAL: ANON_KEY not found in $ENV_FILE" >&2
    exit 1
fi

SERVICE_KEY="$(env_get SERVICE_ROLE_KEY || true)"

# RL_APIKEY / RL_PATH select which limiter a request exercises.
RL_APIKEY="$ANON_KEY"
RL_PATH="$PROBE_PATH"

# ---------------------------------------------------------------------------
# Test 1 - the per-consumer limiter advertises its quota
# ---------------------------------------------------------------------------
echo "[1] Per-consumer quota is advertised in response headers"

call_api

if [ "$LAST_CODE" = "429" ]; then
    fail_msg "baseline request was already rate limited (HTTP 429) - run this test in a quiet window"
else
    advertised="$(header_value X-RateLimit-Limit-Minute)"
    if [ "$advertised" = "$PER_CONSUMER_LIMIT_MINUTE" ]; then
        pass_msg "X-RateLimit-Limit-Minute = $advertised"
    else
        fail_msg "X-RateLimit-Limit-Minute = '${advertised:-<absent>}' (expected $PER_CONSUMER_LIMIT_MINUTE)"
    fi

    for h in RateLimit-Limit RateLimit-Remaining RateLimit-Reset X-RateLimit-Remaining-Minute; do
        v="$(header_value "$h")"
        if [ -n "$v" ]; then
            pass_msg "$h = $v"
        else
            fail_msg "$h missing"
        fi
    done
fi

# ---------------------------------------------------------------------------
# Test 2 - the per-IP limiter is active and ignores a spoofed X-Forwarded-For
# ---------------------------------------------------------------------------
echo ""
echo "[2] Per-IP quota advertised; caller-supplied X-Forwarded-For is ignored"

RL_PATH="$IP_PROBE_PATH"

call_api
ip_limit="$(header_value X-RateLimit-Limit-Minute)"
if [ "$ip_limit" = "$PER_IP_LIMIT_MINUTE" ]; then
    pass_msg "X-RateLimit-Limit-Minute = $ip_limit on a route without key-auth (per-IP instance in effect)"
else
    fail_msg "X-RateLimit-Limit-Minute = '${ip_limit:-<absent>}' on $IP_PROBE_PATH (expected $PER_IP_LIMIT_MINUTE)"
fi

before="$(header_value X-RateLimit-Remaining-Minute)"

call_api -H 'X-Forwarded-For: 198.51.100.7'
spoof_code="$LAST_CODE"
after="$(header_value X-RateLimit-Remaining-Minute)"

if [ "$spoof_code" = "429" ]; then
    fail_msg "spoofed-XFF request was rate limited before the burst started"
elif [ -z "$before" ] || [ -z "$after" ]; then
    skip_msg "remaining counter unavailable, cannot compare buckets"
elif [ "$after" -lt "$before" ] 2>/dev/null; then
    pass_msg "same bucket consumed ($before -> $after), spoofed XFF had no effect"
else
    fail_msg "bucket did not advance ($before -> $after) - spoofed XFF may have created a new bucket"
fi

RL_PATH="$PROBE_PATH"

# ---------------------------------------------------------------------------
# Burst phase - start from an empty window
# ---------------------------------------------------------------------------
echo ""
echo "  --- synchronising rate-limit window ---"
sync_window

# ---------------------------------------------------------------------------
# Test 3 - per-consumer limit is enforced, at the advertised threshold
# ---------------------------------------------------------------------------
echo ""
echo "[3] Per-consumer limit is enforced on the anon API key"

call_api
start_remaining="$(header_value X-RateLimit-Remaining-Minute)"

# A previous run may have partly spent this bucket.  Wait for the next window so
# the trip point is predictable.
if [ -n "$start_remaining" ] && [ "$start_remaining" -lt "$PER_CONSUMER_LIMIT_MINUTE" ] 2>/dev/null; then
    reset="$(header_value RateLimit-Reset)"
    if [ -n "$reset" ]; then
        echo "  consumer bucket already partly spent; waiting $((reset + 2))s for a fresh window..."
        sleep $((reset + 2))
        call_api
        start_remaining="$(header_value X-RateLimit-Remaining-Minute)"
    fi
fi

if [ -z "$start_remaining" ]; then
    skip_msg "could not read the starting remaining count"
else
    burst_n=$((start_remaining + 5))
    fast_burst "$burst_n"
    first429="$(burst_first_429)"
    sent_total="$(wc -l < "$CODES_FILE" | tr -d ' ')"

    if [ -z "$first429" ]; then
        fail_msg "no 429 in $sent_total requests - per-consumer limit not enforced"
    else
        expected=$((start_remaining + 1))
        if [ "$first429" -eq "$expected" ]; then
            pass_msg "HTTP 429 first seen on request $first429 of $sent_total (expected $expected)"
        else
            fail_msg "HTTP 429 first seen on request $first429 (expected $expected)"
        fi

        # A follow-up single request captures the 429 body and headers.
        call_api
        if [ "$LAST_CODE" != "429" ]; then
            fail_msg "follow-up request returned HTTP $LAST_CODE (expected 429)"
        else
            case "$LAST_BODY" in
                *"(per-consumer limit)"*) pass_msg "error message identifies the per-consumer limiter" ;;
                *)                        fail_msg "unexpected 429 body: $LAST_BODY" ;;
            esac
            retry_after="$(header_value Retry-After)"
            if [ -n "$retry_after" ]; then
                pass_msg "Retry-After = $retry_after"
            else
                fail_msg "Retry-After missing on 429"
            fi
            remaining="$(header_value X-RateLimit-Remaining-Minute)"
            if [ "$remaining" = "0" ]; then
                pass_msg "X-RateLimit-Remaining-Minute reached 0"
            else
                fail_msg "X-RateLimit-Remaining-Minute = '${remaining:-<absent>}' (expected 0)"
            fi
        fi
    fi
fi

# ---------------------------------------------------------------------------
# Test 4 - the limit is keyed per API credential, not globally
# ---------------------------------------------------------------------------
echo ""
echo "[4] Throttling the anon key does not throttle service_role"

if [ -z "$SERVICE_KEY" ]; then
    skip_msg "SERVICE_ROLE_KEY not set in .env - cannot test credential isolation"
else
    RL_APIKEY="$SERVICE_KEY"
    call_api
    svc_remaining="$(header_value X-RateLimit-Remaining-Minute)"
    if [ "$LAST_CODE" = "429" ]; then
        fail_msg "service_role key also rate limited (HTTP 429) - limit is not keyed per credential"
    elif [ -n "$svc_remaining" ] && [ "$svc_remaining" -ge $((PER_CONSUMER_LIMIT_MINUTE - 5)) ] 2>/dev/null; then
        pass_msg "service_role served from a fresh bucket (HTTP $LAST_CODE, remaining $svc_remaining)"
    else
        pass_msg "service_role still served (HTTP $LAST_CODE) while the anon key was throttled"
    fi
    RL_APIKEY="$ANON_KEY"
fi

# ---------------------------------------------------------------------------
# Test 5 - per-IP limit is enforced
# ---------------------------------------------------------------------------
echo ""
echo "[5] Per-IP limit is enforced and cannot be escaped by swapping the apikey"

if [ "$QUICK" = "1" ]; then
    skip_msg "--quick: per-IP burst not run"
else
    RL_PATH="$IP_PROBE_PATH"

    call_api
    ip_remaining="$(header_value X-RateLimit-Remaining-Minute)"

    if [ -z "$ip_remaining" ]; then
        skip_msg "could not read the per-IP remaining count"
    else
        ip_burst_n=$((ip_remaining + 5))
        fast_burst "$ip_burst_n"
        first429="$(burst_first_429)"
        sent_total="$(wc -l < "$CODES_FILE" | tr -d ' ')"

        if [ -z "$first429" ]; then
            fail_msg "no 429 in $sent_total requests to $IP_PROBE_PATH - per-IP limit not enforced"
        else
            expected=$((ip_remaining + 1))
            if [ "$first429" -eq "$expected" ]; then
                pass_msg "HTTP 429 first seen on request $first429 of $sent_total (expected $expected)"
            else
                fail_msg "HTTP 429 first seen on request $first429 (expected $expected)"
            fi

            call_api
            ip_msg="$LAST_BODY"
            if [ "$LAST_CODE" != "429" ]; then
                fail_msg "follow-up request returned HTTP $LAST_CODE (expected 429)"
            elif [ "${ip_msg#*(per-IP limit)}" != "$ip_msg" ]; then
                pass_msg "error message identifies the per-IP limiter"
                retry_after="$(header_value Retry-After)"
                if [ -n "$retry_after" ]; then
                    pass_msg "Retry-After = $retry_after"
                else
                    fail_msg "Retry-After missing on 429"
                fi
                # An address-keyed block must not be lifted by changing the key.
                if [ -n "$SERVICE_KEY" ]; then
                    RL_APIKEY="$SERVICE_KEY"
                    call_api
                    RL_APIKEY="$ANON_KEY"
                    if [ "$LAST_CODE" = "429" ] && [ "${LAST_BODY#*(per-IP limit)}" != "$LAST_BODY" ]; then
                        pass_msg "service_role apikey is refused too - block is keyed on the address"
                    else
                        fail_msg "service_role apikey returned HTTP $LAST_CODE '$LAST_BODY' (expected the per-IP 429)"
                    fi
                fi
            else
                fail_msg "429 body was '$ip_msg' (expected the per-IP limit)"
            fi
        fi
    fi

    RL_PATH="$PROBE_PATH"
fi

# ---------------------------------------------------------------------------
# Optional - the limit is a window, not a permanent block
# ---------------------------------------------------------------------------
echo ""
if [ "$VERIFY_RECOVERY" = "1" ]; then
    echo "[6] Requests are served again after the window rolls over"
    waited=0
    while [ "$waited" -lt 70 ]; do
        sleep 5
        waited=$((waited + 5))
        call_api
        if [ "$LAST_CODE" != "429" ]; then
            pass_msg "served again after ~${waited}s (HTTP $LAST_CODE)"
            break
        fi
    done
    if [ "$LAST_CODE" = "429" ]; then
        fail_msg "still rate limited after ${waited}s"
    fi
else
    skip_msg "--verify-recovery not set: window-rollover check not run"
fi

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
echo ""
echo "=== Summary: $pass passed, $fail failed, $skip skipped ==="
echo ""
echo "Note: the rate-limit buckets for this source IP and for the anon API key are"
echo "now exhausted.  Other API clients on the same IP or using the anon key may"
echo "receive 429 for up to one minute."
echo ""

[ "$fail" -eq 0 ]
