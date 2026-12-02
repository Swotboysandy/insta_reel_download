"""Run the browser to Termux to asset repository to Vercel media pipeline."""
import argparse
import hashlib
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from branding import BRAND_DEFAULTS, BRAND_PRESETS
from post_metadata import original_post_metadata, read_post_metadata, write_post_metadata
from write_keys_sidecar import key_for

STAGES = ("download", "upload", "render", "collect", "publish", "verify")
HOST_CONFIG = json.loads(Path(__file__).with_name("pipeline_hosts.json").read_text(encoding="utf-8"))

IMAGE_PROBE = """
import json, sys
from PIL import Image, ImageOps
with Image.open(sys.argv[1]) as image:
    image.load()
    print(json.dumps([image.format, ImageOps.exif_transpose(image).size,
                      image.getexif().get_ifd(34665).get(36867)]))
"""


def asset_host(args, media):
    routes = HOST_CONFIG["routes"].get(args.preset.lower(), {})
    name = routes.get(media, HOST_CONFIG["defaultReels"] if media == "reels" else None)
    if name is None:
        raise ValueError(f"No {media} host configured for publishing preset {args.preset}")
    host = dict(HOST_CONFIG["hosts"][name])
    if media == "reels":
        if args.assets_branch:
            host["branch"] = args.assets_branch
        if args.vercel_url:
            host["videoBaseUrl"] = f"{args.vercel_url.rstrip('/')}/{host['directory']}"
    return host


def post_date(path, *, use_sidecar=True):
    try:
        metadata = read_post_metadata(path) if use_sidecar else None
    except (ValueError, KeyError, TypeError, AttributeError):
        metadata = None
    if metadata:
        return metadata["original_post_date"]
    if path.suffix.lower() != ".mp4":
        return None
    # Instaloader's original download names encode post.date_utc (app.py).
    match = re.fullmatch(r"(\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)_UTC_branded", path.stem)
    try:
        if match:
            return datetime.strptime(match[1], "%Y-%m-%d_%H-%M-%S").isoformat() + "Z"
        # branding._encode_brand writes creation_time from the source date sidecar.
        tags = json.loads(run(probe_args(path), capture=True, timeout=60))["format"].get("tags", {})
        if stamp := tags.get("creation_time"):
            return original_post_metadata("", stamp)["original_post_date"]
    except (ValueError, subprocess.CalledProcessError):
        pass
    return None


def log(message):
    print(message, flush=True)


class PhoneUnavailable(RuntimeError):
    pass


def run(args, *, cwd=ROOT, capture=False, timeout=None):
    result = subprocess.run(
        args, cwd=cwd, check=True, stdout=subprocess.PIPE if capture else None,
        stderr=None, text=True, encoding="utf-8", timeout=timeout,
        env={**os.environ, "MSYS_NO_PATHCONV": "1", "GIT_TERMINAL_PROMPT": "0"},
    )
    return result.stdout.strip() if capture else None


def write_json(path, value):
    pending = path.with_suffix(".pending")
    with pending.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(path)


@contextmanager
def exclusive(path):
    """Release the OS lock automatically even if the process is killed."""
    with path.open("a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def ensure_metadata(path, metadata):
    try:
        saved = read_post_metadata(path)
    except (ValueError, KeyError, TypeError):
        saved = None
    if saved != metadata:
        write_post_metadata(path, metadata)


def shortcode(url):
    parsed = urlsplit(url)
    match = re.fullmatch(r"/(?:[\w.]+/)?(?:reel|p|tv)/([\w-]+)/?", parsed.path, re.ASCII)
    if parsed.scheme != "https" or parsed.netloc not in {"instagram.com", "www.instagram.com"} or not match:
        raise ValueError(f"Unexpected Instagram permalink {url}")
    return match[1]


def check_source_account(url, selected_accounts=()):
    shortcode(url)
    parts = urlsplit(url).path.strip("/").split("/")
    accounts = {account.lower() for account in selected_accounts}
    if len(parts) == 3:
        accounts.add(parts[0].lower())
    blocked = accounts.intersection(account.lower() for account in HOST_CONFIG["blockedSourceAccounts"])
    if blocked:
        raise ValueError(f"Blocked Instagram source: {', '.join(sorted(blocked))}")


def image_sequence_number(name):
    match = re.fullmatch(r"img \(([1-9][0-9]*)\)\.jpg", name)
    return int(match[1]) if match else 0


def probe_args(path):
    return [
        "ffprobe", "-v", "error", "-show_entries",
        "stream=codec_type,width,height:format=duration:format_tags=creation_time,comment",
        "-of", "json", str(path),
    ]


def validate(probe, metadata, *, source_hash=None):
    info = json.loads(probe)
    streams = info["streams"]
    videos = [s for s in streams if s["codec_type"] == "video"]
    duration = float(info["format"]["duration"])
    if len(videos) != 1 or not math.isfinite(duration) or duration <= 0:
        raise ValueError("Expected one video stream with a positive finite duration")
    width, height = videos[0]["width"], videos[0]["height"]
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid video dimensions {width}x{height}")
    if source_hash:
        expected = BRAND_DEFAULTS["target_width"], BRAND_DEFAULTS["target_height"]
        if (width, height) != expected or not any(s["codec_type"] == "audio" for s in streams):
            raise ValueError(f"Expected {expected[0]}x{expected[1]} video with audio")
    tags = info["format"].get("tags", {})
    actual = original_post_metadata(metadata["source_url"], tags["creation_time"])
    if actual != metadata:
        raise ValueError("Embedded creation_time does not match the original post date")
    if source_hash and tags.get("comment") != f"instalaz_key={source_hash[:32]}":
        raise ValueError("instalaz_key does not match the original source")


class Counts:
    def __init__(self, stage):
        self.stage = stage
        self.values = dict(ok=0, failed=0, skipped=0)

    def record(self, status, item, detail=""):
        self.values[status] += 1
        if isinstance(detail, subprocess.CalledProcessError):
            detail = f"{Path(detail.cmd[0]).name} exited with code {detail.returncode}"
        elif isinstance(detail, subprocess.TimeoutExpired):
            detail = f"{Path(detail.cmd[0]).name} timed out after {detail.timeout}s"
        log(f"{self.stage} {status} {item}{' - ' + str(detail) if detail else ''}")

    def summary(self):
        log(f"{self.stage.upper()} " + " ".join(f"{k}={v}" for k, v in self.values.items()))


class Pipeline:
    def __init__(self, args, directory, media, host):
        self.args = args
        self.image = media == "images"
        self.extension = ".jpg" if self.image else ".mp4"
        self.host = host
        self.base_url = host["baseUrl" if self.image else "videoBaseUrl"].rstrip("/")
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.state_file = directory / "state.json"
        self.state = (json.loads(self.state_file.read_text(encoding="utf-8"))
                      if self.state_file.exists() else {"batches": {}, "items": {}})
        batch_id = f"{args.preset}:{args.count}:{','.join(sorted(args.accounts))}"
        self.accounts = self.state["batches"].setdefault(batch_id, {})
        self.sources = directory / "sources"
        self.sources.mkdir(exist_ok=True)
        self.assets = directory / "assets"
        self.outputs = directory / "renders" if self.image else ROOT / "branded_videos"
        self.outputs.mkdir(exist_ok=True)
        # Native Windows OpenSSH accepts drive-letter paths in explicit argv.
        native = Path(os.environ.get("WINDIR", "C:/Windows")) / "System32/OpenSSH"
        self.ssh = str(native / "ssh.exe") if os.name == "nt" and (native / "ssh.exe").is_file() else "ssh"
        self.scp = str(native / "scp.exe") if os.name == "nt" and (native / "scp.exe").is_file() else "scp"
        self.ssh_options = [
            "-i", args.phone_key, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
        ]

    def save(self):
        write_json(self.state_file, self.state)

    def items(self):
        links = {}
        for account in self.args.accounts:
            selected = self.accounts.get(account, {} if self.image else [])
            if self.image:
                for url, codes in selected.items():
                    links.update(dict.fromkeys(codes, url))
            else:
                links.update({shortcode(url): url for url in selected})
        for code, url in links.items():
            source = self.state["items"].setdefault(code, {})
            name = f"{self.args.preset}-{code}_branded{self.extension}"
            yield code, url, source, source.setdefault("renders", {}).setdefault(name, {}), name

    def require_batch(self):
        missing = [account for account in self.args.accounts if account not in self.accounts
                   or (self.image and not all(self.accounts[account].values()))]
        if missing:
            raise ValueError(f"Download must select a batch for {', '.join(missing)} first")

    def collected(self, render, name):
        local = self.outputs / name
        return bool(render.get("sha256") and local.is_file() and digest(local) == render["sha256"])

    def each(self, counts, operation):
        self.require_batch()
        items = list(self.items())
        for index, item in enumerate(items, 1):
            label = f"[{index}/{len(items)}] {item[0]}"
            try:
                status, detail = operation(*item)
                counts.record(status, label, detail)
            except PhoneUnavailable as exc:
                counts.record("failed", label, exc)
                for remaining in items[index:]:
                    counts.record("skipped", remaining[0], "phone unavailable")
                break
            except Exception as exc:
                counts.record("failed", label, exc)

    def download(self, counts):
        items = list(self.items())
        complete = all(account in self.accounts for account in self.args.accounts)
        if self.image and complete:
            complete = all(all(self.accounts[account].values()) for account in self.args.accounts)
        if complete and all(self.downloaded(code, source)
                            for code, _, source, _, _ in items):
            for code, _, _, _, _ in items:
                counts.record("skipped", code, "already downloaded")
            return

        import app
        import browser_media

        loader = app.get_logged_in_loader()
        if loader is None:
            raise RuntimeError("No Instagram session. Check IG_USERNAME and the saved session")
        cookies = browser_media.cookie_dicts(loader)
        jar = {cookie["name"]: cookie["value"] for cookie in cookies}
        driver = app._create_driver()
        try:
            if not browser_media.sign_in(driver, cookies):
                raise RuntimeError("Instagram rejected the saved session")
            if self.image:
                self.download_images(driver, jar, browser_media, counts)
                return
            for account in self.args.accounts:
                if account in self.accounts:
                    continue
                links = browser_media.collect_links(driver, account, self.args.count, "reel")
                if not links:
                    counts.record("failed", account, "browser found no reels")
                    continue
                for url in links:
                    shortcode(url)
                self.accounts[account] = links
                self.save()
                log(f"download selected {len(links)} reels for @{account}")

            def fetch(code, url, source, _render, _name):
                if self.downloaded(code, source):
                    return "skipped", source["metadata"]["original_post_date"]
                status, path = browser_media.download_video(driver, jar, url, str(self.sources))
                if status not in {"ok", "skip"}:
                    raise RuntimeError(status)
                metadata = read_post_metadata(path)
                if not metadata or shortcode(metadata["source_url"]) != code:
                    raise ValueError("Original Instagram post metadata missing or mismatched")
                validate(run(probe_args(path), capture=True, timeout=60), metadata)
                checksum = digest(Path(path))
                if source.get("sha256", checksum) != checksum:
                    raise ValueError("Downloaded source changed since it was recorded")
                source.update(metadata=metadata, sha256=checksum)
                self.save()
                return ("ok" if status == "ok" else "skipped"), metadata["original_post_date"]

            for item in self.items():
                try:
                    status, detail = fetch(*item)
                    counts.record(status, item[0], detail)
                except Exception as exc:
                    counts.record("failed", item[0], exc)
        finally:
            driver.quit()

    def download_images(self, driver, jar, browser_media, counts):
        for account in self.args.accounts:
            if account not in self.accounts:
                links = browser_media.collect_links(driver, account, self.args.count, "post")
                if not links:
                    counts.record("failed", account, "browser found no image post links")
                    continue
                for url in links:
                    shortcode(url)
                self.accounts[account] = dict.fromkeys(links, [])
                self.save()
            for url, codes in self.accounts[account].items():
                if codes and all(self.downloaded(code, self.state["items"][code]) for code in codes):
                    for code in codes:
                        counts.record("skipped", code, "already downloaded")
                    continue
                try:
                    paths = []
                    status, _ = browser_media.download_images(driver, jar, url, str(self.sources), paths=paths)
                    if status not in {"ok", "skip"} or not paths:
                        raise ValueError(status)
                    selected = []
                    for filename in paths:
                        path = Path(filename)
                        code = path.stem
                        metadata = read_post_metadata(path)
                        if not metadata or shortcode(metadata["source_url"]) != shortcode(url):
                            raise ValueError("Original Instagram post metadata missing or mismatched")
                        checksum = digest(path)
                        source = self.state["items"].setdefault(code, {})
                        if source.get("sha256", checksum) != checksum:
                            raise ValueError(f"Downloaded source changed: {code}")
                        image_format, size, date = json.loads(run(self.media_probe(path), capture=True, timeout=60))
                        if image_format != "JPEG" or date != self.exif_date(metadata):
                            raise ValueError(f"Expected a JPEG with the original post date: {code}")
                        source.update(metadata=metadata, sha256=checksum, size=size)
                        selected.append(code)
                    self.accounts[account][url] = selected
                    self.save()
                    for code in selected:
                        counts.record("ok" if status == "ok" else "skipped", code,
                                      self.state["items"][code]["metadata"]["original_post_date"])
                except Exception as exc:
                    counts.record("failed", url, exc)

    def downloaded(self, code, source):
        local = self.sources / f"{code}{self.extension}"
        if not source.get("sha256") or not local.is_file() or digest(local) != source["sha256"]:
            return False
        ensure_metadata(local, source["metadata"])
        return True

    def ssh_run(self, command, *, capture=False, timeout=90):
        return run([self.ssh, *self.ssh_options, "-p", str(self.args.phone_port),
                    self.args.phone, command], capture=capture, timeout=timeout)

    def reach_phone(self):
        delays = (0, 3, 8, 20)
        for attempt, delay in enumerate(delays, 1):
            if delay:
                log(f"Phone SSH unavailable. Retrying in {delay}s ({attempt}/{len(delays)})")
                time.sleep(delay)
            try:
                self.ssh_run("true", timeout=15)
                return
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                last_error = exc
        raise PhoneUnavailable(
            f"Phone SSH unavailable at {self.args.phone}:{self.args.phone_port}"
        ) from last_error

    def transfer(self, source, destination):
        run([self.scp, *self.ssh_options, "-P", str(self.args.phone_port),
             str(source), str(destination)], timeout=600)

    def upload(self, code, _url, source, render, name):
        if self.collected(render, name):
            return "skipped", "verified render already collected"
        local = self.sources / f"{code}{self.extension}"
        if not local.is_file() or not source.get("sha256"):
            raise ValueError("download prerequisite missing")
        if digest(local) != source["sha256"] or read_post_metadata(local) != source["metadata"]:
            raise ValueError("Local source or date sidecar differs from the recorded download")
        self.reach_phone()
        # Stage the sidecar with explicit LF line endings. Never rewrite media bytes.
        sidecar = self.sources / f"{code}.upload.json"
        write_json(sidecar, source["metadata"])
        remote_dir = "reelphone/in"
        remote = f"{remote_dir}/{local.name}"
        files = {
            remote: (local, source["sha256"]),
            f"{remote}.json": (sidecar, digest(sidecar)),
        }
        expected = {f"{checksum}  {path}" for path, (_, checksum) in files.items()}

        def hashes():
            return set(self.ssh_run(
                f"cd ~ && for f in {remote} {remote}.json; do "
                'if test -f "$f"; then sha256sum "$f"; fi; done', capture=True
            ).splitlines())
        try:
            existing = hashes()
            status = "skipped"
            if existing != expected:
                self.ssh_run(f"cd ~ && mkdir -p {remote_dir}")
                for path, (local_file, checksum) in files.items():
                    if f"{checksum}  {path}" not in existing:
                        temporary = f"{path}.{os.getpid()}.part"
                        self.transfer(local_file, f"{self.args.phone}:{temporary}")
                        self.ssh_run(f"cd ~ && mv {temporary} {path}")
                if hashes() != expected:
                    raise ValueError("Uploaded files failed SHA-256 verification")
                status = "ok"
            source["uploaded"] = True
            self.save()
            return status, "source and date sidecar verified on phone"
        finally:
            sidecar.unlink(missing_ok=True)

    def media_probe(self, path):
        return [sys.executable, "-c", IMAGE_PROBE, str(path)] if self.image else probe_args(path)

    def phone_probe(self, path):
        return shlex.join(["python", "-c", IMAGE_PROBE, path] if self.image else probe_args(path))

    @staticmethod
    def exif_date(metadata):
        return datetime.fromisoformat(metadata["original_post_date"].replace("Z", "+00:00")).strftime(
            "%Y:%m:%d %H:%M:%S")

    def validate_render(self, probe, source):
        if self.image:
            image_format, size, date = json.loads(probe)
            if (image_format, size, date) != ("JPEG", source["size"], self.exif_date(source["metadata"])):
                raise ValueError("JPEG dimensions or embedded original post date differ from the source")
        else:
            validate(probe, source["metadata"], source_hash=source["sha256"])

    def render(self, code, _url, source, render, name):
        if self.collected(render, name):
            return "skipped", "verified render already collected"
        if not source.get("uploaded"):
            raise ValueError("upload prerequisite missing")
        self.reach_phone()
        out = f"out/{name}"
        # The phone-wide lock also serializes against an orphaned SSH render.
        probe = self.phone_probe(out)
        pending = f"out/.pending-{name}"
        preset = shlex.quote(self.args.preset)
        input_path = f"in/{code}{self.extension}"
        # Invalidate stale image renders if the input or its original date changed.
        reuse = (f" && cmp -s {input_path}.json {out}.json && "
                 f'test "$(cat {out}.source 2>/dev/null)" = {source["sha256"]}') if self.image else ""
        remember = f'printf "%s\\n" {source["sha256"]} > {out}.source' if self.image else ""
        command = f"""
set -eu
cd "$HOME/reelphone"
for tool in flock ffprobe python termux-wake-lock termux-wake-unlock; do
    command -v "$tool" >/dev/null || {{ echo "Missing Termux tool $tool" >&2; exit 1; }}
done
mkdir -p out
exec 9>.pipeline-render.lock
flock -w 1800 9
if test -f {out}{reuse}; then
    if {probe} >/dev/null; then
        printf 'skipped\n'
        sha256sum {out}
        {probe}
        exit
    fi
    mv {out} {out}.rejected
fi
printf '%s  %s\n' {source["sha256"]} {input_path} | sha256sum -c >&2
test -s {input_path}.json
termux-wake-lock >&2
trap 'termux-wake-unlock >&2' EXIT
cd engine
export BRAND_LOGO_PACKS_DIR="$PWD/assets"
rm -f ../{pending} ../{pending}.json
python reelphone.py ../{input_path} {preset} ../{pending} >&2
cd ..
{self.phone_probe(pending)} >/dev/null
mv {pending}.json {out}.json
mv {pending} {out}
{remember}
printf 'ok\n'
sha256sum {out}
{probe}
"""
        log(f"render checking or rendering {name} on Termux")
        status, checksum_line, probe_json = self.ssh_run(command, capture=True, timeout=3600).split("\n", 2)
        checksum = checksum_line.split()[0]
        try:
            self.validate_render(probe_json, source)
        except (ValueError, KeyError) as exc:
            self.reach_phone()
            self.ssh_run(
                f'cd "$HOME/reelphone" && flock -w 30 .pipeline-render.lock sh -c '
                + shlex.quote(f"printf '%s  %s\\n' {checksum} {out} | sha256sum -c && "
                              f"mv {out} {out}.rejected")
            )
            raise ValueError(f"Rejected phone render: {exc}") from exc
        render["rendered"] = True
        render["phone_sha256"] = checksum
        self.save()
        return status, "JPEG dimensions and EXIF verified on phone" if self.image else "ffprobe verified the phone output"

    def collect(self, _code, _url, source, render, name):
        if not render.get("rendered"):
            raise ValueError("render prerequisite missing")
        final = self.outputs / name
        if self.collected(render, name):
            ensure_metadata(final, source["metadata"])
            return "skipped", "local SHA-256 matches verified render"
        self.reach_phone()
        pending = final.with_suffix(f".part{self.extension}")
        remote = f"reelphone/out/{name}"
        expected = self.ssh_run(f"cd ~ && sha256sum {remote}", capture=True).split()[0]
        if render.get("phone_sha256", expected) != expected:
            raise ValueError("Phone output changed since it was verified")
        if final.is_file() and digest(final) == expected:
            candidate = final
            status = "skipped"
        else:
            self.transfer(f"{self.args.phone}:{remote}", pending)
            candidate = pending
            status = "ok"
        try:
            if digest(candidate) != expected:
                raise ValueError("Collected file differs from phone output")
            self.validate_render(run(self.media_probe(candidate), capture=True, timeout=60), source)
            if candidate == pending:
                pending.replace(final)
            write_post_metadata(final, source["metadata"])
            render["sha256"] = expected
            self.save()
            return status, "local media and SHA-256 verified"
        finally:
            pending.unlink(missing_ok=True)

    def git(self, *args, capture=False, timeout=900):
        return run(["git", *args], cwd=self.assets, capture=capture, timeout=timeout)

    def publish(self, counts):
        self.require_batch()
        pending = []
        for _, url, source, render, name in self.items():
            local = self.outputs / name
            accounts = (account for account in self.args.accounts
                        if url in self.accounts.get(account, ()))
            try:
                check_source_account(source["metadata"]["source_url"], accounts)
            except (KeyError, ValueError) as exc:
                counts.record("failed", name, exc)
                continue
            if not render.get("sha256"):
                counts.record("failed", name, "collect prerequisite missing")
            elif render.get("published"):
                counts.record("skipped", name, "push already verified")
            elif not local.is_file() or digest(local) != render["sha256"]:
                counts.record("failed", name, "local render missing or changed")
            else:
                pending.append((name, local, source, render))
        if counts.values["failed"]:
            for name, _, _, _ in pending:
                counts.record("skipped", name, "another render failed the publish checks")
            return
        try:
            self.publish_batch(pending)
        except Exception as exc:
            for name in [item[0] for item in pending] or ["asset repository"]:
                counts.record("failed", name, exc)
            return
        for name, _, _, render in pending:
            counts.record("ok", name, f'confirmed on origin/{self.host["branch"]} at {render["published"][:12]}')

    def publish_batch(self, pending):
        branch = self.host["branch"]
        repo = self.host["repo"]
        folder = self.host["directory"]
        if not (self.assets / ".git").exists():
            # Clone into a temporary checkout so an interrupted clone is safe to retry.
            log(f"publish cloning {repo}/{branch}")
            with tempfile.TemporaryDirectory(dir=self.directory, prefix="assets-cloning-") as staging:
                checkout = Path(staging) / "checkout"
                run(["git", "clone", "--progress", "--depth", "1", "--branch", branch,
                     repo, str(checkout)], timeout=900)
                checkout.rename(self.assets)
        if self.git("remote", "get-url", "origin", capture=True) != repo:
            raise ValueError("Unexpected origin in pipeline asset checkout")
        remote_ref = f"refs/remotes/origin/{branch}"
        self.git("fetch", "--depth", "1", "origin", f"+refs/heads/{branch}:{remote_ref}")
        # This checkout belongs to the pipeline. Rebuild any unpushed transaction
        # from the remote tip and the verified local renders.
        self.git("reset", "--hard", remote_ref)
        media_dir = self.assets / folder
        media_dir.mkdir(exist_ok=True)
        manifest_path = media_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else []
        # An interrupted transaction may have left untracked files in this
        # checkout. Include only files from the remote tip or this transaction.
        tracked = set(self.git("ls-files", "-z", "--", folder, capture=True).split("\0"))
        suffixes = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"} if self.image else {".mp4"}
        files = {Path(path).name for path in tracked if Path(path).parent == Path(folder)
                 and Path(path).suffix.lower() in suffixes}
        staged = [f"{folder}/{name}" for name in ("manifest.json", "keys.json", "dates.json")]
        keys_path = media_dir / "keys.json"
        keys = json.loads(keys_path.read_text(encoding="utf-8")) if keys_path.exists() else {}
        keys = {name: key for name, key in keys.items() if name in files}
        sequence_path = media_dir / "image-sequence.json"
        if self.image:
            high_water = (json.loads(sequence_path.read_text(encoding="utf-8"))["lastAssigned"]
                          if f"{folder}/{sequence_path.name}" in tracked else 0)
            high_water = max(high_water, max(map(image_sequence_number, files | set(manifest)), default=0))
            image_names = {key: name for name, key in keys.items() if image_sequence_number(name)}
        published = []
        for name, local, source, _ in pending:
            metadata = read_post_metadata(local)
            if metadata != source["metadata"]:
                raise ValueError(f"Local post sidecar differs from the recorded source: {name}")
            check_source_account(metadata["source_url"])
            if self.image:
                key = source["sha256"][:32]
                if key not in image_names:
                    high_water += 1
                    image_names[key] = f"img ({high_water}).jpg"
                name = image_names[key]
                keys[name] = key
            public = media_dir / name
            if name in files:
                if digest(public) != digest(local):
                    raise ValueError(f"Different file already published as {name}")
            else:
                temporary = public.with_suffix(".part")
                shutil.copyfile(local, temporary)
                temporary.replace(public)
                files.add(name)
            write_post_metadata(public, metadata)
            staged.extend((f"{folder}/{name}", f"{folder}/{name}.json"))
            published.append(name)
        if self.image and pending:
            write_json(sequence_path, {"lastAssigned": high_water})
            staged.append(f"{folder}/{sequence_path.name}")
        ordered = list(dict.fromkeys(name for name in manifest if name in files))
        ordered.extend(sorted(files.difference(ordered)))
        write_json(manifest_path, ordered)
        dates_path = media_dir / "dates.json"
        dates = json.loads(dates_path.read_text(encoding="utf-8")) if dates_path.exists() else {}
        dates = {name: date for name, date in dates.items() if name in files}
        for name in sorted(files):
            path = media_dir / name
            # Ignore untracked sidecars left by interrupted transactions.
            if f"{folder}/{name}.json" in tracked or f"{folder}/{name}.json" in staged:
                date = post_date(path)
            else:
                date = dates.get(name) or post_date(path, use_sidecar=False)
            if date:
                dates[name] = date
            if not self.image and (key := key_for(str(path))):
                keys[name] = key
        for name in published:
            if name not in keys:
                raise ValueError(f"Cannot publish {name} without its instalaz_key")
        write_json(keys_path, keys)
        write_json(dates_path, dates)
        self.git("add", "--", *staged)
        if self.git("diff", "--cached", "--name-only", capture=True):
            self.git("commit", "-m", "Publish verified Termux media and original post dates")
            self.git("push", "origin", f"HEAD:refs/heads/{branch}")
        commit = self.git("rev-parse", "HEAD", capture=True)
        advertised = self.git("ls-remote", "--exit-code", "origin", f"refs/heads/{branch}", capture=True)
        if advertised.split()[0] != commit:
            raise RuntimeError("Asset origin moved during publishing. Rerun to reconcile remote files")
        for (_, _, _, render), name in zip(pending, published):
            render["published"] = commit
            if self.image:
                render["published_name"] = name
        self.save()

    def verify_dates(self):
        folder = self.assets / self.host["directory"]
        if not (folder / "dates.json").is_file():
            raise ValueError("Publish the dates sidecar before verifying it")
        expected = {name: json.loads((folder / name).read_text(encoding="utf-8"))
                    for name in ("manifest.json", "dates.json")}
        deadline = time.monotonic() + self.args.verify_timeout
        while True:
            try:
                for name, value in expected.items():
                    with urlopen(f"{self.base_url}/{name}", timeout=20) as response:
                        if json.load(response) != value:
                            raise ValueError(f"Vercel {name} differs from the published checkout")
                break
            except (OSError, ValueError, HTTPException):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(min(10, max(0, deadline - time.monotonic())))
        log(f"{self.base_url}/dates.json verified: "
            f'{len(expected["dates.json"])}/{len(expected["manifest.json"])} dated')

    def verify(self, counts):
        self.require_batch()
        self.verify_dates()
        pending = {}
        for _, _, _, render, name in self.items():
            if not render.get("published"):
                counts.record("failed", name, "publish prerequisite missing")
            elif render.get("verified"):
                counts.record("skipped", name, "Vercel previously verified")
            else:
                local = self.outputs / name
                if not local.is_file() or digest(local) != render["sha256"]:
                    counts.record("failed", name, "verified local copy missing or changed")
                else:
                    pending[render.get("published_name", name)] = (local.stat().st_size, render)
        if not pending:
            return
        unassigned = [name for name, (_, render) in pending.items() if "verify_sample" not in render]
        if unassigned:
            sample = set(random.sample(unassigned, min(self.args.sample, len(unassigned))))
            for name in unassigned:
                pending[name][1]["verify_sample"] = name in sample
            self.save()
        deadline = time.monotonic() + self.args.verify_timeout
        while pending:
            errors = {}
            for name, (size, render) in list(pending.items()):
                sampled = render["verify_sample"]
                try:
                    url = f"{self.base_url}/{quote(name)}"
                    headers = {"Accept-Encoding": "identity"}
                    if not sampled:
                        headers["Range"] = "bytes=0-0"
                    with urlopen(Request(url, headers=headers), timeout=20) as response:
                        if not response.headers.get("Content-Type", "").startswith("image/" if self.image else "video/"):
                            raise ValueError("Vercel returned an unexpected media type")
                        if sampled:
                            checksum = hashlib.sha256()
                            served = 0
                            for chunk in iter(lambda: response.read(1024 * 1024), b""):
                                served += len(chunk)
                                checksum.update(chunk)
                            if served != size:
                                raise ValueError(f"Vercel served {served} bytes, local copy has {size}")
                            if checksum.hexdigest() != render["sha256"]:
                                raise ValueError("Vercel SHA-256 differs from the local render")
                        elif not response.read(1):
                            raise ValueError("Vercel sent an empty media response")
                except (OSError, ValueError, HTTPException) as exc:
                    errors[name] = str(exc)
                else:
                    render["verified"] = True
                    self.save()
                    del pending[name]
                    counts.record("ok", name, "Vercel SHA-256 matched" if sampled else "Vercel serves media")
            if not pending:
                return
            if time.monotonic() >= deadline:
                for name, error in errors.items():
                    counts.record("failed", name, error)
                return
            log(f"verify waiting for Vercel ({len(pending)} pending) - {next(iter(errors.values()))}")
            time.sleep(min(10, max(0, deadline - time.monotonic())))


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accounts", help="Comma-separated Instagram usernames")
    parser.add_argument("--count", type=int, default=20, help="Posts per account per selected media type")
    parser.add_argument("--preset", choices=BRAND_PRESETS)
    parser.add_argument("--media", choices=("reels", "images", "both"), default="reels")
    parser.add_argument("--backfill-dates", action="store_true", help="Publish and verify sidecars on all configured hosts")
    parser.add_argument("--only", choices=STAGES, help="Run a single stage")
    for stage in STAGES:
        parser.add_argument(f"--skip-{stage}", action="store_true")
    parser.add_argument("--state-dir", type=Path, default=ROOT / ".pipeline")
    parser.add_argument("--phone", default="u0@192.168.29.2")
    parser.add_argument("--phone-port", type=int, default=8022)
    parser.add_argument("--phone-key", default="C:/Users/sunny/.ssh/termux_phone")
    parser.add_argument("--assets-branch")
    parser.add_argument("--vercel-url")
    parser.add_argument("--verify-timeout", type=int, default=900)
    parser.add_argument("--sample", type=int, default=3)
    args = parser.parse_args()
    if not args.backfill_dates and (not args.accounts or not args.preset):
        parser.error("--accounts and --preset are required for media runs")
    if args.backfill_dates and (args.accounts or args.preset or args.only or
                               any(getattr(args, f"skip_{stage}") for stage in STAGES)):
        parser.error("--backfill-dates runs independently of account and stage options")
    args.accounts = list(dict.fromkeys(account.strip().lower() for account in args.accounts.split(","))) if args.accounts else []
    if any(not re.fullmatch(r"[a-z0-9_.]{1,30}", account) for account in args.accounts):
        parser.error("--accounts must contain valid Instagram usernames")
    if min(args.count, args.verify_timeout, args.sample) < 1:
        parser.error("--count, --verify-timeout and --sample must be positive")
    if args.only and any(getattr(args, f"skip_{stage}") for stage in STAGES):
        parser.error("--only and --skip-* cannot be combined")
    return args


def main():
    args = parse_args()
    directory = args.state_dir.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with exclusive(directory / "lock"):
            if args.backfill_dates:
                failed = False
                for name, host in HOST_CONFIG["hosts"].items():
                    media = "images" if "baseUrl" in host else "reels"
                    checkout = directory / ("images" if media == "images" else ".")
                    try:
                        pipeline = Pipeline(args, checkout, media, host)
                        pipeline.publish_batch([])
                        pipeline.verify_dates()
                    except Exception as exc:
                        log(f"{name} backfill failed: {exc}")
                        failed = True
                return int(failed)
            kinds = ("reels", "images") if args.media == "both" else (args.media,)
            hosts = [asset_host(args, media) for media in kinds]
            results = []
            for media, host in zip(kinds, hosts):
                log(f"Running {media} pipeline")
                workspace = directory / ("images" if media == "images" else ".")
                results.append(run_pipeline(Pipeline(args, workspace, media, host)))
            return max(results)
    except KeyboardInterrupt:
        log("Interrupted. Rerun the same command to resume.")
        return 130
    except Exception as exc:
        log(f"Pipeline stopped: {exc}")
        return 1


def run_pipeline(pipeline):
    args = pipeline.args
    failed = False
    for stage in STAGES:
        counts = Counts(stage)
        try:
            selected = args.only == stage if args.only else not getattr(args, f"skip_{stage}")
            if not selected or failed:
                counts.values["skipped"] = len(list(pipeline.items())) or len(args.accounts)
                log(f"{stage} skipped - {'earlier stage failed' if failed else 'disabled'}")
            elif stage in {"upload", "render", "collect"}:
                pipeline.each(counts, getattr(pipeline, stage))
            else:
                getattr(pipeline, stage)(counts)
        except Exception as exc:
            counts.record("failed", "stage", exc)
        finally:
            counts.summary()
        failed = failed or bool(counts.values["failed"])
    if failed:
        log("Run failed. Fix the reported error and rerun the same command to resume.")
        return 1
    if not args.only and not args.skip_verify:
        pipeline.require_batch()
        if all(render.get("verified") for _, _, _, render, _ in pipeline.items()):
            log("Pipeline verified on Vercel.")
            return 0
        log("Pipeline incomplete. Some selected items have not been verified on Vercel.")
        return 1
    log("Selected stages finished. See counts above.")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.exit(main())
