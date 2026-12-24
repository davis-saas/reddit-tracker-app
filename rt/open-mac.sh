#!/bin/bash
# What the Reddit Tracker icon on a Mac runs (rt/icon.py makes the icon; nobody runs this by hand).
#   start: starts Reddit Tracker, says its process number, and closes the icon when Reddit Tracker ends
#   again: the icon was clicked while it's open: shows the page
#   stop N: the icon was closed: stops Reddit Tracker and waits until it has closed up
APP=$(cd "$(dirname "$0")/.." && pwd) || exit 1
ICON=$PPID

find_python() {  # the one it was set up with, or else any that's new enough
  local py
  for py in "$(cat "$APP/python.txt" 2>/dev/null)" /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
            /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    # without Apple's developer tools, /usr/bin/python3 only asks to install them
    [ "$py" = /usr/bin/python3 ] && ! /usr/bin/xcode-select -p >/dev/null 2>&1 && continue
    [ -x "$py" ] && "$py" -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1 && echo "$py" && return
  done
  echo "Reddit Tracker needs Python 3.9 or newer, and it's no longer on this Mac. Get it free from python.org/downloads, then open Reddit Tracker again." >&2
  return 1
}

if [ "$1" = stop ]; then
  kill "$2" 2>/dev/null
  for _ in {1..50}; do kill -0 "$2" 2>/dev/null || break; sleep 0.1; done
  exit 0
fi

PY=$(find_python) || exit 1
cd / || exit 1
# -B: it writes nothing into its own folder
RUN=("$PY" -B "$APP/reddit_tracker.py" --app --data "$(dirname "$APP")")
if [ "$1" = again ]; then
  "${RUN[@]}" </dev/null >/dev/null 2>&1 &  # never waits: the icon couldn't be closed meanwhile
  exit 0
fi
{
  "${RUN[@]}" </dev/null 2>/dev/null &  # keeps this script's output open until the page can be opened
  TRACKER=$!
  echo "$TRACKER"
  exec >/dev/null 2>&1
  wait "$TRACKER"
  case "$(ps -o command= -p "$ICON")" in */Contents/MacOS/applet*) kill "$ICON" ;; esac
} &
