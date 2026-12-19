"""Human-vs-bot interactive game sessions.

Each session runs the game loop on a background thread.  The
``InteractiveAgent`` blocks on every decision the human player must make,
serialising the available options to a dict that the Flask polling endpoint
returns to the browser.  When the browser POSTs a response the agent is
unblocked, applies the human choice, and the game thread continues until
the next decision point (which may be the bot's turn, resolved instantly by
the bot, a ``FishBotAgent`` (RandomAgent with the Fish card rules), or another
human decision).

Public surface used by ui.py:
  - ``create_session(...)`` — factory that starts the game thread
  - ``InteractiveSession`` — holds current snapshot, pending decision, result
  - ``_SESSIONS`` — module-level registry (dict keyed by session_id)
"""

from __future__ import annotations

import random
import re
import secrets
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4

from mtg_bot.actions import (
    Action,
    ActivateAbility,
    ActivateStation,
    CastSpell,
    PassPriority,
    PlayLand,
    TapLandForMana,
)
from mtg_bot.agents import Agent
from mtg_bot.fish_bot import FishBotAgent
from mtg_bot.formats import STANDARD, GameFormat
from mtg_bot.game import (
    GameState,
    effective_activated_abilities,
    effective_card_types,
    effective_subtypes,
)
from mtg_bot.game_records import GameRecorder
from mtg_bot.round_numbers import round_of
from mtg_bot.win_meter import win_meter

DECISION_TIMEOUT = 600  # 10 minutes of inactivity kills the game thread
_SESSION_LIMIT = 20     # evict oldest sessions when exceeded


def bot_rng(seed: int) -> random.Random:
    """The bot's random choices for a game with this seed. A recorded game
    replays the same way because the live game and the replay both use it."""
    return random.Random(seed * 7 + 3)


class SessionTimeoutError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Option-serialisation helpers
# ---------------------------------------------------------------------------

def _find_obj(state: GameState, obj_id: int):
    for p in state.players:
        for zone_list in (p.hand, p.library, p.graveyard, p.exile):
            for obj in zone_list:
                if obj.id == obj_id:
                    return obj
    for obj in state.battlefield:
        if obj.id == obj_id:
            return obj
    for item in state.stack:
        if item.source.id == obj_id:
            return item.source
    return None


def _card_opt(state: GameState, obj_id: int, n2id: dict) -> dict:
    obj = _find_obj(state, obj_id)
    if obj is None:
        return {"id": obj_id, "name": f"Card #{obj_id}", "scryfall_id": None}
    name = obj.printing.name
    return {"id": obj_id, "name": name, "scryfall_id": n2id.get(name)}


# A land-type change choice ("Island -> Swamp", Vision Charm's second mode):
# every option names a land type and the basic land type it becomes.
_LAND_TYPE_CHANGE = re.compile(
    r"^([A-Z][A-Za-z' -]*?) -> (Plains|Island|Swamp|Mountain|Forest)$"
)


def land_type_change_options(
    state: GameState, player_id: int, descriptions: list[str],
) -> Optional[list[dict]]:
    """The options of a land-type change choice, one per description, with
    how many lands on the battlefield have the first type (``lands``) and
    how many of those are ``player_id``'s (``your_lands``). ``None`` when a
    description is not of that shape."""
    pairs = []
    for idx, text in enumerate(descriptions):
        m = _LAND_TYPE_CHANGE.match(text) if isinstance(text, str) else None
        if m is None:
            return None
        pairs.append({"idx": idx, "from": m.group(1), "to": m.group(2)})
    if not pairs:
        return None
    total: dict[str, int] = {}
    yours: dict[str, int] = {}
    for obj in state.battlefield:
        if "Land" not in effective_card_types(state, obj):
            continue
        for sub in set(effective_subtypes(state, obj)):
            total[sub] = total.get(sub, 0) + 1
            if obj.controller_id == player_id:
                yours[sub] = yours.get(sub, 0) + 1
    for pair in pairs:
        pair["lands"] = total.get(pair["from"], 0)
        pair["your_lands"] = yours.get(pair["from"], 0)
    return pairs


def _bf_opt(state: GameState, obj_id: int, n2id: dict) -> dict:
    for obj in state.battlefield:
        if obj.id == obj_id:
            name = obj.printing.name
            return {"id": obj_id, "name": name, "scryfall_id": n2id.get(name)}
    return {"id": obj_id, "name": f"Permanent #{obj_id}", "scryfall_id": None}


def _serialize_action(state: GameState, action: Action, n2id: dict) -> dict:
    if isinstance(action, PassPriority):
        return {"type": "pass", "label": "Pass priority"}

    if isinstance(action, TapLandForMana):
        obj = _find_obj(state, action.land_id)
        name = obj.printing.name if obj else f"Land #{action.land_id}"
        mana = "".join("{" + c + "}" for c in action.mana)
        return {
            "type": "tap_mana",
            "label": f"Tap {name} for {mana}",
            "land_id": action.land_id,
            "mana": action.mana,
            "name": name,
        }

    if isinstance(action, PlayLand):
        obj = _find_obj(state, action.card_id)
        name = obj.printing.name if obj else f"Card #{action.card_id}"
        return {
            "type": "play_land",
            "label": f"Play {name}",
            "card_id": action.card_id,
            "name": name,
            "scryfall_id": n2id.get(name),
        }

    if isinstance(action, CastSpell):
        obj = _find_obj(state, action.card_id)
        name = obj.printing.name if obj else f"Card #{action.card_id}"
        suffix = ""
        if action.use_warp:
            suffix = " [Warp]"
        elif action.cast_for_free:
            suffix = " [Free]"
        elif action.kicked:
            suffix = " [Kicked]"
        elif obj is not None and obj.printing.mana_cost_str:
            suffix = f" [{obj.printing.mana_cost_str}]"
        return {
            "type": "cast_spell",
            "label": f"Cast {name}{suffix}",
            "card_id": action.card_id,
            "name": name,
            "scryfall_id": n2id.get(name),
            "use_warp": action.use_warp,
            "kicked": action.kicked,
            "cast_for_free": action.cast_for_free,
        }

    if isinstance(action, ActivateAbility):
        obj = _find_obj(state, action.source_id)
        mana_ability = False
        if obj is not None:
            abilities = effective_activated_abilities(state, obj)
            if 0 <= action.ability_index < len(abilities):
                ability_desc = abilities[action.ability_index].describe()
                mana_ability = bool(abilities[action.ability_index].is_mana_ability)
            else:
                ability_desc = f"Ability {action.ability_index}"
            name = obj.printing.name
        else:
            name = f"Permanent #{action.source_id}"
            ability_desc = f"Ability {action.ability_index}"
        return {
            "type": "activate",
            "label": f"{name}: {ability_desc}",
            "source_id": action.source_id,
            "ability_index": action.ability_index,
            # A mana ability (Svyelunite Temple's sacrifice) is, like a land
            # tap, always there for a hand-tapper: not a reason to stop.
            "mana_ability": mana_ability,
            "name": name,
            "scryfall_id": n2id.get(name) if obj else None,
        }

    if isinstance(action, ActivateStation):
        sc = _find_obj(state, action.spacecraft_id)
        crew = _find_obj(state, action.crew_id)
        sc_name = sc.printing.name if sc else f"Spacecraft #{action.spacecraft_id}"
        crew_name = crew.printing.name if crew else f"Creature #{action.crew_id}"
        return {
            "type": "station",
            "label": f"Station {sc_name} (crew {crew_name})",
            "spacecraft_id": action.spacecraft_id,
            "crew_id": action.crew_id,
        }

    return {"type": "unknown", "label": repr(action)}


# ---------------------------------------------------------------------------
# InteractiveAgent
# ---------------------------------------------------------------------------

class InteractiveAgent(Agent):
    """Blocks on every decision method and waits for a browser response."""

    name = "human"
    # The person taps lands for mana themselves (``TapLandForMana``) and
    # their unspent mana empties between steps, as on MTGO.
    manual_mana = True

    def __init__(self, n2id: dict[str, str], state_callback=None):
        """``state_callback`` (optional) is invoked with the live ``GameState``
        immediately before the agent blocks on each decision. Used by the
        Flask layer to refresh the session's snapshot so the browser always
        sees the *current* step / priority player when picking an action,
        not whatever step happened to fire the most recent ``on_snapshot``."""
        self._n2id = n2id
        self._state_callback = state_callback
        self._lock = threading.Lock()
        self._pending: Optional[dict] = None
        self._response_event = threading.Event()
        self._raw_response: Any = None
        # Numbers each decision (``pending["seq"]``) so a late answer to
        # an earlier one can be told apart (``submit_response``).
        self._seq = 0
        # (card id, name, turn, step) of the spell this player chose to cast
        # last, so a mode prompt while it is being cast can name it (the
        # card has left its zone by then).
        self._casting: Optional[tuple] = None
        self.timed_out = False
        # Called with (pending, response) for each answer that is accepted,
        # before the game goes on (the game recorder uses it).
        self.on_answer = None
        # Called (with no arguments) after an accepted answer: the session
        # starts a new list of the steps passed (``InteractiveSession.get_state``).
        self.on_answered = None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _ask(self, state: GameState, pending: dict) -> Any:
        if self._state_callback is not None:
            self._state_callback(state)
        with self._lock:
            self._seq += 1
            self._pending = {**pending, "seq": self._seq}
            self._response_event.clear()
        if not self._response_event.wait(timeout=DECISION_TIMEOUT):
            self.timed_out = True
            raise SessionTimeoutError("Human player timed out")
        with self._lock:
            resp = self._raw_response
            self._pending = None
            self._raw_response = None
        return resp

    def get_pending(self) -> Optional[dict]:
        with self._lock:
            return dict(self._pending) if self._pending is not None else None

    def submit_response(
        self, response: Any, seq: Optional[int] = None, *, keep_trail: bool = False,
    ) -> bool:
        """Answer the pending decision. With ``seq`` (the ``seq`` of the
        decision the browser showed), an answer to an earlier decision is
        dropped and ``False`` returned: a double click, or a click on a
        board the browser had not refreshed yet, would otherwise answer
        the NEXT question with the old one's option index (a land whose
        enter trigger leaves only "Pass priority" then ended the game
        with "choose_action idx 1 out of range 0..0")."""
        with self._lock:
            if seq is not None and (
                self._pending is None or self._pending.get("seq") != seq
            ):
                return False
            self._raw_response = response
            answered = self._pending
        if self.on_answer is not None and answered is not None:
            self.on_answer(answered, response)
        # An automatic pass (the page yields when there is nothing to do)
        # keeps the steps passed, so the page can show the phases between
        # the human's own decisions.
        if self.on_answered is not None and not keep_trail:
            self.on_answered()
        self._response_event.set()
        return True

    # ------------------------------------------------------------------
    # Agent interface — all 16 decision methods
    # ------------------------------------------------------------------

    def choose_action(self, state, player_id, legal):
        options = [
            {"idx": i, **_serialize_action(state, a, self._n2id)}
            for i, a in enumerate(legal)
        ]
        self._casting = None
        resp = self._ask(state, {"type": "choose_action", "options": options})
        idx = int(resp["idx"])
        if not 0 <= idx < len(legal):
            raise ValueError(f"choose_action idx {idx} out of range 0..{len(legal)-1}")
        action = legal[idx]
        if isinstance(action, CastSpell):
            obj = _find_obj(state, action.card_id)
            if obj is not None:
                self._casting = (
                    action.card_id, obj.printing.name, state.turn_number, state.step,
                )
        return action

    def declare_attackers(self, state, player_id, eligible):
        options = [
            {"id": o.id, "name": o.printing.name,
             "scryfall_id": self._n2id.get(o.printing.name)}
            for o in eligible
        ]
        resp = self._ask(state, {"type": "declare_attackers", "eligible": options})
        return [int(x) for x in resp.get("ids", [])]

    def declare_blockers(self, state, player_id, eligible, attackers):
        resp = self._ask(state, {
            "type": "declare_blockers",
            "eligible": [
                {"id": o.id, "name": o.printing.name,
                 "scryfall_id": self._n2id.get(o.printing.name)}
                for o in eligible
            ],
            "attackers": [
                {"id": o.id, "name": o.printing.name,
                 "scryfall_id": self._n2id.get(o.printing.name)}
                for o in attackers
            ],
        })
        raw = resp.get("assignments", {})
        return {int(k): int(v) for k, v in raw.items()}

    def choose_target(self, state, player_id, legal_targets):
        if not legal_targets:
            return None
        options = []
        for kind, tid in legal_targets:
            if kind == "player":
                label = f"Player {tid}"
            elif kind == "stack":
                item = state.stack[tid] if 0 <= tid < len(state.stack) else None
                label = item.source.printing.name if item else f"Stack item {tid}"
            else:
                obj = _find_obj(state, tid)
                label = obj.printing.name if obj else f"Permanent #{tid}"
            options.append({"kind": kind, "id": tid, "label": label})
        resp = self._ask(state, {
            "type": "choose_target",
            "options": options,
            "can_decline": False,
        })
        if resp.get("decline"):
            return None
        idx = int(resp["idx"])
        if not 0 <= idx < len(legal_targets):
            raise ValueError(f"choose_target idx {idx} out of range")
        return legal_targets[idx]

    def choose_discard(self, state, player_id, hand_card_ids):
        cards = [_card_opt(state, cid, self._n2id) for cid in hand_card_ids]
        resp = self._ask(state, {"type": "choose_discard", "cards": cards})
        return int(resp["id"])

    def choose_surveil(self, state, player_id, top_card_id):
        card = _card_opt(state, top_card_id, self._n2id)
        resp = self._ask(state, {"type": "choose_surveil", "card": card})
        return bool(resp.get("mill", False))

    def choose_scry(self, state, player_id, top_card_id):
        """Scry 1 (CR 701.18): True = put the card on the bottom of the library."""
        card = _card_opt(state, top_card_id, self._n2id)
        resp = self._ask(state, {"type": "choose_scry", "card": card})
        return bool(resp.get("bottom", False))

    def choose_sacrifice(self, state, player_id, legal_object_ids):
        objects = [_bf_opt(state, oid, self._n2id) for oid in legal_object_ids]
        resp = self._ask(state, {"type": "choose_sacrifice", "objects": objects})
        return int(resp["id"])

    def choose_permanent_to_return(self, state, player_id, legal_object_ids,
                                   label="permanent"):
        """"Return a <label> you control to its owner's hand" (the bounce
        lands, e.g. Izzet Boilerworks: any land you control, itself
        included): the same pick as ``choose_sacrifice``, worded as a
        return."""
        objects = [_bf_opt(state, oid, self._n2id) for oid in legal_object_ids]
        resp = self._ask(state, {
            "type": "choose_sacrifice",
            "prompt": f"Choose a {label} you control to return to your hand",
            "objects": objects,
        })
        return int(resp["id"])

    def _mode_source(self, state) -> Optional[dict]:
        """The card a mode prompt is for: the resolving ability's source or
        the resolving spell, else the spell this player is casting. ``None`` when
        neither is known."""
        src = getattr(state, "resolving_source", None)
        if src is None:
            src = getattr(state, "resolving_spell", None)
        if src is not None:
            name = getattr(getattr(src, "printing", None), "name", None)
            if not isinstance(name, str):
                return None
            return {"id": src.id, "name": name,
                    "scryfall_id": self._n2id.get(name), "when": "resolve"}
        if self._casting is None:
            return None
        card_id, name, turn, step = self._casting
        if (turn, step) != (state.turn_number, state.step):
            return None
        return {"id": card_id, "name": name,
                "scryfall_id": self._n2id.get(name), "when": "cast"}

    def choose_mode(self, state, player_id, mode_descriptions):
        modes = [{"idx": i, "description": d} for i, d in enumerate(mode_descriptions)]
        pending = {"type": "choose_mode", "modes": modes,
                   "source": self._mode_source(state)}
        changes = land_type_change_options(state, player_id, list(mode_descriptions))
        if changes is not None:
            pending["land_type_change"] = changes
        resp = self._ask(state, pending)
        idx = int(resp["idx"])
        if not 0 <= idx < len(mode_descriptions):
            raise ValueError(f"choose_mode idx {idx} out of range")
        return idx

    def choose_modes(self, state, player_id, mode_descriptions):
        modes = [{"idx": i, "description": d} for i, d in enumerate(mode_descriptions)]
        resp = self._ask(state, {"type": "choose_modes", "modes": modes,
                                 "source": self._mode_source(state)})
        indices = [int(i) for i in resp.get("indices", [0])]
        if not indices:
            indices = [0]
        return indices

    def choose_pay_shock_life(self, state, player_id, life_cost):
        resp = self._ask(state, {
            "type": "choose_yes_no",
            "prompt": f"Pay {life_cost} life to enter untapped?",
            "life_cost": life_cost,
        })
        return bool(resp.get("yes", False))

    def choose_card_from_opponent_hand(self, state, player_id, opponent_hand_ids):
        cards = [_card_opt(state, cid, self._n2id) for cid in opponent_hand_ids]
        resp = self._ask(state, {
            "type": "choose_card",
            "prompt": "Choose a card from opponent's hand",
            "cards": cards,
            "can_decline": False,
        })
        return int(resp["id"])

    def choose_card_from_library(self, state, player_id, option_ids):
        if not option_ids:
            return None
        cards = [_card_opt(state, cid, self._n2id) for cid in option_ids]
        resp = self._ask(state, {
            "type": "choose_card",
            "prompt": "Search your library — choose a card",
            "cards": cards,
            "can_decline": True,
        })
        if resp.get("decline"):
            return None
        return int(resp["id"])

    def choose_card_from_hand(self, state, player_id, option_ids):
        if not option_ids:
            return None
        cards = [_card_opt(state, cid, self._n2id) for cid in option_ids]
        source = state.resolving_spell or state.resolving_source
        prompt = "Choose a card from your hand"
        if source is not None:
            prompt = f"{source.printing.name}: {prompt[0].lower()}{prompt[1:]}"
        resp = self._ask(state, {
            "type": "choose_card",
            "prompt": prompt,
            "cards": cards,
            "can_decline": True,
        })
        if resp.get("decline"):
            return None
        return int(resp["id"])

    def choose_mulligan(self, state, player_id, hand, mulls_taken):
        lands = sum(1 for c in hand if c.printing.is_land)
        free = state.game_format.is_free_mulligan(hand, mulls_taken)
        # A London mulligan puts one card on the bottom per mulligan taken,
        # this one included; a free mulligan puts none (the hand stays at 7).
        bottom = 0 if free else mulls_taken + 1
        cost = "free" if free else f"you would put {bottom} card(s) on the bottom"
        names = ", ".join(c.printing.name for c in hand)
        resp = self._ask(state, {
            "type": "choose_yes_no",
            "prompt": (
                f"Mulligan this hand ({lands} lands; {cost})? {names}"
            ),
            # What the answers mean, for the buttons: Keep, Free mulligan, or
            # Go to N (N = 7 minus the cards put on the bottom).
            "mulligan": {"free": free, "bottom": bottom, "to_hand": 7 - bottom},
        })
        return bool(resp.get("yes", False))

    def choose_bottom(self, state, player_id, hand, n):
        cards = [_card_opt(state, c.id, self._n2id) for c in hand]
        resp = self._ask(state, {
            "type": "choose_multi_ids",
            "prompt": f"Choose {n} card(s) to put on the bottom of the library",
            "objects": cards,
            "can_decline": False,
        })
        hand_ids = [c.id for c in hand]
        picked = [
            i for i in dict.fromkeys(int(x) for x in resp.get("ids", []))
            if i in hand_ids
        ][:n]
        # Too few picks: fill from the end of the hand so setup can go on.
        for cid in reversed(hand_ids):
            if len(picked) >= n:
                break
            if cid not in picked:
                picked.append(cid)
        return picked

    def choose_x(self, state, player_id, card_name, upper_bound):
        resp = self._ask(state, {
            "type": "choose_x",
            "card_name": card_name,
            "upper_bound": upper_bound,
        })
        val = int(resp.get("value", upper_bound))
        return max(0, min(val, upper_bound))

    def choose_devour_lands(self, state, player_id, land_ids):
        objects = [_bf_opt(state, oid, self._n2id) for oid in land_ids]
        resp = self._ask(state, {
            "type": "choose_multi_ids",
            "prompt": "Choose lands to sacrifice (Devour)",
            "objects": objects,
            "can_decline": True,
        })
        return [int(x) for x in resp.get("ids", [])]

    def choose_mana_color(self, state, player_id, options):
        resp = self._ask(state, {"type": "choose_mana_color", "options": list(options)})
        color = resp.get("color", options[0])
        if color not in options:
            return options[0]
        return color

    def choose_yes_no(self, state, player_id, prompt):
        resp = self._ask(state, {"type": "choose_yes_no", "prompt": prompt})
        return bool(resp.get("yes", True))

    def choose_convoke_creatures(self, state, player_id, candidates,
                                  remaining_generic, remaining_colored):
        objects = [_bf_opt(state, oid, self._n2id) for oid in candidates]
        resp = self._ask(state, {
            "type": "choose_multi_ids",
            "prompt": "Choose creatures to tap for Convoke",
            "objects": objects,
            "can_decline": True,
        })
        return [int(x) for x in resp.get("ids", [])]

    def choose_sac_for_mana(self, state, player_id, candidates,
                             remaining_generic, remaining_colored):
        objects = [_bf_opt(state, oid, self._n2id) for oid, _produces in candidates]
        resp = self._ask(state, {
            "type": "choose_multi_ids",
            "prompt": "Choose permanents to sacrifice for mana",
            "objects": objects,
            "can_decline": True,
        })
        return [int(x) for x in resp.get("ids", [])]

    def choose_legend_keep(self, state, player_id, legend_object_ids):
        objects = [_bf_opt(state, oid, self._n2id) for oid in legend_object_ids]
        resp = self._ask(state, {
            "type": "choose_one_id",
            "prompt": "Legend rule — choose which to keep",
            "objects": objects,
        })
        oid = int(resp["id"])
        if oid not in legend_object_ids:
            return legend_object_ids[0]
        return oid


# ---------------------------------------------------------------------------
# Session
# ---------------------------------------------------------------------------

def _recording(recorder: GameRecorder, seat: int):
    """An ``on_answer`` hook that keeps the answers of one seat."""
    def keep(pending: dict, response: Any) -> None:
        recorder.answer(seat, pending, response)
    return keep


def _viewer_snapshot(snap: dict, seat: int) -> dict:
    """``snap`` as seat ``seat`` may see it: the other player's hand is hidden
    (its size stays, so the page can draw face-down cards)."""
    players = [
        p if p.get("id") == seat else {**p, "hand": []}
        for p in snap.get("players", [])
    ]
    return {**snap, "players": players}


@dataclass
class InteractiveSession:
    session_id: str
    human_player_id: int
    human_agent: InteractiveAgent
    game_thread: threading.Thread
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _snapshot: Optional[dict] = field(default=None, repr=False)
    _is_over: bool = False
    _result: Optional[dict] = None
    # Log length the speech bubbles were last counted against, and the
    # bubbles of the latest step (``bubbles_since_last``).
    _bubble_mark: int = 0
    _bubbles_since: list = field(default_factory=list, repr=False)
    # A game against another person: the agent of each seat, and the secret
    # token its browser sends (token -> seat). Both are empty against the bot.
    seat_agents: dict = field(default_factory=dict, repr=False)
    seat_tokens: dict = field(default_factory=dict, repr=False)
    # The game recorder when the players chose to record this game (else None).
    recorder: Optional[GameRecorder] = field(default=None, repr=False)
    # The steps the game went through since the last answer, in order: the
    # page shows the phases passed between two decisions (``get_state``).
    _trail: list = field(default_factory=list, repr=False)
    _trail_last: Optional[tuple] = field(default=None, repr=False)

    # The most steps kept in the trail (a long run without a decision).
    TRAIL_LIMIT = 200

    # Every snapshot of the game, each with its win meter, for the game
    # review once the game is over (``review_snapshots``). The live
    # snapshot (``_snapshot``) never carries the meter.
    _history: list = field(default_factory=list, repr=False)

    def update_snapshot(self, snap: dict) -> None:
        with self._lock:
            log_len = len(snap.get("log") or [])
            if log_len != self._bubble_mark:
                self._bubbles_since = [
                    b for b in snap.get("bubbles") or []
                    if b["log_index"] >= self._bubble_mark
                ]
                self._bubble_mark = log_len
            snap["bubbles_since_last"] = list(self._bubbles_since)
            self._snapshot = snap
            step = snap.get("step")
            key = (snap.get("turn_number"), step)
            if step is not None and key != self._trail_last:
                self._trail.append({
                    "turn_number": snap.get("turn_number"),
                    "step": step,
                    "active_player_idx": snap.get("active_player_idx"),
                })
                del self._trail[:-self.TRAIL_LIMIT]
                self._trail_last = key

    def clear_trail(self) -> None:
        """A decision was answered: the steps from now on are the next trail."""
        with self._lock:
            self._trail = []

    def record(self, snap: dict, state: GameState) -> None:
        """Add ``snap`` (taken from ``state``) to the review history."""
        entry = dict(snap)
        entry["win_meter"] = win_meter(state)
        with self._lock:
            prev = len(self._history[-1]["log"]) if self._history else 0
            entry["log_since_last"] = list(entry["log"][prev:])
            self._history.append(entry)

    def review_snapshots(self) -> list[dict]:
        with self._lock:
            return list(self._history)

    def mark_over(self, result: dict) -> None:
        with self._lock:
            self._is_over = True
            self._result = result

    def tokens_by_seat(self) -> dict[int, str]:
        return {seat: token for token, seat in self.seat_tokens.items()}

    def seat_for(self, token: Optional[str]) -> int:
        """The seat a browser plays. Against the bot there are no tokens and
        the human seat plays; against a person the token names the seat.
        Raises PermissionError for a missing or unknown token."""
        if not self.seat_tokens:
            return self.human_player_id
        seat = self.seat_tokens.get(token or "")
        if seat is None:
            raise PermissionError("unknown or missing player token")
        return seat

    def agent_for(self, token: Optional[str]) -> InteractiveAgent:
        """The decision agent of the seat ``token`` plays."""
        return self.seat_agents.get(self.seat_for(token), self.human_agent)

    def get_state(self, token: Optional[str] = None) -> dict:
        """The board and pending decision as the viewer of ``token`` sees
        them. Against a person, the other player's hand is hidden."""
        seat = self.seat_for(token)
        agent = self.agent_for(token)
        with self._lock:
            snap = self._snapshot
            if self.seat_tokens and snap is not None:
                snap = _viewer_snapshot(snap, seat)
            return {
                "snapshot": snap,
                "pending": agent.get_pending(),
                "is_over": self._is_over,
                "result": self._result,
                "human_player_id": seat,
                "recorded": self.recorder is not None,
                "trail": list(self._trail),
            }

    @property
    def is_over(self) -> bool:
        with self._lock:
            return self._is_over


# ---------------------------------------------------------------------------
# Session registry and factory
# ---------------------------------------------------------------------------

_SESSIONS: dict[str, InteractiveSession] = {}
_SESSIONS_LOCK = threading.Lock()


def _evict_oldest() -> None:
    while len(_SESSIONS) >= _SESSION_LIMIT:
        oldest_id = next(iter(_SESSIONS))
        _SESSIONS.pop(oldest_id, None)


def create_session(
    *,
    seed: int,
    colors: list[str],
    human_player_id: int,
    n2id: dict[str, str],
    enrich_fn,
    max_turns: int = 300,
    decks: Optional[list[list[str]]] = None,
    game_format: GameFormat = STANDARD,
    opponent_human: bool = False,
    starting_player_idx: int = 0,
    record: bool = False,
    record_root: Optional[Path] = None,
) -> InteractiveSession:
    """Build a session, start the game thread, register it, and return it.

    ``decks`` (explicit decklists) replaces ``colors``' generated decks;
    a shared-library ``game_format`` (Forgetful Fish) takes one list.

    ``enrich_fn(snap_dict) -> dict`` is called for each snapshot to
    annotate card dicts with scryfall_ids (closure from create_app that
    already has ``name_to_id`` in scope).

    ``human_player_id`` is 0 or 1; the other player gets a ``FishBotAgent``.
    With ``opponent_human`` the other seat is a second person: it gets its
    own agent and each seat gets a secret token (``session.tokens_by_seat``).
    ``starting_player_idx`` is the seat that takes the first turn.
    """
    from mtg_bot.simulate import simulate_game

    session_id = uuid4().hex
    # Forward declaration: the callback closes over `session`, but the agent
    # is constructed before the session, so reference it lazily through a list.
    session_box: list = []

    def _refresh_snapshot(state):
        if session_box:
            session_box[0].update_snapshot(enrich_fn(state))

    human_agent = InteractiveAgent(n2id, state_callback=_refresh_snapshot)
    seat_agents: dict[int, InteractiveAgent] = {}
    if opponent_human:
        other_agent = InteractiveAgent(n2id, state_callback=_refresh_snapshot)
        seat_agents = {
            human_player_id: human_agent,
            1 - human_player_id: other_agent,
        }
        agents: list[Agent] = [seat_agents[0], seat_agents[1]]
    else:
        # Seeded from the game seed, so a recorded game replays the same way.
        bot_agent = FishBotAgent(rng=bot_rng(seed))
        if human_player_id == 0:
            agents = [human_agent, bot_agent]
        else:
            agents = [bot_agent, human_agent]

    seat_tokens = (
        {secrets.token_urlsafe(18): seat for seat in seat_agents}
        if opponent_human else {}
    )
    recorder = None
    if record:
        recorder = GameRecorder(session_id, {
            "format": game_format.name,
            "seed": seed,
            "max_turns": max_turns,
            "colors": colors if decks is None else None,
            "decks": decks,
            "starting_player_idx": starting_player_idx,
            "opponent": "human" if opponent_human else "bot",
            "human_seats": sorted(seat_agents) if opponent_human else [human_player_id],
        }, root=record_root)
        for seat, agent in {human_player_id: human_agent, **seat_agents}.items():
            agent.on_answer = _recording(recorder, seat)
    session = InteractiveSession(
        session_id=session_id,
        human_player_id=human_player_id,
        human_agent=human_agent,
        game_thread=threading.Thread(target=None, daemon=True),  # replaced below
        seat_agents=seat_agents,
        seat_tokens=seat_tokens,
        recorder=recorder,
    )
    session_box.append(session)
    for agent in {human_player_id: human_agent, **seat_agents}.values():
        agent.on_answered = session.clear_trail

    def on_snapshot(s) -> None:
        snap = enrich_fn(s)
        session.update_snapshot(snap)
        session.record(snap, s)

    def run() -> None:
        try:
            state = simulate_game(
                agents=agents,
                colors=colors if decks is None else None,
                decks=decks,
                game_format=game_format,
                seed=seed,
                max_turns=max_turns,
                on_snapshot=on_snapshot,
                # "priority" so the board updates after every applied action
                # and around stack resolutions, not only at end of step —
                # otherwise plays-during-a-step look like no-ops in the UI
                # until the step ends.
                snapshot_granularity="priority",
                starting_player_idx=starting_player_idx,
            )
            # The review ends on the final position (the result).
            session.record(enrich_fn(state), state)
            result = {
                "winner_id": state.winner_id,
                "is_draw": state.is_draw,
                "turn_number": state.turn_number,
                "round_number": round_of(state.turn_number),
            }
        except SessionTimeoutError:
            result = {"timed_out": True}
        except Exception as exc:  # noqa: BLE001
            result = {"error": str(exc)}
        session.mark_over(result)
        if recorder is not None:
            recorder.finish(result)

    t = threading.Thread(target=run, daemon=True, name=f"game-{session_id[:8]}")
    # Replace the placeholder thread
    object.__setattr__(session, "game_thread", t)
    t.start()

    with _SESSIONS_LOCK:
        _evict_oldest()
        _SESSIONS[session_id] = session

    return session


def get_session(session_id: str) -> Optional[InteractiveSession]:
    with _SESSIONS_LOCK:
        return _SESSIONS.get(session_id)
