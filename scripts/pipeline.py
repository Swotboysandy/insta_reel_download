"""Run the browser to Termux to asset repository to Vercel reel pipeline."""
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
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from branding import BRAND_DEFAULTS, BRAND_PRESETS
from post_metadata import original_post_metadata, read_post_metadata, write_post_metadata
from write_keys_sidecar import key_for

STAGES = ("download", "upload", "render", "collect", "publish", "verify")
ASSETS = "https://github.com/Swotboysandy/memepageassets.git"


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
    def __init__(self, args, directory):
        self.args = args
        self.directory = directory
        self.state_file = directory / "state.json"
        self.state = (json.loads(self.state_file.read_text(encoding="utf-8"))
                      if self.state_file.exists() else {"batches": {}, "items": {}})
        batch_id = f"{args.preset}:{args.count}:{','.join(sorted(args.accounts))}"
        self.accounts = self.state["batches"].setdefault(batch_id, {})
        self.sources = directory / "sources"
        self.sources.mkdir(exist_ok=True)
        self.assets = directory / "assets"
        self.outputs = ROOT / "branded_videos"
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
        links = {shortcode(url): url for account in self.args.accounts
                 for url in self.accounts.get(account, [])}
        for code, url in links.items():
            source = self.state["items"].setdefault(code, {})
            name = f"{self.args.preset}-{code}_branded.mp4"
            yield code, url, source, source.setdefault("renders", {}).setdefault(name, {}), name

    def require_batch(self):
        missing = [account for account in self.args.accounts if account not in self.accounts]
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

    def downloaded(self, code, source):
        local = self.sources / f"{code}.mp4"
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
        local = self.sources / f"{code}.mp4"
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

    def render(self, code, _url, source, render, name):
        if self.collected(render, name):
            return "skipped", "verified render already collected"
        if not source.get("uploaded"):
            raise ValueError("upload prerequisite missing")
        self.reach_phone()
        out = f"out/{name}"
        # The phone-wide lock also serializes against an orphaned SSH render.
        # Publish the MP4 only after the renderer exits successfully.
        probe = shlex.join(probe_args(out))
        pending = f"out/.pending-{name}"
        preset = shlex.quote(self.args.preset)
        command = f"""
set -eu
cd "$HOME/reelphone"
for tool in flock ffprobe python termux-wake-lock termux-wake-unlock; do
    command -v "$tool" >/dev/null || {{ echo "Missing Termux tool $tool" >&2; exit 1; }}
done
mkdir -p out
exec 9>.pipeline-render.lock
flock -w 1800 9
if test -f {out}; then
    if {probe} >/dev/null; then
        printf 'skipped\n'
        sha256sum {out}
        {probe}
        exit
    fi
    mv {out} {out}.rejected
fi
printf '%s  %s\n' {source["sha256"]} in/{code}.mp4 | sha256sum -c >&2
test -s in/{code}.mp4.json
termux-wake-lock >&2
trap 'termux-wake-unlock >&2' EXIT
cd engine
export BRAND_LOGO_PACKS_DIR="$PWD/assets"
rm -f ../{pending} ../{pending}.json
python reelphone.py ../in/{code}.mp4 {preset} ../{pending} >&2
cd ..
{shlex.join(probe_args(pending))} >/dev/null
mv {pending}.json {out}.json
mv {pending} {out}
printf 'ok\n'
sha256sum {out}
{probe}
"""
        log(f"render checking or rendering {name} on Termux")
        status, checksum_line, probe_json = self.ssh_run(command, capture=True, timeout=3600).split("\n", 2)
        checksum = checksum_line.split()[0]
        try:
            validate(probe_json, source["metadata"], source_hash=source["sha256"])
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
        return status, "ffprobe verified the phone output"

    def collect(self, _code, _url, source, render, name):
        if not render.get("rendered"):
            raise ValueError("render prerequisite missing")
        final = self.outputs / name
        if self.collected(render, name):
            ensure_metadata(final, source["metadata"])
            return "skipped", "local SHA-256 matches verified render"
        self.reach_phone()
        pending = final.with_suffix(".part.mp4")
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
            validate(run(probe_args(candidate), capture=True, timeout=60),
                     source["metadata"], source_hash=source["sha256"])
            if candidate == pending:
                pending.replace(final)
            write_post_metadata(final, source["metadata"])
            render["sha256"] = expected
            self.save()
            return status, "local ffprobe and SHA-256 verified"
        finally:
            pending.unlink(missing_ok=True)

    def git(self, *args, capture=False, timeout=900):
        return run(["git", *args], cwd=self.assets, capture=capture, timeout=timeout)

    def publish(self, counts):
        self.require_batch()
        pending = []
        for _, _, _, render, name in self.items():
            local = self.outputs / name
            if not render.get("sha256"):
                counts.record("failed", name, "collect prerequisite missing")
            elif render.get("published"):
                counts.record("skipped", name, "push already verified")
            elif not local.is_file() or digest(local) != render["sha256"]:
                counts.record("failed", name, "local render missing or changed")
            else:
                pending.append((name, local, render))
        if not pending or counts.values["failed"]:
            for name, _, _ in pending:
                counts.record("skipped", name, "another render failed the publish checks")
            return
        try:
            self.publish_batch(pending)
        except Exception as exc:
            for name, _, _ in pending:
                counts.record("failed", name, exc)
            return
        for name, _, _ in pending:
            counts.record("ok", name, f'confirmed on origin/{self.args.assets_branch} at {render["published"][:12]}')

    def publish_batch(self, pending):
        branch = self.args.assets_branch
        if not (self.assets / ".git").exists():
            # Clone into a temporary checkout so an interrupted clone is safe to retry.
            log(f"publish cloning memepageassets/{branch}")
            with tempfile.TemporaryDirectory(dir=self.directory, prefix="assets-cloning-") as staging:
                checkout = Path(staging) / "checkout"
                run(["git", "clone", "--progress", "--depth", "1", "--branch", branch,
                     ASSETS, str(checkout)], timeout=900)
                checkout.rename(self.assets)
        if self.git("remote", "get-url", "origin", capture=True) != ASSETS:
            raise ValueError("Unexpected origin in pipeline asset checkout")
        remote_ref = f"refs/remotes/origin/{branch}"
        self.git("fetch", "--depth", "1", "origin", f"+refs/heads/{branch}:{remote_ref}")
        # This checkout belongs to the pipeline. Rebuild any unpushed transaction
        # from the remote tip and the verified local renders.
        self.git("reset", "--hard", remote_ref)
        vid = self.assets / "vid"
        vid.mkdir(exist_ok=True)
        manifest_path = vid / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else []
        # An interrupted transaction may have left untracked files in this
        # checkout. Include only files from the remote tip or this transaction.
        tracked = self.git("ls-files", "-z", "--", "vid", capture=True).split("\0")
        files = {Path(path).name for path in tracked if Path(path).parent == Path("vid")
                 and Path(path).suffix == ".mp4"}
        for name, local, _ in pending:
            public = vid / name
            if name in files:
                if digest(public) != digest(local):
                    raise ValueError(f"Different file already published as {name}")
            else:
                temporary = public.with_suffix(".part")
                shutil.copyfile(local, temporary)
                temporary.replace(public)
                files.add(name)
        ordered = list(dict.fromkeys(name for name in manifest if name in files))
        ordered.extend(sorted(files.difference(ordered)))
        write_json(manifest_path, ordered)
        keys = {}
        for name in sorted(files):
            key = key_for(str(vid / name))
            if key:
                keys[name] = key
        for name, _, _ in pending:
            if name not in keys:
                raise ValueError(f"Cannot publish {name} without its instalaz_key")
        write_json(vid / "keys.json", keys)
        self.git("add", "--", "vid/manifest.json", "vid/keys.json", *(f"vid/{name}" for name, _, _ in pending))
        if self.git("diff", "--cached", "--name-only", capture=True):
            self.git("commit", "-m", "Publish verified Termux reel renders")
            self.git("push", "origin", f"HEAD:refs/heads/{branch}")
        commit = self.git("rev-parse", "HEAD", capture=True)
        advertised = self.git("ls-remote", "--exit-code", "origin", f"refs/heads/{branch}", capture=True)
        if advertised.split()[0] != commit:
            raise RuntimeError("Asset origin moved during publishing. Rerun to reconcile remote files")
        for _, _, render in pending:
            render["published"] = commit
        self.save()

    def verify(self, counts):
        self.require_batch()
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
                    pending[name] = (local.stat().st_size, render)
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
                    url = f"{self.args.vercel_url.rstrip('/')}/vid/{quote(name)}"
                    headers = {"Accept-Encoding": "identity"}
                    if not sampled:
                        headers["Range"] = "bytes=0-0"
                    with urlopen(Request(url, headers=headers), timeout=20) as response:
                        if "video/" not in response.headers.get("Content-Type", ""):
                            raise ValueError("Vercel response is not a video")
                        if sampled:
                            served = sum(len(chunk) for chunk in iter(lambda: response.read(1024 * 1024), b""))
                            if served != size:
                                raise ValueError(f"Vercel served {served} bytes, local copy has {size}")
                        elif not response.read(1):
                            raise ValueError("Vercel sent an empty video response")
                except (OSError, ValueError, HTTPException) as exc:
                    errors[name] = str(exc)
                else:
                    render["verified"] = True
                    self.save()
                    del pending[name]
                    counts.record("ok", name, "Vercel bytes matched" if sampled else "Vercel serves video")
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
    parser.add_argument("--accounts", required=True, help="Comma-separated Instagram usernames")
    parser.add_argument("--count", type=int, default=20, help="Reels per account")
    parser.add_argument("--preset", required=True, choices=BRAND_PRESETS)
    parser.add_argument("--only", choices=STAGES, help="Run a single stage")
    for stage in STAGES:
        parser.add_argument(f"--skip-{stage}", action="store_true")
    parser.add_argument("--state-dir", type=Path, default=ROOT / ".pipeline")
    parser.add_argument("--phone", default="u0@192.168.29.2")
    parser.add_argument("--phone-port", type=int, default=8022)
    parser.add_argument("--phone-key", default="C:/Users/sunny/.ssh/termux_phone")
    parser.add_argument("--assets-branch", default="master")
    parser.add_argument("--vercel-url", default="https://memepageassets.vercel.app")
    parser.add_argument("--verify-timeout", type=int, default=900)
    parser.add_argument("--sample", type=int, default=3)
    args = parser.parse_args()
    args.accounts = list(dict.fromkeys(account.strip().lower() for account in args.accounts.split(",")))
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
    failed = False
    try:
        with exclusive(directory / "lock"):
            pipeline = Pipeline(args, directory)
            for stage in STAGES:
                counts = Counts(stage)
                try:
                    selected = args.only == stage if args.only else not getattr(args, f"skip_{stage}")
                    if not selected or failed:
                        count = len(list(pipeline.items())) or len(args.accounts)
                        counts.values["skipped"] = count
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
    except KeyboardInterrupt:
        log("Interrupted. Rerun the same command to resume.")
        return 130
    except Exception as exc:
        log(f"Pipeline stopped: {exc}")
        return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.exit(main())
