import time
from io import BytesIO
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from PIL import Image

from helpers.card_image_fetcher import build_image_url_ladder, fetch_card_image


def _png_bytes():
    buf = BytesIO()
    Image.new("RGB", (4, 4), (10, 20, 30)).save(buf, "PNG")
    return buf.getvalue()


class _FakeResp:
    def __init__(self, status, body=b""):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def read(self):
        return self._body


class _FakeSession:
    """Maps each URL to a queue of _FakeResp; pops per call so a URL can fail
    then succeed. Records the URLs requested in order."""

    def __init__(self, responses: dict):
        self._responses = {u: list(q) for u, q in responses.items()}
        self.requested = []

    def get(self, url, **kwargs):
        self.requested.append(url)
        queue = self._responses.get(url)
        if not queue:
            return _FakeResp(404)
        return queue.pop(0)


CARDDATA = {
    "cid1": {"name": "Lightning Bolt", "image_uris": {"normal": "http://cdn/bolt.jpg"}},
}
CAPTURED = "http://cdn/bolt.jpg"
BY_NAME = "https://api.scryfall.com/cards/named?exact=Lightning%20Bolt&format=image&version=normal"
BY_ID = "https://api.scryfall.com/cards/cid1?format=image&version=normal"

DFC_CARDDATA = {
    "cid2": {
        "name": "Some DFC",
        "card_faces": [
            {"image_uris": {"normal": "http://cdn/face.jpg"}},
            {"image_uris": {"normal": "http://cdn/back.jpg"}},
        ],
    },
}
FACE_URL = "http://cdn/face.jpg"


def test_ladder_order_and_dedup():
    ladder = build_image_url_ladder("cid1", CARDDATA)
    assert ladder[0] == CAPTURED
    assert ladder[-1] == BY_NAME
    assert "cards/cid1?format=image" in ladder[1]
    assert len(ladder) == len(set(ladder))


@pytest.mark.asyncio
async def test_success_on_captured_url_first_try():
    session = _FakeSession({CAPTURED: [_FakeResp(200, _png_bytes())]})
    img = await fetch_card_image(session, "cid1", CARDDATA)
    assert img is not None
    assert session.requested == [CAPTURED]


@pytest.mark.asyncio
async def test_transient_then_success_retries_with_backoff():
    session = _FakeSession({CAPTURED: [_FakeResp(503), _FakeResp(200, _png_bytes())]})
    with patch("helpers.card_image_fetcher.asyncio.sleep", new=AsyncMock()) as slept:
        img = await fetch_card_image(session, "cid1", CARDDATA, base_delay=0.5)
    assert img is not None
    slept.assert_awaited_once_with(0.5)          # one backoff before the retry
    assert session.requested == [CAPTURED, CAPTURED]


@pytest.mark.asyncio
async def test_404_advances_to_name_rung():
    session = _FakeSession({
        CAPTURED: [_FakeResp(404)],
        BY_NAME: [_FakeResp(200, _png_bytes())],
    })
    img = await fetch_card_image(session, "cid1", CARDDATA)
    assert img is not None
    assert session.requested[0] == CAPTURED
    assert session.requested[-1] == BY_NAME       # reached the different-version rung


@pytest.mark.asyncio
async def test_all_rungs_fail_returns_none():
    session = _FakeSession({})                    # every URL -> 404
    with patch("helpers.card_image_fetcher.asyncio.sleep", new=AsyncMock()):
        img = await fetch_card_image(session, "cid1", CARDDATA)
    assert img is None


@pytest.mark.asyncio
async def test_deadline_already_passed_fails_fast():
    session = _FakeSession({CAPTURED: [_FakeResp(200, _png_bytes())]})
    past = time.monotonic() - 1.0
    img = await fetch_card_image(session, "cid1", CARDDATA, deadline=past)
    assert img is None
    assert session.requested == []                # never even attempted


@pytest.mark.asyncio
async def test_dfc_face_rung_used_when_no_top_level_image():
    ladder = build_image_url_ladder("cid2", DFC_CARDDATA)
    assert ladder[0] == FACE_URL                   # no top-level image_uris -> face rung is first

    session = _FakeSession({FACE_URL: [_FakeResp(200, _png_bytes())]})
    img = await fetch_card_image(session, "cid2", DFC_CARDDATA)
    assert img is not None
    assert session.requested == [FACE_URL]


@pytest.mark.asyncio
async def test_retries_exhaust_then_advances_to_next_rung():
    max_retries = 3
    session = _FakeSession({
        CAPTURED: [_FakeResp(503), _FakeResp(503), _FakeResp(503)],
        BY_ID: [_FakeResp(200, _png_bytes())],
    })
    with patch("helpers.card_image_fetcher.asyncio.sleep", new=AsyncMock()) as slept:
        img = await fetch_card_image(
            session, "cid1", CARDDATA, max_retries=max_retries, base_delay=0.5
        )
    assert img is not None
    assert session.requested.count(CAPTURED) == max_retries   # all attempts on first rung used
    assert session.requested[-1] == BY_ID                      # then advanced to next rung
    assert slept.await_count == max_retries - 1                # no wasted sleep on last attempt


@pytest.mark.asyncio
async def test_200_with_non_image_body_advances_to_next_rung():
    # A 200 whose body isn't a decodable image (corrupt/HTML) must not crash
    # with PIL.UnidentifiedImageError - it should be treated as a failed
    # rung and fall through to the next one, without retrying this rung.
    session = _FakeSession({
        CAPTURED: [_FakeResp(200, b"<html>nope")],
        BY_ID: [_FakeResp(200, _png_bytes())],
    })
    img = await fetch_card_image(session, "cid1", CARDDATA)
    assert img is not None
    assert session.requested.count(CAPTURED) == 1               # no retry on same rung
    assert session.requested[-1] == BY_ID                       # advanced to next rung


# Draftmancer draft logs store image_uris keyed by LANGUAGE, not by size
# (the shape that made every team-log card fall through to the rate-limited
# api.scryfall.com rungs on 7/29).
LANG_CARDDATA = {
    "cid3": {
        "name": "Black Lotus",
        "image_uris": {"en": "https://cards.scryfall.io/border_crop/lotus.jpg"},
    },
    "cid4": {
        "name": "Phantasmal Image",
        "image_uris": {
            "fr": "https://cards.scryfall.io/border_crop/image-fr.jpg",
            "ja": "https://cards.scryfall.io/border_crop/image-ja.jpg",
        },
    },
}


def test_ladder_uses_language_keyed_image_uris_as_first_rung():
    ladder = build_image_url_ladder("cid3", LANG_CARDDATA)
    assert ladder[0] == "https://cards.scryfall.io/border_crop/lotus.jpg"
    assert "api.scryfall.com" in ladder[1]        # API rungs demoted, not gone


def test_ladder_falls_back_to_any_language_when_en_missing():
    ladder = build_image_url_ladder("cid4", LANG_CARDDATA)
    assert ladder[0] in (
        "https://cards.scryfall.io/border_crop/image-fr.jpg",
        "https://cards.scryfall.io/border_crop/image-ja.jpg",
    )


def test_ladder_prefers_normal_over_language_keys():
    carddata = {"cid5": {"name": "X", "image_uris": {
        "en": "http://cdn/en.jpg", "normal": "http://cdn/normal.jpg"}}}
    assert build_image_url_ladder("cid5", carddata)[0] == "http://cdn/normal.jpg"


def test_dfc_face_language_keyed_uris_used():
    carddata = {"cid6": {"name": "Some DFC", "card_faces": [
        {"image_uris": {"en": "http://cdn/face-en.jpg"}},
        {"image_uris": {"en": "http://cdn/back-en.jpg"}},
    ]}}
    ladder = build_image_url_ladder("cid6", carddata)
    assert ladder[0] == "http://cdn/face-en.jpg"   # front face only
    assert "http://cdn/back-en.jpg" not in ladder


# ---- Scryfall API throttle -----------------------------------------------------------

@pytest.fixture(autouse=True)
def _reset_fetcher_state():
    import helpers.card_image_fetcher as cif
    cif._scryfall_next_slot = 0.0
    cif._host_down_until.clear()
    yield
    cif._scryfall_next_slot = 0.0
    cif._host_down_until.clear()


@pytest.mark.asyncio
async def test_api_calls_are_paced_by_global_throttle():
    import helpers.card_image_fetcher as cif
    with patch("helpers.card_image_fetcher.asyncio.sleep", new=AsyncMock()) as slept:
        await cif._throttle_scryfall()          # first call: slot free, no sleep
        await cif._throttle_scryfall()          # second call: must wait ~one interval
    assert slept.await_count == 1
    waited = slept.await_args.args[0]
    assert 0 < waited <= cif._SCRYFALL_MIN_INTERVAL


@pytest.mark.asyncio
async def test_cdn_fetch_is_not_throttled():
    session = _FakeSession({CAPTURED: [_FakeResp(200, _png_bytes())]})
    with patch("helpers.card_image_fetcher._throttle_scryfall", new=AsyncMock()) as thr:
        img = await fetch_card_image(session, "cid1", CARDDATA)
    assert img is not None
    thr.assert_not_awaited()                    # captured CDN rung: no throttle


@pytest.mark.asyncio
async def test_api_rung_goes_through_throttle():
    session = _FakeSession({
        CAPTURED: [_FakeResp(404)],
        BY_NAME: [_FakeResp(200, _png_bytes())],
    })
    with patch("helpers.card_image_fetcher._throttle_scryfall", new=AsyncMock()) as thr:
        img = await fetch_card_image(session, "cid1", CARDDATA)
    assert img is not None
    assert thr.await_count == 2                 # by-id attempt + by-name attempt


# ---- mirror and down-host memory -----------------------------------------------------

UUID = "748e6a61-9c1f-4225-9f04-e54002f63ac3"
OTHER = "f49006f2-a097-417d-8eb0-b8016ff2e0d5"
CDN = f"https://cards.scryfall.io/border_crop/front/7/4/{UUID}.jpg?1783919156"
CDN_OTHER = f"https://cards.scryfall.io/border_crop/front/f/4/{OTHER}.jpg"
MIRROR = f"https://cards.greggg230.com/img/{UUID}.webp"
MIRROR_OTHER = f"https://cards.greggg230.com/img/{OTHER}.webp"
MIRRORED_CARDDATA = {
    UUID: {"name": "Ponder", "image_uris": {"en": CDN}},
    OTHER: {"name": "Fury", "image_uris": {"en": CDN_OTHER}},
}


class _HostSession:
    """Answers by host: an exception to raise, or a status. Records requests."""

    def __init__(self, cdn, mirror, api=404):
        self.by_host = {"cards.scryfall.io": cdn, "cards.greggg230.com": mirror,
                        "api.scryfall.com": api}
        self.requested = []
        self.timeouts = []

    def get(self, url, **kwargs):
        self.requested.append(url)
        self.timeouts.append(kwargs["timeout"].total)
        answer = self.by_host[url.split("/")[2]]
        if isinstance(answer, Exception):
            raise answer
        return _FakeResp(answer, _png_bytes() if answer == 200 else b"")


def test_mirror_follows_the_captured_picture_and_precedes_the_api():
    ladder = build_image_url_ladder(UUID, MIRRORED_CARDDATA)
    assert ladder[:2] == [CDN, MIRROR]
    assert all("api.scryfall.com" in url for url in ladder[2:])


def test_mirror_serves_the_back_face_when_that_is_the_captured_one():
    back = CDN.replace("/front/", "/back/")
    ladder = build_image_url_ladder(UUID, {UUID: {"image_uris": {"en": back}}})
    assert ladder[1] == MIRROR.replace(".webp", "-back.webp")


def test_custom_card_pictures_are_never_mirrored():
    carddata = {"my-card": {"name": "Mine", "image_uris": {"en": "https://example.com/a.png"}}}
    assert not any("greggg230" in u for u in build_image_url_ladder("my-card", carddata))


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    aiohttp.ClientConnectionError("refused"), TimeoutError(),
])
async def test_unreachable_scryfall_is_tried_once_then_skipped_for_later_cards(failure):
    session = _HostSession(cdn=failure, mirror=200)
    assert await fetch_card_image(session, UUID, MIRRORED_CARDDATA) is not None
    assert await fetch_card_image(session, OTHER, MIRRORED_CARDDATA) is not None
    assert session.requested == [CDN, MIRROR, MIRROR_OTHER]


@pytest.mark.asyncio
async def test_scryfall_gets_a_short_timeout():
    session = _HostSession(cdn=200, mirror=200)
    await fetch_card_image(session, UUID, MIRRORED_CARDDATA, timeout=10)
    assert session.timeouts == [4]


class _BrokenBody(_FakeResp):
    async def read(self):
        raise aiohttp.ClientPayloadError("cut short")


@pytest.mark.asyncio
async def test_a_broken_download_does_not_mark_an_answering_host_down():
    session = _FakeSession({CDN: [_BrokenBody(200)], MIRROR: [_FakeResp(200, _png_bytes())],
                            CDN_OTHER: [_FakeResp(200, _png_bytes())]})
    with patch("helpers.card_image_fetcher.asyncio.sleep", new=AsyncMock()):
        assert await fetch_card_image(session, UUID, MIRRORED_CARDDATA) is not None
    await fetch_card_image(session, OTHER, MIRRORED_CARDDATA)
    assert session.requested[-1] == CDN_OTHER


@pytest.mark.asyncio
async def test_a_host_that_answers_is_no_longer_down():
    # One slow card among ten in flight must not cost the rest their host.
    import helpers.card_image_fetcher as cif

    class _MarkedMidFlight(_FakeResp):
        async def read(self):
            cif._mark_down("cards.scryfall.io")
            return self._body

    session = _FakeSession({CDN: [_MarkedMidFlight(200, _png_bytes())]})
    await fetch_card_image(session, UUID, MIRRORED_CARDDATA)
    assert not cif._is_down("cards.scryfall.io")


@pytest.mark.asyncio
async def test_api_that_gives_no_answer_is_not_asked_again():
    # What a redirect to the dead image host looks like from here.
    session = _HostSession(cdn=404, mirror=404, api=TimeoutError())
    await fetch_card_image(session, UUID, MIRRORED_CARDDATA)
    await fetch_card_image(session, OTHER, MIRRORED_CARDDATA)
    assert sum("api.scryfall.com" in u for u in session.requested) == 1


@pytest.mark.asyncio
async def test_api_wait_ends_without_a_request_if_the_host_went_down_meanwhile():
    import helpers.card_image_fetcher as cif
    session = _HostSession(cdn=404, mirror=404, api=200)

    async def goes_down():
        cif._mark_down("cards.scryfall.io")

    with patch("helpers.card_image_fetcher._throttle_scryfall", new=goes_down):
        assert await fetch_card_image(session, UUID, MIRRORED_CARDDATA) is None
    assert session.requested == [CDN, MIRROR]


@pytest.mark.asyncio
async def test_scryfall_answering_5xx_throughout_counts_as_down():
    session = _HostSession(cdn=503, mirror=200)
    with patch("helpers.card_image_fetcher.asyncio.sleep", new=AsyncMock()):
        await fetch_card_image(session, UUID, MIRRORED_CARDDATA)
    await fetch_card_image(session, OTHER, MIRRORED_CARDDATA)
    assert CDN_OTHER not in session.requested


@pytest.mark.asyncio
async def test_a_missing_picture_does_not_mark_the_host_down():
    session = _HostSession(cdn=404, mirror=200)
    await fetch_card_image(session, UUID, MIRRORED_CARDDATA)
    await fetch_card_image(session, OTHER, MIRRORED_CARDDATA)
    assert CDN_OTHER in session.requested


@pytest.mark.asyncio
async def test_a_card_the_mirror_lacks_does_not_mark_the_mirror_down():
    session = _HostSession(cdn=aiohttp.ClientConnectionError(), mirror=502)
    assert await fetch_card_image(session, UUID, MIRRORED_CARDDATA) is None
    assert session.requested.count(MIRROR) == 1       # it will not have it next time either
    session.by_host["cards.greggg230.com"] = 200
    assert await fetch_card_image(session, OTHER, MIRRORED_CARDDATA) is not None
    # The API redirects to the dead image host, so it is not asked either.
    assert not any("api.scryfall.com" in u for u in session.requested)


@pytest.mark.asyncio
async def test_scryfall_is_tried_again_once_the_memory_expires():
    import helpers.card_image_fetcher as cif
    session = _HostSession(cdn=aiohttp.ClientConnectionError(), mirror=200)
    await fetch_card_image(session, UUID, MIRRORED_CARDDATA)
    cif._host_down_until["cards.scryfall.io"] = time.monotonic() - 1
    session.by_host["cards.scryfall.io"] = 200
    await fetch_card_image(session, OTHER, MIRRORED_CARDDATA)
    assert session.requested[-1] == CDN_OTHER


@pytest.mark.asyncio
async def test_with_both_hosts_unreachable_later_cards_ask_nobody():
    session = _HostSession(cdn=aiohttp.ClientConnectionError(),
                           mirror=aiohttp.ClientConnectionError())
    await fetch_card_image(session, UUID, MIRRORED_CARDDATA)
    asked = len(session.requested)
    assert await fetch_card_image(session, OTHER, MIRRORED_CARDDATA) is None
    assert len(session.requested) == asked
