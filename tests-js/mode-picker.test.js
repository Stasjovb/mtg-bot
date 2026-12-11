// The mode picker shows the card that asks and full-sentence modes. A
// land-type change (Vision Charm) is two steps: the land type, then the
// basic land type it becomes, and the answer is the idx the server gave
// for that pair.

import './setup.js';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const CHOOSE_ONE = {
  type: 'choose_mode', seq: 5,
  source: { id: 6, name: 'Vision Charm', scryfall_id: 'vc', when: 'cast' },
  modes: [
    { idx: 0, description: 'target player mills 4 cards' },
    { idx: 1, description: 'choose a land type and a basic land type; each land of the first chosen type becomes the second chosen type until end of turn' },
    { idx: 2, description: 'target artifact phases out' },
  ],
};

const BASICS = ['Plains', 'Island', 'Swamp', 'Mountain', 'Forest'];
const PAIRS = [];
BASICS.slice().sort().forEach(from => {
  BASICS.forEach(to => {
    if (from !== to) {
      PAIRS.push({
        idx: PAIRS.length, from, to,
        lands: from === 'Island' ? 4 : 0,
        your_lands: from === 'Island' ? 2 : 0,
      });
    }
  });
});

const LAND_TYPE = {
  type: 'choose_mode', seq: 6,
  source: { id: 6, name: 'Vision Charm', scryfall_id: 'vc', when: 'resolve' },
  modes: PAIRS.map(p => ({ idx: p.idx, description: `${p.from} -> ${p.to}` })),
  land_type_change: PAIRS,
};

function modalButtons() {
  return [...document.querySelectorAll('#decision-modal-body .mode-choices button')];
}

function stubFetch() {
  const fetchMock = vi.fn(async () => ({
    ok: true, status: 200, json: async () => ({ ok: true }), text: async () => '',
  }));
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

function sentResponse(fetchMock, call = 0) {
  return JSON.parse(fetchMock.mock.calls[call][1].body).response;
}

beforeEach(() => {
  vi.useFakeTimers();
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

describe('Choose one', () => {
  it('names the card, shows its image and writes each mode as a sentence', () => {
    window.renderDecision(CHOOSE_ONE);
    expect(document.getElementById('decision-modal-title').textContent)
      .toBe('Choose one — Vision Charm');
    const art = document.querySelector('#decision-modal-body .mode-card');
    expect(art.style.backgroundImage).toContain('/card_image/vc/normal');
    expect(modalButtons().map(b => b.textContent)).toEqual([
      'Target player mills 4 cards.',
      'Choose a land type and a basic land type; each land of the first chosen type becomes the second chosen type until end of turn.',
      'Target artifact phases out.',
    ]);
  });

  it('answers with the mode clicked', () => {
    const fetchMock = stubFetch();
    window.renderDecision(CHOOSE_ONE);
    modalButtons()[1].click();
    expect(sentResponse(fetchMock)).toEqual({ idx: 1 });
  });

  it('without a known card it still works', () => {
    const fetchMock = stubFetch();
    window.renderDecision({ type: 'choose_mode', seq: 2, modes: CHOOSE_ONE.modes, source: null });
    expect(document.getElementById('decision-modal-title').textContent).toBe('Choose');
    expect(document.querySelector('#decision-modal-body .mode-card')).toBeNull();
    modalButtons()[2].click();
    expect(sentResponse(fetchMock)).toEqual({ idx: 2 });
  });

  it('a long list gets a filter box', () => {
    const names = Array.from({ length: 20 }, (_, i) => ({ idx: i, description: `Card ${i}` }));
    window.renderDecision({ type: 'choose_mode', seq: 3, modes: names, source: null });
    const filter = document.querySelector('#decision-modal-body .mode-filter');
    filter.value = 'card 1';
    filter.dispatchEvent(new Event('input'));
    const shown = modalButtons().filter(b => !b.hidden).map(b => b.textContent);
    expect(shown).toEqual([
      'Card 1.', 'Card 10.', 'Card 11.', 'Card 12.', 'Card 13.', 'Card 14.',
      'Card 15.', 'Card 16.', 'Card 17.', 'Card 18.', 'Card 19.',
    ]);
  });
});

describe('Vision Charm land-type change', () => {
  it('step 1 lists the land types, the ones on the battlefield first', () => {
    window.renderDecision(LAND_TYPE);
    const first = modalButtons()[0];
    expect(first.dataset.landType).toBe('Island');
    expect(first.textContent).toBe('Island4 lands (2 yours)');
    expect(modalButtons().map(b => b.dataset.landType))
      .toEqual(['Island', 'Forest', 'Mountain', 'Plains', 'Swamp']);
  });

  it('Island then Swamp answers the idx of "Island -> Swamp"', () => {
    const fetchMock = stubFetch();
    window.renderDecision(LAND_TYPE);
    modalButtons()[0].click();
    const hint = document.querySelector('#decision-modal-body .mode-step');
    expect(hint.textContent).toContain('each Island');
    const targets = modalButtons().filter(b => b.classList.contains('land-type-btn'));
    expect(targets.map(b => b.textContent)).toEqual(['Plains', 'Swamp', 'Mountain', 'Forest']);
    targets[1].click();
    const want = PAIRS.find(p => p.from === 'Island' && p.to === 'Swamp').idx;
    expect(sentResponse(fetchMock)).toEqual({ idx: want });
    expect(LAND_TYPE.modes[want].description).toBe('Island -> Swamp');
  });

  it('Back returns to the land types without answering', () => {
    const fetchMock = stubFetch();
    window.renderDecision(LAND_TYPE);
    modalButtons()[0].click();
    document.querySelector('#decision-modal-body .mode-back').click();
    expect(modalButtons()).toHaveLength(5);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe('a land whose type changed', () => {
  const island = {
    id: 3, name: 'Island', is_land: true, tapped: false, scryfall_id: 'is',
    land_types_now: ['Swamp'],
  };

  it('shows its type now across the card', () => {
    const el = window.cardEl(island, { permanent: true });
    const badge = el.querySelector('.land-type-badge');
    expect(badge.textContent).toBe('Swamp');
    expect(badge.dataset.landType).toBe('Swamp');
    expect(badge.title).toBe('Island is now: Swamp');
  });

  it('a land with no basic type left says so', () => {
    const el = window.cardEl({ ...island, land_types_now: [] }, { permanent: true });
    expect(el.querySelector('.land-type-badge').textContent).toBe('No type');
  });

  it('an unchanged land has no badge, and changed lands pile apart', () => {
    const plain = { ...island, id: 4, land_types_now: null };
    expect(window.cardEl(plain, { permanent: true }).querySelector('.land-type-badge')).toBeNull();
    expect(window.groupBattlefield([island, plain])).toHaveLength(2);
  });
});
