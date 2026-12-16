#!/bin/bash
# Double-click to start Music Video Merger. Close this window to stop it.
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
python3 music_video_merger.py
status=$?
if [ $status -ne 0 ]; then
  echo
  echo "Music Video Merger stopped with an error (see above). Press any key to close."
  read -n1
fi
