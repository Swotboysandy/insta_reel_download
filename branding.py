"""Shared video branding engine for Reel Studio and Termux."""
from collections import Counter
from functools import lru_cache
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import textwrap
import threading

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps

from post_metadata import read_post_metadata

BUNDLE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else BUNDLE_DIR

# Branding defaults
BRAND_DEFAULTS = {
    "target_width": 1080,
    "target_height": 1920,
    "text_area_height": 420,
    "bg_color": [0, 0, 0],
    "text_color": [255, 255, 255],
    "font_size": 52,
    "text_margin": 60,
    "text_top_padding": 80,
    "line_spacing": 14,

    # ── Layout / branding style (customizable from the UI) ──────────────────
    # style: "watermark" = full-frame video plus a bottom profile/caption row.
    # "header" retains the legacy top bar. Overridable per job via config.
    # Explicit style="header" remains supported for saved jobs.
    "style": "watermark",
    # zoom_factor: centre zoom on the video for reframing. 1.0 = unchanged.
    "zoom_factor": 1.0,
    "hflip": True,

    # ── Per-video variation (so a batch isn't 100 byte-identical uploads) ──
    # audio_pitch: 1.0 = untouched. 1.06 raises pitch ~6% WITHOUT changing
    # duration (asetrate shifts pitch+tempo, atempo puts the tempo back).
    "audio_pitch": 1.0,
    # When true, each video gets its own random pitch/zoom from the ranges below.
    "randomize_variation": False,
    # ±3% — enough to break an audio fingerprint, subtle enough that speech
    # doesn't sound chipmunked. Widen only for music-only clips.
    "pitch_range": [0.97, 1.03],
    "zoom_range": [1.0, 1.05],
    # Profile footer styling (saved watermark keys remain accepted).
    "watermark_opacity": 0.92,
    "watermark_position": "middle-left",  # Legacy key; profile rows now anchor below content.
    "watermark_scale": 1.0,
    "upscale_sharpen": 1.25,
    "fill_blur": 28,
    "watermark_margin": 48,
    # Height of the unchanged profile card directly below the picture.
    "profile_footer_height": 126,
    # Breathing room above the content stack, so the picture does not run into
    # the very top edge of the frame. Also shortens the picture by the same
    # amount. Only applies to the profile-footer style; "header" owns its top.
    "content_top_padding": 300,
    # Matching gap between the bottom of the picture and the profile card, so
    # the picture reads as a centred card rather than something wedged against
    # the branding. Both gaps shorten the picture.
    # Small gap between the picture and the identity row, so the row reads as
    # part of the card rather than a separate band at the foot of the frame.
    "content_bottom_gap": 26,
    # Empty space below the identity row, which is what shrinks the picture.
    "content_bottom_margin": 300,
    # Match the frame, the profile row and the watermark to the clip's own
    # background so a white meme card does not sit in a black box. Set false to
    # force the bg_color/text_color below instead.
    "auto_background": True,
    # Draw the caption line under the handle. Off keeps the row to avatar,
    # name, tick and handle only.
    "footer_caption": False,
    # Normalized source coordinates [x, y, width, height], before scaling.
    # Example: {"fboy": {"enabled": True, "region": [.85, .25, .15, .08]}}
    "video_watermark_path": "",  # Empty path or position="off" disables it.
    # Bottom-right: meme captions sit at the top of the picture, so a top
    # corner collides with the words once the blank margins are trimmed.
    "video_watermark_position": "bottom-right",
    "video_watermark_width_fraction": 0.22,
    # Barely there on purpose: enough to survive a repost, not enough to read
    # as part of the meme.
    "video_watermark_opacity": 0.07,
    "source_watermarks": {},
    "source_watermark": {"enabled": False},
}

# Add future pages here, or point BRAND_LOGO_PACKS_DIR at another pack root.
BRAND_LOGO_PACKS_DIR = os.getenv("BRAND_LOGO_PACKS_DIR", os.path.join(os.path.dirname(APP_DIR), "Logo Packs"))
BRAND_PRESETS = {
    name: {
        "page_name": name,
        "handle": handle,
        "avatar_image": os.path.join(BRAND_LOGO_PACKS_DIR, name, "avatar-mark-1024.png"),
        "watermark_image": os.path.join(BRAND_LOGO_PACKS_DIR, name, "watermarks", "watermark-white-1024.png"),
    }
    for name, handle in (("epicmemeOclock", "@epicmemeoclock"),
                         ("sandy_dumps_here", "@sandy_dumps_here"))
}


def _resolve_brand_preset(cfg=None, profile_cfg=None):
    """Explicit job fields override preset fields; no preset preserves legacy jobs."""
    cfg = dict(cfg or {})
    profile = dict(profile_cfg or {})
    name = cfg.get("brand_preset")
    if name:
        if name not in BRAND_PRESETS:
            raise ValueError(f"Unknown brand preset: {name}")
        preset = BRAND_PRESETS[name]
        profile = {"page_name": preset["page_name"], "handle": preset["handle"],
                   "logo_path": preset["avatar_image"], **profile}
        cfg.setdefault("video_watermark_path", preset["watermark_image"])
    return cfg, profile


# All batch workers and previews share this process-wide limit.
BRAND_WORKERS = max(1, int(os.getenv("BRAND_WORKERS", "1")))
BRAND_PRESET = os.getenv("BRAND_PRESET", "veryfast")
BRAND_THREADS = int(os.getenv("BRAND_THREADS", "2"))
BRAND_RENDER_SLOTS = threading.BoundedSemaphore(BRAND_WORKERS)


_FONT_CACHE = {}

# Clean, plain UI sans faces — no Impact/poster fonts. Regular for body text,
# semibold only where emphasis is wanted (names, initials).
_FONT_REGULAR = ["Inter-Regular.ttf", "segoeui.ttf", "arial.ttf",
                 "Helvetica.ttc", "DejaVuSans.ttf", "NotoSans-Regular.ttf"]
_FONT_BOLD = ["Inter-SemiBold.ttf", "seguisb.ttf", "segoeuib.ttf", "arialbd.ttf",
              "Helvetica-Bold.ttf", "DejaVuSans-Bold.ttf", "NotoSans-Bold.ttf"]


def _find_font(size=52, bold=False):
    """Load a simple sans-serif font at the given size, cached per (size, weight)."""
    key = (size, bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]

    search_dirs = [BUNDLE_DIR, APP_DIR, r"C:\Windows\Fonts",
                   "/usr/share/fonts", "/Library/Fonts", "/System/Library/Fonts"]
    font = None
    for name in (_FONT_BOLD if bold else _FONT_REGULAR):
        for d in search_dirs:
            path = os.path.join(d, name)
            if os.path.isfile(path):
                try:
                    font = ImageFont.truetype(path, size)
                    break
                except (OSError, IOError):
                    continue
        if font:
            break
        try:
            font = ImageFont.truetype(name, size)
            break
        except (OSError, IOError):
            continue

    if font is None:
        # load_default() ignores size on older Pillow, which renders microscopic text.
        try:
            font = ImageFont.load_default(size=size)
        except TypeError:
            font = ImageFont.load_default()

    _FONT_CACHE[key] = font
    return font


def _text_size(draw, text, font):
    """Actual rendered width/height and the y-offset needed to top-align it.
    font.size overestimates height (it ignores real ascender/descender), which
    is what throws vertical centering off."""
    if not text:
        return 0, 0, 0
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    return right - left, bottom - top, top


def _sanitize_text(text):
    """Remove emojis/characters outside the Basic Multilingual Plane that cause missing boxes."""
    if not text:
        return text
    return re.sub(r'[^\u0000-\uFFFF]', '', text)


def _clean_path(value):
    """Strip surrounding quotes/whitespace. Windows 'Copy as path' wraps paths in
    double quotes, which makes os.path.isfile fail."""
    if not value:
        return value
    return value.strip().strip('"').strip("'").strip()


def _contrast_text_color(rgb):
    """Pick black or white text for legibility on the given background color."""
    r, g, b = rgb[0], rgb[1], rgb[2]
    luminance = 0.299 * r + 0.587 * g + 0.114 * b
    return (0, 0, 0) if luminance > 140 else (255, 255, 255)


def _render_text_image(text, cfg, profile_cfg=None):
    """
    Render Memezar-style profile header + optional caption text.
    profile_cfg keys: page_name, handle, logo_path, logo_color
    Returns numpy array (H, W, 3) and the actual bottom Y coordinate of the rendered content.
    """
    # Ensure cfg has all defaults
    full_cfg = BRAND_DEFAULTS.copy()
    if cfg: full_cfg.update(cfg)
    cfg = full_cfg

    text = _sanitize_text(text)
    width = cfg["target_width"]
    area_h = cfg["text_area_height"]
    margin = cfg["text_margin"]
    top_pad = cfg["text_top_padding"]
    font_size = cfg["font_size"]
    line_sp = cfg["line_spacing"]
    bg = tuple(cfg.get("bg_color", BRAND_DEFAULTS["bg_color"]))
    fg = tuple(cfg.get("text_color", BRAND_DEFAULTS["text_color"]))
    bg_path = _clean_path(cfg.get("bg_path"))
    usable_w = width - 2 * margin

    if bg_path and os.path.isfile(bg_path):
        try:
            bg_img = Image.open(bg_path).convert("RGB")
            # Resize and crop to fill (width, area_h)
            orig_bw, orig_bh = bg_img.size
            ratio = max(width / orig_bw, area_h / orig_bh)
            new_bw, new_bh = int(orig_bw * ratio), int(orig_bh * ratio)
            bg_img = bg_img.resize((new_bw, new_bh), Image.LANCZOS)
            # Crop center
            left = (new_bw - width) // 2
            top = (new_bh - area_h) // 2
            img = bg_img.crop((left, top, left + width, top + area_h))
        except Exception as e:
            print(f"⚠️ Error loading background image: {e}")
            img = Image.new("RGB", (width, area_h), bg)
    else:
        img = Image.new("RGB", (width, area_h), bg)

    draw = ImageDraw.Draw(img)
    y = top_pad

    # ── Profile Header (logo + name + @handle) ──
    if profile_cfg:
        page_name = profile_cfg.get("page_name", "")
        handle = profile_cfg.get("handle", "")
        logo_path = _clean_path(profile_cfg.get("logo_path", ""))
        logo_color = tuple(profile_cfg.get("logo_color", [220, 30, 30]))  # red default
        logo_size = 64

        # Draw logo (use uploaded image or colored circle placeholder)
        logo_x = margin
        logo_y = y
        if logo_path and os.path.isfile(logo_path):
            try:
                logo_img = Image.open(logo_path).resize((logo_size, logo_size), Image.LANCZOS)
                # Make it rounded
                mask = Image.new("L", (logo_size, logo_size), 0)
                mask_draw = ImageDraw.Draw(mask)
                mask_draw.rounded_rectangle([(0, 0), (logo_size, logo_size)], radius=12, fill=255)
                img.paste(logo_img, (logo_x, logo_y), mask)
            except:
                # Fallback: colored rounded rect
                draw.rounded_rectangle(
                    [(logo_x, logo_y), (logo_x + logo_size, logo_y + logo_size)],
                    radius=12, fill=logo_color
                )
        else:
            # Default: colored rounded rect with initials
            draw.rounded_rectangle(
                [(logo_x, logo_y), (logo_x + logo_size, logo_y + logo_size)],
                radius=12, fill=logo_color
            )
            if page_name:
                init_font = _find_font(24)
                initials = page_name[:2].upper()
                ibbox = draw.textbbox((0, 0), initials, font=init_font)
                iw, ih = ibbox[2] - ibbox[0], ibbox[3] - ibbox[1]
                draw.text(
                    (logo_x + (logo_size - iw) // 2, logo_y + (logo_size - ih) // 2),
                    initials, fill=_contrast_text_color(logo_color), font=init_font
                )

        # Page name (bold, next to logo)
        name_x = logo_x + logo_size + 18
        if page_name:
            name_font = _find_font(36)
            draw.text((name_x, logo_y + 4), page_name, fill=fg, font=name_font)
            # Verified badge (blue circle with checkmark)
            nbbox = draw.textbbox((0, 0), page_name, font=name_font)
            badge_x = name_x + (nbbox[2] - nbbox[0]) + 10
            badge_y = logo_y + 12
            badge_r = 12
            draw.ellipse(
                [(badge_x, badge_y), (badge_x + badge_r * 2, badge_y + badge_r * 2)],
                fill=(0, 149, 246)
            )
            # Checkmark
            check_font = _find_font(14)
            draw.text((badge_x + 5, badge_y + 3), "✓", fill=(255, 255, 255), font=check_font)

        # @handle (grey, below name)
        if handle:
            handle_font = _find_font(26)
            handle_text = handle if handle.startswith("@") else f"@{handle}"
            draw.text((name_x, logo_y + 40), handle_text, fill=(130, 130, 130), font=handle_font)

        y = logo_y + logo_size + 30  # Move below profile header

    # ── Caption Text ──
    if text and text.strip():
        caption_font_size = font_size
        while caption_font_size >= 28:
            font = _find_font(caption_font_size)
            chars_per_line = max(int(usable_w / (caption_font_size * 0.55)), 10)

            lines = []
            for paragraph in text.split("\n"):
                if not paragraph.strip():
                    lines.append("")
                    continue
                lines.extend(textwrap.wrap(paragraph, width=chars_per_line))

            line_h = caption_font_size + line_sp
            total_h = line_h * len(lines)
            if total_h <= (area_h - y - 20):
                break
            caption_font_size -= 4
        else:
            font = _find_font(28)
            chars_per_line = max(int(usable_w / (28 * 0.55)), 10)
            lines = []
            for paragraph in text.split("\n"):
                if not paragraph.strip():
                    lines.append("")
                    continue
                lines.extend(textwrap.wrap(paragraph, width=chars_per_line))
            line_h = 28 + line_sp

        for line in lines:
            if line:
                draw.text((margin, y), line, fill=fg, font=font)
            y += line_h

    # Return the image array AND the actual Y coordinate where content ends
    return np.array(img), y


def _render_profile_label(name, font_size=28):
    font = _find_font(font_size)
    tmp = Image.new("RGB", (1, 1))
    draw = ImageDraw.Draw(tmp)
    bbox = draw.textbbox((0, 0), name, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad = 12
    img = Image.new("RGB", (tw + 2 * pad, th + 2 * pad), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.text((pad, pad), name, fill=(50, 50, 50), font=font)
    return np.array(img)


# Removed _detect_content_box because we now use manual mask sliders


def _source_background(video_path):
    """Sample a frame's border to find the clip's own background colour.

    Meme cards are usually a flat white or black field with the picture inset,
    so the outer edge is a reliable read. Returns an (r, g, b) tuple.
    """
    try:
        with tempfile.TemporaryDirectory() as tmp:
            shot = os.path.join(tmp, "bg.png")
            subprocess.run([_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error",
                            "-ss", "1", "-i", video_path, "-frames:v", "1", "-y", shot],
                           check=True)
            with Image.open(shot) as frame:
                rgb = frame.convert("RGB")
                w, h = rgb.size
                step = max(1, w // 60)
                edge = []
                for x in range(0, w, step):
                    edge.append(rgb.getpixel((x, 1)))
                    edge.append(rgb.getpixel((x, h - 2)))
                for y in range(0, h, max(1, h // 60)):
                    edge.append(rgb.getpixel((1, y)))
                    edge.append(rgb.getpixel((w - 2, y)))
    except Exception:
        return tuple(BRAND_DEFAULTS["bg_color"])
    if not edge:
        return tuple(BRAND_DEFAULTS["bg_color"])
    # The most common edge colour, not the mean: averaging a white card against
    # a dark photo strip gives a muddy grey that matches neither.
    common = Counter((p[0] // 16, p[1] // 16, p[2] // 16) for p in edge).most_common(1)[0][0]
    bucket = [p for p in edge if (p[0] // 16, p[1] // 16, p[2] // 16) == common]
    return tuple(sum(c[i] for c in bucket) // len(bucket) for i in range(3))


def _apply_auto_palette(cfg, video_path, profile_cfg):
    """Point the frame, panel and watermark at the clip's own background."""
    if not cfg.get("auto_background", False):
        return cfg, profile_cfg
    background = _source_background(video_path)
    cfg = dict(cfg)
    cfg["bg_color"] = list(background)
    light = sum(background) / 3 > 140
    cfg["text_color"] = [17, 17, 20] if light else [255, 255, 255]
    cfg["_handle_color"] = [110, 110, 118] if light else [150, 150, 158]
    # Swap to the black wordmark over light footage, white over dark.
    path = _clean_path(cfg.get("video_watermark_path", ""))
    if path:
        want = "watermark-black" if light else "watermark-white"
        other = "watermark-white" if light else "watermark-black"
        swapped = path.replace(other, want)
        if swapped != path and os.path.isfile(swapped):
            cfg["video_watermark_path"] = swapped
    return cfg, profile_cfg


def _render_profile_footer(caption, cfg, profile_cfg):
    """Build the entire dark profile/caption panel once, never per video frame."""
    w, h = int(cfg["target_width"]), int(cfg["profile_footer_height"])
    if not 0 < h < int(cfg["target_height"]):
        raise ValueError("profile_footer_height must fit inside the frame")
    profile = profile_cfg or {}
    scale = max(.25, min(4., float(cfg.get("watermark_scale", 1) or 1)))
    margin = max(12, int(cfg.get("watermark_margin", 48)))
    margin = min(margin, w // 8)
    img = Image.new("RGBA", (w, h), tuple(cfg.get("bg_color", [15, 15, 18])) + (255,))
    d = ImageDraw.Draw(img)
    size = min(round(76 * scale), h - 32)
    y = 24
    color = tuple(profile.get("logo_color", [36, 36, 40]))
    logo = Image.new("RGBA", (size, size), color + (255,))
    logo_path = _clean_path(profile.get("logo_path", ""))
    if logo_path and os.path.isfile(logo_path):
        with Image.open(logo_path) as source:
            logo = ImageOps.fit(source.convert("RGBA"), (size, size), method=Image.Resampling.LANCZOS)
    else:
        ld = ImageDraw.Draw(logo)
        initial = (profile.get("page_name") or profile.get("handle") or "L").lstrip("@")[:1].upper()
        f = _find_font(max(12, size // 2), bold=True)
        box = ld.textbbox((0, 0), initial, font=f)
        ld.text(((size - (box[2]-box[0])) / 2 - box[0], (size - (box[3]-box[1])) / 2 - box[1]), initial, font=f, fill="white")
    mask = Image.new("L", (size, size))
    ImageDraw.Draw(mask).ellipse((0, 0, size-1, size-1), fill=255)
    img.paste(logo, (margin, y), mask)
    x = margin + size + 20
    name = _sanitize_text(profile.get("page_name") or profile.get("handle") or "")
    nf = _find_font(round(36 * scale), bold=True)
    while d.textlength(name, font=nf) > max(1, w - x - margin - 40) and len(name) > 1:
        name = name[:-2] + "?"
    d.text((x, y-2), name, font=nf, fill=tuple(cfg.get("text_color", [255, 255, 255])))
    bx = x + round(d.textlength(name, font=nf)) + 12
    if name and profile.get("verified", True):
        d.ellipse((bx, y+7, bx+26, y+33), fill=(29, 155, 240))
        d.line([(bx+6,y+20),(bx+11,y+25),(bx+21,y+14)], fill="white", width=3)
    handle = _sanitize_text(profile.get("handle", ""))
    if handle:
        hf = _find_font(round(28 * scale))
        handle = "@" + handle.lstrip("@")
        while d.textlength(handle, font=hf) > w-x-margin and len(handle) > 1:
            handle = handle[:-2] + "?"
        d.text((x, y+43), handle, font=hf, fill=tuple(cfg.get("_handle_color", [150, 150, 158])))
    if not cfg.get("footer_caption", True):
        opacity = max(0., min(1., float(cfg.get("watermark_opacity", .92))))
        img.putalpha(round(255 * opacity))
        return img
    cy = y + size + 20
    cf = _find_font(min(int(cfg.get("font_size", 52)), 38))
    words = _sanitize_text(caption).split()
    lines, line = [], ""
    for word in words:
        candidate = (line + " " + word).strip()
        if line and d.textlength(candidate, font=cf) > w - 2*margin:
            lines.append(line)
            line = word
        else:
            line = candidate
    if line:
        lines.append(line)
    line_h = cf.size + min(14, int(cfg.get("line_spacing", 14)))
    count = max(0, (h - cy - 16) // line_h)
    for i, line in enumerate(lines[:count]):
        if i == count-1 and len(lines) > count:
            line += "?"
        while d.textlength(line, font=cf) > w-2*margin and len(line)>1:
            line = line[:-2] + "?"
        d.text((margin, cy+i*line_h), line, font=cf, fill=tuple(cfg.get("text_color", [255,255,255])))
    opacity = max(0., min(1., float(cfg.get("watermark_opacity", .92))))
    img.putalpha(round(255 * opacity))
    return img


def _content_bbox(video_path, background):
    """Bounding box of the pixels that differ from the clip's own background.

    Meme cards carry wide blank margins baked into the source. Trimming them
    lets the real content run full width inside our frame instead of being
    scaled down to fit around its own padding. Works for any flat background
    colour, unlike the black-only canvas split above. Returns an even-aligned
    (x, y, w, h) in source pixels, or None when there is nothing worth cutting.
    """
    try:
        info = _source_video_info(video_path)
        sw, sh = info["size"]
        sample_w = min(320, sw)
        sample_h = round(sh * sample_w / sw) // 2 * 2
        masks = []
        for fraction in (.15, .5, .85):
            result = subprocess.run([
                _ffmpeg_exe(), "-v", "error", "-ss", str(info["duration"] * fraction),
                "-threads", "1", "-i", video_path, "-frames:v", "1", "-vf",
                f"scale={sample_w}:{sample_h},format=rgb24", "-threads", "1",
                "-f", "rawvideo", "pipe:1"], capture_output=True, check=True)
            if len(result.stdout) != sample_w * sample_h * 3:
                return None
            frame = np.frombuffer(result.stdout, np.uint8).reshape(sample_h, sample_w, 3).astype(np.int16)
            masks.append(np.abs(frame - np.array(background, np.int16)).max(axis=2) > 26)
        # Union across time: a shot that briefly matches the background must not
        # shrink the box and clip the content on other frames.
        mask = np.any(masks, axis=0)
    except Exception:
        return None
    rows = np.flatnonzero(mask.mean(axis=1) > .01)
    cols = np.flatnonzero(mask.mean(axis=0) > .01)
    if not len(rows) or not len(cols):
        return None
    pad = 2
    y0 = max(0, int(rows[0]) - pad)
    y1 = min(sample_h, int(rows[-1]) + 1 + pad)
    x0 = max(0, int(cols[0]) - pad)
    x1 = min(sample_w, int(cols[-1]) + 1 + pad)
    if (y1 - y0) < sample_h * .2 or (x1 - x0) < sample_w * .2:
        return None
    trimmed = (sample_h - (y1 - y0)) / sample_h + (sample_w - (x1 - x0)) / sample_w
    if trimmed < .04:
        return None
    def to_source(value, sample, actual):
        return max(0, min(actual, round(value * actual / sample / 2) * 2))
    sx0 = to_source(x0, sample_w, sw)
    sy0 = to_source(y0, sample_h, sh)
    sx1 = to_source(x1, sample_w, sw)
    sy1 = to_source(y1, sample_h, sh)
    if sx1 - sx0 < 2 or sy1 - sy0 < 2:
        return None
    return sx0, sy0, sx1 - sx0, sy1 - sy0


def _occupied_runs(occupied):
    edges = np.diff(np.r_[False, occupied, False].astype(int))
    return list(zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)))


def _has_account_header(ink, text_runs):
    """Require a round avatar, two short label lines, and a gap to the joke."""
    if len(text_runs) < 2:
        return False
    start, end = text_runs[0]
    height = end - start
    width = ink.shape[1]
    if not width * .06 <= height <= width * .18 or text_runs[1][0] - end < height * .18:
        return False
    strip = ink[start:end]
    columns = _occupied_runs(strip.any(axis=0))
    left, right = columns[0]
    if left > width * .25 or not .8 <= (right - left) / height <= 1.25:
        return False
    occupancy = strip[:, left:right].mean(axis=1)
    edge = max(1, height // 8)
    middle = occupancy[height//4:3*height//4].mean()
    if middle < .55 or max(occupancy[:edge].mean(), occupancy[-edge:].mean()) > middle * .8:
        return False
    # Limit the label search to the left half so a separate badge on the
    # right doesn't obscure the two lines. The crop removes the full row.
    label = strip[:, right: min(width, right + round(height * 3))]
    lines = _occupied_runs(label.any(axis=1))
    return (len(lines) == 2
            and all(height * .14 <= b-a <= height * .48 for a, b in lines)
            and label.mean() < .45)


def _source_framing(video_path, background):
    stat = os.stat(video_path)
    return _measure_source_framing(video_path, stat.st_size, stat.st_mtime_ns, tuple(background))


@lru_cache(maxsize=128)
def _measure_source_framing(video_path, file_size, modified_ns, background):
    """Locate a static caption above a wide picture on a flat card."""
    info = _source_video_info(video_path)
    sw, sh = info["size"]
    sample_w = min(320, sw)
    sample_h = max(2, round(sh * sample_w / sw / 2) * 2)
    frames = []
    for fraction in (.1, .5, .9):
        result = subprocess.run([
            _ffmpeg_exe(), "-v", "error", "-ss", str(info["duration"] * fraction),
            "-threads", "1", "-i", video_path, "-frames:v", "1", "-vf",
            f"scale={sample_w}:{sample_h},format=rgb24", "-threads", "1",
            "-f", "rawvideo", "pipe:1"], capture_output=True, check=True)
        if len(result.stdout) != sample_w * sample_h * 3:
            return None
        frames.append(np.frombuffer(result.stdout, np.uint8).reshape(sample_h, sample_w, 3))
    frames = np.array(frames, dtype=np.int16)
    ink = (np.abs(frames - background).max(axis=3) > 26).any(axis=0)
    motion = (np.ptp(frames, axis=0).max(axis=2) > 32).mean(axis=1)
    islands = _occupied_runs(ink.any(axis=1))
    # A blank separator must precede the picture. A dense region with no
    # reliable separator could contain caption pixels, so leave it upright.
    for top, end in islands:
        if end-top >= sample_h * .15 and (ink[top:end].mean(axis=1) > .4).mean() > .5:
            break
    else:
        return None
    text_runs = [(a, b) for a, b in islands if b <= top]
    if not text_runs or top-text_runs[-1][1] < 3 or motion[:top].max() > .08:
        return None

    removed_header = _has_account_header(ink, text_runs)
    first_ink = text_runs[int(removed_header)][0]
    if removed_header:
        # Right-hand badges can extend below the avatar. Only remove the
        # first band when the full width has a blank gap before the joke.
        first_ink = max(first_ink, text_runs[0][1] + 2)
    columns = np.flatnonzero(ink[first_ink:].any(axis=0))
    x0, x1 = max(0, columns[0]-2), min(sample_w, columns[-1]+3)

    def source_floor(value, sample, actual):
        return int(value * actual / sample / 2) * 2

    def source_ceil(value, sample, actual):
        return min(actual, source_floor(value, sample, actual) + 2)

    left = source_floor(x0, sample_w, sw)
    return {
        "left": left,
        "width": source_ceil(x1, sample_w, sw) - left,
        "caption_top": source_floor(first_ink-2 if first_ink >= 2 else 0, sample_h, sh),
        "top": source_floor(top, sample_h, sh),
        "bottom": source_ceil(min(sample_h, islands[-1][1]+1), sample_h, sh),
        "removed_header": removed_header,
    }


def _composite_video_watermark(panel, cfg, frame_size, footage_rect, panel_y):
    """One static PNG and one FFmpeg overlay, including the existing profile row."""
    path = _clean_path(cfg.get("video_watermark_path", ""))
    position = cfg.get("video_watermark_position", "top-left")
    if not path or position == "off":
        return panel, panel_y
    if position not in {"top-left", "top-right", "bottom-left", "bottom-right"}:
        raise ValueError("video_watermark_position must be a corner or off")
    fraction = float(cfg.get("video_watermark_width_fraction", .22))
    opacity = float(cfg.get("video_watermark_opacity", .5))
    if not 0 < fraction <= 1 or not 0 <= opacity <= 1:
        raise ValueError("Watermark width fraction must be in (0,1], opacity in [0,1]")
    if os.path.basename(path).lower() == "alpha-mask.png":
        raise ValueError("alpha-mask.png is an editing mask, not a watermark")
    with Image.open(path) as source:
        mark = source.convert("RGBA")
        bounds = mark.getchannel("A").getbbox()
        if not bounds:
            raise ValueError("Watermark image is fully transparent")
        mark = mark.crop(bounds)
    x, y, width, height = footage_rect
    margin = min(round(frame_size[0] * .025), max(0, (min(width, height)-2)//2))
    available_w, available_h = width-2*margin, height-2*margin
    ratio = min(frame_size[0]*fraction/mark.width, available_w/mark.width, available_h/mark.height)
    mark = mark.resize((max(1, round(mark.width*ratio)), max(1, round(mark.height*ratio))), Image.Resampling.LANCZOS)
    mark.putalpha(mark.getchannel("A").point(lambda a: round(a*opacity)))
    mx = x+margin if position.endswith("left") else x+width-margin-mark.width
    my = y+margin if position.startswith("top") else y+height-margin-mark.height
    overlay = Image.new("RGBA", frame_size)
    overlay.alpha_composite(panel, (0, panel_y))
    # No contrast halo. It was there to keep white lettering legible on light
    # footage, but it reads as a dark smudge at the low opacity we want, and
    # the mark now swaps to its black version over light clips anyway.
    overlay.alpha_composite(mark, (mx, my))
    bounds = overlay.getbbox()
    return overlay.crop((0, bounds[1], frame_size[0], bounds[3])), bounds[1]


def _branding_filter(video_path, cfg, caption, profile_cfg, mask_top, mask_bot, overlay_path):
    """The same FFmpeg graph is used for still previews and full exports.

    Separate embedded caption/canvas from footage before allocating the stack.
    Footage covers all space left by the caption and the unchanged profile row.
    Masks only paint pixels.
    """
    cfg, profile_cfg = _apply_auto_palette(cfg, video_path, profile_cfg)
    pad_colour = "0x%02x%02x%02x" % tuple(cfg.get("bg_color", [0, 0, 0]))
    w, h = int(cfg["target_width"]), int(cfg["target_height"])
    if w < 2 or h < 2 or w % 2 or h % 2:
        raise ValueError("Target dimensions must be positive even numbers")
    header = cfg.get("style") == "header"
    panel = (Image.fromarray(_render_text_image(caption, cfg, profile_cfg)[0]).convert("RGBA")
             if header else _render_profile_footer(caption, cfg, profile_cfg))
    ph = panel.height
    if ph >= h:
        raise ValueError("Branding panel must fit inside the frame")
    top_pad = 0 if header else max(0, int(cfg.get("content_top_padding", 0) or 0))
    bottom_gap = 0 if header else max(0, int(cfg.get("content_bottom_gap", 0) or 0))
    bottom_margin = 0 if header else max(0, int(cfg.get("content_bottom_margin", 0) or 0))
    top_pad -= top_pad % 2
    bottom_gap -= bottom_gap % 2
    bottom_margin -= bottom_margin % 2
    if ph+top_pad+bottom_gap+bottom_margin >= h:
        raise ValueError("Branding panel and gaps must fit inside the frame")
    area_h = h-ph-top_pad-bottom_gap-bottom_margin
    account = os.path.basename(os.path.dirname(os.path.abspath(video_path))).lower()
    accounts = cfg.get("source_watermarks") or {}
    policy = accounts.get(account, cfg.get("source_watermark") or {})
    source_filters = []
    if policy.get("enabled", False):
        region = policy.get("region")
        if not isinstance(region, (list, tuple)) or len(region) != 4:
            raise ValueError("Source watermark region must be [x,y,width,height] in 0..1")
        x,y,rw,rh = map(float, region)
        if not (0 <= x < 1 and 0 <= y < 1 and 0 < rw <= 1-x and 0 < rh <= 1-y):
            raise ValueError("Source watermark region must be inside the source")
        if policy.get("mode", "cover") == "crop":
            # Crop a configured edge strip, then let the normal geometry fit it.
            edge = policy.get("edge", "top")
            crops = {"top": f"crop=iw:ih*(1-{y+rh}):0:ih*{y+rh}",
                     "bottom": f"crop=iw:ih*{y}:0:0",
                     "left": f"crop=iw*(1-{x+rw}):ih:iw*{x+rw}:0",
                     "right": f"crop=iw*{x}:ih:0:0"}
            if edge not in crops:
                raise ValueError("Watermark crop edge must be top/bottom/left/right")
            source_filters.append(crops[edge])
        else:
            source_filters.append(f"drawbox=x=iw*{x}:y=ih*{y}:w=iw*{rw}:h=ih*{rh}:color=black:t=fill")
    # A configured edge crop changes the source coordinates. Without a
    # reliable split, keep the source upright to protect any embedded text.
    framing = None
    if not (policy.get("enabled") and policy.get("mode") == "crop"):
        background = cfg["bg_color"] if cfg.get("auto_background") else _source_background(video_path)
        framing = _source_framing(video_path, background)
    if not framing and cfg.get("auto_background"):
        trim = _content_bbox(video_path, cfg["bg_color"])
        if trim:
            tx, ty, tw, th = trim
            source_filters.append(f"crop={tw}:{th}:{tx}:{ty}")
    source_filters.append("setsar=1")
    graph = ["[0:v]" + ",".join(source_filters) + "[source]"]
    zoom = max(1., float(cfg.get("zoom_factor", 1) or 1))
    caption_h = 0
    base_label = "source"
    if framing:
        ct, top, bottom = (framing[key] for key in ("caption_top", "top", "bottom"))
        sx, sw = framing["left"], framing["width"]
        # Scale the caption and footage by the same factor, including when
        # the footage is tall enough that the fit is constrained by height.
        scale = min(w / sw, area_h / (bottom-ct))
        caption_h = max(2, min(area_h-2, round((top-ct) * scale / 2) * 2))
        caption_w = max(2, int(sw * scale / 2) * 2)
        flip = ",hflip" if cfg.get("hflip", True) else ""
        graph += [
            "[source]split[caption_src][picture_src]",
            f"[caption_src]crop={sw}:{top-ct}:{sx}:{ct},"
            f"scale={caption_w}:{caption_h}:flags=lanczos,"
            f"pad={w}:{caption_h}:(ow-iw)/2:0:color={pad_colour}[caption]",
            f"[picture_src]crop={sw}:{bottom-top}:{sx}:{top}{flip}[picture]",
        ]
        base_label = "picture"
    picture_h = area_h-caption_h
    zw, zh = int(w*zoom)//2*2, int(picture_h*zoom)//2*2
    # Fit the whole picture inside the area, never fill-and-crop. The gaps above
    # and below shrink the area, so filling the width would slice the bottom off
    # a 9:16 source -- which is exactly what it used to do.
    geometry = (f"scale={w}:{picture_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"pad={w}:{picture_h}:(ow-iw)/2:(oh-ih)/2:color={pad_colour}")
    if zoom > 1:
        geometry += f",scale={zw}:{zh}:flags=lanczos,crop={w}:{picture_h}"
    sharp = max(0., min(5., float(cfg.get("upscale_sharpen", 1.25))))
    if sharp:
        geometry += f",unsharp=3:3:{sharp}:3:3:0"
    for fraction, bottom in [(mask_top, False), (mask_bot, True)]:
        pixels = round(picture_h * max(0., min(45., float(fraction))) / 100)
        if pixels:
            geometry += f",drawbox=x=0:y={picture_h-pixels if bottom else 0}:w=iw:h={pixels}:color=black:t=fill"
    graph.append(f"[{base_label}]" + geometry + "[framed]")
    if caption_h:
        graph.append("[caption][framed]vstack=inputs=2[stack]")
        stack_label = "stack"
    else:
        stack_label = "framed"
    content_y = ph if header else top_pad
    graph.append(f"[{stack_label}]pad={w}:{h}:0:{content_y}:color={pad_colour}[base]")
    panel, overlay_y = _composite_video_watermark(
        panel, cfg, (w, h), (0, content_y+caption_h, w, picture_h),
        0 if header else content_y+caption_h+picture_h+bottom_gap)
    panel.save(overlay_path)
    graph.append(f"[base][1:v]overlay=0:{overlay_y}:format=auto,format=yuv420p[out]")
    return ";".join(graph)


def _source_video_info(video_path):
    stat = os.stat(video_path)
    return _read_source_info(video_path, stat.st_size, stat.st_mtime_ns)


@lru_cache(maxsize=128)
def _read_source_info(video_path, file_size, modified_ns):
    import imageio_ffmpeg
    reader = imageio_ffmpeg.read_frames(video_path, input_params=["-threads", "1"])
    try:
        return next(reader)
    finally:
        reader.close()


def _run_brand_ffmpeg(video_path, output_path, caption, cfg, profile_cfg, mask_top=0, mask_bot=0, preview=False, quick=False):
    with BRAND_RENDER_SLOTS:
        return _encode_brand(video_path, output_path, caption, cfg, profile_cfg, mask_top, mask_bot, preview, quick)


def source_identity(video_path):
    """A stable id for the SOURCE clip, unchanged by re-branding.

    Instalaz fingerprints hosted media by its bytes, which is rename-proof but
    not re-encode-proof: every time we re-render the library the bytes change,
    the fingerprint changes, and already-posted clips look brand new. Hashing
    the untouched source instead gives an id that survives any number of
    re-renders, so posting history keeps pointing at the right thing.
    """
    h = hashlib.sha256()
    with open(video_path, "rb") as fh:
        for block in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()[:32]


def _encode_brand(video_path, output_path, caption, cfg, profile_cfg, mask_top, mask_bot, preview=False, quick=False):
    cfg, profile_cfg = _resolve_brand_preset(cfg, profile_cfg)
    cfg = {**BRAND_DEFAULTS, **cfg}
    if preview and not quick:
        # Decode the actual delivery encode: pre-encode PNGs cannot be pixel
        # identical to a CRF export. Encode the full stream so GOP/lookahead and
        # rate control match export, including frames after the preview stamp.
        with tempfile.TemporaryDirectory(prefix="reel-preview-encode-") as tmp:
            encoded = os.path.join(tmp, "delivery.mp4")
            _encode_brand(video_path, encoded, caption, cfg, profile_cfg, mask_top, mask_bot)
            stamp = min(1., _source_video_info(video_path)["duration"] / 2)
            subprocess.run([_ffmpeg_exe(), "-y", "-v", "error", "-threads", "1", "-i", encoded,
                            "-ss", str(stamp), "-frames:v", "1", "-threads", "1",
                            output_path], check=True, capture_output=True)
        return output_path
    with tempfile.TemporaryDirectory(prefix="reel-brand-") as tmp:
        overlay = os.path.join(tmp, "branding.png")
        graph = _branding_filter(video_path, cfg, caption, profile_cfg, mask_top, mask_bot, overlay)
        cmd = [_ffmpeg_exe(), "-y", "-v", "error", "-filter_complex_threads", "1"]
        if preview:
            stamp = min(1., _source_video_info(video_path)["duration"] / 2)
            cmd += ["-ss", str(stamp)]
        cmd += ["-threads", str(BRAND_THREADS), "-i", video_path, "-threads", "1", "-i", overlay]
        if preview:
            graph += ";[out]scale='min(540,iw)':-2[still]"
            subprocess.run(cmd + ["-filter_complex", graph, "-map", "[still]", "-frames:v", "1",
                                  "-threads", "1", output_path], check=True, capture_output=True)
            return output_path
        cmd += ["-filter_complex", graph, "-map", "[out]"]
        cmd += ["-map", "0:a?", "-c:v", "libx264", "-preset", BRAND_PRESET,
                # Delivery quality: crisp text without lossless upload sizes.
                "-crf", "22", "-pix_fmt", "yuv420p", "-threads", str(BRAND_THREADS),
                "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart"]
        # Stamp the source id into the file so the posting history survives a
        # re-render. Read it back with: ffprobe -show_entries format_tags=comment
        cmd += ["-metadata", "comment=instalaz_key=%s" % source_identity(video_path)]
        metadata = read_post_metadata(video_path)
        if metadata:
            cmd += ["-metadata", f"creation_time={metadata['original_post_date']}"]
        pitch = float(cfg.get("audio_pitch", 1) or 1)
        if abs(pitch-1) >= .001:
            if not .5 <= pitch <= 2:
                raise ValueError("audio_pitch must be between 0.5 and 2")
            cmd += ["-af", f"aresample=44100,asetrate=44100*{pitch},aresample=44100,atempo={1/pitch}"]
        cmd.append(output_path)
        result = subprocess.run(cmd, capture_output=True)
        if result.returncode:
            raise RuntimeError(result.stderr.decode("utf-8", "replace")[-4000:])
    return output_path


def _job_brand_config(video_path, cfg):
    resolved, _ = _resolve_brand_preset(cfg)
    merged = {**BRAND_DEFAULTS, **resolved}
    if merged.get("randomize_variation"):
        # Stable per source/config so preview and render choose the same variation.
        rng = random.Random(os.path.abspath(video_path) + json.dumps(merged, sort_keys=True))
        merged["audio_pitch"] = rng.uniform(*merged["pitch_range"])
        merged["zoom_factor"] = rng.uniform(*merged["zoom_range"])
        merged["randomize_variation"] = False
    return merged


def _ffmpeg_exe():
    if os.getenv("ANDROID_ROOT"):
        return "ffmpeg"
    try:
        from imageio_ffmpeg import get_ffmpeg_exe
        return get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"
