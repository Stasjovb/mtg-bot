"""Game setup and the main simulation loop."""

from __future__ import annotations

import random
from typing import Callable, Literal, Optional

SnapshotCallback = Callable[["GameState"], None]
SnapshotGranularity = Literal["step", "priority"]

from mtg_bot.actions import (
    DeclareAttackers,
    DeclareBlockers,
    PassPriority,
    apply_action,
    empty_manual_mana_pools,
    resolve_top_of_stack,
)
from mtg_bot.agents import Agent, RandomAgent
from mtg_bot.cards.source import get_active_source
from mtg_bot.combat import (
    clear_combat_state,
    eligible_attackers,
    eligible_blockers,
    resolve_combat_damage,
)
from mtg_bot.conspiracies import (
    begin_game_with_conspiracies,
    reveal_hands_after_mulligans,
)
from mtg_bot.formats import STANDARD, GameFormat, apply_hand_ownership
from mtg_bot.game import GameState, Player, Zone
from mtg_bot.legal import legal_actions
from mtg_bot.round_numbers import round_of
from mtg_bot.opening_hand import (
    apply_mulligan_window_actions,
    apply_opening_hand_actions,
)
from mtg_bot.turn import (
    STEP_ORDER,
    STEPS_WITH_PRIORITY,
    Step,
    draw_card,
    run_beginning_of_combat_triggers,
    run_beginning_of_end_step_triggers,
    run_beginning_of_postcombat_main_triggers,
    run_beginning_of_precombat_main_triggers,
    run_beginning_of_upkeep_triggers,
    run_cleanup_step,
    run_delayed_end_step_triggers,
    run_impending_decrement_turn_based_action,
    run_draw_step,
    next_step,
    run_untap_step,
    state_based_actions,
)


def _next_alive(state: GameState, start_idx: int) -> int:
    idx = start_idx
    for _ in range(len(state.players)):
        if not state.players[idx].has_lost:
            return idx
        idx = (idx + 1) % len(state.players)
    return start_idx


def _build_player_from_names(
    state: GameState, player_id: int, deck_names: list[str], agent: Agent,
) -> Player:
    """Materialize a player with a library built from explicit card
    names. Caller is responsible for shuffling — this just instantiates
    one GameObject per name in the order given."""
    p = Player(id=player_id, agent=agent)
    printings = get_active_source().get_printings()
    unknown = [name for name in deck_names if name not in printings]
    if unknown:
        raise ValueError(
            f"deck for player {player_id} contains unknown cards: "
            f"{sorted(set(unknown))}"
        )
    for name in deck_names:
        obj = state.new_object(
            printings[name], owner_id=player_id, zone=Zone.LIBRARY,
        )
        p.library.append(obj)
    return p


# Free mulligans per player before further mulligans count as usual: a
# safety cap so an agent that always mulligans a free hand still ends
# setup (see docs/SEARCH_LIMITATIONS.md, "Forgetful Fish").
MAX_FREE_MULLIGANS = 10


def _apply_format_to_players(state: GameState) -> None:
    """Format-level player setup: starting life, and for a shared-zone
    format every player's shared zone becomes player 0's list object."""
    fmt = state.game_format
    if fmt.starting_life != STANDARD.starting_life:
        for p in state.players:
            p.life = p.starting_life = fmt.starting_life
    first = state.players[0]
    for p in state.players[1:]:
        if fmt.shared_library:
            p.library = first.library
        if fmt.shared_graveyard:
            p.graveyard = first.graveyard


def _game_has_layered_statics(state: GameState) -> bool:
    """Whether a card of this game (in a library, hand or command zone at
    setup, or outside the game) synthesizes layer-4 / layer-5 effects or
    the any-color mana rule from the battlefield (Mycosynth Lattice) --
    ``GameState.layered_statics_possible``."""
    for p in state.players:
        printings = [c.printing for c in (*p.library, *p.hand)]
        printings += list(p.sideboard)
        for pr in printings:
            faces = (
                pr, getattr(pr, "mdfc_back_face", None),
                getattr(pr, "transform_back_face", None),
            )
            for face in faces:
                if face is not None and (
                    face.all_permanents_gain_card_type is not None
                    or face.all_objects_colorless
                    or face.mana_spendable_as_any_color
                ):
                    return True
    return False


def setup_game(
    agents: list[Agent],
    decks: list[list[str]],
    seed: Optional[int] = None,
    enable_mulligans: bool = True,
    max_mulligans: int = 7,
    starting_player_idx: int = 0,
    sideboards: Optional[list[list[str]]] = None,
    minimum_deck_size: Optional[int] = None,
    game_format: GameFormat = STANDARD,
) -> GameState:
    """Build a fresh game state.

    ``decks`` is one decklist per agent — a list of card names. Card
    names must all exist in the active card source's printings dict.
    This is the only deck-build path: the legacy synthetic mono-color
    ``colors`` parameter was removed; production data-gen / eval feeds
    real 17lands archetypes here.

    Mulligan handling
    -----------------
    Default ``enable_mulligans=True`` runs the London-mulligan loop at
    game start. Production callers (data_gen, self_play, distributed,
    iterate, eval, capture) all use the default — the legacy
    ``--enable-mulligans`` CLI flag and its plumbing were removed in
    feature/always-on-mulligans. The parameter survives as a leaf
    knob for test fixtures that want to pin "deal 7 and go" semantics
    (see ``tests/test_mulligan.py``).

    With ``enable_mulligans=True`` (default) each player runs the
    London-mulligan loop:

    1. Deal 7 cards.
    2. Ask ``agent.choose_mulligan(state, player_id, hand, mulls_taken)``.
       If True, shuffle the hand back into the library, redraw 7,
       increment ``mulls_taken``, and ask again.
    3. On the first False, the player has decided to keep — call
       ``agent.choose_bottom(state, player_id, hand, n=mulls_taken)``
       to pick which cards go to the bottom of the library
       (modern London rule: number bottomed = number of mulligans
       taken, no free first mulligan).

    ``max_mulligans`` is a safety cap (default 7 — matches the
    CR 103.4 floor of 0 cards; mulliganing 7 times yields a hand of
    exactly 0 after bottoming and is a guaranteed loss). On the
    last allowed offer the agent is forced to keep regardless of
    its choice. Set higher for stress tests; lower for shorter
    decision space.

    Opening-hand actions
    --------------------
    ``starting_player_idx`` is the player who takes the first turn
    (``state.active_player_idx``). After the final keep -- with or
    without mulligans -- players take their opening-hand actions (CR
    103.6) in turn order from the starting player
    (``mtg_bot.opening_hand.apply_opening_hand_actions``): Gemstone
    Caverns in a non-starting player's hand may begin the game on the
    battlefield with a luck counter (the player decides through
    ``Agent.choose_yes_no`` and exiles a card via ``choose_discard``).
    Callers that alternate the starting seat must pass it here rather
    than patch ``active_player_idx`` afterwards, or those actions would
    be offered to the wrong player.

    Sideboards
    ----------
    ``sideboards`` (optional, one list of card names per agent) are the
    cards each player owns outside the game (CR 400.11), the pool that
    "a card you own from outside the game" effects fetch from (Burning
    Wish, Karn, the Great Creator). In a roto draft that is the
    drafter's unused picks. ``None`` (the default) gives every player an
    empty sideboard, so games built without one are unchanged.

    Conspiracies
    ------------
    A conspiracy card in a decklist starts the game face up in the
    command zone instead of in the library (CR 313.2,
    ``mtg_bot.conspiracies``). Its rules apply before anything else:
    "You are the starting player" (Power Play) overrides
    ``starting_player_idx``, and "Your minimum deck size is reduced by
    five" (Advantageous Proclamation) moves the player's minimum when
    ``minimum_deck_size`` (the format's minimum, e.g.
    ``conspiracies.LIMITED_MINIMUM_DECK_SIZE``) is given -- a deck below
    its adjusted minimum raises ``ValueError``. ``None`` (the default)
    checks no deck size. "At the beginning of each game, after
    mulligans, your opponent reveals their hand to you" (Meddling
    Wizard) is applied once, after the final keep and bottoming (also
    with ``enable_mulligans=False``) and before the opening-hand actions:
    the opponent's hand becomes known to the Wizard's controller
    (``conspiracies.reveal_hands_after_mulligans``).

    Formats
    -------
    ``game_format`` (``mtg_bot.formats``; default ``STANDARD``, the
    game described above) sets format-level rules. A shared-library
    format (``FORGETFUL_FISH``) takes ONE decklist in ``decks`` -- the
    shared library -- and every player's ``library`` / ``graveyard`` is
    that one list object; its cards start owned by player 0 and a card
    in a hand is owned by that hand's player
    (``formats.apply_hand_ownership``). A mulligan the format makes free
    (``GameFormat.is_free_mulligan``: Fish's fewer than 2 or more than 5
    lands, until the player's first regular mulligan) doesn't count
    toward the cards bottomed; past
    ``MAX_FREE_MULLIGANS`` free mulligans in a row, further mulligans
    count as usual so setup always ends.
    """
    expected_decks = 1 if game_format.shared_library else len(agents)
    if len(decks) != expected_decks:
        if game_format.shared_library:
            raise ValueError(
                f"format {game_format.name!r} shares one library: pass "
                f"exactly one decklist, got {len(decks)}"
            )
        raise ValueError(
            f"decks length {len(decks)} != agents length {len(agents)}"
        )
    if sideboards is not None and len(sideboards) != len(agents):
        raise ValueError(
            f"sideboards length {len(sideboards)} != agents length "
            f"{len(agents)}"
        )
    if not 0 <= starting_player_idx < len(agents):
        raise ValueError(
            f"starting_player_idx {starting_player_idx} out of range for "
            f"{len(agents)} players"
        )

    state = GameState()
    # Seed the canonical game RNG off the caller's seed so every
    # engine-level shuffle / random choice is reproducible across
    # processes. The local ``rng`` below stays scoped to setup —
    # deck-build + initial shuffle — to keep that work deterministic
    # even if future engine work draws from state.rng during setup.
    state.rng.seed(seed)
    rng = random.Random(seed)
    state.game_format = game_format
    state.log.bubbles_enabled = game_format.shared_library

    if game_format.shared_library:
        # Player 0 builds the shared library; the rest start empty and
        # are pointed at player 0's zones just below.
        decks = [decks[0]] + [[] for _ in agents[1:]]
    for i, (agent, deck) in enumerate(zip(agents, decks)):
        p = _build_player_from_names(state, i, list(deck), agent)
        state.players.append(p)
    _apply_format_to_players(state)
    if sideboards is not None:
        from mtg_bot.roto_turns import sideboard_printings

        for p, names in zip(state.players, sideboards):
            p.sideboard = sideboard_printings(p.id, list(names))
    state.layered_statics_possible = _game_has_layered_statics(state)

    starting_player_idx = begin_game_with_conspiracies(
        state, starting_player_idx, rng, minimum_deck_size,
    )

    if game_format.shared_library:
        rng.shuffle(state.players[0].library)
        for p in state.players:
            for _ in range(7):
                draw_card(state, p.id)
    else:
        for p in state.players:
            rng.shuffle(p.library)
            for _ in range(7):
                draw_card(state, p.id)

    if enable_mulligans:
        # Each player decides independently. Per-player loop:
        # mulligan-or-keep, until keep (or max_mulligans hit), then
        # bottom ``mulls_taken`` cards. The shuffle on mulligan uses
        # the same setup-scoped ``rng`` as the initial shuffle so the
        # whole setup phase is deterministic in ``seed``.
        for p, agent in zip(state.players, agents):
            mulls_taken = 0
            free_mulls = 0
            while True:
                hand = list(p.hand)
                if mulls_taken >= max_mulligans:
                    # Forced keep — return the remaining cards back
                    # before bottoming so we don't run the agent for
                    # a no-op decision when there's nothing to choose.
                    break
                # "Any time you could mulligan" (Serum Powder).
                apply_mulligan_window_actions(state, p)
                hand = list(p.hand)
                if not agent.choose_mulligan(
                    state, p.id, hand, mulls_taken,
                ):
                    break
                free = (
                    free_mulls < MAX_FREE_MULLIGANS
                    and game_format.is_free_mulligan(hand, mulls_taken)
                )
                # Mulligan: shuffle hand back, redraw 7.
                while p.hand:
                    card = p.hand.pop()
                    card.zone = Zone.LIBRARY
                    p.library.append(card)
                rng.shuffle(p.library)
                for _ in range(7):
                    draw_card(state, p.id)
                if free:
                    free_mulls += 1
                    state.log.append(f"P{p.id} takes a free mulligan")
                else:
                    mulls_taken += 1
            # Kept — bottom ``mulls_taken`` cards.
            if mulls_taken > 0:
                hand = list(p.hand)
                bottom_ids = agent.choose_bottom(
                    state, p.id, hand, mulls_taken,
                )
                # Validate: must be ``mulls_taken`` distinct ids
                # from the kept hand. Defensive — a buggy agent
                # could return wrong-shaped output and we'd rather
                # surface it loudly than silently advance with a
                # broken hand.
                if len(bottom_ids) != mulls_taken:
                    raise ValueError(
                        f"P{p.id} agent.choose_bottom returned "
                        f"{len(bottom_ids)} ids, expected "
                        f"{mulls_taken}"
                    )
                if len(set(bottom_ids)) != len(bottom_ids):
                    raise ValueError(
                        f"P{p.id} agent.choose_bottom returned "
                        f"duplicate ids: {bottom_ids}"
                    )
                hand_id_set = {c.id for c in hand}
                if not all(oid in hand_id_set for oid in bottom_ids):
                    raise ValueError(
                        f"P{p.id} agent.choose_bottom returned ids "
                        f"not in hand: {set(bottom_ids) - hand_id_set}"
                    )
                # Move the chosen cards to the bottom of the library
                # in the agent's stated order (last id ends up
                # directly atop earlier-placed bottomed cards). The
                # remaining hand stays in its original order.
                by_id = {c.id: c for c in p.hand}
                for oid in bottom_ids:
                    card = by_id[oid]
                    p.hand.remove(card)
                    card.zone = Zone.LIBRARY
                    # Bottom = end of the list (top is index 0 by
                    # convention in this engine — see ``draw_card``
                    # which pops index 0).
                    p.library.append(card)

    apply_hand_ownership(state)
    # Mulligans are over (every player kept and bottomed): Meddling
    # Wizard's reveal, then the opening-hand actions (CR 103.6).
    reveal_hands_after_mulligans(state, starting_player_idx)
    state.active_player_idx = starting_player_idx
    state.priority_player_idx = starting_player_idx
    apply_opening_hand_actions(state, starting_player_idx)
    state.step = Step.UNTAP
    state.turn_number = 1
    return state


def priority_loop(
    state: GameState,
    on_snapshot: Optional[SnapshotCallback] = None,
) -> None:
    """Run the priority loop until all alive players pass with empty stack.

    When ``on_snapshot`` is provided, it fires after each applied (non-pass)
    action and around each stack resolution (once just before the top of the
    stack is resolved, once just after), giving the UI a chance to render
    spells mid-flight instead of only seeing drained end-of-step state.
    """
    alive_count = lambda: sum(1 for p in state.players if not p.has_lost)
    pass_count = 0
    priority_idx = _next_alive(state, state.active_player_idx)

    while True:
        state_based_actions(state)
        if state.is_over():
            return

        p = state.players[priority_idx]
        if p.has_lost:
            priority_idx = _next_alive(state, (priority_idx + 1) % len(state.players))
            continue

        state.priority_player_idx = priority_idx
        legal = legal_actions(state, p.id)
        action = p.agent.choose_action(state, p.id, legal)

        if isinstance(action, PassPriority):
            pass_count += 1
            if pass_count >= alive_count():
                if state.stack:
                    # Snapshot the stack populated state before resolution —
                    # this is the "you can see the Counterspell targeting a
                    # Lightning Bolt" moment.
                    if on_snapshot is not None:
                        on_snapshot(state)
                    resolve_top_of_stack(state)
                    state_based_actions(state)
                    if on_snapshot is not None:
                        on_snapshot(state)
                    if state.is_over():
                        return
                    pass_count = 0
                    priority_idx = _next_alive(state, state.active_player_idx)
                else:
                    return
            else:
                priority_idx = _next_alive(
                    state, (priority_idx + 1) % len(state.players)
                )
        else:
            apply_action(state, p.id, action)
            state_based_actions(state)
            if on_snapshot is not None:
                on_snapshot(state)
            if state.is_over():
                return
            pass_count = 0
            priority_idx = _next_alive(state, state.active_player_idx)


def run_step(
    state: GameState,
    step: Step,
    priority_on_snapshot: Optional[SnapshotCallback] = None,
) -> None:
    """Run one step of a turn. ``priority_on_snapshot`` (if provided) is
    forwarded to the priority loop for fine-grained mid-stack snapshots."""
    state.step = step
    empty_manual_mana_pools(state)

    if step == Step.UNTAP:
        run_untap_step(state)
        return

    if step == Step.UPKEEP:
        run_beginning_of_upkeep_triggers(state)
        state_based_actions(state)
        if state.is_over():
            return

    if step == Step.DRAW:
        # Starting player skips their very first draw step. On turn 1
        # the active player IS the starting player (turn_number only
        # ticks past 1 after the first turn ends), so checking
        # turn_number alone is correct regardless of which seat is
        # starting — the previous ``active_player_idx == 0`` condition
        # encoded a hidden "seat 0 is always starting" assumption that
        # broke once data-gen started alternating starting seats per
        # game_idx.
        if state.turn_number != 1:
            run_draw_step(state)

    elif step == Step.DECLARE_ATTACKERS:
        ap = state.active_player()
        eligible = eligible_attackers(state, ap.id)
        chosen = ap.agent.declare_attackers(state, ap.id, eligible)
        apply_action(
            state, ap.id, DeclareAttackers(attacker_ids=frozenset(chosen))
        )

    elif step == Step.DECLARE_BLOCKERS:
        attackers = [o for o in state.battlefield if o.attacking]
        if attackers:
            defender_idx = _next_alive(
                state, (state.active_player_idx + 1) % len(state.players)
            )
            defender = state.players[defender_idx]
            eligible = eligible_blockers(state, defender.id)
            assignments = defender.agent.declare_blockers(
                state, defender.id, eligible, attackers
            )
            apply_action(
                state,
                defender.id,
                DeclareBlockers(assignments=tuple(assignments.items())),
            )

    elif step == Step.COMBAT_DAMAGE:
        if any(o.attacking for o in state.battlefield):
            defender_idx = _next_alive(
                state, (state.active_player_idx + 1) % len(state.players)
            )
            resolve_combat_damage(state, state.players[defender_idx].id)
            state_based_actions(state)
            if state.is_over():
                return

    elif step == Step.BEGINNING_OF_COMBAT:
        run_beginning_of_combat_triggers(state)
        state_based_actions(state)
        if state.is_over():
            return

    elif step == Step.PRECOMBAT_MAIN:
        # "At the beginning of your first main phase" (Coalition Relic)
        # and delayed "your next main phase" triggers (Mana Drain);
        # mirrored in the search adapter's ``_enter_step``.
        # SBAs only when the hook did something (the pre-hook engine ran
        # none here; the Rust engine's cadence is pinned against that).
        if run_beginning_of_precombat_main_triggers(state):
            state_based_actions(state)
            if state.is_over():
                return

    elif step == Step.POSTCOMBAT_MAIN:
        # Fire "At the beginning of your second main phase" triggers
        # (DSK Survival ability-word family). Mirrors the
        # BEGINNING_OF_COMBAT / UPKEEP wiring exactly — dispatch BEFORE
        # priority opens so the trigger lands on the stack while the
        # active player can respond. Triggers fire only on the active
        # player's post-combat main; the predicate path's
        # ``Controlled(YOU)`` against the active-player subject handles
        # the gate.
        run_beginning_of_postcombat_main_triggers(state)
        state_based_actions(state)
        if state.is_over():
            return

    elif step == Step.CLEANUP:
        run_cleanup_step(state)
        return

    # Turn-based actions at the beginning of the end step. Order:
    #   1. Decrement Impending time counters on each
    #      impending-active permanent the active player controls.
    #      Runs BEFORE end-step triggers so an Overlord whose final
    #      counter is removed this end step is already a creature
    #      for any same-step trigger that keys off creature state.
    #   2. Fire "beginning of end step" triggered abilities (Void, etc.) —
    #      they see the turn's state before any deferred warp-exile etc.
    #   3. Fire delayed end-step triggers (warp self-exile, Mystifying
    #      Maze return-to-battlefield, etc.).
    if step == Step.END:
        run_impending_decrement_turn_based_action(state)
        state_based_actions(state)
        if state.is_over():
            return
        run_beginning_of_end_step_triggers(state)
        state_based_actions(state)
        if state.is_over():
            return
        run_delayed_end_step_triggers(state)
        state_based_actions(state)
        if state.is_over():
            return

    if step in STEPS_WITH_PRIORITY:
        priority_loop(state, on_snapshot=priority_on_snapshot)
        if state.is_over():
            return

    if step == Step.END_OF_COMBAT:
        clear_combat_state(state)


def _advance_to_next_active_player(state: GameState) -> None:
    """Pick the next turn's active player.

    If ``state.extra_turn_queue`` has a still-alive player, they go
    next. Otherwise fall back to the natural next-alive rotation.
    Exposed as a top-level helper so the extra-turn branches are
    directly unit-testable.

    Turn-skip replacements (Time Vault: "If you would begin your turn
    while this artifact is tapped, you may skip that turn instead")
    are applied here: a skipped turn never begins, so the pick repeats
    for the following turn.
    """
    _pick_next_active_player(state)
    while _maybe_skip_turn(state):
        _pick_next_active_player(state)


def _maybe_skip_turn(state: GameState) -> bool:
    """Offer the incoming active player each tapped
    ``may_skip_turn_to_untap`` permanent they control; on the first
    acceptance, untap it and report the turn skipped."""
    ap = state.active_player()
    if ap.agent is None:
        return False
    for obj in state.battlefield:
        if (
            obj.controller_id != ap.id
            or not obj.tapped
            or not obj.printing.may_skip_turn_to_untap
        ):
            continue
        if ap.agent.choose_yes_no(
            state, ap.id,
            f"Skip your turn to untap {obj.printing.name}?",
        ):
            obj.tapped = False
            state.log.append(
                f"P{ap.id} skips their turn; {obj.printing.name} untaps"
            )
            return True
    return False


def _pick_next_active_player(state: GameState) -> None:
    queued_next_player = None
    while state.extra_turn_queue:
        candidate_id = state.extra_turn_queue.pop(0)
        candidate = next(
            (p for p in state.players if p.id == candidate_id), None,
        )
        if candidate is not None and not candidate.has_lost:
            queued_next_player = candidate_id
            break
    if queued_next_player is not None:
        state.active_player_idx = next(
            i for i, p in enumerate(state.players)
            if p.id == queued_next_player
        )
        state.log.append(f"P{queued_next_player} takes an extra turn")
    else:
        state.active_player_idx = _next_alive(
            state, (state.active_player_idx + 1) % len(state.players)
        )


def run_turn(
    state: GameState,
    on_snapshot: Optional[SnapshotCallback] = None,
    priority_on_snapshot: Optional[SnapshotCallback] = None,
) -> None:
    """Run one turn. ``on_snapshot`` (if set) fires after each step.
    ``priority_on_snapshot`` (if set) fires additionally at priority
    boundaries inside each step's priority loop."""
    state.log.append(
        f"--- Turn {round_of(state.turn_number)}: P{state.active_player_idx} ---"
    )
    step: "Step | None" = STEP_ORDER[0]
    while step is not None:
        run_step(state, step, priority_on_snapshot=priority_on_snapshot)
        if on_snapshot is not None:
            on_snapshot(state)
        if state.is_over():
            return
        # ``turn.next_step`` follows STEP_ORDER, plus additional combat
        # phases (Fear of Missing Out); mirrored by the search adapter.
        step = next_step(state, step)


_COLOR_TO_BASIC: dict[str, str] = {
    "W": "Plains", "U": "Island", "B": "Swamp", "R": "Mountain", "G": "Forest",
}


def _default_deck_for_color(color: str, *, seed: Optional[int]) -> list[str]:
    """Build a 60-card deck (24 of the matching basic + 36 nonland
    cards in that color or colorless) from the active card source.

    The single-color playground path's deck builder. Lives in
    ``simulate`` rather than on the card source because the engine
    no longer depends on the source for synthetic-deck generation —
    production training feeds real 17lands decks via
    ``setup_game(decks=...)`` and this helper is only used by the
    one-line "just play a game" entry points (``__main__``, the UI's
    /api/play playground, ``simulate_game`` with ``colors=``).
    """
    if color not in _COLOR_TO_BASIC:
        raise ValueError(f"unknown color: {color}")
    rng = random.Random(seed)
    land_name = _COLOR_TO_BASIC[color]
    printings = get_active_source().get_printings()
    candidates = [
        name for name, p in printings.items()
        if "Land" not in p.card_types
        and (color in p.mana_cost.colors or not p.mana_cost.colors)
    ]
    if not candidates:
        raise ValueError(f"no creatures in color {color}")
    deck = [candidates[i % len(candidates)] for i in range(36)]
    deck.extend([land_name] * 24)
    rng.shuffle(deck)
    return deck


def simulate_game(
    agents: Optional[list[Agent]] = None,
    colors: Optional[list[str]] = None,
    seed: Optional[int] = None,
    max_turns: int = 150,
    verbose: bool = False,
    on_snapshot: Optional[SnapshotCallback] = None,
    snapshot_granularity: SnapshotGranularity = "step",
    decks: Optional[list[list[str]]] = None,
    game_format: GameFormat = STANDARD,
    starting_player_idx: int = 0,
) -> GameState:
    """Run a full game.

    Provide each player's library via either ``decks`` (production
    path — explicit decklists) or ``colors`` (playground path —
    each color is materialized into a default deck on the fly via
    ``_default_deck_for_color``). A shared-library ``game_format``
    (Forgetful Fish) takes one decklist, the shared library, for a
    two-player game unless ``agents`` names the seats.

    When neither is provided, falls back to the legacy ``["G", "R"]``
    default so single-line "just play a game" callers (``__main__``,
    quick tests) keep their previous behavior unchanged.

    When ``on_snapshot`` is provided it is called with the current ``GameState``
    once after setup, after each step inside every turn, and once at game end.

    ``snapshot_granularity`` controls whether extra snapshots also fire during
    each step's priority loop:

    - ``"step"`` (default): only end-of-step snapshots. ~150-200 per game.
    - ``"priority"``: additionally after every action applied and around every
      stack resolution. Much finer (~1000-2000 per game). The stack is
      typically populated in these snapshots, so the UI can render spells
      mid-resolution instead of only the drained end-of-step state.

    The callback receives a live reference — callers that want a persistable
    snapshot should serialize inside the callback.
    """
    if snapshot_granularity not in ("step", "priority"):
        raise ValueError(
            f"snapshot_granularity must be 'step' or 'priority', "
            f"got {snapshot_granularity!r}"
        )
    priority_on_snapshot = (
        on_snapshot if snapshot_granularity == "priority" else None
    )
    if decks is None and colors is None:
        colors = ["G", "R"]
    if decks is not None and game_format.shared_library:
        n_seats = len(agents) if agents is not None else 2
    elif decks is not None:
        n_seats = len(decks)
    else:
        assert colors is not None
        n_seats = len(colors)
    if agents is None:
        rng = random.Random(seed)
        agents = [
            RandomAgent(rng=random.Random(rng.randint(0, 10**9)))
            for _ in range(n_seats)
        ]
    if len(agents) != n_seats:
        if decks is not None:
            raise ValueError("agents and decks must have same length")
        raise ValueError("agents and colors must have same length")

    if decks is None:
        # Playground path: build a single-color deck per seat. The
        # per-seat sub-seeds keep two seats with the same color from
        # producing identical libraries.
        rng = random.Random(seed)
        decks = [
            _default_deck_for_color(c, seed=rng.randint(0, 10**9))
            for c in colors  # type: ignore[arg-type]
        ]
    state = setup_game(
        agents, decks=decks, seed=seed, game_format=game_format,
        starting_player_idx=starting_player_idx,
    )
    if on_snapshot is not None:
        on_snapshot(state)
    while not state.is_over() and state.turn_number <= max_turns:
        if verbose:
            print(
                f"--- Turn {round_of(state.turn_number)}, Player {state.active_player_idx} "
                f"(life: {[p.life for p in state.players]}, "
                f"bf: {len(state.battlefield)}) ---"
            )
        run_turn(
            state,
            on_snapshot=on_snapshot,
            priority_on_snapshot=priority_on_snapshot,
        )
        if state.is_over():
            break
        state.turn_number += 1
        _advance_to_next_active_player(state)

    if not state.is_over():
        state.is_draw = True
        state.log.append(f"draw: reached max {max_turns} turns")
    if on_snapshot is not None:
        on_snapshot(state)
    return state
