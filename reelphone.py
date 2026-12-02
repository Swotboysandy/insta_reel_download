"""Render a branded video or JPEG wallpaper using Termux's local tools."""
import argparse
import os
import tempfile
from pathlib import Path

from PIL import Image, ImageOps

from branding import BRAND_PRESETS, _encode_brand
from post_metadata import jpeg_exif, read_post_metadata, write_post_metadata


def render_wallpaper(source, output, preset, hflip):
    with Image.open(source) as image:
        frame = ImageOps.exif_transpose(image).convert("RGBA")
        if hflip:
            frame = ImageOps.mirror(frame)
    with Image.open(BRAND_PRESETS[preset]["watermark_image"]) as image:
        mark = image.convert("RGBA")
    mark.thumbnail((max(1, round(frame.width * .22)), max(1, round(frame.height * .16))),
                   Image.Resampling.LANCZOS)
    mark.putalpha(mark.getchannel("A").point(lambda alpha: round(alpha * .07)))
    margin = round(min(frame.size) * .035)
    frame.alpha_composite(mark, (frame.width - mark.width - margin, frame.height - mark.height - margin))
    frame.convert("RGB").save(output, quality=95, subsampling=0)


def main():
    if os.getenv("ANDROID_ROOT"):
        os.environ.setdefault("IMAGEIO_FFMPEG_EXE", "ffmpeg")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("preset", choices=BRAND_PRESETS)
    parser.add_argument("output", type=Path)
    parser.add_argument("--caption", default="")
    parser.add_argument("--hflip", action=argparse.BooleanOptionalAction, default=True)
    args = parser.parse_args()
    if args.source.resolve() == args.output.resolve():
        parser.error("source and output must be different")
    extension = args.output.suffix.lower()
    if extension not in {".mp4", ".jpg", ".jpeg"}:
        parser.error("output must be MP4 or JPEG")
    metadata = read_post_metadata(args.source)
    if extension != ".mp4" and not metadata:
        parser.error("wallpaper source has no original-post-date sidecar")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent) as tmp:
        pending = Path(tmp) / args.output.name
        if extension == ".mp4":
            _encode_brand(str(args.source), str(pending), args.caption,
                          {"brand_preset": args.preset, "hflip": args.hflip}, {}, 0, 0)
        else:
            render_wallpaper(args.source, pending, args.preset, args.hflip)
            jpeg_exif(pending, metadata)
        os.replace(pending, args.output)
        if metadata:
            write_post_metadata(args.output, metadata)


if __name__ == "__main__":
    main()
