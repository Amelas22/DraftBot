"""/history replies only to the person who ran it, so it stops filling channels.

Visibility of a deferred command reply is fixed by the defer, not by the
followup that fills it in, so the defer is what is asserted here.
"""
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import update

from cogs.history_cog import HistoryCog
from conftest import seed_session
from models.draft_session import DraftSession
from session import AsyncSessionLocal

GUILD = "g"
P = "101"


def _ctx():
    ctx = MagicMock()
    ctx.author.id = int(P)
    ctx.author.display_name = "Ada"
    ctx.guild.id = GUILD
    ctx.guild.get_member.return_value = None
    ctx.defer = AsyncMock()
    ctx.followup.send = AsyncMock()
    return ctx


async def _run_history(ctx):
    await HistoryCog.history.callback(HistoryCog(MagicMock()), ctx)


@pytest.mark.asyncio
async def test_the_no_history_reply_is_private(test_db):
    ctx = _ctx()

    await _run_history(ctx)

    ctx.defer.assert_awaited_once_with(ephemeral=True)
    ctx.followup.send.assert_awaited_once_with(
        "No draft history found for you in this server.")


@pytest.mark.asyncio
async def test_the_history_pages_are_private(test_db):
    await seed_session("d1", guild=GUILD, stype="random", sign_ups={P: "Ada"})
    async with AsyncSessionLocal() as db:
        async with db.begin():
            await db.execute(
                update(DraftSession)
                .where(DraftSession.session_id == "d1")
                .values(victory_message_id_draft_chat="900",
                        teams_start_time=datetime(2026, 1, 1)))
    ctx = _ctx()

    await _run_history(ctx)

    ctx.defer.assert_awaited_once_with(ephemeral=True)
    sent = ctx.followup.send.await_args.kwargs
    assert sent["embed"].fields, "the draft should be listed"
    assert sent["view"].timeout is None
