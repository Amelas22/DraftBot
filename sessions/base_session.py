from database.message_management import make_message_sticky
from models.session_details import SessionDetails
from session import DraftSession, AsyncSessionLocal
from datetime import datetime, timedelta
from helpers.utils import get_cube_thumbnail_url
from helpers.draft_footer import apply_draft_footer, draft_footer_text
from views import PersistentView
import discord
from services.draft_setup_manager import DraftSetupManager
from services.hosted_draft import FALLBACK_ROUTE, open_draft_room
from config import hosted_route_for, public_draftmancer_session_url
import asyncio
from loguru import logger
from sqlalchemy import delete, select
from services.team_draft import release_deleted_draft
from config import get_session_deletion_hours

# How long the signup board's library line may hold up the draft it describes.
#
# Discord gives three seconds to answer an interaction, and this runs BEFORE
# that answer: the line is read from CubeCobra, and a slow read is not an error
# the note's own try/except can catch. Overrunning does not merely lose the
# line -- the command has already written a draft row and opened a Draftmancer
# session, so the board is refused and the draft is reset (see _reset):
# the player sees the interaction fail and has to press Start draft again.
#
# A second is generous for a read that normally takes a quarter of one, and
# losing the line costs only a convenience: the cube is still listed, the
# library still lends, /borrow still works. Deferring the interaction is the
# better answer once this is in front of players who do not already know the
# library is there; it is not worth the UX change while the feature is behind
# a whitelist.
_SIGNUP_INTERACTION_BUDGET_S = 1.0


async def _best_effort(session_id, what, step):
    """Run one step of a reset, logging rather than raising if it fails.

    `step` is called here, not by the caller, so a step that fails before it
    gets as far as returning an awaitable is caught too.
    """
    try:
        await step()
    except Exception:
        logger.exception("draft {}: could not {} during the reset", session_id, what)


class BaseSession:
    def __init__(self, session_details: SessionDetails, session_factory=None):
        self.session_details = session_details
        self.draft_manager = None
        self.connection_task = None
        # Use injected session factory or default to production factory
        if session_factory is None:
            from database.db_session import get_session_factory
            session_factory = get_session_factory()
        self.session_factory = session_factory
        # The row this creation saved, once it has: a reset touches no other.
        self._saved_draft_id = None

    async def create_draft_session(self, interaction, bot):
        # Until its board is posted and recorded, a failure of any kind -- a
        # cancel included -- resets the draft, so Start draft works again.
        try:
            new_draft_session, hosted, message, view = await self._post_board(interaction, bot)
        except BaseException:
            await self._reset(interaction, bot)
            raise

        # From here the draft is usable: its board is up and its buttons find
        # the row. A failure below does not change that.

        # Step 5b: Open the room on the hosted server -- or, when that
        # server cannot open it, on a plain draftmancer.com session the
        # players run, its notice following the board. No manager
        # either way. Sign-ups read the link from the row when they
        # happen, so they get the new session's from here on.
        if hosted:
            route = await open_draft_room(new_draft_session, channel=interaction.channel)
            if route == FALLBACK_ROUTE:
                moved = await DraftSession.get_by_session_id(new_draft_session.session_id)
                if moved is not None:
                    self.session_details.draft_id = moved.draft_id
                    self.session_details.draft_link = moved.draft_link

        # After the reply, so its database read is outside the
        # interaction's three-second window.
        from services.library_boards import watch
        try:
            await watch(new_draft_session.session_id, new_draft_session.guild_id,
                        self.library_note)
        except Exception:
            # Without it the line stays as posted, as it did before.
            logger.exception("signup board: could not watch the library for {}",
                             new_draft_session.session_id)

        # Step 6: Make the message sticky
        await make_message_sticky(interaction.guild.id, message.channel.id, message, view, bot)

    async def _post_board(self, interaction, bot):
        """Save the draft and post its board: steps 1 to 5, the ones it can't
        be used without."""
        async with self.session_factory() as session:
            async with session.begin():
                # Step 1: Set up the draft session. A manager draft runs on the
                # public draftmancer.com whatever DRAFTMANCER_BASE_URL says --
                # that is our own server once hosting is on.
                hosted = hosted_route_for(self.session_details.guild_id)
                if not hosted:
                    self.session_details.draft_link = public_draftmancer_session_url(
                        self.session_details.draft_id)
                new_draft_session = self.setup_draft_session(session, self.session_details.friendly_id)
                await session.commit()
                # Before the contexts exit: a cancel there must not hide
                # from the reset a row that is already saved.
                self._saved_draft_id = new_draft_session.id

        # Step 2: Without hosting, the manager joins the Draftmancer
        # session and runs it from inside. With it, the room is opened
        # after the board is posted (step 5b): the hosted server can
        # take seconds to answer, or not answer at all, and the
        # interaction must be answered within three.
        if not hosted:
            self.start_draft_manager(new_draft_session)

        # Step 3: Create Embed and Persistent View
        #
        # Read before the embed is built, because it is a database and
        # network question and create_embed is synchronous. Somebody
        # deciding whether to join needs to know whether they can play
        # without owning the cards, and the signup board is the only
        # surface they see.
        from cube_views.pack_options import library_signup_note
        try:
            self.library_note = await asyncio.wait_for(
                library_signup_note(new_draft_session.cube,
                                    new_draft_session.guild_id),
                timeout=_SIGNUP_INTERACTION_BUDGET_S)
        except asyncio.TimeoutError:
            logger.warning(
                "signup board: the library line took longer than {}s; "
                "posting the draft without it",
                _SIGNUP_INTERACTION_BUDGET_S)
            self.library_note = None
        embed = self.create_embed()
        from services.library_boards import note_board
        try:
            await note_board(new_draft_session.session_id, new_draft_session.guild_id)
        except Exception:
            # Without it the board just lacks its Library button.
            logger.exception("signup board: could not check the library for {}",
                             new_draft_session.session_id)
        view = PersistentView(
            bot=bot,
            draft_session_id=new_draft_session.session_id,
            session_type=self.get_session_type(),
            team_a_name=new_draft_session.team_a_name,
            team_b_name=new_draft_session.team_b_name
        )
        await interaction.response.send_message(embed=embed, view=view)

        # Step 4: Get the original response message to set as sticky
        message = await interaction.original_response()

        # Step 5: Update the draft session with message information
        await self.update_message_info(new_draft_session, message)
        return new_draft_session, hosted, message, view

    async def _reset(self, interaction, bot):
        """Put things back as they were before Start draft was pressed.

        A draft whose board was not posted and recorded can't be joined or
        cancelled, and one linked to a tournament match or team-draft matchup
        would go on claiming it, so every Start draft after it would be told a
        draft is already underway. The reset deletes the row and frees the
        matchup, takes down a board that went out unrecorded, stops the manager
        and redraws the match's controls.

        Each step stands alone and none raises: on the way out of a failure, the
        original error is the one that matters.
        """
        session_id = self.session_details.session_id
        row_id = self._saved_draft_id
        try:
            async with self.session_factory() as session:
                async with session.begin():
                    if row_id is not None:
                        await session.execute(
                            delete(DraftSession)
                            .where(DraftSession.id == row_id)
                            .where(DraftSession.message_id.is_(None)))
                    if await session.scalar(
                            select(DraftSession.id).where(DraftSession.session_id == session_id)):
                        # Either this draft, recorded before the failure and so
                        # usable, or another creation's in the same second (ids
                        # are the creator and the second), which this one
                        # failed to save beside. Neither is this reset's.
                        return
                    await release_deleted_draft(session, session_id)
        except Exception:
            # Taking down the board and the manager while the row stays would
            # leave a draft that blocks Start draft and can't run either.
            logger.exception("draft {}: could not reset it in the database; left it as it is",
                             session_id)
            return
        if row_id is None:
            # Never saved, so nothing of it was posted or started.
            return
        logger.warning("draft {}: its board was not posted and recorded; reset it", session_id)

        await _best_effort(session_id, "take down its unrecorded board",
                           lambda: self._take_down_unrecorded_board(interaction))
        # Two steps, each on its own: cancel_for_session also unregisters a
        # manager whose task was cancelled mid-connect, and cleanup still
        # cancels the task when that fails.
        await _best_effort(session_id, "cancel its manager",
                           lambda: DraftSetupManager.cancel_for_session(session_id))
        await _best_effort(session_id, "stop its manager task", self.cleanup)
        match_id = self.session_details.tournament_match_id
        if match_id is not None:
            # A Start draft pressed while this draft existed re-rendered the
            # controls as "drafting", without the button.
            async def redraw():
                from match_control_view import safe_refresh_match_views
                await safe_refresh_match_views(bot, match_id)
            await _best_effort(session_id, f"redraw match {match_id}'s controls", redraw)

    async def _take_down_unrecorded_board(self, interaction):
        """Delete this draft's board if it went out without being recorded.

        Only a message carrying this draft's own footer is deleted: Discord may
        answer the lookup with another message, such as the one the interaction
        came from. If Discord can't be asked, a board that did go out stays up,
        and its buttons will find no draft.
        """
        try:
            message = await interaction.original_response()
        except (discord.HTTPException, discord.ClientException):
            return
        footer = draft_footer_text(self.session_details.friendly_id,
                                   self.session_details.cube_choice)
        if footer and any(embed.footer.text == footer for embed in message.embeds):
            await message.delete()

    def start_draft_manager(self, new_draft_session):
        """Run the draft with a DraftSetupManager sitting in the session."""
        self.draft_manager = DraftSetupManager(
            session_id=new_draft_session.session_id,
            draft_id=new_draft_session.draft_id,
            friendly_id=new_draft_session.friendly_id,
            cube_id=new_draft_session.cube,
            guild_id=new_draft_session.guild_id,
            packs_per_player=new_draft_session.packs_per_player,
            cards_per_pack=new_draft_session.cards_per_pack
        )
        # Start the connection manager as a background task
        self.connection_task = asyncio.create_task(self.draft_manager.keep_connection_alive())

    async def cleanup(self):
        """Call this method when the draft session needs to be cleaned up"""
        if self.connection_task and not self.connection_task.done():
            self.connection_task.cancel()
            try:
                await self.connection_task
            except asyncio.CancelledError:
                pass

        if self.draft_manager and self.draft_manager.socket_client.connected:
            await self.draft_manager.socket_client.disconnect()

    def setup_draft_session(self, session, friendly_id=None):
        # Set deletion time based on guild configuration
        session_deletion_hours = get_session_deletion_hours(self.session_details.guild_id)
        deletion_time = datetime.now() + timedelta(hours=session_deletion_hours)

        new_draft_session = DraftSession(
            session_id=self.session_details.session_id,
            guild_id=str(self.session_details.guild_id),
            draft_link=self.session_details.draft_link,
            draft_id=self.session_details.draft_id,
            friendly_id=friendly_id,
            draft_start_time=datetime.fromtimestamp(self.session_details.draft_start_time),
            deletion_time=deletion_time,
            session_type=self.get_session_type(),
            premade_match_id=self.get_premade_match_id(),
            tournament_match_id=getattr(self.session_details, 'tournament_match_id', None),
            team_a_name=self.session_details.team_a_name,
            team_b_name=self.session_details.team_b_name,
            tracked_draft=True,
            cube=self.session_details.cube_choice,
            min_stake=getattr(self.session_details, 'min_stake', 10),
            entry_fee=getattr(self.session_details, 'entry_fee', None),
            donation=getattr(self.session_details, 'donation', False),
            packs_per_player=self.session_details.packs_per_player,
            cards_per_pack=self.session_details.cards_per_pack
        )
        session.add(new_draft_session)
        return new_draft_session

    def create_embed(self):
        """Create the base embed that all sessions will extend."""
        # This will be implemented by subclasses
        embed = self._create_embed_content()

        # Add a dedicated Cube field (easier to update in views.py)
        cube_field_value = f"[{self.session_details.cube_choice}](https://cubecobra.com/cube/list/{self.session_details.cube_choice})"
        embed.add_field(name="Cube:", value=cube_field_value, inline=True)

        # Beside the cube, because it is a fact ABOUT this cube. Absent unless
        # the library lends for it, which is most drafts.
        library_note = getattr(self, "library_note", None)
        if library_note:
            from cube_views.pack_options import LIBRARY_FIELD_NAME
            embed.add_field(name=LIBRARY_FIELD_NAME, value=library_note,
                            inline=False)

        # Surface pack structure only when it differs from the default.
        from cube_views.pack_options import pack_format_display, PACK_FORMAT_FIELD_NAME
        pack_format = pack_format_display(
            self.session_details.packs_per_player,
            self.session_details.cards_per_pack,
        )
        if pack_format:
            embed.add_field(name=PACK_FORMAT_FIELD_NAME, value=pack_format, inline=True)

        # Add signup fields (can be overridden by subclasses)
        self._add_signup_fields(embed)

        # Add thumbnail
        embed.set_thumbnail(url=get_cube_thumbnail_url(self.session_details.cube_choice))

        # Universal draft metadata, stamped identically on every post for this
        # draft so they read consistently and share one searchable identifier.
        apply_draft_footer(
            embed,
            self.session_details.friendly_id,
            self.session_details.cube_choice,
        )

        return embed

    def _create_embed_content(self):
        """Implemented in subclasses to provide session-specific embed content."""
        raise NotImplementedError

    def _add_signup_fields(self, embed):
        """Add signup-related fields to the embed. Override in subclasses for custom behavior."""
        embed.add_field(name="Sign-Ups:", value="No players yet.", inline=False)

    def get_session_type(self):
        """Implemented in subclasses."""
        raise NotImplementedError

    def get_premade_match_id(self):
        """Return None by default, overridden in subclasses if applicable."""
        return None

    async def update_message_info(self, draft_session, message):
        async with self.session_factory() as session:
            async with session.begin():
                draft_session = await session.get(DraftSession, draft_session.id)  # Refetch session
                draft_session.message_id = str(message.id)
                draft_session.draft_channel_id = str(message.channel.id)
                await session.commit()

    def get_common_description(self):
        """Generate common description parts for draftmancer link."""
        return (
            "\n\n"  # Add some spacing for formatting
            # Note: Cube information is now in a separate field
            # Each user will get their own personalized link when they sign up
            "**Draftmancer Link**: Click your username below to open your personalized link."
        )