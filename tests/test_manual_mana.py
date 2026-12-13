"""Tapping lands for mana by hand (``TapLandForMana``): offered only to a
player whose agent sets ``manual_mana`` (the website's people), appended
after every other legal action; the mana goes to the pool, automatic
payment spends the pool first, and a hand-tapper's unspent mana empties
between steps (CR 500.4)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from mtg_bot.actions import (
    ActivateAbility,
    CastSpell,
    PassPriority,
    TapLandForMana,
    apply_action,
    empty_manual_mana_pools,
    manual_mana_actions,
)
from mtg_bot.game import ManaCoin, Zone
from mtg_bot.interactive import InteractiveAgent, _serialize_action
from mtg_bot.legal import legal_actions
from mtg_bot.simulate import run_step
from mtg_bot.turn import Step

from tests._fish_helpers import ScriptedAgent, lands, make_state, place


class HandTapper(ScriptedAgent):
    manual_mana = True

    def choose_action(self, state, player_id, legal):
        return PassPriority()


def _state(step=Step.PRECOMBAT_MAIN):
    state = make_state(step=step, agent0=HandTapper(), agent1=ScriptedAgent())
    state.priority_player_idx = 0
    return state


def _taps(state, pid=0):
    return [a for a in legal_actions(state, pid) if isinstance(a, TapLandForMana)]


def test_a_bot_is_never_offered_a_tap():
    state = _state()
    lands(state, 1, "Island", 2)
    state.priority_player_idx = 1
    assert _taps(state, 1) == []


def test_each_untapped_land_offers_its_mana_after_every_other_action():
    state = _state()
    islands = lands(state, 0, "Island", 2)
    islands[1].tapped = True
    lands(state, 1, "Island", 1)  # the opponent's: not offered
    legal = legal_actions(state, 0)
    assert legal[-1] == TapLandForMana(islands[0].id, "U")
    assert _taps(state) == [TapLandForMana(islands[0].id, "U")]
    assert isinstance(legal[0], PassPriority)


def test_boilerworks_taps_for_both_colors_at_once():
    state = _state(step=Step.UPKEEP)
    works = place(state, 0, "Izzet Boilerworks")
    assert _taps(state) == [TapLandForMana(works.id, "UR")]


def test_boilerworks_mana_ability_in_a_sorcery_window_is_not_offered_twice():
    state = _state()
    works = place(state, 0, "Izzet Boilerworks")
    legal = legal_actions(state, 0)
    assert any(isinstance(a, ActivateAbility) and a.source_id == works.id for a in legal)
    assert _taps(state) == []
    # Without the activation in the list (another window) the tap is back.
    assert manual_mana_actions(state, 0) == [TapLandForMana(works.id, "UR")]


def test_no_taps_while_the_turn_is_ending():
    state = _state()
    lands(state, 0, "Island", 1)
    state.turn_ending = True
    assert _taps(state) == []


def test_tapping_adds_the_mana_and_logs_it():
    state = _state()
    island = lands(state, 0, "Island", 1)[0]
    apply_action(state, 0, TapLandForMana(island.id, "U"))
    assert island.tapped
    assert [c.color for c in state.players[0].mana_pool] == ["U"]
    assert state.log[-1] == "P0 taps Island for {U}"
    assert _taps(state) == []


def test_an_illegal_tap_is_refused():
    state = _state()
    island = lands(state, 0, "Island", 1)[0]
    with pytest.raises(ValueError):
        apply_action(state, 0, TapLandForMana(island.id, "R"))
    island.tapped = True
    with pytest.raises(ValueError):
        apply_action(state, 0, TapLandForMana(island.id, "U"))


def test_a_spell_is_paid_from_the_floating_mana_first():
    state = _state()
    first, second = lands(state, 0, "Island", 2)
    spell = place(state, 0, "Brainstorm", Zone.HAND)
    apply_action(state, 0, TapLandForMana(second.id, "U"))
    assert CastSpell(spell.id) in legal_actions(state, 0)
    apply_action(state, 0, CastSpell(spell.id))
    assert state.players[0].mana_pool == []
    assert second.tapped and not first.tapped


def test_life_paying_lands_charge_their_life():
    from tests._rmc_helpers import printing as cube_printing

    state = _state()
    canopy = place(state, 0, cube_printing("Horizon Canopy"))
    life = state.players[0].life
    apply_action(state, 0, TapLandForMana(canopy.id, "G"))
    assert state.players[0].life == life - 1
    assert state.log[-1].startswith("P0 pays 1 life for Horizon Canopy's mana")


def test_tapped_for_mana_triggers_fire(monkeypatch):
    import mtg_bot.effects.generic.roto_mana as roto_mana

    pushed = []
    monkeypatch.setattr(
        roto_mana, "push_tapped_for_mana_triggers",
        lambda state, pid, land: pushed.append((pid, land.id)),
    )
    state = _state()
    island = lands(state, 0, "Island", 1)[0]
    island.printing = replace(island.printing, tapped_for_mana_triggers=("trigger",))
    apply_action(state, 0, TapLandForMana(island.id, "U"))
    assert pushed == [(0, island.id)]


def test_a_type_changed_boilerworks_taps_for_its_new_color():
    state = _state(step=Step.UPKEEP)
    works = place(state, 0, "Izzet Boilerworks")
    # Set to a Mountain (Blood Moon style): its rules-text mana is gone.
    state.add_continuous_effect(
        source_id=works.id, layer=4, kind="set_basic_land_subtype",
        target_id=works.id, params=("Mountain",), expires_at="cleanup",
        description="Izzet Boilerworks is a Mountain",
    )
    assert _taps(state) == [TapLandForMana(works.id, "R")]


def test_unspent_mana_empties_for_a_hand_tapper_only():
    state = _state()
    state.players[0].mana_pool.extend([ManaCoin("U"), ManaCoin("R")])
    state.players[1].mana_pool.append(ManaCoin("U"))
    empty_manual_mana_pools(state)
    assert state.players[0].mana_pool == []
    assert [c.color for c in state.players[1].mana_pool] == ["U"]
    assert state.log[-1] == "P0's unspent mana empties ({U}{R})"


def test_each_step_starts_with_the_hand_tappers_pool_empty():
    state = _state(step=Step.PRECOMBAT_MAIN)
    state.players[0].mana_pool.append(ManaCoin("U"))
    run_step(state, Step.BEGINNING_OF_COMBAT)
    assert state.players[0].mana_pool == []


def test_the_page_gets_a_tap_option():
    state = _state()
    island = lands(state, 0, "Island", 1)[0]
    assert _serialize_action(state, TapLandForMana(island.id, "U"), {}) == {
        "type": "tap_mana", "label": "Tap Island for {U}",
        "land_id": island.id, "mana": "U", "name": "Island",
    }
    gone = _serialize_action(state, TapLandForMana(999, "UR"), {})
    assert gone["label"] == "Tap Land #999 for {U}{R}"


def test_website_seats_tap_by_hand():
    assert InteractiveAgent.manual_mana is True
    assert ScriptedAgent.manual_mana is False


def test_the_policy_codec_skips_the_taps():
    from mtg_bot.training.action_encoding import legal_action_mask

    state = _state()
    lands(state, 0, "Island", 2)
    with_taps = legal_action_mask(state, 0)
    state.players[0].agent = ScriptedAgent()
    assert (legal_action_mask(state, 0) == with_taps).all()


# ---- backlog item 7: High Tide on a hand tap; mana abilities at any priority


def _temple_sacrifice(state, temple):
    from mtg_bot.game import effective_activated_abilities

    abilities = effective_activated_abilities(state, temple)
    idx = next(i for i, a in enumerate(abilities) if a.is_mana_ability)
    return ActivateAbility(temple.id, idx)


def test_high_tide_adds_its_extra_blue_to_a_hand_tapped_island():
    from mtg_bot.actions import resolve_top_of_stack
    from tests._roto_helpers import printing as roto_printing

    state = _state()
    islands = lands(state, 0, "Island", 2)
    tide = place(state, 0, roto_printing("High Tide"), Zone.HAND)
    apply_action(state, 0, CastSpell(tide.id))  # pays with one Island
    resolve_top_of_stack(state)
    untapped = next(i for i in islands if not i.tapped)
    state.players[0].mana_pool.clear()
    apply_action(state, 0, TapLandForMana(untapped.id, "U"))
    assert [c.color for c in state.players[0].mana_pool] == ["U", "U"]
    assert state.log[-1] == "P0 taps Island for {U}{U} (extra mana)"


def test_a_hand_tap_without_a_grant_adds_only_the_lands_mana():
    state = _state()
    island = lands(state, 0, "Island", 1)[0]
    apply_action(state, 0, TapLandForMana(island.id, "U"))
    assert [c.color for c in state.players[0].mana_pool] == ["U"]


def test_svyelunite_temple_sacrifices_for_mana_at_instant_speed():
    state = _state(step=Step.UPKEEP)
    temple = place(state, 0, "Svyelunite Temple")
    sac = _temple_sacrifice(state, temple)
    legal = legal_actions(state, 0)
    assert sac in legal
    # After every other action, before the plain taps.
    taps = [i for i, a in enumerate(legal) if isinstance(a, TapLandForMana)]
    assert legal.index(sac) < min(taps)
    assert all(not isinstance(a, ActivateAbility) for a in legal[: legal.index(sac)])
    apply_action(state, 0, sac)
    assert [c.color for c in state.players[0].mana_pool] == ["U", "U"]
    assert temple not in state.battlefield


def test_a_mana_ability_in_a_sorcery_window_is_not_offered_twice():
    state = _state()
    temple = place(state, 0, "Svyelunite Temple")
    legal = legal_actions(state, 0)
    assert legal.count(_temple_sacrifice(state, temple)) == 1


def test_a_bot_still_gets_mana_abilities_in_sorcery_windows_only():
    state = make_state(step=Step.UPKEEP, agent0=ScriptedAgent(), agent1=ScriptedAgent())
    state.priority_player_idx = 0
    temple = place(state, 0, "Svyelunite Temple")
    assert _temple_sacrifice(state, temple) not in legal_actions(state, 0)


def test_no_mana_abilities_without_priority():
    from mtg_bot.legal import _manual_mana_ability_activations

    state = _state(step=Step.UPKEEP)
    place(state, 0, "Svyelunite Temple")
    state.priority_player_idx = 1
    assert _manual_mana_ability_activations(state, 0, []) == []


def test_the_page_marks_a_mana_ability():
    state = _state(step=Step.UPKEEP)
    temple = place(state, 0, "Svyelunite Temple")
    opt = _serialize_action(state, _temple_sacrifice(state, temple), {})
    assert opt["type"] == "activate" and opt["mana_ability"] is True
    assert _serialize_action(state, ActivateAbility(999, 0), {})["mana_ability"] is False
