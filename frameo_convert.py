#!/usr/bin/env python3
"""
frameo_convert.py
-----------------
Converts HEIC, MOV, and JPG files to Frameo-compatible formats.

Supported conversions:
  HEIC  -> JPG  (via pillow-heif)
  MOV   -> MP4  (via ffmpeg, H.264 + AAC, capped at frame resolution)
  JPG   -> JPG  (resized only if exceeding frame resolution)

Output target: SD card or USB drive (FAT32, <=32GB)

Usage:
  python3 frameo_convert.py --input /path/to/immich/export --output /path/to/sd_card

Requirements:
  pip install pillow pillow-heif
  ffmpeg must be installed and on PATH (brew install ffmpeg / apt install ffmpeg)

Frame resolution options (set via --resolution):
  720p   = 1280x720   (common small frames)
  800p   = 1280x800   (common 10" frames, Frameo default)  <-- DEFAULT
  1080p  = 1920x1080  (large frames)
"""

import argparse
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

# ── Optional HEIC support ────────────────────────────────────────────────────
try:
    import pillow_heif
    from PIL import Image
    pillow_heif.register_heif_opener()
    HEIC_SUPPORTED = True
except ImportError:
    HEIC_SUPPORTED = False

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ── Resolution presets ───────────────────────────────────────────────────────
RESOLUTIONS = {
    "720p":  (1280, 720),
    "800p":  (1280, 800),   # Frameo 10" default
    "1080p": (1920, 1080),
}

# ── File type groups ─────────────────────────────────────────────────────────
PHOTO_EXTS = {".heic", ".jpg", ".jpeg"}
VIDEO_EXTS = {".mov"}
SKIP_EXTS  = {".ds_store", ".aae", ".thm"}   # sidecar/metadata files


# ─────────────────────────────────────────────────────────────────────────────
# Photo conversion
# ─────────────────────────────────────────────────────────────────────────────

def convert_photo(src: Path, dst_dir: Path, max_w: int, max_h: int) -> Path | None:
    """
    Convert a photo to JPG and resize if larger than frame resolution.
    Returns the output path, or None on failure.
    """
    if not HEIC_SUPPORTED and src.suffix.lower() == ".heic":
        log.warning("SKIP  %s  (pillow-heif not installed — run: pip install pillow-heif)", src.name)
        return None

    dst = dst_dir / (src.stem + ".jpg")

    try:
        with Image.open(src) as img:
            # Preserve EXIF orientation
            img = _apply_exif_orientation(img)

            # Convert to RGB (HEIC can be RGBA or other modes)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")

            # Resize only if image exceeds frame resolution
            w, h = img.size
            if w > max_w or h > max_h:
                img.thumbnail((max_w, max_h), Image.LANCZOS)
                log.info("RESIZE  %s  (%dx%d -> %dx%d)", src.name, w, h, *img.size)

            img.save(dst, "JPEG", quality=90, optimize=True)
            log.info("OK      %s -> %s", src.name, dst.name)
            return dst

    except Exception as exc:
        log.error("FAIL    %s  (%s)", src.name, exc)
        return None


def _apply_exif_orientation(img: "Image.Image") -> "Image.Image":
    """Rotate image according to EXIF orientation tag so Frameo displays correctly."""
    try:
        from PIL import ImageOps
        return ImageOps.exif_transpose(img)
    except Exception:
        return img


# ─────────────────────────────────────────────────────────────────────────────
# Video conversion
# ─────────────────────────────────────────────────────────────────────────────

def convert_video(src: Path, dst_dir: Path, max_w: int, max_h: int) -> Path | None:
    """
    Re-encode MOV -> MP4 (H.264 video + AAC audio).
    Caps resolution at frame max and strips metadata that can confuse Frameo.
    Returns the output path, or None on failure.
    """
    dst = dst_dir / (src.stem + ".mp4")

    # ffmpeg scale filter: shrink if larger than frame, keep aspect ratio,
    # ensure width/height are divisible by 2 (H.264 requirement).
    scale_filter = (
        f"scale='if(gt(iw,{max_w}),{max_w},iw)':"
        f"'if(gt(ih,{max_h}),{max_h},ih)':"
        f"force_original_aspect_ratio=decrease,"
        f"scale=trunc(iw/2)*2:trunc(ih/2)*2"
    )

    cmd = [
        "ffmpeg", "-y",                         # overwrite without prompt
        "-i", str(src),
        "-vf", scale_filter,
        "-c:v", "libx264",                      # H.264 — widest Frameo support
        "-preset", "slow",                      # better compression, small files
        "-crf", "23",                           # quality (18=lossless, 28=low)
        "-c:a", "aac",                          # AAC audio
        "-b:a", "128k",
        "-movflags", "+faststart",              # allows playback before full download
        "-map_metadata", "-1",                  # strip metadata (privacy + compat)
        str(dst),
    ]

    log.info("ENCODE  %s -> %s", src.name, dst.name)

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=300,   # 5 min max per video
        )
        if result.returncode != 0:
            log.error("FAIL    %s\n%s", src.name, result.stderr[-500:])
            dst.unlink(missing_ok=True)
            return None

        log.info("OK      %s (%.1f MB)", dst.name, dst.stat().st_size / 1_048_576)
        return dst

    except FileNotFoundError:
        log.error(
            "ffmpeg not found. Install it:\n"
            "  macOS:  brew install ffmpeg\n"
            "  Ubuntu: sudo apt install ffmpeg\n"
            "  Windows: https://ffmpeg.org/download.html"
        )
        sys.exit(1)
    except subprocess.TimeoutExpired:
        log.error("TIMEOUT %s (exceeded 5 min)", src.name)
        dst.unlink(missing_ok=True)
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Convert Immich exports (HEIC/MOV/JPG) to Frameo-compatible files."
    )
    parser.add_argument(
        "--input", "-i", required=True,
        help="Folder containing files exported from Immich"
    )
    parser.add_argument(
        "--output", "-o", required=True,
        help="Destination folder (SD card root or USB drive)"
    )
    parser.add_argument(
        "--resolution", "-r", default="800p",
        choices=list(RESOLUTIONS.keys()),
        help="Max display resolution of your Frameo frame (default: 800p = 1280x800)"
    )
    parser.add_argument(
        "--recursive", action="store_true", default=True,
        help="Recursively scan subfolders (default: True)"
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print what would be converted without doing anything"
    )
    args = parser.parse_args()

    src_root = Path(args.input).expanduser().resolve()
    dst_root = Path(args.output).expanduser().resolve()
    max_w, max_h = RESOLUTIONS[args.resolution]

    if not src_root.is_dir():
        log.error("Input folder not found: %s", src_root)
        sys.exit(1)

    if not args.dry_run:
        dst_root.mkdir(parents=True, exist_ok=True)

    log.info("Input:      %s", src_root)
    log.info("Output:     %s", dst_root)
    log.info("Resolution: %s (%dx%d)", args.resolution, max_w, max_h)
    log.info("Dry run:    %s", args.dry_run)
    log.info("─" * 60)

    # ── Collect files ────────────────────────────────────────────────────────
    pattern = "**/*" if args.recursive else "*"
    all_files = [f for f in src_root.glob(pattern) if f.is_file()]

    photos = [f for f in all_files if f.suffix.lower() in PHOTO_EXTS]
    videos = [f for f in all_files if f.suffix.lower() in VIDEO_EXTS]
    skipped = [f for f in all_files
               if f.suffix.lower() not in PHOTO_EXTS | VIDEO_EXTS | SKIP_EXTS]

    log.info("Found: %d photos, %d videos, %d unknown (will skip)", len(photos), len(videos), len(skipped))
    for f in skipped:
        log.info("SKIP    %s  (unsupported extension %s)", f.name, f.suffix)

    if args.dry_run:
        log.info("\n── DRY RUN — no files written ──")
        for f in photos:
            log.info("WOULD CONVERT  %s -> %s.jpg", f.name, f.stem)
        for f in videos:
            log.info("WOULD CONVERT  %s -> %s.mp4", f.name, f.stem)
        return

    # ── Convert ──────────────────────────────────────────────────────────────
    ok = fail = 0

    for src in photos:
        result = convert_photo(src, dst_root, max_w, max_h)
        if result:
            ok += 1
        else:
            fail += 1

    for src in videos:
        result = convert_video(src, dst_root, max_w, max_h)
        if result:
            ok += 1
        else:
            fail += 1

    log.info("─" * 60)
    log.info("Done. ✅ %d converted  ❌ %d failed", ok, fail)

    if fail > 0:
        log.warning("Some files failed. Check the log above for details.")
        sys.exit(1)


if __name__ == "__main__":
    main()
