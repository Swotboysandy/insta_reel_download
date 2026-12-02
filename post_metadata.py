"""Original Instagram timestamps shared by downloaders and renderers."""
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path


def original_post_metadata(url, date):
    stamp = datetime.fromisoformat(date.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Instagram post date must include a timezone")
    return {
        "source_url": url,
        "original_post_date": stamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def sidecar_path(media):
    return Path(f"{media}.json")


def read_post_metadata(media):
    try:
        data = json.loads(sidecar_path(media).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    return original_post_metadata(data["source_url"], data["original_post_date"])


def write_post_metadata(media, metadata):
    path = sidecar_path(media)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        pending = Path(tmp) / path.name
        pending.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        os.replace(pending, path)


def jpeg_exif(path, metadata):
    import piexif

    stamp = datetime.fromisoformat(metadata["original_post_date"].replace("Z", "+00:00"))
    value = stamp.strftime("%Y:%m:%d %H:%M:%S").encode("ascii")
    exif = piexif.load(str(path))
    exif["0th"][piexif.ImageIFD.DateTime] = value
    exif["Exif"][piexif.ExifIFD.DateTimeOriginal] = value
    exif["Exif"][piexif.ExifIFD.DateTimeDigitized] = value
    piexif.insert(piexif.dump(exif), str(path))
