"""Download post images from an Instagram profile using the logged-in browser.

Instagram's graphql API now redirects to the homepage regardless of session, so
Instaloader can no longer fetch media. The browser session still works, so this
drives SeleniumBase UC mode: scroll the profile, open each post, read the <img>
source straight from the DOM, then fetch the bytes with the browser's cookies.

Usage:
    python scripts/browser_image_download.py <username> [max_posts] [out_dir]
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
    want = int(sys.argv[2]) if len(sys.argv) > 2 else 30
    direct = target.startswith("https://www.instagram.com/")
    out_dir = sys.argv[3] if len(sys.argv) > 3 else os.path.join(
        app.DOWNLOAD_FOLDER, "singles" if direct else f"{target}-images")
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
        links = [target] if direct else browser_media.collect_links(driver, target, want, "post")
        print(f"found {len(links)} posts", flush=True)
        failures = 0
        for link in links:
            try:
                status, _ = browser_media.download_images(driver, jar, link, out_dir)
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
