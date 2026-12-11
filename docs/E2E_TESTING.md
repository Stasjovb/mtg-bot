# Writing Playwright end-to-end (E2E) tests

A practical guide to the browser tests in `tests/test_e2e.py`: how to run
them, how they are built, and how to write new ones. Every code example in
this guide was run against this repo on 2026-12-10 (Playwright 1.65,
Python 3.13, Windows 11) and passed.

Commands are for **PowerShell on Windows**. On macOS/Linux use
`.venv/bin/python` and `export NAME=value` instead of `$env:NAME = 'value'`.

---

## 1. Where E2E tests fit

The project has three kinds of tests:

| Kind | Where | What it checks | Speed |
|---|---|---|---|
| Python unit tests | `tests/` (pytest) | engine, parser, training, server routes | full suite in minutes |
| JS unit tests | `tests-js/` (Vitest + jsdom) | functions in `src/mtg_bot/static/app.js`, with a fake DOM | about 2 seconds |
| **E2E tests** | `tests/test_e2e.py` (pytest + Playwright) | the **real** Flask app in a **real** browser: clicks, keys, layout | a second or two per test |

An E2E test does what a person does: open the page, click Run game, look
at the board. It catches what unit tests can't: the HTML, CSS, JavaScript
and server have to work *together*.

E2E tests are **opt-in**. Without the environment variable below, the
whole module is skipped, so the normal `pytest` run stays fast.

---

## 2. One-time setup

```powershell
.venv\Scripts\python.exe -m pip install playwright
.venv\Scripts\python.exe -m playwright install chromium
```

The second command downloads the browser Playwright drives (Chromium
headless shell, stored in `%LOCALAPPDATA%\ms-playwright`).

---

## 3. Running the tests

From the main checkout:

```powershell
$env:MTG_BOT_E2E = '1'
$env:MTG_BOT_CARD_POOL = 'fish'
.venv\Scripts\python.exe -m pytest tests/test_e2e.py --no-cov
```

Why each piece is there:

| Piece | Why |
|---|---|
| `MTG_BOT_E2E=1` | Without it the module calls `pytest.skip(...)` and nothing runs. |
| `MTG_BOT_CARD_POOL=fish` | Since 2026-11-03 the UI plays only Forgetful Fish. Its cards live in the `fish` pool; the default pool (`all`) does not contain them. Without this, every game start returns `400` *"the saved list isn't playable yet -- these cards still need rules: ..."*. |
| `--no-cov` | `pyproject.toml` adds `--cov-fail-under=95` to every run. A run of one file can't reach 95% coverage, so pytest would report a failure even when every test passed. |

From a **worktree** (where you should be working, see section 13), also set
`PYTHONPATH` so Python imports *your* copy of the code:

```powershell
$env:PYTHONPATH = 'src'
$env:MTG_BOT_E2E = '1'
$env:MTG_BOT_CARD_POOL = 'fish'
..\..\mtg-bot\.venv\Scripts\python.exe -m pytest tests/test_e2e.py --no-cov
```

Run one test, or every test whose name matches a word:

```powershell
..\..\mtg-bot\.venv\Scripts\python.exe -m pytest "tests/test_e2e.py::test_prev_button_disabled_at_start" --no-cov
..\..\mtg-bot\.venv\Scripts\python.exe -m pytest tests/test_e2e.py -k mobile --no-cov
```

> **Clear the variables before running the unit tests.** `$env:` settings
> last until you close that PowerShell window, and the unit tests expect
> the default card pool:
>
> ```powershell
> Remove-Item Env:MTG_BOT_CARD_POOL, Env:MTG_BOT_E2E
> ```

**The first run is slower.** The first games download card images from
Scryfall and cache them in `data/card_images/`. A test that waits only the
default 5 seconds can time out on a cold cache. Warm the cache first with
`.venv\Scripts\python.exe scripts\fetch_card_images.py`, or just run the
suite again.

**Not every test passes today.** On 2026-12-10, a full run on `main` with
the `fish` pool gave **26 passed, 36 failed** (about 9 minutes). Many of the
failing tests were written for the older two-player board, before the
Forgetful Fish UI with its one shared graveyard. Their errors are
`Page.wait_for_function: Timeout 10000ms exceeded`, *"no clickable graveyard
zone-box found"*, and a mobile card-width check. They fail the same way
without your change, so when you work on a test, run that one test (see above)
and compare it with `main`, not the whole file.

---

## 4. How the suite is built

Everything the tests share is defined at the top of `tests/test_e2e.py`
(not in `conftest.py`, so new E2E tests belong in that file).

### Fixtures

| Fixture | Scope | What it gives the test |
|---|---|---|
| `live_server` | session | Starts `mtg_bot.ui.create_app()` on a background thread at `127.0.0.1` on a free port; yields the URL. One server for the whole run. |
| `browser` | session | One headless Chromium, launched once. |
| `page` | **each test** | A fresh browser *context* (1400×900) with one tab already on the app's home page. |
| `mobile_page` | each test | Same, but 390×844 with `is_mobile=True` and touch: a phone. |
| `replay_server`, `replay_page` | session / each test | A second server whose replay folder holds a generated game, and a tab opened on `/?replay=<file>`. |

A *context* is like a fresh browser profile: no cookies, no
`localStorage`, nothing left over from the previous test. That is why each
test gets its own: tests never affect each other.

### Helpers

| Helper | What it does |
|---|---|
| `_run_short_game(page, seed=0, max_turns=6)` | Watch tab: fills seed and max turns, clicks Run game, waits until the status line says who won (or Draw/Error). |
| `_start_play_game(page, seed=0, human=0)` | Play tab: starts an interactive game and waits until the board shows a decision for you. |
| `_wait_for_pending(page)` | Waits until the decision panel is showing. |
| `_stub_post(page)` | Fakes the server for the decision-modal tests (section 9). |

---

## 5. Anatomy of a test

The first test in the file, annotated:

```python
def test_board_appears_after_running_a_game(page):          # 1
    # Before running, board and scrubber are hidden.
    assert page.locator("#board.hidden").count() == 1        # 2
    assert page.locator("#scrubber.hidden").count() == 1

    _run_short_game(page)                                    # 3

    # After running, both are visible and populated.
    assert page.locator("#board.hidden").count() == 0        # 4
    assert page.locator("#scrubber.hidden").count() == 0
    assert page.locator("#board .card").count() > 0
```

1. Asking for the `page` fixture starts the server and browser (once) and
   opens a fresh tab on the home page.
2. **Arrange / check the start.** `page.locator(css)` finds elements with a
   CSS selector. `#board.hidden` means "the element with id `board` that
   also has class `hidden`". `.count()` returns how many match right now.
3. **Act.** Do what a user would do.
4. **Assert the result.** The `hidden` class is gone and cards were drawn.

---

## 6. The toolbox

The Playwright calls you will use most. `page` is the tab; a *locator* is
a description of elements on it.

| Goal | Code |
|---|---|
| Open a URL | `page.goto(url)` |
| Find by id / class / attribute | `page.locator("#status")`, `page.locator(".card")`, `page.locator('input[name="seed"]')` |
| Find like a user would | `page.get_by_role("button", name="Run game")`, `page.get_by_text("Graveyard")` |
| Narrow down | `page.locator("#row-p0 .life")` (CSS descendant), `locator.first`, `locator.nth(2)` |
| Click / type / choose | `locator.click()`, `page.fill(sel, "42")`, `page.select_option(sel, "1")`, `locator.hover()` |
| Press a key | `page.keyboard.press("ArrowRight")`, `page.keyboard.press("Shift+ArrowRight")` |
| Read | `locator.inner_text()`, `locator.get_attribute("max")`, `locator.count()`, `locator.is_disabled()` |
| Run JavaScript in the page | `page.evaluate("() => document.title")`, `page.evaluate("n => n * 2", 21)` |
| Assert (waits and retries) | `expect(locator).to_be_visible()`, `.to_contain_text("wins")`, `.to_be_disabled()`, `.to_contain_class("hidden")` |
| Wait for any JS condition | `page.wait_for_function("() => window.iplay !== null", timeout=10_000)` |
| Fake a server response | `page.route("**/api/play**", handler)` (section 9) |
| Save a picture | `page.screenshot(path="board.png", full_page=True)` |

`expect` comes from `from playwright.sync_api import expect`.

Prefer selectors that mean something to a user (`get_by_role`, ids the
app already has) over long CSS paths like `div > div:nth-child(3) > span`,
which break as soon as the layout changes.

---

## 7. Waiting: the main cause of flaky tests

The app does things *after* you click: it calls the server, then redraws.
A test that checks too early fails sometimes and passes other times: a
*flaky* test. Playwright has three tools for this:

- **Actions wait for you.** `click()` and `fill()` wait until the element
  exists, is visible and is enabled before acting (up to 30 s).
- **`expect(...)` retries.** It re-checks until the condition is true or
  5 s pass (change it with `timeout=`).
- **`page.wait_for_function(js)`** waits for any condition you can write in
  JavaScript. The existing helpers use it to wait for the status line.

A plain `assert locator.count() == 0` checks **once**, immediately. It is
fine *after* you've already waited (as the tests above do after
`_run_short_game`), but not straight after a click.

Avoid `page.wait_for_timeout(400)`: that is a fixed sleep. It is too long
on a fast machine and too short on a slow one. Some older tests use it;
new tests should use `expect` instead.

```python
# Fragile: hope 200 ms was enough.
page.click("#btn-first")
page.wait_for_timeout(200)
assert page.locator("#btn-prev").is_disabled()

# Robust: retry until true (or fail with a clear message after 5 s).
page.click("#btn-first")
expect(page.locator("#btn-prev")).to_be_disabled()
```

---

## 8. Your first test, step by step

There is already a test that **Previous** is disabled at the start of a
game. Write the mirror image: **Next** is disabled at the end.

1. Create a worktree and branch (section 13).
2. In `tests/test_e2e.py`, add `expect` to the Playwright import near the
   top:

   ```python
   from playwright.sync_api import expect, sync_playwright  # noqa: E402
   ```

3. Add the test, for example after `test_prev_button_disabled_at_start`:

   ```python
   def test_next_button_disabled_at_end(page):
       _run_short_game(page)

       page.click("#btn-first")                 # go to the start...
       expect(page.locator("#btn-next")).to_be_enabled()

       page.click("#btn-last")                  # ...then jump to the end
       expect(page.locator("#btn-next")).to_be_disabled()
       expect(page.locator("#btn-last")).to_be_disabled()
       expect(page.locator("#btn-prev")).to_be_enabled()
   ```

   Why click **First** before **Last**: after a game the viewer already
   shows the final snapshot, so **Last** is disabled, and `click()` on a
   disabled button waits 30 seconds and then fails.

4. Run just this test:

   ```powershell
   ..\..\mtg-bot\.venv\Scripts\python.exe -m pytest "tests/test_e2e.py::test_next_button_disabled_at_end" --no-cov
   ```

5. **Make it fail on purpose** to learn what a failure looks like: change
   the last line to `.to_be_disabled()`. Playwright prints the locator,
   what it expected, what it found, and a log of every retry. Change it
   back.

Two more examples that pass as written:

```python
def test_status_and_board_after_game(page):
    _run_short_game(page)
    expect(page.locator("#status")).to_contain_text(re.compile(r"wins|Draw"))
    expect(page.locator("#board")).not_to_contain_class("hidden")


def test_home_and_arrow_keys_move_the_scrubber(page):
    _run_short_game(page, max_turns=10)
    page.keyboard.press("Home")
    expect(page.locator("#btn-prev")).to_be_disabled()
    page.keyboard.press("ArrowRight")
    expect(page.locator("#btn-prev")).to_be_enabled()
```

For classes, use `to_contain_class("hidden")`: it checks for that one
class. `to_have_class("hidden")` with a plain string must match the
*whole* class attribute, so it fails on `class="board hidden"`. (`re` is
already imported at the top of `tests/test_e2e.py`.)

---

## 9. Faking the server

Sometimes you want a situation that is hard to reach in a real game: a
server error, or one specific decision. There are two ways.

### A. `page.route`: replace a network response

Playwright intercepts the request before it leaves the browser. Register
the route *before* the action that sends the request.

```python
def test_server_failure_via_route(page):
    page.route(
        "**/api/play**",
        lambda route: route.fulfill(
            status=500,
            content_type="application/json",
            body='{"error": "boom"}',
        ),
    )
    page.click('button[type="submit"]')
    status = page.locator("#status")
    expect(status).to_contain_text("Error")
    expect(status).to_contain_class("loss")
    expect(page.locator("#board")).to_contain_class("hidden")
```

`**` matches anything, including the query string. Inside the handler you
can also `route.continue_()` (let it through) or `route.abort()` (fail it
like a network error).

### B. `_stub_post` + `page.evaluate`: inject a decision

The decision-modal tests (`test_choose_yes_no_modal` and the ones after
it) start a real game, then:

1. `_stub_post(page)` wraps `window.fetch` so action POSTs are **recorded**
   in `window._submitted` instead of sent, and state polls never return
   (so the real game can't redraw over the test).
2. `page.evaluate("() => renderDecision({...})")` calls the app's own
   renderer with a hand-written decision.
3. The test clicks the modal and reads `window._submitted` to check what
   would have been sent.

Shortened from the real test:

```python
def test_choose_yes_no_modal(page):
    _start_play_game(page)
    _stub_post(page)
    page.evaluate("""() => {
      renderDecision({type: 'choose_yes_no', prompt: 'Sacrifice your firstborn?'});
    }""")
    page.click("#decision-modal-body .decision-yes")
    page.wait_for_function("() => window._submitted !== null", timeout=2000)
    assert page.evaluate("() => window._submitted")["response"]["yes"] is True
```

Use **A** to test how the page reacts to a server answer. Use **B** to test
one decision screen without playing a game to reach it.

---

## 10. Phones: `mobile_page`

Ask for `mobile_page` instead of `page`. A common check is that nothing
sticks out sideways:

```python
def test_mobile_no_horizontal_overflow_on_initial_load(mobile_page):
    overflow = mobile_page.evaluate(
        "() => document.documentElement.scrollWidth - window.innerWidth"
    )
    assert overflow <= 1
```

---

## 11. Let Playwright write the first draft (codegen)

1. Start the UI in one terminal:

   ```powershell
   $env:MTG_BOT_CARD_POOL = 'fish'
   .venv\Scripts\python.exe -m mtg_bot.ui
   ```

2. In a second terminal:

   ```powershell
   .venv\Scripts\python.exe -m playwright codegen http://127.0.0.1:5002
   ```

3. A browser and a code window open. Pick **Pytest** as the target: it
   writes a `def test_...(page)` function, the same shape as this file's
   tests. Click around; the code window writes the Python for each step.
4. Copy the useful lines into a test in `tests/test_e2e.py`. Then tidy:
   drop the `page.goto(...)` (the fixture already opened the page), prefer
   the app's ids where codegen picked long selectors, and turn checks into
   `expect(...)` calls.

---

## 12. Debugging a failing test

| Tool | How |
|---|---|
| **Watch it run, step by step** | `$env:PWDEBUG = '1'`, run *one* test. A visible browser and the Playwright Inspector open; step through each action. `Remove-Item Env:PWDEBUG` when done. |
| **Stop at a line** | Put `page.pause()` in the test and run with `PWDEBUG=1`. |
| **Screenshot** | `page.screenshot(path="debug.png", full_page=True)` |
| **Full recording (trace)** | See below. |
| **Browser console output** | `page.on("console", lambda msg: print(msg.text))`, run pytest with `-s` to see prints. |
| **Is it the server?** | Failed tests print the werkzeug request log: look for `400`/`500` lines. |

A trace records every action with a DOM snapshot and screenshot you can
scrub through afterwards:

```python
def test_something(page):
    page.context.tracing.start(screenshots=True, snapshots=True)
    page.get_by_role("button", name="Run game").click()
    expect(page.locator("#status")).to_contain_text(re.compile(r"wins|Draw"), timeout=60_000)
    page.context.tracing.stop(path="trace.zip")
```

```powershell
.venv\Scripts\python.exe -m playwright show-trace trace.zip
```

---

## 13. Rules for E2E tests in this repo

- Work in a worktree on a `feature/` branch (`CLAUDE.md`):
  `git worktree add ../mtg-bot-worktrees/<name> -b feature/<name> main`.
- Put new tests in `tests/test_e2e.py`; the fixtures live there.
- **Pass explicit seeds.** Since 2026-11-09 the forms default to a random
  seed; `_run_short_game` and `_start_play_game` fill one in for you.
- Each test must work alone and in any order. Don't rely on what another
  test left behind.
- Use `expect(...)` after actions; don't add `wait_for_timeout`.
- Name tests after the behaviour: `test_<what>_<when/where>`.
- Before committing, run **both** the unit suite (with the default card
  pool, coverage on) and the E2E suite (section 3).

---

## 14. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `1 skipped`, or the whole file skipped | `MTG_BOT_E2E` is not set. |
| `Executable doesn't exist at ...ms-playwright...` | Run `python -m playwright install chromium`. |
| Status shows `Error: 400 BAD REQUEST`; log says *"the saved list isn't playable yet"* | `MTG_BOT_CARD_POOL` is not `fish`. |
| `FAIL Required test coverage of 95% not reached` | You ran a subset with coverage on. Add `--no-cov`. |
| `Timeout 5000ms exceeded` on the first test only | Card images were downloading. Warm the cache (section 3) or pass a bigger `timeout=`. |
| `Timeout 30000ms exceeded` in a `click()` | The element is hidden or disabled. Check that the step before it really happened. |
| Your code changes have no effect | In a worktree, set `$env:PYTHONPATH = 'src'`. |
| Unit tests fail after an E2E session | `MTG_BOT_CARD_POOL` is still `fish` in that window. `Remove-Item Env:MTG_BOT_CARD_POOL`. |

---

## 15. Further reading

- Playwright for Python: <https://playwright.dev/python/docs/intro>
- Locators: <https://playwright.dev/python/docs/locators>
- Assertions (`expect`): <https://playwright.dev/python/docs/test-assertions>
- Network mocking (`page.route`): <https://playwright.dev/python/docs/network>
- Debugging and the Inspector: <https://playwright.dev/python/docs/debug>
- Codegen: <https://playwright.dev/python/docs/codegen>
- Trace viewer: <https://playwright.dev/python/docs/trace-viewer>
