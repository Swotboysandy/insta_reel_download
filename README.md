# Reel Studio: Instagram Downloader & Branding Automator

This project contains:

- A Python/Flask backend in [`app.py`](./app.py) for Instagram download, preview generation, and branding/video processing.
- A Next.js frontend in [`frontend`](./frontend) for the UI.

## Stack

### Backend
- Flask
- Instaloader
- Selenium
- MoviePy
- Pillow

### Frontend
- Next.js
- React
- lucide-react

## Run The Backend

1. Install Python dependencies:
   `pip install -r requirements.txt`
2. Start Flask:
   `python app.py`
3. The API will be available at:
   `http://127.0.0.1:5000`

## Run The Next.js Frontend

1. Open a second terminal.
2. Go into the frontend folder:
   `cd frontend`
3. Install frontend dependencies:
   `npm install`
4. Copy `.env.local.example` to `.env.local` if you need to change the API URL.
5. Start the frontend:
   `npm run dev`
6. Open:
   `http://127.0.0.1:3000`

By default the frontend calls the Flask API at `http://127.0.0.1:5000` through `NEXT_PUBLIC_API_BASE_URL`.

## Notes

### Phone rendering

Use the authenticated PC browser to download reels and image posts. Both
commands accept an Instagram username or a direct post/reel URL.

```powershell
python -X utf8 scripts/browser_video_download.py <username-or-reel-url> 5 <output-folder>
python -X utf8 scripts/browser_image_download.py <username-or-post-url> 5 <output-folder>
```

Each new download needs a timestamp from the Instagram post page. The downloader
embeds it as MP4 `creation_time` or JPEG EXIF `DateTimeOriginal` in UTC and saves
the permalink and timestamp alongside the media as `<filename>.<ext>.json`.
Transfer that sidecar with the media.

On Termux, install the dependencies and place `reelphone.py`, `branding.py`,
`post_metadata.py`, and `Inter-SemiBold.ttf` together in `~/reelphone/engine`.
Copy each preset's logo pack to `~/reelphone/engine/assets`, keeping the pack's
directory layout. Place the PC's `segoeui.ttf` beside the scripts for matching
regular text. Use `sed -i 's/\r$//' *.py` after copying from Windows.

```bash
pkg install ffmpeg python python-numpy python-pillow
python -m pip install imageio-ffmpeg piexif
cd ~/reelphone/engine
export BRAND_LOGO_PACKS_DIR="$PWD/assets"
python reelphone.py ../in/source.mp4 epicmemeOclock ../out/branded.mp4
python reelphone.py ../in/source.jpg sandy_dumps_here ../out/wallpaper.jpg
```

The phone renders the video or JPEG locally and carries the original date and
sidecar into the output. Horizontal flip covers the entire source before
branding. Use `--no-hflip` to disable it on the phone, or set `hflip: false`
in the Studio's branding config.

### Local storage

- Downloaded videos go to `downloaded_reels/`.
- Branded outputs go to `branded_videos/`.
- `download_history.json` records which shortcodes have been downloaded so profile crawls can skip them. Wiped automatically when "Delete All Videos" is clicked.
