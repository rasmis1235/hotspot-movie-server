#!/usr/bin/env sh
# Hotspot Movie Server - macOS / Linux launcher
# Usage: ./start.sh [movie-folder] [--port 8000] [--name "My Movies"]
# Without a folder it serves the folder this script is in.
DIR="$(cd "$(dirname "$0")" && pwd)"
if [ $# -gt 0 ] && [ "${1#-}" = "$1" ]; then
  FOLDER="$1"; shift
else
  FOLDER="$DIR"
fi
exec python3 "$DIR/movie_server.py" "$FOLDER" "$@"
