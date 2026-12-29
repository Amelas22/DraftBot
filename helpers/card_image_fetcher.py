"""Shared, retry-aware card-image fetch for quiz composites.

Walks a URL ladder (captured printing -> DFC face -> the same picture on a
mirror -> Scryfall by-UUID -> Scryfall by-name = a different printing) and
retries transient failures with exponential backoff, honouring an optional
wall-clock deadline. An image host that stops answering is skipped for a few
minutes, so one outage is not waited out again for every card. Returns a PIL
image, or None only after the whole ladder is exhausted (or the deadline
passes)."""

import asyncio
import re
import time
from io import BytesIO
from typing import List, Optional
from urllib.parse import quote, urlsplit

import aiohttp
from loguru import logger
from PIL import Image

SCRYFALL_HEADERS = {
    "User-Agent": "DraftBot/1.0 (quiz card images)",
    "Accept": "image/*",
}
_TRANSIENT_STATUSES = {429, 500, 502, 503, 504}

_SCRYFALL_API_HOST = "api.scryfall.com"
_SCRYFALL_IMAGE_HOST = "cards.scryfall.io"

# The mirror serves Scryfall's pictures keyed by Scryfall id:
#   https://cards.scryfall.io/<size>/front/0/a/<id>.jpg?123 -> <mirror>/img/<id>.webp
#   https://cards.scryfall.io/<size>/back/0/a/<id>.jpg?123  -> <mirror>/img/<id>-back.webp
# It answers 502 for a card it does not hold.
_MIRROR_HOST = "cards.greggg230.com"
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_SCRYFALL_IMAGE_URL = re.compile(
    rf"https://{re.escape(_SCRYFALL_IMAGE_HOST)}/[a-z_]+/(front|back)/[0-9a-f]/[0-9a-f]/({_UUID})\.[a-z]+(?:\?.*)?"
)

# Both normally answer in well under a second, so neither is worth the caller's
# full timeout.
_HOST_TIMEOUT = {_SCRYFALL_IMAGE_HOST: 4, _MIRROR_HOST: 4}

# Hosts that stopped answering, and the time.monotonic() at which each is worth
# trying again. Process-wide: every image built during an outage would otherwise
# wait for the same dead host. Any answered download clears its host.
_HOST_DOWN_SECONDS = 300
_host_down_until: dict[str, float] = {}

# Global pacing for api.scryfall.com (Scryfall asks for <=10 req/s; direct
# cards.scryfall.io CDN fetches are exempt). Shared across every concurrent
# build in the process — per-build pacing would still stampede in aggregate.
_SCRYFALL_MIN_INTERVAL = 0.11
_scryfall_next_slot = 0.0  # time.monotonic() when the next API call may go


async def _throttle_scryfall() -> None:
    """Reserve the next api.scryfall.com slot and sleep until it arrives.
    The read-reserve of `_scryfall_next_slot` has no await between them, so
    concurrent tasks can't grab the same slot (single-threaded event loop)."""
    global _scryfall_next_slot
    now = time.monotonic()
    wait = _scryfall_next_slot - now
    _scryfall_next_slot = max(now, _scryfall_next_slot) + _SCRYFALL_MIN_INTERVAL
    if wait > 0:
        await asyncio.sleep(wait)


def _is_down(host: str) -> bool:
    """Whether asking `host` now is a known waste. Scryfall's API answers an
    image request with a redirect to its image host, so it is no use without it."""
    if host == _SCRYFALL_API_HOST and _is_down(_SCRYFALL_IMAGE_HOST):
        return True
    return time.monotonic() < _host_down_until.get(host, 0.0)


def _mark_down(host: str) -> None:
    if not _is_down(host):
        logger.warning(f"[card-image] {host} is not answering; "
                       f"skipping it for {_HOST_DOWN_SECONDS}s")
    _host_down_until[host] = time.monotonic() + _HOST_DOWN_SECONDS


def _mirror_image(scryfall_id: str, face: str = "front") -> str:
    return f"https://{_MIRROR_HOST}/img/{scryfall_id}{'-back' if face == 'back' else ''}.webp"


def _mirror_url(url: str) -> Optional[str]:
    """The mirror's address for a Scryfall-hosted picture, or None for any other."""
    match = _SCRYFALL_IMAGE_URL.fullmatch(url)
    if not match:
        return None
    face, scryfall_id = match.groups()
    return _mirror_image(scryfall_id, face)


def _direct_image_url(image_uris: dict) -> Optional[str]:
    """Direct CDN URL from an image_uris dict in either known shape: Scryfall's
    size-keyed ({"normal": url, ...}) or Draftmancer's language-keyed
    ({"en": url, "fr": url, ...}, as in captured draft logs). Preferring these
    over the api.scryfall.com rungs matters: CDN fetches are not rate-limited,
    while a whole pod's worth of API fetches gets 429-stormed."""
    if not image_uris:
        return None
    for key in ("normal", "en"):
        if image_uris.get(key):
            return image_uris[key]
    return next((url for url in image_uris.values() if url), None)


def build_image_url_ladder(card_id: str, carddata: dict) -> List[str]:
    """Ordered, de-duplicated candidate image URLs for one card."""
    urls: List[str] = []
    info = carddata.get(card_id) or {}

    captured = _direct_image_url(info.get("image_uris") or {})
    if captured:
        urls.append(captured)

    faces = info.get("card_faces") or []
    if faces:
        face = _direct_image_url((faces[0] or {}).get("image_uris") or {})
        if face:
            urls.append(face)

    if urls:
        urls.extend([mirrored for url in urls if (mirrored := _mirror_url(url))])
    elif re.fullmatch(_UUID, card_id):
        urls.append(_mirror_image(card_id))

    urls.append(f"https://api.scryfall.com/cards/{card_id}?format=image&version=normal")

    name = info.get("name")
    if name:
        urls.append(
            f"https://api.scryfall.com/cards/named?exact={quote(name)}"
            "&format=image&version=normal"
        )

    return list(dict.fromkeys(urls))


async def fetch_card_image(
    session: aiohttp.ClientSession,
    card_id: str,
    carddata: dict,
    *,
    max_retries: int = 3,
    base_delay: float = 0.5,
    timeout: int = 10,
    deadline: Optional[float] = None,
) -> Optional[Image.Image]:
    """Fetch one card image, retrying transient failures with exponential
    backoff and falling through the URL ladder. A host that gives no answer is
    not retried but skipped for a while, for every card. `timeout` is a ceiling:
    the image hosts get less. `deadline` is an absolute
    time.monotonic() timestamp; once passed the fetch gives up immediately."""
    for url in build_image_url_ladder(card_id, carddata):
        host = urlsplit(url).netloc
        is_api = host == _SCRYFALL_API_HOST
        headers = SCRYFALL_HEADERS if is_api else None
        rung_timeout = min(timeout, _HOST_TIMEOUT.get(host, timeout))
        for attempt in range(max_retries):
            if deadline is not None and time.monotonic() >= deadline:
                logger.warning(f"[card-image] deadline exceeded fetching {card_id}")
                return None
            if is_api:
                if _is_down(host):
                    break
                await _throttle_scryfall()
            # Checked last, per attempt: another card may have found the host
            # down while this one was waiting.
            if _is_down(host):
                break
            try:
                async with session.get(
                    url,
                    timeout=aiohttp.ClientTimeout(total=rung_timeout),
                    headers=headers,
                ) as resp:
                    if resp.status == 200:
                        body = await resp.read()
                        _host_down_until.pop(host, None)
                        try:
                            return Image.open(BytesIO(body))
                        except Exception as e:
                            logger.warning(
                                f"[card-image] undecodable image body for {card_id} "
                                f"at {url}: {e}"
                            )
                            break  # treat as a failed rung -> next rung
                    if resp.status in _TRANSIENT_STATUSES and host != _MIRROR_HOST:
                        if attempt < max_retries - 1:
                            await asyncio.sleep(base_delay * (2 ** attempt))
                        elif host == _SCRYFALL_IMAGE_HOST:
                            _mark_down(host)
                        continue
                    break  # definitive failure for this rung -> next rung
            except (asyncio.TimeoutError, aiohttp.ClientConnectionError):
                _mark_down(host)
                break  # no answer at all -> next rung
            except aiohttp.ClientError:
                if attempt < max_retries - 1:
                    await asyncio.sleep(base_delay * (2 ** attempt))
                continue
    logger.warning(f"[card-image] all rungs exhausted for {card_id}")
    return None
