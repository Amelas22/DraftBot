"""Handing each drafter their pool when the draft ends.

This is the join between a draft and the card library. `assign_deck` has built
the "assigned" loan that `/borrow` collects since the library landed, but
nothing in the bot called it -- only the seeding script -- so a deck reached a
player's hands only by hand. This is what calls it.

It is deliberately NOT part of `post_team_logs`, which is the other thing that
happens to a finished draft's log. That function refuses to stamp itself done
whenever a team channel will not resolve, so the reconciler retries it: an
all-or-nothing rule about DISCORD CHANNELS. Whether a player was handed their
deck has nothing to do with whether a room existed, and hanging one off the
other would lose a loan to a missing channel.

The mapping is the part that has to be right. Sign-ups line up against
Draftmancer seats POSITIONALLY -- or by exact name, for a log that carries no
seat numbers -- and `map_discord_to_draftmancer` returns an empty mapping
rather than guess when the counts or the names disagree. Getting it wrong here
does not mis-post a message: it hands somebody another player's forty-five
cards and takes collateral off them for it. So an empty mapping assigns nobody
anything -- not the subset that could be lined up.
"""
from datetime import datetime
from typing import Any, Literal, Optional, Sequence

from loguru import logger
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import undefer

from services.library_service import library_for, offers
from services.library_access_service import may_borrow_many
from models.library import RENTAL
from services.library_reservation import users_if_reserved
from services.library_reminders import (
    draft_state, may_still_request, who_can_still_use)
from database.db_session import AsyncSessionLocal
from helpers.mtgo_names import mtgo_name
from helpers.mtgo_untradeable import split_untradeable
from services.card_substitution_service import to_mtgo_names
from models.card_loan import ACTIVE_STATES, CardLoan
from models.draft_session import DraftSession
from services.card_lending_service import PoolOutWithSub, assign_deck, sub_loan_for
from services.card_library_inventory import library_available
from services.draft_log_store import map_discord_to_draftmancer, pool_items
from services.mtgo_tradebot_client import max_cards_per_trade, too_large

# Sessions this process has already complained about, so a draft that can never
# assign anybody warns once instead of once a minute for three days.
_SAID: "set[str]" = set()

# Sessions whose seating the mapper refused, each with the capture stamp of
# the log it judged. Held separately because this one also skips the WORK: the
# answer is derived from a captured log and a fixed sign-up list, so it cannot
# come out differently on a later tick -- for THAT log. A draft stopped and
# restarted in the same room captures a second log, which gets its own
# verdict; keyed on the stamp, the old one lapses on its own, whichever path
# replaced the log.
_UNSEATABLE: "dict[str, Optional[datetime]]" = {}

# Sessions whose draft is settled. Held for the same reason as _UNSEATABLE:
# asking costs a scan of match_results, which carries no index on session_id,
# and the check below guarantees its own recurrence -- it returns 0, so the
# draft keeps its unserved candidates and is re-asked every tick until it ages
# out of the reconciler's 72-hour window.
#
# Only settlement is cached. "Everyone still owed a deck has reported" looks
# terminal and is not: regenerating a draft's pairings deletes its match rows
# and recreates them unreported, which puts those players back in play.
_OVER: "set[str]" = set()


def loan_source(session_id: Any) -> str:
    """What a loan from this draft is stamped with.

    Both the endDraft push and the reconciler's retry sweep call this, and the
    reconciler re-runs freely, so "have I already done this draft" has to be
    answerable from the ledger. Stamping the loan answers it without a column
    on the session and therefore without a migration.
    """
    return f"draft:{session_id}"


async def _already_assigned(session_id: Any) -> "set[str]":
    """Who this draft has already been assigned a deck, in any state -- a loan
    that has since been borrowed or returned still means we have done our job
    for them, and re-assigning would hand out the pool twice."""
    async with AsyncSessionLocal() as session:
        rows = await session.scalars(
            select(CardLoan.borrower_id).where(CardLoan.source == loan_source(session_id)))
        return {str(r) for r in rows.all()}


async def _holding_a_deck(borrower_ids: "list[str]") -> "set[str]":
    """Which of these already have an unfinished loan, in ANY server.

    A borrower may hold exactly one at a time -- the card_loans partial unique
    index says so -- so someone who has not returned last week's deck is passed
    over rather than the whole draft's assignment failing on their row.

    Takes no guild, because that index does not either: the library is a single
    MTGO account, so a deck out in one server is out everywhere. Asking per
    guild let a cross-server holder past this skip and into assign_deck, where
    the index refused them anyway -- they still got nothing, but arrived there
    down the collision path, which reports a concurrent assignment instead. The
    tally then counted them in neither the skips nor the failures, so nothing
    afterwards could say they had been passed over, or why.
    """
    if not borrower_ids:
        return set()
    async with AsyncSessionLocal() as session:
        rows = await session.scalars(
            select(CardLoan.borrower_id).where(
                CardLoan.borrower_id.in_([str(b) for b in borrower_ids]),
                CardLoan.state.in_(ACTIVE_STATES)))
        return {str(r) for r in rows.all()}


async def _cube_of(session_id: Any) -> "Optional[str]":
    """The cube this draft was played with, or None if it recorded none."""
    async with AsyncSessionLocal() as session:
        return await session.scalar(
            select(DraftSession.cube).where(
                DraftSession.session_id == str(session_id)))


async def _session_meta(session_id: Any
                        ) -> "Optional[tuple[Any, dict[str, Any], Optional[datetime]]]":
    """(guild_id, sign_ups, logs_captured_at) WITHOUT touching draft_data.

    Kept apart from the log on purpose. The reconciler re-runs this for every
    draft captured in the last 72 hours, once a minute, so loading a draft's
    whole carddata block to discover there is nothing to do would read tens of
    megabytes of JSON an hour to reach the same answer every time.
    """
    async with AsyncSessionLocal() as session:
        row = await session.scalar(
            select(DraftSession).where(DraftSession.session_id == str(session_id)))
    if row is None:
        logger.warning("deck assignment: no session row for {}", session_id)
        return None
    return (row.guild_id, dict(row.sign_ups or {}), row.logs_captured_at)


async def _draft_log(session_id: Any) -> "Optional[dict[str, Any]]":
    """The captured Draftmancer log, or None if it has not landed yet.

    The reconciler sweeps sessions whose log may not have arrived. Nothing to
    assign is not a failure; it calls again once the log is captured.
    """
    async with AsyncSessionLocal() as session:
        row = await session.scalar(
            select(DraftSession)
            .options(undefer(DraftSession.draft_data))
            .where(DraftSession.session_id == str(session_id)))
    if row is None or not row.draft_data:
        return None
    return dict(row.draft_data)


def _shared_names(sign_ups: "dict[str, Any]") -> "set[str]":
    """Display names held by more than one drafter in this session.

    The seating is requested from Draftmancer by USERNAME, and two players with
    the same one are resolved in the order they connected -- which need not be
    the order they signed up in. The mapping back is positional, so it cannot
    notice the swap: it returns a full, confident, wrong answer, and the two
    players are handed each other's decks and charged collateral for them.

    The bot already refuses to guess on duplicate names when it is only
    deciding who to PING ("a wrong ping is worse than no ping"). This is the
    same hazard with cards attached.
    """
    seen: "dict[str, int]" = {}
    for name in sign_ups.values():
        key = str(name)
        seen[key] = seen.get(key, 0) + 1
    return {name for name, n in seen.items() if n > 1}


def _say_once(key: str, message: str, *args: Any) -> None:
    """Warn the first time this process sees `key`, then drop to debug.

    A draft that can never assign anybody -- a seating the mapper will not
    trust, a borrower who never returns their deck -- stays selected by the
    reconciler for its full 72-hour window. At one tick a minute that is over
    four thousand identical warnings, which does not make the problem easier to
    find; it makes every OTHER problem harder to find.
    """
    if key in _SAID:
        logger.debug(message, *args)
        return
    _SAID.add(key)
    logger.warning(message, *args)


async def _pool_the_library_can_lend(
    cards: "list[dict[str, Any]]",
) -> "list[dict[str, Any]]":
    """A drafted pool in the vocabulary custody is booked in.

    Named rather than inlined so the rule has somewhere to be tested and
    somewhere to be found. Two rules beyond the face-splitting pool_items has
    already done: cards MTGO has never had come out, because an order naming
    one is refused whole; and the rest are renamed to whatever MTGO calls them,
    because the ledger holds them under the name that MOVED.

    What is dropped here is not reported to the drafter. Unlike a deposit --
    where the cube's owner can fix their list -- nobody can act on a pool: the
    draft has happened, and a card the library could never lend was never going
    to be part of the deck it offers.
    """
    kept, _ = split_untradeable(cards)
    return await to_mtgo_names(kept)


async def assign_drafted_decks(session_id: Any) -> int:
    """Give every drafter their own pool as a deck they may collect.

    DMs each drafter that their deck is waiting. That DM is not a courtesy: a library in whitelist mode says nothing on
    the shared signup board (cube_views.pack_options.library_signup_note), so it
    is the only thing that tells a borrower a deck exists. Sent from here rather
    than from the watchdog because a borrower waiting to start wants it now, and
    the watchdog is a ten-minute poll.

    Returns how many were assigned. Safe to call repeatedly, which it will be:
    the push path runs it the moment the log is captured and the reconciler
    runs it again, every minute, for anything that did not take.

    The order of the checks is chosen so that the work grows with what is left
    to DO rather than with how many drafts exist: the guild's config, then who
    already has their deck, then whether the draft can still use one, then who
    cannot be given one -- and only if somebody is still owed a deck does it
    read the draft log at all.
    """
    meta = await _session_meta(session_id)
    if meta is None:
        return 0
    guild_id, sign_ups, captured_at = meta

    # Offered by the LIBRARY this server draws on. A server admin can rewrite
    # their own configs/<guild>.json through the bot, so nothing they control
    # may decide this; the binding and the cube list are both set from a shell
    # tool. A server with no library, or a cube the library does not offer,
    # assigns nobody a deck.
    cube = await _cube_of(session_id)
    library = await library_for(guild_id)
    if cube is None or library is None or not await offers(library.id, cube):
        logger.debug("deck assignment: {} is not offered to {} here",
                     cube or "(no cube)", session_id)
        return 0

    done = await _already_assigned(session_id)
    candidates = [d for d in sign_ups if d not in done]
    if not candidates:
        # The steady state, and the one this is called in most often: every
        # drafter already has their deck. Two cheap queries and out.
        logger.debug("deck assignment: {} is already done ({} loans)",
                     session_id, len(done))
        return 0

    # Who still has a match this deck could change. Asked with the library's own
    # rule, which is also what decides when a deck is asked for BACK, so the two
    # cannot drift; and asked per drafter, because one player reporting says
    # nothing about whether another still needs their cards.
    if str(session_id) in _OVER:
        return 0
    if str(session_id) in _UNSEATABLE and _UNSEATABLE[str(session_id)] == captured_at:
        # Already decided for this log, and the decision cannot change: the
        # seating is read from this session's own sign-ups and that log.
        # Checked beside _OVER rather than after the eligibility read below,
        # so a draft that can never seat does not pay an unindexed scan of
        # match_results every tick to find that out.
        return 0
    state = await draft_state(session_id)
    still_playing = who_can_still_use(state, candidates)
    if not still_playing:
        # Memoised only when the DRAFT is settled, which is terminal. "Everyone
        # left has reported" is not: create_rooms_pairings deletes a session's
        # match rows and regenerates them unreported (utils.py), so a re-run
        # puts players back in play, and a cache keyed on that would skip them
        # for the rest of the process's life.
        if state.settled:
            _OVER.add(str(session_id))
        logger.debug("deck assignment: {} has nobody left with a match to play",
                     session_id)
        return 0
    finished = [d for d in candidates if str(d) not in still_playing]
    candidates = [d for d in candidates if str(d) in still_playing]

    # A borrower may hold exactly one unfinished loan -- the card_loans partial
    # unique index says so -- so someone who has not returned last week's deck
    # is passed over rather than the whole draft failing on their row.
    busy = await _holding_a_deck(candidates)
    # The third case this function refuses, alongside an empty pool and a pool
    # too large to trade: a deck nobody may collect. On a gated library some
    # drafters would be turned away at /library borrow, and the loan would
    # still take their ONE active-loan slot -- the unique index is not scoped by
    # guild, so it also locks them out of a room served by an open library,
    # where they could really have borrowed. Asked through may_borrow_many, so
    # it is the same rule /library borrow applies, read once for the pod.
    allowed = await may_borrow_many(library.id, candidates)
    not_invited = [d for d in candidates
                   if d not in busy and str(d) not in allowed]
    # And a rental library lends only to a draft that reserved its copy of the
    # cube, and within it only to the players who still need it -- who said
    # they borrow, and have not released it (services/library_reservation). An
    # offer nobody needed would still take their one loan slot and a deck's
    # worth of the shelf until it expired. A communal library lends to
    # everyone in the pod, as it always has.
    eligible = [d for d in candidates if d not in busy and str(d) in allowed]
    not_opted: "list[str]" = []
    if library.kind == RENTAL:
        draft = await DraftSession.get_by_session_id(str(session_id))
        if draft is None:
            logger.warning("deck assignment: draft {} is gone, so it holds no "
                           "reservation and nobody is offered a deck", session_id)
        wanting = await users_if_reserved(draft) if draft is not None else set()
        not_opted = [d for d in eligible if str(d) not in wanting]
    assignable = [d for d in eligible if d not in set(not_opted)]
    if finished:
        logger.debug("deck assignment: {} drafter(s) on {} have no match left "
                     "to play", len(finished), session_id)
    if not assignable:
        if busy:
            _say_once(f"busy:{session_id}",
                      "deck assignment: nobody on {} can be given a deck -- {} of {} "
                      "drafters are still holding one. They are not queued, and the "
                      "horizon is the draft ending, not the reconciler's window: "
                      "once it is over their pools are gone.",
                      session_id, len(busy), len(sign_ups))
        else:
            _say_once(f"none:{session_id}",
                      "deck assignment: nobody on {} wants or may borrow a deck "
                      "({} not allowed, {} not using the library, of {} drafters)",
                      session_id, len(not_invited), len(not_opted), len(sign_ups))
        return 0

    draft_data = await _draft_log(session_id)
    if draft_data is None:
        return 0

    duplicated = _shared_names(sign_ups)
    if duplicated:
        _UNSEATABLE[str(session_id)] = captured_at
        logger.warning(
            "deck assignment: {} has drafters sharing a display name ({}), so the "
            "seating cannot be tied to a Discord account -- assigning NOBODY a "
            "deck. Seats are requested by username, and two players with one name "
            "are resolved in the order they connected, which need not be the order "
            "they signed up in.", session_id, ", ".join(sorted(duplicated)))
        return 0

    seats = map_discord_to_draftmancer(draft_data, sign_ups)
    if not seats:
        _UNSEATABLE[str(session_id)] = captured_at
        logger.warning(
            "deck assignment: the seating for {} cannot be trusted ({} sign-ups), "
            "so NOBODY is being assigned a deck. Assigning the part that lined up "
            "would hand someone another player's cards.", session_id, len(sign_ups))
        return 0

    assigned = 0
    announce: "list[tuple[Any, Any]]" = []
    empty: "list[str]" = []
    failed: "list[str]" = []
    for discord_id in assignable:
        seat = seats.get(discord_id)
        if seat is None:
            continue
        # Named the way the SERVE names them, not the way Draftmancer does. It
        # matches exactly and refuses an order containing a name it does not
        # know, so one two-faced card takes the whole deck down with it.
        #
        # Three rules make a card list nameable to the serve, and a pool needs
        # all three. mtgo_name settles the two-faced ones; the library's own
        # vocabulary settles the other two -- cards MTGO has never had (no deck
        # can include one, because the order would be refused whole) and cards
        # MTGO calls something else. Custody is booked under the name that
        # MOVED, so a pool left in Draftmancer's vocabulary names a Universes
        # Beyond card the library cannot match: the entitlement reads as zero,
        # _cap quietly drops it, and the drafter loses a card the library is
        # holding for them.
        cards = await _pool_the_library_can_lend(
            pool_items(draft_data, seat, name_of=mtgo_name))
        if not cards:
            # An empty pool is not a deck, and a loan of nothing would still
            # occupy their one active-loan slot and block the next draft.
            empty.append(discord_id)
            continue
        total = sum(int(c["qty"]) for c in cards)
        if too_large(total):
            # A loan nobody can collect is worse than no loan: it takes the
            # borrower's one active slot and there is no way to give it back,
            # because /return only accepts a deck that was actually borrowed.
            failed.append(discord_id)
            logger.error("deck assignment: {}'s pool from {} is {} cards and MTGO "
                         "moves {} in one trade, so it would be unborrowable -- "
                         "not assigning it", discord_id, session_id, total,
                         max_cards_per_trade())
            continue
        try:
            loan_id = await assign_deck(guild_id, discord_id, cards,
                                        source=loan_source(session_id),
                                        library_id=str(library.id))
        except IntegrityError:
            # The push path and a reconciler tick can both be inside this
            # function for one session; they share an event loop and interleave
            # at every await. The loser hits the one-active-loan index, and the
            # row it collided with is the deck being assigned right now.
            #
            # Counted as a failure even so. It is benign only on that reading,
            # and the skip above cannot rule out the other one: a loan taken
            # out between it and this line collides identically. Leaving the
            # branch uncounted made the tally stop adding up, which is how a
            # drafter who got nothing became invisible.
            failed.append(discord_id)
            logger.warning("deck assignment: {} collided with the one-active-loan "
                           "index on {} -- they hold a deck already", discord_id,
                           session_id)
        except Exception:
            # One player's row, not the draft. Everyone after them still gets a
            # deck, which is the same rule the skips above follow.
            failed.append(discord_id)
            logger.opt(exception=True).error(
                "deck assignment: could not assign {}'s pool from {}",
                discord_id, session_id)
        else:
            assigned += 1
            announce.append((loan_id, discord_id))

    # After the loop, not inside it. Each DM is one or two Discord round trips,
    # so announcing inline stretched the assignment phase by seconds for a full
    # pod and widened the interleave window documented above, where the push
    # path and the reconciler tick race the one-active-loan index.
    for loan_id, discord_id in announce:
        await _say_it_is_ready(loan_id, discord_id)

    _report(session_id, sign_ups, assigned, done, busy, empty, failed, not_invited,
            not_opted)
    if assigned:
        await _refresh_panel(session_id)
    return assigned


async def latest_draft_of(guild_id: Any, player_id: Any) -> Optional[str]:
    """The newest draft in this server that the player drafted in, or None.

    What /library borrow asks a deck for when the caller has none waiting:
    the command names no draft, and the one they mean is the one they just
    played. Whether it can still lend them anything is assign_on_request's
    question, not this one's.
    """
    async with AsyncSessionLocal() as session:
        drafts = (await session.execute(
            select(DraftSession.session_id, DraftSession.sign_ups)
            .where(DraftSession.guild_id == str(guild_id),
                   DraftSession.teams_start_time.isnot(None))
            .order_by(DraftSession.teams_start_time.desc())
            .limit(20))).all()
    for session_id, sign_ups in drafts:
        if str(player_id) in {str(p) for p in (sign_ups or {})}:
            return str(session_id)
    return None


RequestOutcome = Literal[
    "assigned", "not_drafter", "not_offered", "closed", "over", "busy",
    "not_allowed", "subbed", "no_log", "unseatable", "empty", "too_large", "nothing",
    "failed"]

# Why a drafter's pool cannot be read: the subset of RequestOutcome that comes
# from the log and the seating rather than from the library's rules.
PoolRefusal = Literal["not_drafter", "no_log", "unseatable"]


async def subbed_message(session_id: Any, player_id: Any) -> str:
    """Why a drafter cannot borrow their own pool: a sub is holding it."""
    loan = await sub_loan_for(loan_source(session_id), player_id)
    sub = "somebody"
    if loan is not None:
        meta = await _session_meta(session_id)
        names: "dict[str, Any]" = meta[1] if meta is not None else {}
        sub = str(next((n for k, n in names.items() if str(k) == str(loan.borrower_id)),
                       f"<@{loan.borrower_id}>"))
    return (f"📭 **{sub}** has your deck as your sub. "
            "It has to come back before you can borrow it again.")


async def _pool_of(session_id: Any, key: Any, sign_ups: "dict[str, Any]"
                   ) -> "list[dict[str, Any]] | PoolRefusal":
    """The pool the drafter seated as `key` would be handed, or why it cannot
    be read. Writes nothing.

    The one copy of the rule, shared by the request that creates the loan and
    the matching that runs before it: a name matched against one reading of
    the pool and then borrowed from another could be a card the loan does not
    hold, and the dispatch would refuse a trade the drafter was just told was
    fine. Duplicate display names are refused here exactly as they are when
    every deck is handed out (see _shared_names).
    """
    draft_data = await _draft_log(session_id)
    if draft_data is None:
        return "no_log"
    seat = (None if _shared_names(sign_ups)
            else map_discord_to_draftmancer(draft_data, sign_ups).get(key))
    if seat is None:
        return "unseatable"
    return await _pool_the_library_can_lend(
        pool_items(draft_data, seat, name_of=mtgo_name))


async def pool_for_request(session_id: Any, player_id: Any
                           ) -> "list[dict[str, Any]] | PoolRefusal":
    """What assign_on_request would lend this drafter from this draft, without
    asking whether it may: no loan is written and no library rule is applied.

    For borrowing a few named cards, whose names are matched BEFORE anything is
    reserved -- so a drafter who reads the match and cancels is left with no
    loan, exactly as if they had never pressed the button. The rules that
    decide whether they may have it run later, in assign_on_request, when they
    confirm. An empty list is a pool with nothing lendable in it, which the
    matching reports name by name rather than as a refusal.
    """
    meta = await _session_meta(session_id)
    if meta is None:
        return "not_drafter"
    _, sign_ups, _ = meta
    key = next((k for k in sign_ups if str(k) == str(player_id)), None)
    if key is None:
        return "not_drafter"
    return await _pool_of(session_id, key, sign_ups)


async def assign_on_request(session_id: Any, player_id: Any) -> RequestOutcome:
    """Hand ONE drafter their pool because they asked for it after the draft.

    Anyone who holds no deck now may ask: they never agreed, declined, let the
    offer lapse, or collected the deck and returned it. The horizon is the
    chat closing and their own unreported match, not the decision or the
    offer window (see library_reminders.may_still_request, which owns that
    rule). Every other rule assign_drafted_decks applies still does -- the
    library offers this cube, the drafter holds no other deck, may borrow
    here, and the seating can be trusted. What is skipped is only the rental
    library's "agreed before it fired": asking now IS agreeing.

    The loan is dated from now (CardLoan.claimed_at), not from the draft: a
    queue that reserved the cube since keeps what it reserved, and whatever of
    the pool is spoken for is what /library borrow's "take what's there"
    offers to leave behind. No "deck waiting" DM, now or from the watchdog's
    retry sweep: the caller is collecting it, and was told so.

    Returns "assigned", or why not: "not_drafter", "not_offered", "closed",
    "over", "busy", "not_allowed", "no_log", "unseatable", "empty",
    "too_large", "nothing" or "failed". "nothing" -- none of the pool is on
    the shelf -- is said now, not as a shortfall listing every card, and
    mints no row to pin their one loan slot. A partial shelf still mints.
    """
    player = str(player_id)
    meta = await _session_meta(session_id)
    if meta is None:
        return "not_drafter"
    guild_id, sign_ups, _ = meta
    key = next((k for k in sign_ups if str(k) == player), None)
    if key is None:
        return "not_drafter"
    cube = await _cube_of(session_id)
    library = await library_for(guild_id)
    if cube is None or library is None or not await offers(library.id, cube):
        return "not_offered"
    refused = may_still_request(await draft_state(session_id), player)
    if refused is not None:
        return refused
    if await _holding_a_deck([player]):
        return "busy"
    if await sub_loan_for(loan_source(session_id), player) is not None:
        return "subbed"
    if player not in await may_borrow_many(library.id, [player]):
        return "not_allowed"

    cards = await _pool_of(session_id, key, sign_ups)
    if isinstance(cards, str):
        return cards
    if not cards:
        return "empty"
    if too_large(sum(int(c["qty"]) for c in cards)):
        return "too_large"
    # The ledger alone decides whether any of the pool is lendable; the vault is
    # read once, at the collect that follows, which already handles a physically
    # short shelf. On behalf of this draft: one nobody agreed in before it fired
    # still holds its whole cube, and that hold is these very cards.
    avail = await library_available(library.id, exclude_session_id=str(session_id))
    if not any(avail.get(c["name"], 0) for c in cards):
        return "nothing"
    try:
        loan_id = await assign_deck(guild_id, player, cards,
                                    source=loan_source(session_id),
                                    library_id=str(library.id),
                                    claimed_at=datetime.now())
    except IntegrityError:
        # The one-active-loan index: a deck reached them between the check
        # above and this write. From this draft -- the reconciler, or a second
        # press -- it is the deck they asked for.
        async with AsyncSessionLocal() as session:
            held = await session.scalar(select(CardLoan.source).where(
                CardLoan.borrower_id == player, CardLoan.state.in_(ACTIVE_STATES)))
        return "assigned" if held == loan_source(session_id) else "busy"
    except PoolOutWithSub:
        # A teammate's sub offer landed between the check above and this write.
        return "subbed"
    except Exception:
        logger.opt(exception=True).error(
            "deck assignment: could not assign {}'s pool from {} on request",
            player, session_id)
        return "failed"
    async with AsyncSessionLocal() as session:
        loan = await session.get(CardLoan, loan_id)
        if loan is not None:
            loan.ready_dm_at = datetime.now()
            await session.commit()
    logger.info("deck assignment: {} asked for their deck from {} after the draft",
                player, session_id)
    await _refresh_panel(session_id)
    return "assigned"


async def _refresh_panel(session_id: Any) -> None:
    """Show the new decks on the draft chat's library panel, if one is up. A
    panel that cannot be drawn costs nobody their deck."""
    import bot_registry
    from services.library_panel import nudge

    bot = bot_registry.get_bot()
    if bot is not None:
        await nudge(bot, str(session_id))


async def _say_it_is_ready(loan_id: Any, discord_id: Any) -> None:
    """Tell one drafter their deck is waiting, and never let that failure cost
    anybody else theirs -- the same rule every other per-player step here
    follows.

    Sent here rather than left to the watchdog because a drafter waiting to
    start should not wait for a ten-minute poll. Everything about what counts as
    having been told lives in library_reminders.announce_one, which the
    watchdog's retry sweep also calls.
    """
    from services.library_reminders import announce_one

    try:
        await announce_one(loan_id)
    except Exception:
        logger.opt(exception=True).warning(
            "deck assignment: assigned loan {} to {} but could not tell them; "
            "the watchdog will retry", loan_id, discord_id)


def _report(session_id: Any, sign_ups: "dict[str, Any]", assigned: int,
            done: "set[str]", busy: "set[str]", empty: "list[str]",
            failed: "list[str]", not_invited: "Sequence[Any]" = (),
            not_opted: "Sequence[Any]" = ()) -> None:
    """Say what happened, every time, including when the answer is "nothing".

    Logging only on success is how a whole draft assigns nobody in silence: the
    count guard swallows the one line that would have said so, and neither
    caller looks at the return value. Nobody -- player or operator -- gets a
    signal that anything was meant to happen.
    """
    # "nothing to lend" rather than "unreadable": it used to mean only that the
    # draft log had no pool for that seat, and it now also means the pool had
    # one but nothing in it was a card the library could lend -- every name
    # dropped as not-on-MTGO. Those are the same non-event to this feature and
    # a very different thing to go and look at, and an operator sent after a
    # parse failure that never happened reads the log and finds nothing wrong.
    tail = (f"{assigned} assigned, {len(done)} already had one, {len(busy)} "
            f"holding a deck, {len(empty)} with nothing to lend, "
            f"{len(not_invited)} not allowed to borrow, "
            f"{len(not_opted)} not using the library, "
            f"{len(failed)} failed, of {len(sign_ups)} drafters")
    if failed or empty:
        logger.warning("deck assignment for {}: {} -- nothing-to-lend={} failed={}",
                       session_id, tail, empty, failed)
    elif assigned:
        logger.info("deck assignment for {}: {}", session_id, tail)
    else:
        logger.debug("deck assignment for {}: {}", session_id, tail)
