#!/bin/bash
# Run this once on Linux, or on a Raspberry Pi with its own screen:  bash start-linux.sh
# It gives Reddit Tracker its own icon in the app menu and opens it. After that, use the icon.
cd "$(dirname "$0")" || exit 1

tell() {  # say it so that it can be read: some desktops close this window at the end, or open none at all
  echo "$1"
  if [ -t 0 ] && [ -t 1 ]; then
    read -r -p "Press Enter to close this. " _
  elif [ ! -t 1 ] && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
    if command -v zenity >/dev/null 2>&1; then zenity --info --no-markup --title="Reddit Tracker" --text="$1"
    elif command -v kdialog >/dev/null 2>&1; then kdialog --title "Reddit Tracker" --msgbox "$1"
    elif command -v xmessage >/dev/null 2>&1; then xmessage -center "$1"
    fi >/dev/null 2>&1
  fi
}

if ! command -v python3 >/dev/null 2>&1; then
  tell "Reddit Tracker needs Python 3.9 or newer. Install it with your system's software tool (for example: sudo apt install python3), then run this again."
  exit 1
fi
if ! FOUND=$(python3 -c 'import sys; print("%d.%d.%d" % sys.version_info[:3]); sys.exit(sys.version_info < (3, 9))' 2>/dev/null); then
  tell "This computer's Python is too old for Reddit Tracker${FOUND:+ (it has Python $FOUND; Reddit Tracker needs 3.9 or newer)}, and the usual updates won't bring a newer one. Upgrade to a newer version of your Linux (on a Raspberry Pi: put the newest Raspberry Pi OS on the memory card with Raspberry Pi Imager, from raspberrypi.com/software; that erases the card), then run this again."
  exit 1
fi

if [ $# -eq 0 ] && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
  echo "Setting up Reddit Tracker..."
  said=$(python3 reddit_tracker.py --make-icon 2>&1)
  made=$?
  if [ "$made" -eq 0 ] || [ "$made" -eq 3 ]; then  # it's open from its icon, or something has to be done first
    tell "$said"
    exit "$made"
  fi
  if [ -t 1 ]; then
    echo "$said"
    echo "Starting Reddit Tracker in this window instead."
    python3 reddit_tracker.py
    status=$?
    said="Reddit Tracker stopped because of the problem above."
  else  # there's no window
    tell "$said" &
    said=$(python3 reddit_tracker.py 2>&1)
    status=$?
  fi
  [ "$status" -eq 0 ] || tell "$said"
  exit "$status"
fi

exec python3 reddit_tracker.py "$@"
