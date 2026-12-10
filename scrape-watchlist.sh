#!/usr/bin/env bash
set -euo pipefail

# Supply a private netrc with the operator account for this service.
origin=${1:-localhost:5007}
case "$origin" in
    localhost|localhost:[0-9]*|127.0.0.1|127.0.0.1:[0-9]*) origin="http://$origin" ;;
    https://*) ;;
    *) echo "Expected a loopback host:port or an HTTPS origin" >&2; exit 1 ;;
esac
if ! python3 -c 'import sys, urllib.parse as u
v=u.urlsplit(sys.argv[1])
valid=v.hostname and not (v.username or v.password or v.query or v.fragment or v.path.strip("/"))
sys.exit(0 if valid and (v.scheme=="https" or v.hostname in {"localhost","127.0.0.1"}) else 1)' "$origin"; then exit 1; fi
: "${SNAPCHAT_NETRC:?Set SNAPCHAT_NETRC to the operator netrc path}"
origin=${origin%/}
request() { curl -q --silent --show-error --fail --connect-timeout 5 --max-time 10 --netrc-file "$SNAPCHAT_NETRC" "$@"; }
job=$(request -H 'X-Dashboard-Request: 1' -X POST "$origin/api/scrape-watchlist" |
    python3 -c 'import json,re,sys; v=json.load(sys.stdin)["id"]; sys.exit(1) if not re.fullmatch("[0-9a-f]{32}",v) else print(v)')
until (( SECONDS >= 330 )); do
    state=$(request "$origin/api/jobs/$job" | python3 -c 'import json,sys; print(json.load(sys.stdin)["state"])')
    case "$state" in
        success) echo "Watchlist job $job succeeded"; exit 0 ;;
        running) sleep 2 ;;
        partial) echo "Watchlist job $job partially completed" >&2; exit 2 ;;
        *) echo "Watchlist job $job ended with state $state" >&2; exit 1 ;;
    esac
done
echo "Timed out waiting for watchlist job $job" >&2
exit 1
