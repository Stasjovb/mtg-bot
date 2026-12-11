"""Mode prompts on the website (``InteractiveAgent.choose_mode``): the card
that asks (``source``) and, for a land-type change such as Vision Charm's
second mode, the land types with how many lands each has
(``land_type_change``). The Vision Charm test plays the spell the way the
page does: the cast, "Choose one" and the land-type choice are all answered
through the agent the browser talks to."""

from __future__ import annotations

import threading
import time

from mtg_bot.actions import apply_action
from mtg_bot.game import Zone
from mtg_bot.interactive import InteractiveAgent, land_type_change_options
from mtg_bot.legal import legal_actions
from mtg_bot.turn import Step

from tests._fish_helpers import lands, make_state, place, resolve_all


def _wait_pending(agent: InteractiveAgent, after: int = 0, timeout: float = 5.0) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        pending = agent.get_pending()
        if pending is not None and pending["seq"] > after:
            return pending
        time.sleep(0.005)
    raise AssertionError("the agent was not asked anything")


def _cast_through_agent(state, agent: InteractiveAgent, pid: int) -> threading.Thread:
    """The game thread: ask the agent for an action, apply it, resolve."""
    def play():
        action = agent.choose_action(state, pid, legal_actions(state, pid))
        apply_action(state, pid, action)
        resolve_all(state)

    thread = threading.Thread(target=play, daemon=True)
    thread.start()
    return thread


def test_vision_charm_island_to_swamp_from_the_page_sinks_every_dandan():
    agent = InteractiveAgent({"Vision Charm": "vc-id"})
    state = make_state(agent0=agent)
    lands(state, 0, "Island", 2)
    lands(state, 1, "Island", 2)
    fish0 = place(state, 0, "Dandân")
    fish1 = place(state, 1, "Dandân")
    spell = place(state, 0, "Vision Charm", Zone.HAND)
    game = _cast_through_agent(state, agent, 0)

    ask = _wait_pending(agent)
    assert ask["type"] == "choose_action"
    cast_opt = next(o for o in ask["options"]
                    if o["type"] == "cast_spell" and o["card_id"] == spell.id)
    assert agent.submit_response({"idx": cast_opt["idx"]}, ask["seq"])

    choose_one = _wait_pending(agent, ask["seq"])
    assert choose_one["type"] == "choose_mode"
    assert choose_one["source"] == {
        "id": spell.id, "name": "Vision Charm", "scryfall_id": "vc-id", "when": "cast",
    }
    assert "land_type_change" not in choose_one
    assert agent.submit_response({"idx": 1}, choose_one["seq"])

    land_type = _wait_pending(agent, choose_one["seq"])
    assert land_type["source"]["name"] == "Vision Charm"
    assert land_type["source"]["when"] == "resolve"
    pairs = land_type["land_type_change"]
    assert len(pairs) == len(land_type["modes"])
    island = [p for p in pairs if p["from"] == "Island"]
    assert {p["to"] for p in island} == {"Plains", "Swamp", "Mountain", "Forest"}
    assert all(p["lands"] == 4 and p["your_lands"] == 2 for p in island)
    swamp = next(p for p in island if p["to"] == "Swamp")
    assert land_type["modes"][swamp["idx"]]["description"] == "Island -> Swamp"
    assert agent.submit_response({"idx": swamp["idx"]}, land_type["seq"])

    game.join(timeout=10)
    assert not game.is_alive()
    assert fish0 not in state.battlefield
    assert fish1 not in state.battlefield
    assert fish0 in state.players[0].graveyard or fish0 in state.players[1].graveyard


def test_land_type_change_counts_lands_by_type_and_controller():
    state = make_state()
    lands(state, 0, "Island", 3)
    lands(state, 1, "Island", 1)
    lands(state, 1, "Swamp", 2)
    place(state, 0, "Dandân")  # not a land: not counted
    pairs = land_type_change_options(
        state, 0, ["Island -> Swamp", "Swamp -> Island", "Forest -> Plains"],
    )
    assert pairs == [
        {"idx": 0, "from": "Island", "to": "Swamp", "lands": 4, "your_lands": 3},
        {"idx": 1, "from": "Swamp", "to": "Island", "lands": 2, "your_lands": 0},
        {"idx": 2, "from": "Forest", "to": "Plains", "lands": 0, "your_lands": 0},
    ]


def test_land_type_change_is_none_for_other_choices():
    state = make_state()
    assert land_type_change_options(state, 0, ["odd", "even"]) is None
    assert land_type_change_options(state, 0, ["Island -> Swamp", "tap"]) is None
    assert land_type_change_options(state, 0, ["Island -> Wastes"]) is None
    assert land_type_change_options(state, 0, []) is None
    assert land_type_change_options(state, 0, [None]) is None


def _ask_mode(agent: InteractiveAgent, state, modes) -> dict:
    """Run ``choose_mode`` on a thread; return what the page is shown."""
    holder = []
    thread = threading.Thread(
        target=lambda: holder.append(agent.choose_mode(state, 0, modes)), daemon=True,
    )
    thread.start()
    pending = _wait_pending(agent)
    agent.submit_response({"idx": 0}, pending["seq"])
    thread.join(timeout=5)
    assert holder == [0]
    return pending


def test_mode_prompt_without_a_known_card_has_no_source():
    agent = InteractiveAgent({})
    state = make_state()
    pending = _ask_mode(agent, state, ["odd", "even"])
    assert pending["source"] is None
    assert "land_type_change" not in pending


def test_mode_prompt_forgets_the_cast_after_the_step_changes():
    agent = InteractiveAgent({})
    state = make_state()
    spell = place(state, 0, "Vision Charm", Zone.HAND)
    agent._casting = (spell.id, "Vision Charm", state.turn_number, state.step)
    state.step = Step.END
    assert _ask_mode(agent, state, ["odd", "even"])["source"] is None


def test_mode_prompt_names_the_resolving_card():
    agent = InteractiveAgent({})
    state = make_state()
    spell = place(state, 0, "Vision Charm", Zone.HAND)
    state.resolving_source = spell
    pending = _ask_mode(agent, state, ["odd", "even"])
    assert pending["source"] == {
        "id": spell.id, "name": "Vision Charm", "scryfall_id": None, "when": "resolve",
    }


def test_mode_prompt_skips_a_source_without_a_name():
    agent = InteractiveAgent({})
    state = make_state()
    state.resolving_source = object()
    assert _ask_mode(agent, state, ["odd", "even"])["source"] is None


def test_choose_modes_names_the_card():
    agent = InteractiveAgent({})
    state = make_state()
    spell = place(state, 0, "Vision Charm", Zone.HAND)
    state.resolving_source = spell
    holder = []
    thread = threading.Thread(
        target=lambda: holder.append(agent.choose_modes(state, 0, ["a", "b"])), daemon=True,
    )
    thread.start()
    pending = _wait_pending(agent)
    assert pending["type"] == "choose_modes"
    assert pending["source"]["name"] == "Vision Charm"
    agent.submit_response({"indices": [1]}, pending["seq"])
    thread.join(timeout=5)
    assert holder == [[1]]


def test_the_board_says_which_lands_changed_type():
    from mtg_bot.serialize import serialize_permanent

    state = make_state()
    island, other = lands(state, 0, "Island", 2)
    fish = place(state, 0, "Dandân")
    state.add_continuous_effect(
        source_id=island.id, layer=4, kind="set_basic_land_subtype",
        target_id=island.id, params=("Swamp",), expires_at="cleanup",
        description="Island is a Swamp until end of turn",
    )
    assert serialize_permanent(state, island)["land_types_now"] == ["Swamp"]
    assert serialize_permanent(state, other)["land_types_now"] is None
    assert serialize_permanent(state, fish)["land_types_now"] is None
