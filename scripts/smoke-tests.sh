#!/usr/bin/env bash
#
# Post-deployment smoke tests (stage 6 of the CI_CD_Pipeline).
#
# Validates the public entry point of an Environment right after `cdk deploy`
# and before promoting the version to the next Environment. Documented in
# docs/deployment-strategy.md ("Smoke tests that gate promotion").
#
# Checks (Reqs 7.3, 7.4, 3.5, 8.5):
#   1. GET https://{domain}/            -> 200 in <= 5 s with SSR content
#   2. GET https://{domain}/api/status  -> 200 with "database": "connected"
#   3. GET http://{domain}/             -> 301 towards the HTTPS equivalent
#
# Every check runs even when a previous one failed, so a single run reports
# every broken behaviour. The exit code identifies the first failed check
# (Reqs 10.2, 10.6):
#
#   0  every check passed
#   1  usage error or missing prerequisite (no check was run)
#   2  check 1 failed (SSR home page)
#   3  check 2 failed (Backend_API status)
#   4  check 3 failed (HTTP to HTTPS redirect)
#
# Usage:
#   scripts/smoke-tests.sh <domain> [--no-tls]
#
#   <domain>    Public entry point of the Environment, without a scheme
#               (for example dev.example.com).
#   --no-tls    The Environment declares no domain, so it has no ACM
#               certificate and is exposed over HTTP only (see the synthesis
#               warning in stacks/compute_stack.py). Checks 1 and 2 run over
#               HTTP and check 3 is skipped with an explicit warning.

set -uo pipefail

# Exit codes per check.
readonly EXIT_USAGE=1
readonly EXIT_FRONTEND=2
readonly EXIT_STATUS=3
readonly EXIT_REDIRECT=4

# Maximum response time accepted for the SSR home page, in seconds (Req 7.3).
readonly MAX_RESPONSE_SECONDS=5

# Ceiling for each request: it must exceed MAX_RESPONSE_SECONDS so that a slow
# response is reported as "too slow" instead of as a connection error.
readonly CURL_MAX_TIME=15

# Markers rendered on the server by the Frontend home page. They prove the
# response is server-side rendered content that shows the connectivity status
# with the Backend_API, not an empty shell or a static placeholder (Reqs 7.3, 3.1).
readonly SSR_MARKER='Server-side rendered on this request'
readonly CONNECTIVITY_MARKER='Backend_API connectivity'

# Successful Backend_API payload: tolerates any spacing in the JSON (Req 7.4).
readonly CONNECTED_PATTERN='"database"[[:space:]]*:[[:space:]]*"connected"'

usage() {
  sed -n '/^# Usage:/,/^$/p' "$0" | sed 's/^# \{0,1\}//'
}

log() {
  printf '[smoke] %s\n' "$*"
}

report_pass() {
  printf '[smoke] PASS  %s\n' "$*"
}

report_fail() {
  printf '[smoke] FAIL  %s\n' "$*" >&2
}

# Check 1: the SSR home page answers 200 within the time budget (Req 7.3).
check_frontend_ssr() {
  local base_url="$1"
  local body metrics http_code elapsed curl_status
  body="$(mktemp)"

  metrics="$(
    curl --silent --show-error \
      --output "$body" \
      --write-out '%{http_code} %{time_total}' \
      --max-time "$CURL_MAX_TIME" \
      "${base_url}/"
  )"
  curl_status=$?

  if [[ $curl_status -ne 0 ]]; then
    report_fail "check 1 (SSR home page): the request to ${base_url}/ failed (curl exit ${curl_status})"
    rm -f "$body"
    return 1
  fi

  http_code="${metrics%% *}"
  elapsed="${metrics##* }"

  if [[ "$http_code" != "200" ]]; then
    report_fail "check 1 (SSR home page): ${base_url}/ answered ${http_code}, expected 200"
    rm -f "$body"
    return 1
  fi

  if ! awk -v elapsed="$elapsed" -v budget="$MAX_RESPONSE_SECONDS" \
    'BEGIN { exit !(elapsed <= budget) }'; then
    report_fail "check 1 (SSR home page): ${base_url}/ answered in ${elapsed}s, over the ${MAX_RESPONSE_SECONDS}s budget"
    rm -f "$body"
    return 1
  fi

  if ! grep -qF "$SSR_MARKER" "$body"; then
    report_fail "check 1 (SSR home page): the response from ${base_url}/ contains no server-rendered content (marker '${SSR_MARKER}' missing)"
    rm -f "$body"
    return 1
  fi

  if ! grep -qF "$CONNECTIVITY_MARKER" "$body"; then
    report_fail "check 1 (SSR home page): the response from ${base_url}/ does not show the Backend_API connectivity status (marker '${CONNECTIVITY_MARKER}' missing)"
    rm -f "$body"
    return 1
  fi

  rm -f "$body"
  report_pass "check 1 (SSR home page): ${base_url}/ answered 200 in ${elapsed}s with SSR content"
}

# Check 2: the Backend_API confirms Database connectivity (Req 7.4).
check_backend_status() {
  local base_url="$1"
  local body http_code curl_status
  body="$(mktemp)"

  http_code="$(
    curl --silent --show-error \
      --output "$body" \
      --write-out '%{http_code}' \
      --max-time "$CURL_MAX_TIME" \
      "${base_url}/api/status"
  )"
  curl_status=$?

  if [[ $curl_status -ne 0 ]]; then
    report_fail "check 2 (Backend_API status): the request to ${base_url}/api/status failed (curl exit ${curl_status})"
    rm -f "$body"
    return 1
  fi

  if [[ "$http_code" != "200" ]]; then
    report_fail "check 2 (Backend_API status): ${base_url}/api/status answered ${http_code}, expected 200"
    rm -f "$body"
    return 1
  fi

  if ! grep -Eq "$CONNECTED_PATTERN" "$body"; then
    report_fail "check 2 (Backend_API status): ${base_url}/api/status did not report \"database\": \"connected\""
    rm -f "$body"
    return 1
  fi

  rm -f "$body"
  report_pass "check 2 (Backend_API status): ${base_url}/api/status answered 200 with \"database\": \"connected\""
}

# Check 3: unencrypted HTTP is redirected to HTTPS (Reqs 3.5, 8.5).
check_https_redirect() {
  local domain="$1"
  local metrics http_code redirect_url curl_status

  # No --location: the redirect itself is what is being verified.
  metrics="$(
    curl --silent --show-error \
      --output /dev/null \
      --write-out '%{http_code} %{redirect_url}' \
      --max-time "$CURL_MAX_TIME" \
      "http://${domain}/"
  )"
  curl_status=$?

  if [[ $curl_status -ne 0 ]]; then
    report_fail "check 3 (HTTP to HTTPS redirect): the request to http://${domain}/ failed (curl exit ${curl_status})"
    return 1
  fi

  http_code="${metrics%% *}"
  redirect_url="${metrics#* }"

  if [[ "$http_code" != "301" ]]; then
    report_fail "check 3 (HTTP to HTTPS redirect): http://${domain}/ answered ${http_code}, expected 301"
    return 1
  fi

  if [[ "$redirect_url" != https://* ]]; then
    report_fail "check 3 (HTTP to HTTPS redirect): http://${domain}/ redirected to '${redirect_url}', which is not HTTPS"
    return 1
  fi

  report_pass "check 3 (HTTP to HTTPS redirect): http://${domain}/ answered 301 towards ${redirect_url}"
}

main() {
  local domain="" tls_enabled="true" arg

  for arg in "$@"; do
    case "$arg" in
      --no-tls)
        tls_enabled="false"
        ;;
      -h | --help)
        usage
        return 0
        ;;
      -*)
        report_fail "unknown option '${arg}'"
        usage >&2
        return "$EXIT_USAGE"
        ;;
      *)
        if [[ -n "$domain" ]]; then
          report_fail "only one domain is accepted, got '${domain}' and '${arg}'"
          usage >&2
          return "$EXIT_USAGE"
        fi
        domain="$arg"
        ;;
    esac
  done

  if [[ -z "$domain" ]]; then
    report_fail "the Environment domain is required"
    usage >&2
    return "$EXIT_USAGE"
  fi

  # A scheme in the argument would produce URLs such as https://https://host.
  if [[ "$domain" == *://* ]]; then
    report_fail "the domain must not include a scheme, got '${domain}'"
    return "$EXIT_USAGE"
  fi

  if ! command -v curl > /dev/null 2>&1; then
    report_fail "curl is not available; no check was run"
    return "$EXIT_USAGE"
  fi

  local base_url="https://${domain}"
  if [[ "$tls_enabled" != "true" ]]; then
    base_url="http://${domain}"
    log "WARNING: --no-tls requested; the Environment has no certificate, so checks 1 and 2 run over HTTP and check 3 (HTTP to HTTPS redirect) is skipped"
  fi

  log "target Environment: ${base_url}"

  # Every check runs so that the log reports all failures, and the exit code
  # keeps the first one.
  local first_failure=0

  if ! check_frontend_ssr "$base_url"; then
    first_failure="$EXIT_FRONTEND"
  fi

  if ! check_backend_status "$base_url"; then
    if [[ $first_failure -eq 0 ]]; then
      first_failure="$EXIT_STATUS"
    fi
  fi

  if [[ "$tls_enabled" == "true" ]] && ! check_https_redirect "$domain"; then
    if [[ $first_failure -eq 0 ]]; then
      first_failure="$EXIT_REDIRECT"
    fi
  fi

  if [[ $first_failure -ne 0 ]]; then
    report_fail "smoke tests failed; exiting with code ${first_failure}"
    return "$first_failure"
  fi

  log "every smoke test check passed"
  return 0
}

main "$@"
