# cleanshot-renamer

Watches a folder for [CleanShot](https://cleanshot.com/) screenshots and renames them with a content-derived description from Google Gemini Flash.

```
CleanShot - Arc - PostHog - 2025-07-23 175155@2x.jpg
        →  2025-07-23-event-tier-pricing-usage.jpg
```

The original capture date is preserved; the rest is whatever Gemini decides best describes the screenshot, kebab-cased.

## How it works

- A `watchdog` observer watches the configured folder.
- When a new file matching `^CleanShot.*\.(png|jpe?g|gif|webp|heic)$` lands, the script waits until the file size has been stable for 1.5s (avoids partial writes).
- Before sending to Gemini, the image is downscaled in memory to 768px on its longest edge and JPEG-encoded — Gemini bills images by 768×768 tiles, so this drops a typical full-res `@2x` screenshot from ~9 tiles to 1 (roughly 9× cheaper). The file on disk is never modified by this step.
- `gemini-2.5-flash` returns a 3–6 word description, which is sanitized to lowercase kebab-case and combined with the date from the original filename (or `mtime` as a fallback).
- The file is renamed in place. On collision a `-2`, `-3`, ... suffix is appended.
- Already-renamed files (matching `^\d{4}-\d{2}-\d{2}-[a-z0-9-]+\.\w+$`) are ignored, so the loop is self-protecting.
- On startup, any pre-existing un-renamed CleanShot files in the folder are processed (catch-up after the daemon was off).

## Requirements

- macOS
- Python 3.13 (3.11 / 3.12 also work; 3.14 has an `ensurepip` issue at the time of writing)
- A [Google AI Studio](https://aistudio.google.com/) API key with access to Gemini 2.5 Flash

## Setup

```sh
git clone <this-repo>
cd cleanshot-renamer

python3.13 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env
# edit .env and paste your key
chmod 600 .env
```

By default the script watches `~/Documents/cleanshot_exports`. Edit `WATCH_DIR` near the top of `renamer.py` if yours lives elsewhere.

## Usage

**Manual run** (foreground, useful for testing):

```sh
.venv/bin/python renamer.py             # watch indefinitely
.venv/bin/python renamer.py --once      # process existing files and exit
.venv/bin/python renamer.py --dry-run   # call Gemini but log proposed renames instead of applying them
```

Logs go to `~/Library/Logs/cleanshot-renamer.log` and stdout.

**Run as a launchd agent** (always-on background daemon, starts at login):

The included plist hardcodes user-specific paths — edit it before installing if your username isn't `bailey.jennings` or your project lives elsewhere.

```sh
cp com.bailey.cleanshot-renamer.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.bailey.cleanshot-renamer.plist
```

To stop:

```sh
launchctl unload ~/Library/LaunchAgents/com.bailey.cleanshot-renamer.plist
```

To check it's running:

```sh
launchctl list | grep cleanshot-renamer
```

stdout/stderr from the daemon land in `~/Library/Logs/cleanshot-renamer.{out,err}.log`.

## Customizing

All knobs are constants near the top of `renamer.py`. Edit in place — there's no config file by design.

### Watch a different folder

```python
WATCH_DIR = Path.home() / "Documents" / "cleanshot_exports"
```

Point this at wherever your screenshots land. Common alternatives: `Path.home() / "Desktop"`, `Path.home() / "Screenshots"`, `Path("/some/absolute/path")`.

### Match a different filename pattern

If you don't use CleanShot, change the regex:

```python
CLEANSHOT_RE = re.compile(r"^CleanShot.*\.(png|jpe?g|gif|webp|heic)$", re.IGNORECASE)
```

Examples:
- macOS default screenshots: `r"^Screenshot \d{4}-\d{2}-\d{2}.*\.(png|jpe?g)$"`
- Anything that isn't already date-prefixed: `r"^(?!\d{4}-\d{2}-\d{2}-).*\.(png|jpe?g|gif|webp|heic)$"`
- All images regardless of name: `r".*\.(png|jpe?g|gif|webp|heic)$"` — careful, this will rename anything you drop in the folder.

If you change the input regex, also consider whether `RENAMED_RE` (the loop-protection regex matching files we already renamed) still makes sense for your output format.

### Change the output naming format

The output is built here in `_process_inner`:

```python
base = f"{date_prefix}-{description}"
target = resolve_target(path.parent, base, ext)
```

Tweak to taste:
- Drop the date entirely: `base = description`
- Snake_case instead of kebab: change the sanitizer (`sanitize_description`) — replace hyphens with underscores in the substitutions and in `RENAMED_RE`.
- Add a prefix/suffix: `base = f"shot-{date_prefix}-{description}"`

If you change the format, update `RENAMED_RE` too so already-renamed files keep getting skipped — otherwise you'll loop on your own output.

### Tune the description Gemini returns

The prompt lives at `PROMPT`. Edit it freely. Things people commonly want to change:

- **Length**: "3 to 6 words" → "5 to 10 words" for more detail (filenames get longer; bump the 60-char cap in `sanitize_description` if you go big).
- **Style**: tell it to focus on the app, the content, the action, etc. Examples: "Describe the app and main UI element shown" or "Describe the bug or error visible in this screenshot".
- **Domain hints**: if all your screenshots are from one product, mention it: "These screenshots are from a job-marketplace product called Snagajob; describe the page and primary state."

The output is always sanitized to `[a-z0-9-]` — Gemini can't break the renaming logic by returning weird characters.

### Use a different Gemini model

```python
MODEL = "gemini-2.5-flash"
```

`gemini-2.5-flash-lite` is cheaper and faster but produces less specific descriptions. `gemini-2.5-pro` is more accurate at higher cost — overkill for filenames, in my experience. `gemini-flash-latest` always points at the current Flash model.

### Adjust retry behavior

```python
MAX_ATTEMPTS = 4
RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
```

Backoff is `2 ** attempt` seconds, so 4 attempts = up to 30 seconds of retry per file. Bump `MAX_ATTEMPTS` if Gemini is being especially throttled, or lower if you'd rather skip flaky files faster and let the next FS event / restart catch them.

### Resize threshold

```python
MAX_DIM_PX = 768
JPEG_QUALITY = 85
```

`MAX_DIM_PX` is the longest-edge ceiling we resize to before sending to Gemini. 768 is the sweet spot — it's exactly Gemini's tile size, so a downscaled image costs a single tile (~258 tokens) regardless of original dimensions. Going lower (e.g. 512) doesn't save more tokens but does lose detail the model could use; going higher (e.g. 1024) puts you back into 4-tile territory unnecessarily. Don't change this unless you know what you're doing.

Images already smaller than `MAX_DIM_PX` on their longest edge are sent as-is in their original format (PNG transparency preserved, etc.) — no re-encode wasted.

`JPEG_QUALITY` 85 is a good size/quality tradeoff for screenshots; bump to 95 if you ever notice the model misreading text.

### File-stability debounce

If your screenshot tool writes files in chunks and 1.5s isn't enough, raise `STABLE_REQUIRED_DURATION`. If you're impatient and your tool writes atomically, drop it to 0.5.

### Plist customization

If you're installing the launchd agent on your own machine, edit `com.bailey.cleanshot-renamer.plist`:

- Change the `Label` from `com.bailey.cleanshot-renamer` to `com.<yourname>.cleanshot-renamer`. The plist filename should match the label.
- Replace `/Users/bailey.jennings/` with your home directory in `ProgramArguments`, `WorkingDirectory`, `StandardOutPath`, and `StandardErrorPath`.

A quick way:

```sh
sed -i '' "s|/Users/bailey.jennings|$HOME|g; s|com.bailey|com.$(whoami)|g" com.bailey.cleanshot-renamer.plist
mv com.bailey.cleanshot-renamer.plist "com.$(whoami).cleanshot-renamer.plist"
```

## Cost

Gemini 2.5 Flash bills images by 768×768 tile count. Because we downscale to a single tile before sending, a screenshot costs roughly **$0.00003** in input tokens plus ~$0.00001 for the tiny output — call it $0.00004 per file. A 5,000-image backfill runs about $0.20. Without the resize step, the same backfill would be 8–10× that.

If your screenshots are routinely small (e.g. ≤768px on the long edge), no resize happens and you pay the same single-tile rate.

## Notes and caveats

- The startup catch-up scan will process every un-renamed CleanShot file in the folder when the daemon launches. If you have thousands of legacy files, run `--once` deliberately first rather than letting launchd discover them on first load.
- The Gemini API throttles aggressively under load. Transient 503/429 errors are retried with exponential backoff (4 attempts).
- The processed-set is in-memory only — a daemon restart re-evaluates the folder. This is intentional: failed files get another chance after restart.
- The in-memory resize uses Pillow + pillow-heif. The original file on disk is never touched until the final atomic rename.
