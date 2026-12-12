"""A new draft is either usable or reset, so Start draft works again.

The draft row is committed before its sign-up board is posted. When the board
never got posted and recorded, the row used to stay behind with no board to join
or cancel it from, and for a tournament match it claimed the match, so every
later Start draft was told a draft was already underway.
"""
import asyncio
import gc
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from sqlalchemy import select

from helpers.draft_footer import draft_footer_text


def _interaction():
    interaction = MagicMock()
    interaction.user.id = 42
    interaction.guild_id = 123
    interaction.guild = MagicMock()
    interaction.guild.id = 123
    interaction.response = AsyncMock()
    interaction.original_response = AsyncMock()
    message = MagicMock()
    message.id = "1"
    message.channel = MagicMock()
    message.channel.id = "2"
    interaction.original_response.return_value = message
    interaction.client = MagicMock()
    return interaction


def _http_error(cls, status, code, text):
    response = MagicMock()
    response.status = status
    response.reason = text
    return cls(response, {"code": code, "message": text})


def _unknown_interaction():
    """What Discord answers once an interaction's three seconds are up."""
    return _http_error(discord.NotFound, 404, 10062, "Unknown interaction")


def _server_error():
    return _http_error(discord.DiscordServerError, 503, 0, "Service Unavailable")


def _posted_board(session):
    """The message Discord holds when this draft's board did get posted."""
    details = session.session_details
    board = MagicMock()
    board.id = "9"
    board.embeds = [SimpleNamespace(footer=SimpleNamespace(
        text=draft_footer_text(details.friendly_id, details.cube_choice)))]
    board.delete = AsyncMock()
    return board


async def _linked_premade(interaction):
    from conftest import seed_tournament_match
    from database.db_session import db_session
    from models.session_details import SessionDetails
    from sessions.premade_session import PremadeSession

    async with db_session() as session:
        match = await seed_tournament_match(session)
    details = SessionDetails(interaction)
    details.cube_choice = "AlphaFrog"
    details.team_a_name = "Alpha"
    details.team_b_name = "Bravo"
    details.tournament_match_id = match.id
    return PremadeSession(details), match.id


@contextmanager
def _discord_edges(sticky=None):
    manager = MagicMock()
    manager.keep_connection_alive = AsyncMock()
    manager.socket_client.connected = False
    manager_cls = MagicMock(return_value=manager)
    manager_cls.cancel_for_session = AsyncMock(return_value=True)
    refresh = AsyncMock()
    with patch("sessions.base_session.DraftSetupManager", manager_cls), \
         patch("sessions.base_session.PersistentView"), \
         patch("sessions.base_session.make_message_sticky", sticky or AsyncMock()), \
         patch("sessions.base_session.get_session_deletion_hours", return_value=5), \
         patch("sessions.base_session.get_cube_thumbnail_url", return_value="https://example.com/t.jpg"), \
         patch("match_control_view.announce_and_refresh", new_callable=AsyncMock), \
         patch("match_control_view.safe_refresh_match_views", refresh):
        yield SimpleNamespace(manager_cls=manager_cls, refresh=refresh)


async def _saved(session_id):
    from database.db_session import db_session
    from models.draft_session import DraftSession

    async with db_session() as session:
        return (await session.execute(
            select(DraftSession).where(DraftSession.session_id == session_id)
        )).scalars().first()


async def _assert_reset(session, match_id):
    from match_control_view import launch_block_for

    assert await _saved(session.session_details.session_id) is None
    assert await launch_block_for(match_id) is None


@pytest.mark.asyncio
async def test_a_board_discord_refused_resets_the_draft(test_db):
    """Start draft can be pressed again only if the match's control message
    shows it: a click made while the half-made draft existed hid it."""
    interaction = _interaction()
    interaction.response.send_message.side_effect = _unknown_interaction()
    interaction.original_response.side_effect = _unknown_interaction()
    session, match_id = await _linked_premade(interaction)

    with _discord_edges() as edges, pytest.raises(discord.NotFound):
        await session.create_draft_session(interaction, interaction.client)

    await _assert_reset(session, match_id)
    edges.manager_cls.cancel_for_session.assert_awaited_once_with(
        session.session_details.session_id)
    edges.refresh.assert_awaited_once_with(interaction.client, match_id)


@pytest.mark.asyncio
async def test_a_failure_before_the_board_is_sent_resets_the_draft(test_db):
    interaction = _interaction()
    interaction.original_response.side_effect = _unknown_interaction()
    session, match_id = await _linked_premade(interaction)

    with _discord_edges(), \
         patch.object(type(session), "create_embed", side_effect=RuntimeError("no embed")), \
         pytest.raises(RuntimeError):
        await session.create_draft_session(interaction, interaction.client)

    interaction.response.send_message.assert_not_awaited()
    await _assert_reset(session, match_id)


@pytest.mark.asyncio
async def test_a_board_that_posted_but_was_not_recorded_is_removed_and_the_draft_reset(test_db):
    """The steps after the send never ran, so the draft is not usable even
    though its board is showing: take the board down too."""
    interaction = _interaction()
    interaction.response.send_message.side_effect = TimeoutError("no answer")
    session, match_id = await _linked_premade(interaction)
    board = _posted_board(session)
    interaction.original_response.return_value = board

    with _discord_edges(), pytest.raises(TimeoutError):
        await session.create_draft_session(interaction, interaction.client)

    board.delete.assert_awaited_once()
    await _assert_reset(session, match_id)


@pytest.mark.asyncio
async def test_a_message_that_is_not_this_drafts_board_is_left_alone(test_db):
    """Discord can answer the lookup with some other message, such as the one
    the interaction came from; only this draft's own board may be deleted."""
    interaction = _interaction()
    interaction.response.send_message.side_effect = TimeoutError("no answer")
    session, match_id = await _linked_premade(interaction)
    other = MagicMock()
    other.embeds = []
    other.delete = AsyncMock()
    interaction.original_response.return_value = other

    with _discord_edges(), pytest.raises(TimeoutError):
        await session.create_draft_session(interaction, interaction.client)

    other.delete.assert_not_awaited()
    await _assert_reset(session, match_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup_error", [
    _server_error(),
    _http_error(discord.HTTPException, 429, 0, "rate limited"),
    discord.ClientException("no connection"),
])
async def test_the_draft_is_reset_even_when_discord_cannot_be_asked(test_db, lookup_error):
    interaction = _interaction()
    interaction.response.send_message.side_effect = TimeoutError("no answer")
    interaction.original_response.side_effect = lookup_error
    session, match_id = await _linked_premade(interaction)

    with _discord_edges(), pytest.raises(TimeoutError):
        await session.create_draft_session(interaction, interaction.client)

    await _assert_reset(session, match_id)


@pytest.mark.asyncio
async def test_a_cancelled_send_resets_the_draft(test_db):
    interaction = _interaction()
    interaction.response.send_message.side_effect = asyncio.CancelledError()
    interaction.original_response.side_effect = _unknown_interaction()
    session, match_id = await _linked_premade(interaction)

    with _discord_edges(), pytest.raises(asyncio.CancelledError):
        await session.create_draft_session(interaction, interaction.client)

    await _assert_reset(session, match_id)


@pytest.mark.asyncio
async def test_a_failing_reset_step_does_not_hide_the_original_error(test_db):
    interaction = _interaction()
    interaction.response.send_message.side_effect = _unknown_interaction()
    interaction.original_response.side_effect = _unknown_interaction()
    session, match_id = await _linked_premade(interaction)

    with _discord_edges() as edges, \
         patch.object(type(session), "cleanup", AsyncMock()) as cleanup, \
         pytest.raises(discord.NotFound):
        # Fails when called, before there is anything to await.
        edges.manager_cls.cancel_for_session = MagicMock(side_effect=RuntimeError("socket gone"))
        edges.refresh.side_effect = RuntimeError("discord gone")
        await session.create_draft_session(interaction, interaction.client)

    await _assert_reset(session, match_id)
    # A failed cancel still lets the manager's task be stopped.
    cleanup.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_creation_that_could_not_save_leaves_another_with_its_id_alone(test_db):
    """A draft's id is its creator and the second it started, so two in the
    same second collide: the second fails to save, and must not reset the
    first, which may be mid-way through posting its own board."""
    from database.db_session import db_session
    from models.draft_session import DraftSession
    from sqlalchemy.exc import IntegrityError

    interaction = _interaction()
    session, _match_id = await _linked_premade(interaction)
    session_id = session.session_details.session_id
    async with db_session() as db:
        db.add(DraftSession(session_id=session_id, guild_id="123", session_type="premade"))

    with _discord_edges() as edges, pytest.raises(IntegrityError):
        await session.create_draft_session(interaction, interaction.client)

    assert await _saved(session_id) is not None
    edges.manager_cls.cancel_for_session.assert_not_awaited()
    # The failed save's traceback holds its connection in a reference cycle;
    # collect it so the fixture can delete the database file on Windows.
    gc.collect()


@pytest.mark.asyncio
async def test_a_reset_that_cannot_reach_the_database_takes_nothing_down(test_db):
    """Deleting the board and stopping the manager while the row stays would
    leave the worst of both: a draft that blocks Start draft and can't run."""
    interaction = _interaction()
    interaction.response.send_message.side_effect = TimeoutError("no answer")
    session, _match_id = await _linked_premade(interaction)
    board = _posted_board(session)
    interaction.original_response.return_value = board

    with _discord_edges() as edges, \
         patch("sessions.base_session.release_deleted_draft",
               AsyncMock(side_effect=RuntimeError("database is locked"))), \
         pytest.raises(TimeoutError):
        await session.create_draft_session(interaction, interaction.client)

    assert await _saved(session.session_details.session_id) is not None
    board.delete.assert_not_awaited()
    edges.manager_cls.cancel_for_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failure_after_the_board_was_recorded_keeps_the_draft(test_db):
    """The board is live and its buttons work: resetting would strand it."""
    interaction = _interaction()
    session, _match_id = await _linked_premade(interaction)

    with _discord_edges(sticky=AsyncMock(side_effect=RuntimeError("no sticky"))) as edges, \
         pytest.raises(RuntimeError):
        await session.create_draft_session(interaction, interaction.client)

    draft = await _saved(session.session_details.session_id)
    assert draft is not None
    assert draft.message_id == "1"
    edges.manager_cls.cancel_for_session.assert_not_awaited()
    edges.refresh.assert_not_awaited()
