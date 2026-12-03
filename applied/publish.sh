#!/bin/sh
# Rebuild /applied/week.enc and push it, once a day. launchd (com.pratham.applied-sheet) calls this at login and
# every 15 minutes; it does nothing once today's update is pushed. A failed build or push leaves the day open,
# so the next call (after the laptop wakes and has network) tries again.
set -eu

SITE="$(cd "$(dirname "$0")/.." && pwd)"
STATE="$HOME/.config/prathameshjadhav-site"
STAMP="$STATE/applied-last-publish"
UV="$HOME/.local/bin/mise"
TODAY="$(date +%Y-%m-%d)"

[ "${1:-}" = "--force" ] || { [ -f "$STAMP" ] && [ "$(cat "$STAMP")" = "$TODAY" ] && exit 0; }
mkdir -p "$STATE"
cd "$SITE"

echo "$(date '+%Y-%m-%d %H:%M') updating applied sheet"
"$UV" exec uv -- uv run --quiet --no-project --with openpyxl --with cryptography python applied/build.py

git commit --quiet -m "applied: daily update $TODAY" -- applied/week.enc
if ! git push --quiet; then
    git pull --quiet --rebase --autostash
    git push --quiet
fi
echo "$TODAY" > "$STAMP"
echo "$(date '+%Y-%m-%d %H:%M') pushed"
