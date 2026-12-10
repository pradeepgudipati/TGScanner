#!/usr/bin/env python3
"""
Find Magazine by Keyword Feature
Searches Telegram channels for English magazines and uses an OpenAI-compatible
API to evaluate relevance.
Outputs results to outputs/find_magazine_<timestamp>.json and .md.

Requires OPENAI_MODEL; optional OPENAI_API_KEY and OPENAI_BASE_URL
(see openai_compat.py).
"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from langdetect import DetectorFactory, detect
from telethon import TelegramClient
from telethon.tl.types import DocumentAttributeFilename, Message

import paths
from openai_compat import OpenAICompatConfigError, load_openai_compat
from telegram_links import message_deep_link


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
                logger.error(f"Database lock persisted after {max_retries} retries.")
                raise
            logger.warning(
                f"Database locked (attempt {attempt + 1}/{max_retries}), retrying in {delay}s..."
            )
            await asyncio.sleep(delay)
            delay *= 2


# For reproducible language detection
DetectorFactory.seed = 0

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler(paths.logs_dir() / "find_magazine.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(__name__)

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

# Constants
SESSION_NAME = str(paths.session_base())
OUTPUT_DIR = paths.outputs_dir()
CACHE_DIR = paths.cache_dir()
MAX_LLM_RETRIES = 5
# Upper bound for the pre-scan AI probe. Without it the OpenAI SDK waits 600s
# per attempt and retries twice, which makes an unavailable backend look like a
# frozen app.
DEFAULT_CONNECTIVITY_TIMEOUT = 60.0
DEFAULT_BATCH_DELAY = 40
# Local models typically have 4k–16k context; reserved max_tokens counts against it.
DEFAULT_BATCH_SIZE = 50
DEFAULT_MAX_AGE_DAYS = 90  # ~3 months; skip older channel posts
TOKENS_PER_DECISION = 48
MAX_COMPLETION_TOKENS_CAP = 4096
CAPTION_PROMPT_CHARS = 320
PUBLICATION_CACHE_TTL = 30 * 24 * 60 * 60
PUBLICATION_NEGATIVE_CACHE_TTL = 24 * 60 * 60
DDG_API_URL = "https://api.duckduckgo.com/"
WIKIPEDIA_API_URL = "https://en.wikipedia.org/w/api.php"
HTTP_USER_AGENT = "TelegramTOI/1.0 (magazine publication verification)"
# Bump whenever the relevance logic changes so stale cached decisions are
# re-evaluated instead of silently hiding matches.
DECISION_CACHE_VERSION = "2"
# Trailing words that qualify a publication name ("... Express", "... Weekly").
PUBLICATION_NAME_QUALIFIERS = frozenset(
    {
        "express",
        "supplement",
        "edition",
        "special",
        "weekly",
        "monthly",
        "daily",
        "today",
        "plus",
        "lite",
        "compact",
        "digest",
        "news",
        "times",
    }
)
MONTH_NAMES = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
MONTH_ALTERNATION = "|".join(MONTH_NAMES)


def publication_lookup_name(filename: str) -> str:
    """Remove common issue/date suffixes to get a publication title for lookup.

    The cleanup must never swallow a real title word: "Nova Magazine" and
    "No Limits" are publications, not "issue 12"-style filenames, so the
    issue/number patterns only strip when an actual number follows.
    """
    title = Path(filename).stem.replace("_", " ").replace("-", " ")
    title = re.sub(r"\s+", " ", title).strip()

    # "Issue 108", "Vol. 3", "No 12" — only when a number actually follows.
    title = re.sub(
        r"\b(?:issue|vol(?:ume)?|no)\b\.?\s*#?\s*\d+.*$",
        "",
        title,
        flags=re.IGNORECASE,
    )
    # "05/12/2026", "05‹12‹2026"
    title = re.sub(
        r"\b\d{1,2}[‹/.-]\d{1,2}[‹/.-](?:19|20)\d{2}.*$",
        "",
        title,
        flags=re.IGNORECASE,
    )
    # A year starts the issue/date tail: "November 2026" -> keep the month.
    title = re.sub(r"\b(?:19|20)\d{2}\b.*$", "", title)
    # Drop a trailing month name: "Electronics For You Express March".
    title = re.sub(
        rf"\s+(?:{MONTH_ALTERNATION})\s*$",
        "",
        title,
        flags=re.IGNORECASE,
    )

    title = re.sub(r"[\W_]+$", "", title, flags=re.UNICODE).strip()
    if not title:
        # Never return an empty title for a non-empty file name.
        fallback = re.sub(r"[\W_]+", " ", Path(filename).stem, flags=re.UNICODE).strip()
        return fallback
    return title


def publication_name_candidates(filename: str) -> list[str]:
    """Return progressively shorter publication names to look up online.

    A Telegram file is often named after a specific edition of a publication
    ("Electronics For You Express - November 2026.pdf"), while the publication
    itself is only listed under its parent title ("Electronics For You"). Each
    candidate is tried in turn until one yields usable evidence.
    """
    name = publication_lookup_name(filename)
    candidates = [name]

    # Strip a trailing edition qualifier ("... Express", "... Weekly").
    words = name.split()
    while len(words) > 1 and words[-1].casefold() in PUBLICATION_NAME_QUALIFIERS:
        words = words[:-1]
        trimmed = " ".join(words).strip()
        if trimmed and trimmed not in candidates:
            candidates.append(trimmed)

    # Finally try the first two words ("Electronics For You" -> "Electronics For").
    if len(words) > 2:
        short = " ".join(words[:2]).strip()
        if short and short not in candidates:
            candidates.append(short)

    return [c for c in candidates if c]


def fetch_duckduckgo_publication_info(title: str) -> dict[str, Any]:
    """Query DuckDuckGo's public instant-answer API for publication metadata."""
    params = urllib.parse.urlencode(
        {
            "q": title,
            "format": "json",
            "no_html": "1",
            "skip_disambig": "1",
        }
    )
    request = urllib.request.Request(
        f"{DDG_API_URL}?{params}",
        headers={"User-Agent": HTTP_USER_AGENT},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        payload = json.loads(response.read().decode("utf-8"))

    infobox = payload.get("Infobox")
    infobox_items = infobox.get("content", []) if isinstance(infobox, dict) else []
    details = [
        f"{item.get('label')}: {item.get('value')}"
        for item in infobox_items
        if isinstance(item, dict)
        and item.get("label")
        and item.get("value")
        and str(item.get("label")).lower()
        in {"type", "categories", "format", "frequency"}
    ]
    return {
        "heading": str(payload.get("Heading") or ""),
        "entity": str(payload.get("Entity") or ""),
        "abstract": str(payload.get("AbstractText") or payload.get("Abstract") or ""),
        "source": str(payload.get("AbstractSource") or ""),
        "details": details,
    }


def _wikipedia_page_info(page: dict[str, Any]) -> dict[str, Any]:
    """Reduce a MediaWiki page payload to publication evidence."""
    pageprops = page.get("pageprops") or {}
    categories = [
        str(c.get("title", "")).removeprefix("Category:")
        for c in page.get("categories", [])
        if isinstance(c, dict) and c.get("title")
    ]
    return {
        "heading": str(page.get("title") or ""),
        "entity": "",
        "abstract": str(page.get("extract") or ""),
        "source": "Wikipedia",
        "details": [],
        "shortdesc": str(pageprops.get("wikibase-shortdesc") or ""),
        "categories": categories,
    }


def _normalized_title(value: str) -> str:
    """Lowercase title with punctuation and spaces collapsed."""
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def _wikipedia_title_matches(candidate: str, title: str) -> bool:
    """True when a Wikipedia result is clearly the same publication."""
    left = _normalized_title(candidate)
    right = _normalized_title(title)
    if not left or not right:
        return False
    if left == right:
        return True
    # "Electronics For You" should match "Electronics For You magazine".
    return right.startswith(left + " ")


def fetch_wikipedia_publication_info(title: str) -> dict[str, Any]:
    """Look up a publication on Wikipedia by title.

    DuckDuckGo's instant-answer API only answers for a small set of well-known
    entities, so many legitimate magazines return nothing there. Wikipedia
    covers far more publications and states their type explicitly.
    """
    params = urllib.parse.urlencode(
        {
            "action": "query",
            "format": "json",
            "redirects": "1",
            "prop": "extracts|pageprops|categories",
            "exintro": "1",
            "explaintext": "1",
            "cllimit": "50",
            "titles": title,
        }
    )
    request = urllib.request.Request(
        f"{WIKIPEDIA_API_URL}?{params}",
        headers={"User-Agent": HTTP_USER_AGENT},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        payload = json.loads(response.read().decode("utf-8"))

    for page in (payload.get("query") or {}).get("pages", {}).values():
        if not isinstance(page, dict) or "missing" in page:
            continue
        info = _wikipedia_page_info(page)
        if info["abstract"] or info["shortdesc"]:
            return info

    # No exact article — try the search index for a close title match.
    search_params = urllib.parse.urlencode(
        {
            "action": "query",
            "format": "json",
            "list": "search",
            "srsearch": title,
            "srlimit": "5",
        }
    )
    search_request = urllib.request.Request(
        f"{WIKIPEDIA_API_URL}?{search_params}",
        headers={"User-Agent": HTTP_USER_AGENT},
    )
    with urllib.request.urlopen(search_request, timeout=10) as response:
        search_payload = json.loads(response.read().decode("utf-8"))

    for result in (search_payload.get("query") or {}).get("search", []):
        if not isinstance(result, dict):
            continue
        page_title = str(result.get("title") or "")
        if not _wikipedia_title_matches(title, page_title):
            continue
        page_params = urllib.parse.urlencode(
            {
                "action": "query",
                "format": "json",
                "redirects": "1",
                "prop": "extracts|pageprops|categories",
                "exintro": "1",
                "explaintext": "1",
                "cllimit": "50",
                "titles": page_title,
            }
        )
        page_request = urllib.request.Request(
            f"{WIKIPEDIA_API_URL}?{page_params}",
            headers={"User-Agent": HTTP_USER_AGENT},
        )
        with urllib.request.urlopen(page_request, timeout=10) as response:
            page_payload = json.loads(response.read().decode("utf-8"))
        for page in (page_payload.get("query") or {}).get("pages", {}).values():
            if not isinstance(page, dict) or "missing" in page:
                continue
            info = _wikipedia_page_info(page)
            if info["abstract"] or info["shortdesc"]:
                return info

    return {
        "heading": "",
        "entity": "",
        "abstract": "",
        "source": "",
        "details": [],
        "shortdesc": "",
        "categories": [],
    }


def publication_type(info: dict[str, Any]) -> str:
    """Return a type only when the online description explicitly identifies it."""
    entity = str(info.get("entity", ""))
    shortdesc = str(info.get("shortdesc", ""))
    details = " ".join(str(i) for i in info.get("details", []))
    explicit = f"{entity} {shortdesc} {details}".casefold()
    categories = " ".join(str(c) for c in info.get("categories", [])).casefold()
    evidence = f"{explicit} {categories}".strip()

    # Newspapers are checked first: a publication may be described as
    # "magazine" in passing while still being a newspaper.
    if re.search(r"\b(newspapers?|daily papers?|news dailies?)\b", explicit):
        return "newspaper"
    if re.search(r"\b(newspapers?|news dailies)\b", categories):
        return "newspaper"
    if re.search(r"\b(magazines?|periodicals?)\b", evidence):
        return "magazine"
    return "unknown"


def _search_text(candidate: dict[str, Any], search_field: str) -> str:
    if search_field == "name":
        return str(candidate.get("filename") or "")
    if search_field == "content":
        return str(candidate.get("caption") or "")
    raise ValueError(f"Unsupported magazine search field: {search_field}")


def message_cutoff(max_age_days: int, *, now: Optional[datetime] = None) -> datetime:
    """UTC timestamp before which channel messages are ignored."""
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return ref - timedelta(days=max(0, int(max_age_days)))


def resolve_max_age_days(cli_value: Optional[int] = None) -> int:
    """Resolve max age from CLI override, else MAGAZINE_MAX_AGE_DAYS, else default."""
    if cli_value is not None:
        return max(0, int(cli_value))
    raw = (os.getenv("MAGAZINE_MAX_AGE_DAYS") or "").strip()
    if raw.isdigit():
        return max(0, int(raw))
    return DEFAULT_MAX_AGE_DAYS


def resolve_connectivity_timeout() -> float:
    """Seconds allowed for the pre-scan AI connectivity probe."""
    raw = (os.getenv("OPENAI_CONNECTIVITY_TIMEOUT") or "").strip()
    if not raw:
        return DEFAULT_CONNECTIVITY_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "Ignoring OPENAI_CONNECTIVITY_TIMEOUT=%r (expected seconds).", raw
        )
        return DEFAULT_CONNECTIVITY_TIMEOUT
    if value <= 0:
        logger.warning("Ignoring OPENAI_CONNECTIVITY_TIMEOUT=%r (must be > 0).", raw)
        return DEFAULT_CONNECTIVITY_TIMEOUT
    return value


def is_message_recent(msg_date: Optional[datetime], cutoff: datetime) -> bool:
    """True when msg_date is on/after cutoff (missing dates are treated as recent)."""
    if msg_date is None:
        return True
    if msg_date.tzinfo is None:
        msg_date = msg_date.replace(tzinfo=timezone.utc)
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=timezone.utc)
    return msg_date >= cutoff


def completion_token_budget(item_count: int) -> int:
    """Scale max_tokens with batch size without blowing typical local contexts."""
    cap = MAX_COMPLETION_TOKENS_CAP
    env_cap = (os.getenv("OPENAI_MAX_TOKENS") or "").strip()
    if env_cap.isdigit():
        cap = max(256, int(env_cap))
    return min(cap, max(512, int(item_count) * TOKENS_PER_DECISION + 256))


def _is_context_overflow_error(err: BaseException) -> bool:
    err_str = str(err).lower()
    needles = (
        "context size",
        "context length",
        "context_length",
        "maximum context",
        "too many tokens",
        "prompt is too long",
        "exceeds the model",
    )
    return any(n in err_str for n in needles)


class MagazineSearcher:
    def __init__(
        self,
        api_id: int,
        api_hash: str,
        *,
        batch_size: int = DEFAULT_BATCH_SIZE,
        batch_delay: float = DEFAULT_BATCH_DELAY,
        keyword_only: bool = False,
        search_field: str = "name",
        cache_enabled: bool = True,
        openai_client=None,
        openai_model: Optional[str] = None,
    ):
        self.api_id = api_id
        self.api_hash = api_hash
        self.batch_size = batch_size
        self.batch_delay = batch_delay
        self.keyword_only = keyword_only
        if search_field not in {"name", "content"}:
            raise ValueError(f"Unsupported magazine search field: {search_field}")
        self.search_field = search_field
        self.cache_enabled = cache_enabled
        self.client = TelegramClient(SESSION_NAME, api_id, api_hash)

        self.openai_client = openai_client
        self.openai_model = openai_model
        self._publication_cache: dict[str, dict[str, Any]] = {}

        if not keyword_only and (self.openai_client is None or not self.openai_model):
            compat = load_openai_compat()
            self.openai_client = compat.client
            self.openai_model = compat.model

        OUTPUT_DIR.mkdir(exist_ok=True)
        if cache_enabled:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)

    async def start(self):
        await retry_with_backoff(self.client.start)
        logger.info("Telegram client started.")

    async def stop(self):
        await self.client.disconnect()
        logger.info("Telegram client disconnected.")

    async def scan_channels(
        self, limit: int = 500, max_age_days: int = DEFAULT_MAX_AGE_DAYS
    ) -> List[Dict[str, Any]]:
        candidates = []
        cutoff = message_cutoff(max_age_days)
        logger.info(
            "Enumerating channels and scanning for candidate magazines "
            "(messages since %s, last %s days)...",
            cutoff.date().isoformat(),
            max_age_days,
        )

        async for dialog in self.client.iter_dialogs():
            if not getattr(dialog.entity, "broadcast", False):
                continue

            title = dialog.name or "Unknown Channel"

            logger.info(f"Scanning channel: {title}")

            is_junk = False
            channel_candidates = []
            msg_count = 0

            async for msg in self.client.iter_messages(dialog.id, limit=limit):
                msg_count += 1

                # Newest-first: stop once we leave the recency window.
                if not is_message_recent(getattr(msg, "date", None), cutoff):
                    break

                # Check for "junk" channels (APK/Software) early (first 20 messages)
                if msg_count <= 20 and msg.media and hasattr(msg.media, "document"):
                    for attr in msg.media.document.attributes:
                        if isinstance(attr, DocumentAttributeFilename):
                            if attr.file_name.lower().endswith(
                                (".apk", ".exe", ".dmg", ".ipa")
                            ):
                                is_junk = True
                                break

                if is_junk:
                    logger.info(f"Skipping junk/APK channel: {title}")
                    channel_candidates = []  # Discard any gathered candidates
                    break

                candidate = self._extract_candidate(
                    msg,
                    title,
                    dialog.id,
                    getattr(dialog.entity, "username", None),
                )
                if candidate:
                    channel_candidates.append(candidate)

            if not is_junk:
                candidates.extend(channel_candidates)

        # Deduplicate by filename + size
        deduped = {}
        for c in candidates:
            key = (c["filename"], c["size"])
            if key not in deduped or c["date"] > deduped[key]["date"]:
                deduped[key] = c

        logger.info(f"Found {len(deduped)} unique candidates.")
        return list(deduped.values())

    async def validate_ai_connectivity(self) -> None:
        """Fail fast on AI config/connectivity before Telegram scanning starts.

        The probe is bounded by ``OPENAI_CONNECTIVITY_TIMEOUT`` seconds and runs
        without the SDK's built-in retries, so an unavailable backend reports an
        error instead of leaving the app waiting for minutes.
        """
        if self.keyword_only:
            return
        if not self.openai_client or not self.openai_model:
            raise RuntimeError("AI client/model is not configured for magazine search.")

        timeout = resolve_connectivity_timeout()
        logger.info(
            "Checking AI connectivity before Telegram scan (model=%s, timeout=%.0fs)...",
            self.openai_model,
            timeout,
        )

        client = self.openai_client
        with_options = getattr(client, "with_options", None)
        if callable(with_options):
            client = with_options(timeout=timeout, max_retries=0)

        started = time.monotonic()
        try:
            await client.chat.completions.create(
                model=self.openai_model,
                messages=[{"role": "user", "content": "Reply with OK."}],
                max_tokens=4,
            )
        except Exception as e:
            elapsed = time.monotonic() - started
            logger.error(
                "AI connectivity check failed after %.1fs (model=%s): %s",
                elapsed,
                self.openai_model,
                e,
            )
            raise RuntimeError(
                f"AI connectivity check failed after {elapsed:.0f}s for model "
                f"{self.openai_model!r}. Verify OPENAI_BASE_URL / OPENAI_MODEL / "
                "OPENAI_API_KEY and server availability (an HTTP 503 usually means "
                "the server cannot load that model)."
            ) from e
        logger.info(
            "AI connectivity check passed in %.1fs.", time.monotonic() - started
        )

    def _extract_candidate(
        self,
        msg: Message,
        channel_name: str,
        channel_id: int,
        channel_username: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if not msg.media or not hasattr(msg.media, "document"):
            return None

        filename = None
        for attr in msg.media.document.attributes:
            if isinstance(attr, DocumentAttributeFilename):
                filename = attr.file_name
                break

        if not filename:
            return None

        ext = Path(filename).suffix.lower()
        valid_exts = {".pdf", ".epub", ".mobi", ".zip", ".rar"}

        # Heuristic: filename or caption suggests magazine
        caption = msg.message or ""

        # Relaxed logic: If it's a PDF/EPUB, it's likely a candidate even without explicit "magazine" keywords
        # The AI will filter out irrelevant stuff later.
        is_potential_magazine = ext in valid_exts

        if is_potential_magazine:
            # Language check (fast)
            if not self._is_likely_english(filename, caption):
                return None

            return {
                "msg_id": msg.id,
                "channel_id": channel_id,
                "channel_username": channel_username,
                "channel_name": channel_name,
                "filename": filename,
                "size": msg.media.document.size,
                "date": msg.date.isoformat(),
                "caption": caption,
                "message": msg,
                "link": message_deep_link(
                    channel_id=channel_id,
                    msg_id=msg.id,
                    username=channel_username,
                ),
            }
        return None

    def _is_likely_english(self, filename: str, caption: str) -> bool:
        text = f"{filename} {caption}".strip()
        if not text:
            return False

        # For short text, langdetect is unreliable. Let it pass to AI.
        if len(text) < 50:
            return True

        try:
            # Simple check: if mostly non-ascii, maybe not English?
            # But langdetect is better.
            lang = detect(text)
            return lang == "en"
        except Exception:
            return True  # Fallback to true if detection fails

    def _get_deep_link(
        self,
        channel_id: int,
        msg_id: int,
        channel_username: Optional[str] = None,
    ) -> str:
        return message_deep_link(
            channel_id=channel_id,
            msg_id=msg_id,
            username=channel_username,
        )

    def _keyword_only_filter(
        self, candidates: List[Dict[str, Any]], user_keywords: str
    ) -> List[Dict[str, Any]]:
        """Filter candidates by all query terms in the selected metadata field."""
        keywords = re.findall(r"[^\W_]+", user_keywords.casefold())
        if not keywords:
            return []
        results = []
        for c in candidates:
            text = re.findall(r"[^\W_]+", _search_text(c, self.search_field).casefold())
            if all(term in text for term in keywords):
                c["ai_decision"] = {
                    "decision": "RELEVANT",
                    "confidence": 0.8,
                    "reasons": [
                        f"All query terms matched in the selected {self.search_field} field"
                    ],
                }
                results.append(c)
                self._log_match(c)
        return results

    def _decision_cache_path(
        self, candidate: dict[str, Any], user_keywords: str
    ) -> Path:
        cache_key = hashlib.sha256(
            (
                f"v{DECISION_CACHE_VERSION}:{user_keywords}:{self.search_field}:"
                f"{candidate['filename']}:{candidate['size']}"
            ).encode()
        ).hexdigest()
        return CACHE_DIR / f"{cache_key}.json"

    def _cache_decision(self, candidate: dict[str, Any], user_keywords: str) -> None:
        if not self.cache_enabled:
            return
        cache_path = self._decision_cache_path(candidate, user_keywords)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as cache_file:
            json.dump(candidate["ai_decision"], cache_file)

    async def evaluate_candidates(
        self, candidates: List[Dict[str, Any]], user_keywords: str
    ) -> List[Dict[str, Any]]:
        if self.keyword_only:
            return self._keyword_only_filter(candidates, user_keywords)

        results = []
        to_evaluate = []
        for c in candidates:
            if not _search_text(c, self.search_field).strip():
                continue
            cache_path = self._decision_cache_path(c, user_keywords)
            if self.cache_enabled and cache_path.exists():
                try:
                    with open(cache_path, "r", encoding="utf-8") as f:
                        c["ai_decision"] = json.load(f)
                        if c["ai_decision"].get("decision") == "RELEVANT":
                            c["publication_type"] = "magazine"
                            results.append(c)
                            self._log_match(c)
                except (FileNotFoundError, json.JSONDecodeError):
                    # Cache can disappear/corrupt if the app folder is replaced while running.
                    # Treat it as a miss and let AI re-evaluate.
                    pass
                continue
            to_evaluate.append(c)

        for i in range(0, len(to_evaluate), self.batch_size):
            batch = to_evaluate[i : i + self.batch_size]
            logger.info(f"Evaluating batch of {len(batch)} magazines...")
            metadata_list = [
                {
                    "id": idx,
                    "search_text": _search_text(c, self.search_field)[
                        :CAPTION_PROMPT_CHARS
                    ],
                }
                for idx, c in enumerate(batch)
            ]
            decisions = await self._call_llm_batch(
                metadata_list, user_keywords, self.search_field
            )
            shortlisted = []
            for idx, c in enumerate(batch):
                decision = decisions.get(str(idx), {"decision": "NOT_RELEVANT"})
                c["ai_decision"] = decision
                if decision.get("decision") == "RELEVANT":
                    shortlisted.append((idx, c))
                else:
                    self._cache_decision(c, user_keywords)

            if shortlisted:
                verification_items = []
                for idx, candidate in shortlisted:
                    info = await self._get_publication_info(candidate["filename"])
                    candidate["publication_info"] = info
                    candidate["publication_type"] = publication_type(info)
                    if candidate["publication_type"] != "magazine":
                        source = str(info.get("source") or "online sources")
                        if candidate["publication_type"] == "newspaper":
                            reason = (
                                f"{source} identifies the publication as a newspaper"
                            )
                        else:
                            reason = (
                                f"{source} could not verify this publication "
                                "as a magazine"
                            )
                        candidate["ai_decision"] = {
                            "decision": "NOT_RELEVANT",
                            "confidence": 1.0,
                            "reasons": [reason],
                        }
                        logger.info(
                            "[FILTERED] %s | Publication type: %s | %s",
                            candidate["filename"],
                            candidate["publication_type"],
                            reason,
                        )
                        self._cache_decision(candidate, user_keywords)
                        continue
                    verification_items.append(
                        {
                            "id": idx,
                            "publication": publication_lookup_name(
                                candidate["filename"]
                            ),
                            "search_text": _search_text(candidate, self.search_field)[
                                :CAPTION_PROMPT_CHARS
                            ],
                            "online_evidence": info,
                        }
                    )

                verified = (
                    await self._call_llm_batch(
                        verification_items,
                        user_keywords,
                        self.search_field,
                        verify_publication=True,
                    )
                    if verification_items
                    else {}
                )
                for idx, candidate in shortlisted:
                    if candidate["publication_type"] != "magazine":
                        continue
                    decision = verified.get(str(idx))
                    if decision and decision.get("decision") == "RELEVANT":
                        candidate["ai_decision"] = decision
                        results.append(candidate)
                        self._log_match(candidate)
                    else:
                        candidate["ai_decision"] = decision or {
                            "decision": "NOT_RELEVANT",
                            "confidence": 0.0,
                            "reasons": [
                                "Publication type or keyword relevance was not verified online"
                            ],
                        }
                    self._cache_decision(candidate, user_keywords)
            if self.batch_delay > 0 and i + self.batch_size < len(to_evaluate):
                await asyncio.sleep(self.batch_delay)
        return results

    async def _get_publication_info(self, filename: str) -> dict[str, Any]:
        """Look up online evidence for a publication, trying several names.

        The exact file-derived name is tried first, then progressively shorter
        variants (edition qualifiers stripped), and each is looked up on
        DuckDuckGo and Wikipedia. A publication counts as verified only when
        one of these lookups explicitly identifies it.
        """
        candidates = publication_name_candidates(filename)
        key = candidates[0].casefold() if candidates else ""
        if key in self._publication_cache:
            return self._publication_cache[key]

        cache_path = CACHE_DIR / (
            "publication_" + hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json"
        )
        if self.cache_enabled and cache_path.exists():
            try:
                cache_text = await asyncio.to_thread(
                    cache_path.read_text, encoding="utf-8"
                )
                cached = json.loads(cache_text)
                if isinstance(cached, dict):
                    timestamp = float(cached.get("timestamp", 0))
                    info = cached.get("info")
                    ttl = (
                        PUBLICATION_CACHE_TTL
                        if isinstance(info, dict)
                        and publication_type(info) != "unknown"
                        else PUBLICATION_NEGATIVE_CACHE_TTL
                    )
                    if (
                        time.time() - timestamp < ttl
                        and isinstance(info, dict)
                    ):
                        self._publication_cache[key] = info
                        return info
            except (FileNotFoundError, json.JSONDecodeError, TypeError, ValueError):
                logger.warning("Ignoring invalid publication cache for %s.", key)

        info = await self._lookup_publication(candidates)
        self._publication_cache[key] = info
        if self.cache_enabled:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_content = json.dumps({"timestamp": time.time(), "info": info})
            await asyncio.to_thread(
                cache_path.write_text, cache_content, encoding="utf-8"
            )
        return info

    async def _lookup_publication(self, candidates: list[str]) -> dict[str, Any]:
        """Try each candidate name on DuckDuckGo, then Wikipedia."""
        for title in candidates:
            await asyncio.sleep(0.25)
            try:
                info = await asyncio.to_thread(fetch_duckduckgo_publication_info, title)
            except (OSError, ValueError, json.JSONDecodeError) as e:
                logger.warning("DuckDuckGo lookup failed for %r: %s", title, e)
                info = {}
            if publication_type(info) != "unknown":
                info["matched_name"] = title
                return info

        for title in candidates:
            await asyncio.sleep(0.25)
            try:
                info = await asyncio.to_thread(fetch_wikipedia_publication_info, title)
            except (OSError, ValueError, json.JSONDecodeError) as e:
                logger.warning("Wikipedia lookup failed for %r: %s", title, e)
                continue
            if publication_type(info) != "unknown":
                info["matched_name"] = title
                return info

        empty = {
            "heading": "",
            "entity": "",
            "abstract": "",
            "source": "",
            "details": [],
            "shortdesc": "",
            "categories": [],
        }
        if candidates:
            empty["matched_name"] = candidates[0]
        return empty

    def _log_match(self, c: Dict[str, Any]):
        size_mb = c["size"] / (1024 * 1024)
        logger.info(
            f"[MATCH] {c['filename']} | Channel: {c['channel_name']} | Size: {size_mb:.2f} MB | msg_id: {c['msg_id']} | Link: {c['link']}"
        )

    def _build_eval_prompt(
        self,
        items: List[Dict[str, Any]],
        keywords: str,
        search_field: str = "name",
        verify_publication: bool = False,
    ) -> str:
        # Compact payload + no free-text "reasons" — local models often emit
        # unescaped quotes there ("Expecting ',' delimiter").
        if verify_publication:
            criteria = (
                "The online evidence must support both that the named publication is "
                "a magazine and that its subject matter matches the keywords. Reject "
                "newspapers, and reject evidence that does not establish a magazine "
                "or a subject match."
            )
        else:
            field_name = (
                "magazine filename/name"
                if search_field == "name"
                else "Telegram post caption/content"
            )
            criteria = (
                f"Judge keyword relevance only from the selected {field_name} field "
                "in each item. Require a meaningful match to the query as a whole; "
                "do not accept an item because of one generic or incidental word."
            )
        return f"""Evaluate magazine relevance for keywords: {json.dumps(keywords)}.
{criteria}

Items: {json.dumps(items, ensure_ascii=False, separators=(",", ":"))}

Return ONLY a JSON object. Keys are item id strings. Each value is:
{{"decision":"RELEVANT"|"NOT_RELEVANT"|"UNCERTAIN","confidence":0.0}}
No markdown. No extra keys. No trailing commas."""

    async def _call_llm_batch(
        self,
        items: List[Dict[str, Any]],
        keywords: str,
        search_field: str = "name",
        *,
        verify_publication: bool = False,
    ) -> Dict[str, Any]:
        """Call OpenAI-compatible chat Completions for a batch."""
        if not self.openai_client or not self.openai_model:
            return {}
        if not items:
            return {}

        prompt = self._build_eval_prompt(
            items, keywords, search_field, verify_publication
        )
        messages: List[Dict[str, str]] = [{"role": "user", "content": prompt}]
        use_json_object = True
        last_text = ""

        for attempt in range(MAX_LLM_RETRIES):
            try:
                kwargs: Dict[str, Any] = {
                    "model": self.openai_model,
                    "messages": messages,
                    "max_tokens": completion_token_budget(len(items)),
                }
                if use_json_object:
                    kwargs["response_format"] = {"type": "json_object"}
                response = await self.openai_client.chat.completions.create(**kwargs)
                choice = response.choices[0]
                last_text = (choice.message.content or "").strip()
                finish = getattr(choice, "finish_reason", None)
                if finish == "length":
                    raise json.JSONDecodeError(
                        "response truncated (finish_reason=length)",
                        last_text or "",
                        0,
                    )
                if not last_text:
                    raise ValueError("empty model response")
                parsed = self._parse_llm_json(last_text)
                return self._normalize_decisions(parsed)
            except Exception as e:
                err_str = str(e).lower()
                is_429 = "429" in err_str or "rate" in err_str
                is_context = _is_context_overflow_error(e)
                is_json_mode = (
                    use_json_object
                    and (
                        "response_format" in err_str
                        or "json_object" in err_str
                    )
                )
                is_parse = isinstance(e, (json.JSONDecodeError, ValueError))

                # Oversized prompt/output: split immediately — retries won't help.
                if is_context and len(items) > 1:
                    logger.warning(
                        "Context exceeded for batch of %s; splitting.",
                        len(items),
                    )
                    break

                if is_json_mode:
                    logger.warning(
                        "JSON response_format unsupported; retrying without it."
                    )
                    use_json_object = False
                    continue

                if is_429 and attempt < MAX_LLM_RETRIES - 1:
                    delay = 30.0 * (2**attempt)
                    logger.warning(
                        "AI rate limit (429). Retrying after %.0fs.", delay
                    )
                    await asyncio.sleep(min(delay, 120.0))
                    continue

                if is_parse and attempt < MAX_LLM_RETRIES - 1:
                    logger.warning(
                        "AI JSON parse failed (attempt %s/%s): %s",
                        attempt + 1,
                        MAX_LLM_RETRIES,
                        e,
                    )
                    messages = [
                        {"role": "user", "content": prompt},
                        {"role": "assistant", "content": last_text[:4000]},
                        {
                            "role": "user",
                            "content": (
                                "Your previous reply was invalid JSON "
                                f"({e}). Reply again with ONLY valid JSON matching "
                                "the required schema. No markdown."
                            ),
                        },
                    ]
                    continue

                logger.error("AI batch error: %s", e)
                break

        # Last resort: split so one bad object cannot wipe the whole batch.
        if len(items) > 1:
            mid = len(items) // 2
            logger.warning(
                "Splitting failed AI batch of %s into %s + %s",
                len(items),
                mid,
                len(items) - mid,
            )
            left = await self._call_llm_batch(
                items[:mid],
                keywords,
                search_field,
                verify_publication=verify_publication,
            )
            right = await self._call_llm_batch(
                items[mid:],
                keywords,
                search_field,
                verify_publication=verify_publication,
            )
            merged = dict(left)
            merged.update(right)
            return merged
        return {}

    @staticmethod
    def _clean_json_text(text: str) -> str:
        """Strip markdown fences and isolate the outermost JSON object."""
        text = text.strip()
        if text.startswith("```json"):
            text = text[7:]
        elif text.startswith("```"):
            text = text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]
        text = re.sub(r",\s*}", "}", text)
        text = re.sub(r",\s*]", "]", text)
        return text.strip()

    @staticmethod
    def _parse_llm_json(text: str) -> Dict[str, Any]:
        cleaned = MagazineSearcher._clean_json_text(text)
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError:
            repaired = (
                cleaned.replace("\u201c", '"')
                .replace("\u201d", '"')
                .replace("\u2018", "'")
                .replace("\u2019", "'")
            )
            data = json.loads(repaired)
        if not isinstance(data, dict):
            raise ValueError(f"expected JSON object, got {type(data).__name__}")
        return data

    @staticmethod
    def _normalize_decisions(raw: Dict[str, Any]) -> Dict[str, Any]:
        """Coerce model output into {id: {decision, confidence, reasons}}."""
        out: Dict[str, Any] = {}
        for key, value in raw.items():
            sid = str(key)
            if isinstance(value, str):
                decision = value.strip().upper().replace(" ", "_")
                out[sid] = {
                    "decision": decision
                    if decision in {"RELEVANT", "NOT_RELEVANT", "UNCERTAIN"}
                    else "NOT_RELEVANT",
                    "confidence": 0.5,
                    "reasons": [],
                }
                continue
            if not isinstance(value, dict):
                continue
            decision = str(value.get("decision", "NOT_RELEVANT")).strip().upper()
            decision = decision.replace(" ", "_")
            if decision in {"R", "YES", "TRUE"}:
                decision = "RELEVANT"
            elif decision in {"N", "NO", "FALSE"}:
                decision = "NOT_RELEVANT"
            elif decision in {"U", "UNKNOWN", "MAYBE"}:
                decision = "UNCERTAIN"
            if decision not in {"RELEVANT", "NOT_RELEVANT", "UNCERTAIN"}:
                decision = "NOT_RELEVANT"
            try:
                confidence = float(value.get("confidence", 0.5))
            except (TypeError, ValueError):
                confidence = 0.5
            reasons = value.get("reasons", [])
            if isinstance(reasons, str):
                reasons = [reasons]
            elif not isinstance(reasons, list):
                reasons = []
            out[sid] = {
                "decision": decision,
                "confidence": confidence,
                "reasons": reasons,
            }
        return out


def save_outputs(
    results: List[Dict[str, Any]], keywords: str, search_field: str = "name"
):
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = OUTPUT_DIR / f"find_magazine_{timestamp}.json"
    md_path = OUTPUT_DIR / f"find_magazine_{timestamp}.md"

    # Save JSON
    with open(json_path, "w") as f:
        json.dump(
            {
                "keywords": keywords,
                "search_field": search_field,
                "timestamp": timestamp,
                "total_matches": len(results),
                "results": [
                    {k: v for k, v in r.items() if k != "message"} for r in results
                ],
            },
            f,
            indent=2,
        )

    # Save Markdown
    with open(md_path, "w") as f:
        f.write(f"# Magazine Search Results: {keywords}\n")
        f.write(f"Search field: {search_field}\n")
        f.write(f"Generated at: {timestamp}\n\n")
        f.write(f"Total Matches: {len(results)}\n\n")
        for i, r in enumerate(results, 1):
            f.write(f"## {i}. {r['filename']}\n")
            f.write(f"- **Channel**: {r['channel_name']}\n")
            f.write(f"- **Size**: {r['size'] / (1024*1024):.2f} MB\n")
            f.write(f"- **Link**: [Open in Telegram]({r['link']})\n")
            if r.get("publication_type"):
                f.write(
                    f"- **Publication type**: {r['publication_type'].title()} (DuckDuckGo)\n"
                )
            f.write(
                f"- **Decision**: {r['ai_decision'].get('decision')} (Conf: {r['ai_decision'].get('confidence')})\n"
            )
            f.write(
                f"- **Reasons**: {', '.join(r['ai_decision'].get('reasons', []))}\n"
            )
            f.write("\n---\n")


async def main(argv=None) -> int:
    paths.load_env()

    parser = argparse.ArgumentParser(
        description=(
            "Find Magazines by Keyword using an OpenAI-compatible API "
            "(OPENAI_MODEL required; OPENAI_API_KEY / OPENAI_BASE_URL optional)."
        ),
    )
    parser.add_argument(
        "--keywords", required=True, help="Keywords to search for (e.g. computers)"
    )
    parser.add_argument(
        "--limit", type=int, default=500, help="Messages to scan per channel"
    )
    parser.add_argument(
        "--max-age-days",
        type=int,
        default=None,
        help=(
            "Only consider messages from the last N days "
            f"(default from MAGAZINE_MAX_AGE_DAYS or {DEFAULT_MAX_AGE_DAYS})"
        ),
    )
    parser.add_argument(
        "--keyword-only",
        action="store_true",
        help="Filter by all query terms in the selected field only (no API calls)",
    )
    parser.add_argument(
        "--search-field",
        choices=("name", "content"),
        default="name",
        help="Match keywords in the magazine filename or Telegram post caption",
    )
    parser.add_argument(
        "--batch-delay",
        type=float,
        default=DEFAULT_BATCH_DELAY,
        help=f"Seconds to wait between AI batches (default {DEFAULT_BATCH_DELAY})",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=(
            f"Candidates per AI batch (default {DEFAULT_BATCH_SIZE}; "
            "oversized batches auto-split on context errors)"
        ),
    )
    args = parser.parse_args(argv)

    api_id = os.getenv("TG_API_ID")
    api_hash = os.getenv("TG_API_HASH")

    if not api_id or not api_hash:
        logger.error("Missing TG_API_ID or TG_API_HASH in .env")
        return 1

    openai_client = None
    openai_model = None
    if not args.keyword_only:
        try:
            compat = load_openai_compat()
            openai_client = compat.client
            openai_model = compat.model
        except OpenAICompatConfigError as e:
            logger.error("%s", e)
            return 1

    max_age_days = resolve_max_age_days(args.max_age_days)
    logger.info("Using magazine max age of %s days.", max_age_days)
    logger.info("Matching keywords in the magazine %s field.", args.search_field)

    searcher = MagazineSearcher(
        int(api_id),
        api_hash,
        batch_size=args.batch_size,
        batch_delay=args.batch_delay,
        keyword_only=args.keyword_only,
        search_field=args.search_field,
        openai_client=openai_client,
        openai_model=openai_model,
    )
    try:
        await searcher.validate_ai_connectivity()
        await searcher.start()
        candidates = await searcher.scan_channels(
            limit=args.limit, max_age_days=max_age_days
        )
        results = await searcher.evaluate_candidates(candidates, args.keywords)
        save_outputs(results, args.keywords, args.search_field)
        logger.info("Done! Results saved to %s", OUTPUT_DIR)
        return 0
    except Exception as e:
        # A single actionable line keeps the GUI output readable; the full
        # traceback stays available in the log file for debugging.
        logger.exception("%s", e)
        return 1
    finally:
        await searcher.stop()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
