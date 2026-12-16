# Video Audio Combine (Music Video Merger)

Give it one music file and one or more video clips. It:

- mutes the sound of every video clip, so only the music is heard,
- repeats the clips in a loop until the music ends,
- cuts the video exactly where the music ends,
- lets you preview the result and download it as an MP4.

## Requirements

- macOS (also works on Linux/Windows from the command line)
- Python 3.9+
- ffmpeg: `brew install ffmpeg`

## Use the app

Double-click **`Start Music Video Merger.command`**, or run:

```bash
python3 music_video_merger.py
```

The app opens in your browser (it runs only on your computer, nothing is uploaded to the internet).

1. Drag & drop your music and clips anywhere on the page: audio becomes the music, videos become clips. Drag clips to reorder them.
2. Pick a size (same as first clip, 1080p, 720p, vertical 1080×1920, square) and options (shuffle, fade in/out).
3. Click **Create merged video**, preview it, then click **Download video**.

Keep the Terminal window open while using the app; close it to stop.
Errors are written to `merger_log.txt` next to the app.

## Command line

```bash
python3 music_video_merger.py --music song.mp3 --clips clip1.mp4 clip2.mov -o output.mp4 --resolution vertical --shuffle
```

Options: `--resolution auto|1080p|720p|vertical|square`, `--shuffle`, `--no-fade`, `--port N`.
