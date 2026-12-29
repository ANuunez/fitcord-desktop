# FitCord Desktop

Desktop companion to **FitCord** built with Python and FFmpeg to compress heavy game clips (**1 GB+**), images, audio, and arbitrary files under Discord's 10 MB upload limit—100% locally.

## Features

- **Multi-file Queue:** Batch compress clips, screenshots, audio, and documents at once.
- **Heavy Video Compression (FFmpeg 2-pass):** H.264 + AAC `.mp4` with automatic bitrate calculation, resolution scaling (`1080p` → `720p` → `480p` → `360p`), and `-movflags +faststart` for instant playback inside Discord.
- **Smart Image Optimization:** Binary-searches the highest WebP or JPEG quality under the limit, downscaling only when needed.
- **Audio Compression:** Converts audio tracks into Discord-playable MP3 files sized to your target limit (splits automatically if too long).
- **ZIP + Lossless Split & Merge:** Compresses other files into `.zip` and splits oversized archives into `.part001`, `.part002`, etc.—fully compatible with the **Merge Parts** tab in FitCord Web.

## Requirements

- **Python 3** (standard `tkinter` included on Windows/macOS installers).
- **FFmpeg & ffprobe** (for video and audio compression): install FFmpeg and add it to your `PATH`, or point the app to its folder using the **Localizar FFmpeg...** button.
- **Pillow** (optional, for image compression):
  ```bash
  pip install -r requirements.txt
