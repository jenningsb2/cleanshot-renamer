"""
CleanShot auto-renamer.

Watches a folder for CleanShot screenshots, sends each to Gemini Flash for a
short description, and renames the file to YYYY-MM-DD-kebab-case-description.ext.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
import time
from datetime import datetime
from io import BytesIO
from pathlib import Path
from threading import Lock

import pillow_heif
from dotenv import load_dotenv
from google import genai
from google.genai import types
from PIL import Image
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

pillow_heif.register_heif_opener()

WATCH_DIR = Path.home() / "Documents" / "cleanshot_exports"
LOG_PATH = Path.home() / "Library" / "Logs" / "cleanshot-renamer.log"
MODEL = "gemini-2.5-flash"

CLEANSHOT_RE = re.compile(r"^CleanShot.*\.(png|jpe?g|gif|webp|heic)$", re.IGNORECASE)
RENAMED_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-[a-z0-9-]+\.\w+$")
DATE_IN_NAME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")

EXT_TO_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".heic": "image/heic",
}

# Gemini bills images by 768x768 tiles. An image whose longest edge is ≤768
# costs a single tile (~258 tokens) regardless of original size. Resizing to
# this ceiling is ~8-10x cheaper for typical 2x screenshots.
MAX_DIM_PX = 768
JPEG_QUALITY = 85

PROMPT = (
    "Describe this screenshot in 3 to 6 words for use as a filename. "
    "Output only kebab-case lowercase words separated by hyphens. "
    "No punctuation, no file extension, no date, no quotes, no explanation. "
    "Example: react-native-build-error-stack-trace"
)

STABLE_POLL_INTERVAL = 0.5
STABLE_REQUIRED_DURATION = 1.5
STABLE_TIMEOUT = 30.0


def setup_logging() -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(LOG_PATH),
            logging.StreamHandler(sys.stdout),
        ],
    )


def is_cleanshot_file(path: Path) -> bool:
    return CLEANSHOT_RE.match(path.name) is not None


def is_already_renamed(path: Path) -> bool:
    return RENAMED_RE.match(path.name) is not None


def extract_date(path: Path) -> str:
    match = DATE_IN_NAME_RE.search(path.name)
    if match:
        return match.group(1)
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")


def wait_until_stable(path: Path) -> bool:
    """Block until file size has been unchanged for STABLE_REQUIRED_DURATION."""
    deadline = time.monotonic() + STABLE_TIMEOUT
    last_size = -1
    stable_since: float | None = None
    while time.monotonic() < deadline:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return False
        now = time.monotonic()
        if size == last_size and size > 0:
            if stable_since is None:
                stable_since = now
            elif now - stable_since >= STABLE_REQUIRED_DURATION:
                return True
        else:
            stable_since = None
            last_size = size
        time.sleep(STABLE_POLL_INTERVAL)
    return False


def sanitize_description(raw: str) -> str:
    s = raw.strip().lower()
    s = re.sub(r"[\s_]+", "-", s)
    s = re.sub(r"[^a-z0-9-]", "", s)
    s = re.sub(r"-+", "-", s).strip("-")
    return s[:60].rstrip("-")


RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 4


def encode_for_gemini(path: Path) -> tuple[bytes, str]:
    """Return (bytes, mime) optimized for token cost.

    Already-small images (longest edge ≤ MAX_DIM_PX) are sent as-is. Larger
    images are downscaled and JPEG-encoded in memory; the file on disk is
    untouched.
    """
    original_mime = EXT_TO_MIME.get(path.suffix.lower())
    with Image.open(path) as img:
        if max(img.size) <= MAX_DIM_PX and original_mime:
            return path.read_bytes(), original_mime
        img = img.convert("RGB")
        img.thumbnail((MAX_DIM_PX, MAX_DIM_PX), Image.LANCZOS)
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=True)
        return buf.getvalue(), "image/jpeg"


def describe_image(client: genai.Client, path: Path) -> str:
    image_bytes, mime = encode_for_gemini(path)
    parts = [
        PROMPT,
        types.Part.from_bytes(data=image_bytes, mime_type=mime),
    ]

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = client.models.generate_content(model=MODEL, contents=parts)
            break
        except Exception as e:
            code = getattr(e, "code", None) or getattr(e, "status_code", None)
            is_transient = code in RETRY_STATUS_CODES or "503" in str(e) or "429" in str(e)
            if not is_transient or attempt == MAX_ATTEMPTS:
                raise
            backoff = 2 ** attempt
            logging.warning("gemini transient error (attempt %d/%d), retrying in %ds: %s",
                            attempt, MAX_ATTEMPTS, backoff, e)
            time.sleep(backoff)

    text = (response.text or "").strip()
    cleaned = sanitize_description(text)
    if not cleaned:
        raise ValueError(f"gemini returned unusable description: {text!r}")
    return cleaned


def resolve_target(directory: Path, base: str, ext: str) -> Path:
    candidate = directory / f"{base}{ext}"
    if not candidate.exists():
        return candidate
    for n in range(2, 1000):
        candidate = directory / f"{base}-{n}{ext}"
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"could not find free filename for {base}{ext}")


class Renamer:
    def __init__(self, client: genai.Client, dry_run: bool) -> None:
        self.client = client
        self.dry_run = dry_run
        self.in_flight: set[str] = set()
        self.lock = Lock()

    def process(self, path: Path) -> None:
        key = str(path)
        with self.lock:
            if key in self.in_flight:
                return
            self.in_flight.add(key)
        try:
            self._process_inner(path)
        except Exception as e:
            logging.exception("failed to process %s: %s", path.name, e)
        finally:
            with self.lock:
                self.in_flight.discard(key)

    def _process_inner(self, path: Path) -> None:
        if not path.exists():
            return
        if not is_cleanshot_file(path) or is_already_renamed(path):
            return
        if not wait_until_stable(path):
            logging.warning("file never stabilized: %s", path.name)
            return

        date_prefix = extract_date(path)
        description = describe_image(self.client, path)
        ext = path.suffix.lower()
        base = f"{date_prefix}-{description}"
        target = resolve_target(path.parent, base, ext)

        if self.dry_run:
            logging.info("[dry-run] would rename %s -> %s", path.name, target.name)
            return

        os.rename(path, target)
        with self.lock:
            self.processed.add(str(target))
        logging.info("renamed %s -> %s", path.name, target.name)


class Handler(FileSystemEventHandler):
    def __init__(self, renamer: Renamer) -> None:
        self.renamer = renamer

    def _maybe_handle(self, path_str: str) -> None:
        path = Path(path_str)
        if is_cleanshot_file(path) and not is_already_renamed(path):
            self.renamer.process(path)

    def on_created(self, event) -> None:
        if not event.is_directory:
            self._maybe_handle(event.src_path)

    def on_moved(self, event) -> None:
        if not event.is_directory:
            self._maybe_handle(event.dest_path)


def startup_scan(directory: Path, renamer: Renamer) -> None:
    for entry in directory.iterdir():
        if entry.is_file() and is_cleanshot_file(entry) and not is_already_renamed(entry):
            logging.info("startup catch-up: %s", entry.name)
            renamer.process(entry)


def build_client() -> genai.Client:
    load_dotenv(Path(__file__).parent / ".env")
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY not set (check .env)")
    return genai.Client(api_key=api_key)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="log proposed renames without applying")
    parser.add_argument("--once", action="store_true", help="process existing files and exit (no watch)")
    args = parser.parse_args()

    setup_logging()

    if not WATCH_DIR.is_dir():
        logging.error("watch dir does not exist: %s", WATCH_DIR)
        sys.exit(1)

    client = build_client()
    renamer = Renamer(client=client, dry_run=args.dry_run)

    logging.info("starting cleanshot-renamer (dry_run=%s, once=%s) on %s",
                 args.dry_run, args.once, WATCH_DIR)

    startup_scan(WATCH_DIR, renamer)

    if args.once:
        return

    observer = Observer()
    observer.schedule(Handler(renamer), str(WATCH_DIR), recursive=False)
    observer.start()
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        logging.info("shutting down")
    finally:
        observer.stop()
        observer.join()


if __name__ == "__main__":
    main()
