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

## Automated media pipeline

Run from the repository root with Python dependencies, Chrome, FFmpeg/ffprobe,
Git, and OpenSSH installed on the PC. Use the saved Instagram session from the
browser downloader above. Set up the Termux renderer and preset assets as
described above. Termux also needs `sshd`, `flock`, and the
`termux-wake-lock` and `termux-wake-unlock` commands. The PC needs Git push
credentials for `Swotboysandy/memepageassets`.

```powershell
python -X utf8 scripts/pipeline.py --accounts memezar,daquan --count 20 --preset epicmemeOclock
```

The count is per account. The pipeline downloads reels and their original
Instagram timestamps, sends them to Termux, renders one at a time, and collects
verified files under `branded_videos/`. It appends the videos to `vid/` on the
asset repository's `master` branch, regenerates `manifest.json` and
`keys.json` and `dates.json`, and polls Vercel for every new video. It downloads
a random sample and compares SHA-256 checksums with the local files.

`--media` defaults to `reels`. Use `--media images` for image posts or
`--media both` for both media types. Images use the browser image downloader
and the Termux wallpaper renderer. Set up image publishing credentials and
the preset's image host in `scripts/pipeline_hosts.json`.

```powershell
python -X utf8 scripts/pipeline.py --accounts skysparxx --media images --count 3 --preset sandy_dumps_here
python -X utf8 scripts/pipeline.py --backfill-dates
```

Image publishing assigns consecutive `img (N).jpg` names. The image host keeps
the highest assigned number in `image-sequence.json` so deleting an image does
not free its number. Set `blockedSourceAccounts` in
`scripts/pipeline_hosts.json` to reject Instagram sources at publish time.

The backfill regenerates and verifies the sidecars on every configured host.
`dates.json` maps each filename with a known original post date to an ISO 8601
timestamp. Files with unknown original dates are omitted.

Use the same accounts, media, count, and preset to run one stage against the saved batch.

```powershell
python -X utf8 scripts/pipeline.py --accounts memezar,daquan --count 20 --preset epicmemeOclock --only download
python -X utf8 scripts/pipeline.py --accounts memezar,daquan --count 20 --preset epicmemeOclock --only upload
python -X utf8 scripts/pipeline.py --accounts memezar,daquan --count 20 --preset epicmemeOclock --only render
python -X utf8 scripts/pipeline.py --accounts memezar,daquan --count 20 --preset epicmemeOclock --only collect
python -X utf8 scripts/pipeline.py --accounts memezar,daquan --count 20 --preset epicmemeOclock --only publish
python -X utf8 scripts/pipeline.py --accounts memezar,daquan --count 20 --preset epicmemeOclock --only verify
```

Use `--skip-download`, `--skip-upload`, `--skip-render`, `--skip-collect`,
`--skip-publish`, or `--skip-verify` to omit individual stages. The default
phone is `u0@192.168.29.2` on port `8022` with the key
`C:/Users/sunny/.ssh/termux_phone`. Use `--phone`, `--phone-port`, and
`--phone-key` if those change. Use `--verify-timeout` to extend the default
15-minute deployment wait.

If the phone drops off Wi-Fi or Android stops Termux, reconnect it, open
Termux, and run `sshd` if needed. Then rerun the same pipeline command.
Keep `.pipeline/` intact. It holds the selected reels, downloads, checkpoints,
and a private asset checkout. The pipeline checks for completed phone files
after a disconnect and retries interrupted renders serially. Use a new
`--state-dir` to select a fresh batch for the same accounts, count, and preset
after finishing the current one.
