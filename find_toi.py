#!/usr/bin/env python3
"""
Find papers/magazines from Telegram channels whose filenames contain specified keywords and a date in DD-MM-YYYY.

Usage:
    python find_toi.py [--date DD-MM-YYYY] [--keywords KEY1,KEY2] [--ai-query QUERY]

Requires:
- TELEGRAM_API_ID and TELEGRAM_API_HASH environment variables
- A valid Telethon session file named `toi_session.session` in the project root
- For --ai-query: OPENAI_MODEL (required), OPENAI_API_KEY / OPENAI_BASE_URL (optional)
"""

import argparse
import asyncio
import logging
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional

import paths
from openai_compat import OpenAICompatConfigError, load_openai_compat
from telegram_links import message_deep_link

paths.load_env()
try:
    from telethon import TelegramClient, errors
    from telethon.tl.types import DocumentAttributeFilename, Message
except Exception:
    TelegramClient = None  # type: ignore
    DocumentAttributeFilename = object  # type: ignore
    Message = object  # type: ignore
    errors = None  # type: ignore
# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler(paths.logs_dir() / "find_toi.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(__name__)

# Fix console encoding for Windows
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass  # If reconfigure fails, continue anyway

NEWSPAPER_PROFILES = {
    "toi": {
        "label": "TOI",
        "keywords": ["TOI", "TOIH"],
        "aliases": [r"(?<![A-Za-z0-9])TOIH?(?![A-Za-z0-9])"],
        "city_aliases": [r"(?<![A-Za-z0-9])hyd(?:erabad)?(?![A-Za-z0-9])"],
        "city_description": "Hyderabad/Hyd",
    },
    "toi_any": {
        "label": "TOI (Any City)",
        "keywords": ["TOI", "TOIH"],
        "aliases": [r"(?<![A-Za-z0-9])TOIH?(?![A-Za-z0-9])"],
        "city_aliases": [],
        "city_description": "Any city",
    },
    "dc": {
        "label": "DC",
        "keywords": ["DC", "Deccan Chronicle"],
        "aliases": [
            r"(?<![A-Za-z0-9])DC(?![A-Za-z0-9])",
            r"Deccan[\s_-]+Chronicle",
        ],
        "city_aliases": [r"(?<![A-Za-z0-9])hyd(?:erabad)?(?![A-Za-z0-9])"],
        "city_description": "Hyderabad/Hyd",
    },
}
DEFAULT_NEWSPAPER = "toi"
DEFAULT_KEYWORDS = NEWSPAPER_PROFILES[DEFAULT_NEWSPAPER]["keywords"]
SESSION_NAME = str(paths.session_base())


def get_env_api_credentials():
    api_id = os.getenv("TG_API_ID")
    api_hash = os.getenv("TG_API_HASH")
    return api_id, api_hash


async def retry_with_backoff(func, *args, max_retries=5, initial_delay=1, **kwargs):
    """Retry an async operation with exponential backoff for database lock errors."""
    delay = initial_delay
    for attempt in range(max_retries):
        try:
            return await func(*args, **kwargs)
        except sqlite3.OperationalError as e:
            if "database is locked" not in str(e):
                raise
            if attempt == max_retries - 1:
                logger.error(
                    f"Database lock persisted after {max_retries} retries. "
                    f"Possible causes: another instance running, file lock, or corrupted session. "
                    f"Try: 1) Close other instances, 2) Delete {SESSION_NAME}.session-shm and -wal files, "
                    f"3) Restart your system."
                )
                raise
            logger.warning(
                f"Database locked (attempt {attempt + 1}/{max_retries}), retrying in {delay}s..."
            )
            await asyncio.sleep(delay)
            delay *= 2  # Exponential backoff


def keyword_to_pattern(keyword: str) -> str:
    """Convert a filename keyword into a separator-tolerant regex fragment."""
    escaped = re.escape(keyword.strip()).replace(r"\ ", r"[\s_-]+")
    if re.fullmatch(r"[A-Za-z0-9]{1,4}", keyword.strip()):
        return rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])"
    return escaped


def compile_matchers(
    keywords: List[str], date_str: str, newspaper: str = DEFAULT_NEWSPAPER
):
    """Build regexes for the selected newspaper profile and date component."""
    # Parse the input date (DD-MM-YYYY)
    try:
        dt = datetime.strptime(date_str, "%d-%m-%Y")
        day = dt.day
        month = dt.month
        year = dt.year
        date_sep = r"[-./'\s_]"

        # Build multiple date pattern variations
        date_patterns = [
            rf"{day:02d}{date_sep}{month:02d}{date_sep}{year}",  # 29-11-2025, 29.11.2025, 29'11'2025
            rf"{day:02d}{date_sep}{month:02d}",  # 29-11, 29.11, 29'11
            rf"{day}{date_sep}{month:02d}{date_sep}{year}",  # 9-11-2025 (day without leading zero)
            rf"{day}{date_sep}{month:02d}",  # 9-11, 9.11, 9'11
        ]
        date_pattern = "|".join(date_patterns)
    except ValueError:
        # Fallback to exact match if date parsing fails
        date_pattern = re.escape(date_str)

    profile = NEWSPAPER_PROFILES.get(newspaper.lower())
    city_patterns = profile["city_aliases"] if profile else []
    if profile and keywords == profile["keywords"]:
        paper_patterns = profile["aliases"]
    else:
        paper_patterns = [keyword_to_pattern(k) for k in keywords]
    paper_pattern = "|".join(paper_patterns)

    # Match files that contain the selected paper and (if configured) city aliases.
    if city_patterns:
        city_pattern = "|".join(city_patterns)
        base_pattern = rf"(?=.*(?:{paper_pattern}))(?=.*(?:{city_pattern}))"
    else:
        base_pattern = rf"(?=.*(?:{paper_pattern}))"
    base_regex = re.compile(base_pattern, re.IGNORECASE)
    date_regex = re.compile(date_pattern, re.IGNORECASE)
    return base_regex, date_regex


def should_scan_message_date(msg_date, target_date) -> bool:
    """Use message dates as a bounded search window, not an exact-match requirement."""
    if not target_date or not msg_date:
        return True

    # Files are often posted slightly before/after the paper date.
    # Keep a tight window for performance, then let the filename regex decide.
    return (
        target_date - timedelta(days=2) <= msg_date <= target_date + timedelta(days=1)
    )


def is_target_day_post(msg_date, target_date) -> bool:
    """Return True when the Telegram message itself was posted on the target day."""
    return bool(msg_date and target_date and msg_date == target_date)


def extract_filename_from_message(msg: Message) -> Optional[str]:
    """Extract filename from a Telethon message with media attachment."""
    # Check for document attribute
    if hasattr(msg, "document") and msg.document:
        attrs = getattr(msg.document, "attributes", []) or []
        for attr in attrs:
            if isinstance(attr, DocumentAttributeFilename):
                return attr.file_name
    return None


def get_file_size(msg: Message) -> int:
    """Get file size in bytes from message."""
    if hasattr(msg, "document") and msg.document:
        return getattr(msg.document, "size", 0)
    return 0


def get_deep_link(dialog, msg) -> str:
    """Generate a Telegram deep link for a message (opens Telegram app directly)."""
    try:
        channel_username = getattr(dialog.entity, "username", None)
        return message_deep_link(
            channel_id=dialog.id,
            msg_id=msg.id,
            username=channel_username,
        )
    except Exception:
        return "N/A"


def play_alert_sound(repeats: int = 3) -> None:
    """Play an audible alert when a search completes with matches.

    Windows: uses winsound.Beep, falls back to the console bell.
    Other platforms: console bell (\\a) so it works over SSH/terminals too.
    Never raises — sound must not break the search result.
    """
    try:
        if sys.platform == "win32":
            try:
                import winsound

                for _ in range(max(1, repeats)):
                    # Two-tone siren: high then low, easy to hear.
                    winsound.Beep(880, 500)
                    winsound.Beep(660, 500)
                return
            except Exception:
                pass
        # Fallback: terminal bell.
        try:
            for _ in range(max(1, repeats)):
                print("\a", end="", flush=True)
                time.sleep(0.3)
        except Exception:
            pass
    except Exception:
        pass


async def ai_filter_matches(filenames: List[str], query: str) -> List[str]:
    """Use an OpenAI-compatible API to filter filenames based on a semantic query."""
    compat = load_openai_compat()

    try:
        prompt = (
            f"Given the following list of filenames from Telegram messages, "
            f"identify which ones best match the search query: '{query}'.\n"
            f"Return ONLY the matching filenames, one per line, no other text or explanation.\n\n"
            f"Filenames:\n" + "\n".join(filenames)
        )

        response = await compat.client.chat.completions.create(
            model=compat.model,
            messages=[{"role": "user", "content": prompt}],
            # ~1 line per filename; leave headroom for longer names.
            max_tokens=min(65536, max(2048, len(filenames) * 48 + 512)),
        )
        text = (response.choices[0].message.content or "").strip()
        matches = [line.strip() for line in text.split("\n") if line.strip()]
        return [f for f in matches if f in filenames]
    except Exception as e:
        logger.error(f"Error during AI filtering: {e}")
        return filenames


async def find_matching_files(
    keywords: List[str],
    date_str: str,
    verbose: bool,
    max_retries: int = 5,
    ai_query: Optional[str] = None,
    newspaper: str = DEFAULT_NEWSPAPER,
    out_results: Optional[List[dict]] = None,
):
    api_id, api_hash = get_env_api_credentials()
    profile = NEWSPAPER_PROFILES.get(newspaper.lower())
    newspaper_label = profile["label"] if profile else newspaper.upper()
    city_description = profile["city_description"] if profile else "Any city"
    logger.info(f"Starting {newspaper_label} PDF lookup for date: {date_str}")
    logger.info(f"Keywords: {keywords}, City filter: {city_description}")

    if TelegramClient is None:
        logger.error("Error: telethon is not installed. Please install it.")
        return 1
    if not api_id or not api_hash:
        logger.error("Error: TG_API_ID and TG_API_HASH must be set in environment.")
        return 1

    session_file = Path(SESSION_NAME + ".session")
    if not session_file.exists():
        logger.error(
            f"Session file not found: {session_file}. Make sure you have a valid Telethon session."
        )
        return 1

    logger.info(f"Using session file: {session_file}")
    client = TelegramClient(SESSION_NAME, int(api_id), api_hash)

    base_regex, date_regex = compile_matchers(keywords, date_str, newspaper)

    # Parse target date for message filtering
    try:
        target_date = datetime.strptime(date_str, "%d-%m-%Y").date()
        logger.info(f"Filtering messages from: {target_date}")
    except ValueError:
        logger.warning(f"Could not parse date {date_str}, will scan all messages")
        target_date = None

    logger.info("Connecting to Telegram...")
    await retry_with_backoff(client.start, max_retries=max_retries)
    logger.info("Successfully connected to Telegram")

    matches = []  # list of tuples: (dialog, msg, filename, channel_title, file_size)

    try:
        logger.info(
            "Starting channel scan (filtering for newspaper/epaper channels only)..."
        )
        scanned = 0
        async for dialog in client.iter_dialogs():
            # only channels (broadcast)
            if not getattr(dialog.entity, "broadcast", False):
                continue

            title = getattr(dialog.entity, "title", None) or ""
            title_l = title.lower()

            # Channel name filter
            _channel_filters = ("newspapers", "newspaper", "epaper", "paper", "epapers")
            if not any(k in title_l for k in _channel_filters):
                logger.debug(
                    f"Skipping channel (no newspaper keywords in name): {title}"
                )
                continue

            scanned += 1
            logger.info(f"[{scanned}] Scanning channel: {title}")

            async for msg in client.iter_messages(dialog.id, limit=None):
                if not getattr(msg, "media", None):
                    continue

                msg_date = None
                if target_date and getattr(msg, "date", None):
                    try:
                        msg_date = msg.date.date()
                    except Exception:
                        msg_date = None

                    if msg_date:
                        if msg_date < target_date - timedelta(days=2):
                            # Telegram yields messages newest to oldest. If we hit much older messages, stop scanning.
                            logger.debug(
                                f"Reached messages older than {target_date - timedelta(days=2)}. Breaking early."
                            )
                            break
                        if not should_scan_message_date(msg_date, target_date):
                            continue

                fname = extract_filename_from_message(msg)
                if not fname:
                    continue

                is_match = False
                if ai_query:
                    is_match = True
                else:
                    has_base_match = bool(base_regex.search(fname))
                    has_date_in_filename = bool(date_regex.search(fname))
                    posted_on_target_day = is_target_day_post(msg_date, target_date)
                    is_match = has_base_match and (
                        has_date_in_filename or posted_on_target_day
                    )

                if is_match:
                    size = get_file_size(msg)
                    matches.append((dialog, msg, fname, title, size))
                    size_mb = size / (1024 * 1024) if size else 0.0
                    if not ai_query:
                        deep_link = get_deep_link(dialog, msg)
                        logger.info(
                            f"[MATCH] {fname} | Channel: {title} | Size: {size_mb:.2f} MB | msg_id: {msg.id} | Link: {deep_link}"
                        )

        if not matches:
            logger.warning(f"No matching files found for {date_str}")
            return 2

        if ai_query:
            logger.info(f"Performing AI semantic search for: '{ai_query}'...")
            filenames = [m[2] for m in matches]
            try:
                ai_matches_filenames = await ai_filter_matches(filenames, ai_query)
            except OpenAICompatConfigError as e:
                logger.error("%s", e)
                return 1

            filtered_matches = [m for m in matches if m[2] in ai_matches_filenames]
            if not filtered_matches:
                logger.warning(f"AI search found no matches for: '{ai_query}'")
                return 2
            matches = filtered_matches

            for dialog, msg, fname, title, size in matches:
                size_mb = size / (1024 * 1024) if size else 0.0
                deep_link = get_deep_link(dialog, msg)
                logger.info(
                    f"[MATCH] {fname} | Channel: {title} | Size: {size_mb:.2f} MB | msg_id: {msg.id} | Link: {deep_link}"
                )

        matches.sort(key=lambda x: x[4] or 0, reverse=True)

        logger.info(
            f"\nSummary: Found {len(matches)} matching file(s). Listing all with deep links:"
        )
        for idx, (dialog, msg, fname, channel_title, size) in enumerate(matches, 1):
            size_mb = (size / (1024 * 1024)) if size else 0.0
            deep_link = get_deep_link(dialog, msg)

            logger.info(
                f"[{idx}] {fname} | Channel: {channel_title} | Size: {size_mb:.2f} MB"
            )
            logger.info(f"     Link: {deep_link}")

            if out_results is not None:
                out_results.append(
                    {
                        "filename": fname,
                        "channel": channel_title,
                        "size_mb": round(size_mb, 2),
                        "msg_id": msg.id,
                        "date": (
                            msg.date.isoformat() if getattr(msg, "date", None) else None
                        ),
                        "deep_link": deep_link,
                        "newspaper": newspaper,
                    }
                )

        return 0

    except errors.RPCError as e:
        logger.error(f"Telegram RPC error: {e}", exc_info=True)
    except Exception as e:
        logger.error(f"Unexpected error while scanning: {e}", exc_info=True)
    finally:
        logger.info("Disconnecting from Telegram...")
        await client.disconnect()

    # Reached only after a scan exception above (found/no-match return
    # inside the try). Exit 1 = error, so the GUI stops auto-repeat and
    # api_server reports a failure instead of "no matches".
    return 1


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Find papers/magazines deep links from Telegram channels"
    )
    parser.add_argument("--date", help="Override date in DD-MM-YYYY format")
    parser.add_argument(
        "--keywords",
        help="Comma-separated keywords to match in filename (defaults depend on newspaper)",
    )
    parser.add_argument(
        "--newspaper",
        choices=sorted(NEWSPAPER_PROFILES),
        default=DEFAULT_NEWSPAPER,
        help="Newspaper to search for (default toi)",
    )
    parser.add_argument(
        "--ai-query",
        help="Use OpenAI-compatible AI to semantically search for files",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Verbose output")
    parser.add_argument(
        "--retry",
        type=int,
        default=5,
        help="Number of retries for database lock errors (default 5)",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Run continuously: repeat the search until files are found "
        "(stop + alert sound on success).",
    )
    parser.add_argument(
        "--loop-interval",
        type=float,
        default=60.0,
        help="Seconds to wait between attempts in --loop mode (default 60)",
    )
    parser.add_argument(
        "--loop-max",
        type=int,
        default=0,
        help="Max attempts in --loop mode (default 0 = infinite until found)",
    )
    parser.add_argument(
        "--no-sound",
        action="store_true",
        help="Disable the alert sound on success (loop and single-run)",
    )
    return parser.parse_args(argv)


def validate_date(date_str: str) -> Optional[str]:
    try:
        datetime.strptime(date_str, "%d-%m-%Y")
        return date_str
    except Exception:
        return None


def main(argv=None):
    args = parse_args(argv)

    if args.date:
        date_str = validate_date(args.date)
        if not date_str:
            logger.error("Date must be in DD-MM-YYYY format")
            return 1
    else:
        date_str = datetime.now().strftime("%d-%m-%Y")

    profile = NEWSPAPER_PROFILES[args.newspaper]
    keywords = profile["keywords"]
    if args.keywords:
        keywords = [k.strip() for k in args.keywords.split(",") if k.strip()]

    def _run_once() -> int:
        return asyncio.run(
            find_matching_files(
                keywords=keywords,
                date_str=date_str,
                verbose=args.verbose,
                max_retries=args.retry,
                ai_query=args.ai_query,
                newspaper=args.newspaper,
            )
        ) or 0

    try:
        if not args.loop:
            return_code = _run_once()
            if return_code == 0 and not args.no_sound:
                play_alert_sound()
            return return_code

        interval = max(1.0, float(args.loop_interval))
        max_attempts = max(0, int(args.loop_max))
        attempt = 0
        logger.info(
            "Loop mode: repeating every %.0fs until files are found "
            "(Ctrl+C to stop)%s.",
            interval,
            f", max {max_attempts} attempts" if max_attempts else "",
        )
        while True:
            attempt += 1
            logger.info("Attempt %s — searching...", attempt)
            return_code = _run_once()
            if return_code == 0:
                logger.info(
                    "Search complete — file(s) found on attempt %s.", attempt
                )
                if not args.no_sound:
                    play_alert_sound()
                return 0
            if max_attempts and attempt >= max_attempts:
                logger.warning(
                    "Loop stopped after %s attempt(s) with no matches.", attempt
                )
                return 2
            logger.info(
                "No matches on attempt %s — retrying in %.0fs...",
                attempt,
                interval,
            )
            time.sleep(interval)
    except KeyboardInterrupt:
        logger.warning("Interrupted by user")
        return 1
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
