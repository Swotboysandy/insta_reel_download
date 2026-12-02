"""Download reels/videos from an Instagram profile using the logged-in browser.

Instagram's graphql API returns 401 and redirects to the homepage regardless of
session, so Instaloader cannot fetch media any more. The browser session still
works. Playing a reel makes Chrome request its DASH tracks; those requests are
visible in the performance timeline. Each request is a byte range, so stripping
`bytestart`/`byteend` yields the complete track. Video and audio arrive as
separate tracks and are muxed back together with ffmpeg.

Usage:
    python scripts/browser_video_download.py <username> [max_reels] [out_dir]
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
import browser_media


def main():
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    target = sys.argv[1]
    want = int(sys.argv[2]) if len(sys.argv) > 2 else 20
    direct = target.startswith("https://www.instagram.com/")
    out_dir = sys.argv[3] if len(sys.argv) > 3 else os.path.join(
        app.DOWNLOAD_FOLDER, "singles" if direct else target)
    os.makedirs(out_dir, exist_ok=True)
    loader = app.get_logged_in_loader()
    if not loader:
        raise SystemExit("No Instagram session. Check IG_USERNAME in .env.")
    cookies = browser_media.cookie_dicts(loader)
    jar = {cookie["name"]: cookie["value"] for cookie in cookies}
    driver = app._create_driver()
    try:
        if not browser_media.sign_in(driver, cookies):
            raise SystemExit("Session cookies rejected by Instagram.")
        links = [target] if direct else browser_media.collect_links(driver, target, want, "reel")
        print(f"found {len(links)} reels", flush=True)
        failures = 0
        for link in links:
            try:
                status, _ = browser_media.download_video(driver, jar, link, out_dir)
            except Exception as exc:
                status = f"{type(exc).__name__}: {exc}"
            print(f"{link} {status}", flush=True)
            if status not in {"ok", "skip"}:
                failures += 1
        if failures or not links:
            raise SystemExit(1)
    finally:
        driver.quit()


if __name__ == "__main__":
    main()
