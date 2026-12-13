// Tapping lands for mana by hand: a land whose only action is a tap gets a
// quiet "mana-tappable" mark, a click on it sends that tap, and a Pass whose
// only company is land taps is still a lone Pass (yield and pass chains go on).

import './setup.js';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const TAP = { idx: 1, type: 'tap_mana', land_id: 5, mana: 'U', label: 'Tap Island for {U}' };
const PASS = { idx: 0, type: 'pass', label: 'Pass priority' };

function pending(seq, options) {
  return { type: 'choose_action', seq, options };
}

function putLandOnBoard(id) {
  const bf = document.createElement('div');
  bf.className = 'battlefield';
  const card = document.createElement('div');
  card.className = 'card';
  card.dataset.objId = String(id);
  bf.appendChild(card);
  document.body.appendChild(bf);
  return card;
}

function setYield(on) {
  document.getElementById('phase-tracker').dispatchEvent(new MouseEvent('contextmenu', {
    bubbles: true, cancelable: true, clientX: 40, clientY: 50,
  }));
  const box = document.getElementById('phase-menu-yield');
  if ((box.getAttribute('aria-checked') === 'true') !== on) box.click();
  document.body.click();
}

function stubFetch() {
  const fetchMock = vi.fn(async () => ({
    ok: true, status: 200, json: async () => ({ ok: true }), text: async () => '',
  }));
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

function sent(fetchMock, call = 0) {
  return JSON.parse(fetchMock.mock.calls[call][1].body);
}

beforeEach(() => {
  vi.useFakeTimers();
  document.getElementById('phase-menu-clear').click();
  window.iplay = {
    sessionId: 'test', token: null, pendingSeq: null, answered: false,
    humanPlayerId: 0,
  };
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  window.iplay = null;
});

describe('tapping a land for mana', () => {
  it('marks the land quietly and taps it on click', () => {
    setYield(false);
    const fetchMock = stubFetch();
    const land = putLandOnBoard(5);
    window.renderDecision(pending(1, [PASS, TAP]));
    expect(land.classList.contains('mana-tappable')).toBe(true);
    expect(land.classList.contains('actionable')).toBe(false);
    expect(land.title).toBe('Tap Island for {U}');
    expect(document.getElementById('decision-prompt').textContent)
      .toContain('tap lands for mana');
    land.click();
    expect(sent(fetchMock).response).toEqual({ idx: 1 });
  });

  it('a land with a tap and another action gets the full mark and a menu', () => {
    setYield(false);
    stubFetch();
    const land = putLandOnBoard(5);
    const other = { idx: 2, type: 'activate', source_id: 5, ability_index: 0, label: 'Island: something' };
    window.renderDecision(pending(2, [PASS, TAP, other]));
    expect(land.classList.contains('actionable')).toBe(true);
    land.click();
    const items = [...document.querySelectorAll('.options-popover-item')].map(b => b.textContent);
    expect(items).toEqual(['Tap Island for {U}', 'Island: something']);
  });

  // Svyelunite Temple: "{T}, Sacrifice: Add {U}{U}" is a mana ability the
  // server offers at any priority (backlog item 7), so like a tap it is
  // never a reason to stop.
  const SAC = {
    idx: 2, type: 'activate', source_id: 5, ability_index: 1,
    mana_ability: true, label: 'Svyelunite Temple: {T}, Sacrifice: Add {U}{U}',
  };

  it('a land with a tap and a mana ability keeps the quiet mark and gets a menu', () => {
    setYield(false);
    const fetchMock = stubFetch();
    const land = putLandOnBoard(5);
    window.renderDecision(pending(5, [PASS, TAP, SAC]));
    expect(land.classList.contains('mana-tappable')).toBe(true);
    expect(land.classList.contains('actionable')).toBe(false);
    land.click();
    const items = [...document.querySelectorAll('.options-popover-item')];
    expect(items.map(b => b.textContent)).toEqual([TAP.label, SAC.label]);
    items[1].click();
    expect(sent(fetchMock).response).toEqual({ idx: 2 });
  });

  it('a Pass with only taps and mana abilities beside it is yielded', () => {
    setYield(true);
    const fetchMock = stubFetch();
    putLandOnBoard(5);
    window.renderDecision(pending(6, [PASS, TAP, SAC]));
    expect(sent(fetchMock).response).toEqual({ idx: 0 });
  });

  it('an activation that is not a mana ability is still a real choice', () => {
    setYield(true);
    const fetchMock = stubFetch();
    putLandOnBoard(5);
    const other = { ...SAC, mana_ability: false, label: 'Temple: something' };
    window.renderDecision(pending(7, [PASS, TAP, other]));
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('a Pass with only land taps beside it is yielded like a lone Pass', () => {
    setYield(true);
    const fetchMock = stubFetch();
    putLandOnBoard(5);
    window.renderDecision(pending(3, [PASS, TAP]));
    const body = sent(fetchMock);
    expect(body.response).toEqual({ idx: 0 });
    expect(body.auto).toBe(true);
  });

  it('a real choice next to the taps is still shown', () => {
    setYield(true);
    const fetchMock = stubFetch();
    putLandOnBoard(5);
    const cast = { idx: 2, type: 'cast_spell', card_id: 7, label: 'Cast Brainstorm [{U}]' };
    window.renderDecision(pending(4, [PASS, TAP, cast]));
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
