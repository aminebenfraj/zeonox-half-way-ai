#!/usr/bin/env python3
"""
ExtJS mod-site login + navigation + page-classification helpers.

Shared by the Justlo-family sites: all drive the SAME old ExtJS moderation console
(Play/Pause, the 'Unterhaltung' grid, the message box) but reach it through
DIFFERENT login flows. Everything here is config-driven so one module serves both.

Three surfaces, in order:

  1. login      — the logged-out entry.
       justlo: mod.justlo.de redirects to the justlo.de landing page, whose
               header 'Login' link opens a `#login` MODAL (cfg.sel_login_link).
       linduu: a dedicated login PAGE at cfg.login_url; no modal to open.
  2. community  — after 'Einloggen', the logged-in community home. A 'Mod' link
       leads to the console. justlo shows it in the navbar; linduu tucks it in a
       'Mehr' dropdown, so linduu reaches the console by URL (cfg.console_via_goto).
  3. mod console — the ExtJS moderation UI. Pressing 'Play' (cfg.sel_play_btn)
       starts the dialog scanner that feeds conversations into the workspace.

The chameleon (tab2) half is identical to every other platform, so it keeps
using login_chameleon() from core/login.py.
"""

import asyncio

from playwright.async_api import TimeoutError as PlaywrightTimeout

# ── Page states returned by classify_page() ─────────────────────────────────────
PAGE_LOGIN     = "login"      # logged out — the landing page / login modal is showing
PAGE_COMMUNITY = "community"  # logged in but on justlo.de community, not the console yet
PAGE_CHAT      = "chat"       # a dialog is loaded in the console workspace
PAGE_WAITING   = "waiting"    # in the console, scanner running, no dialog yet
PAGE_UNKNOWN   = "unknown"    # none of the above — recover by re-running login_justlo()


# ── Low-level surface detectors ─────────────────────────────────────────────────
# Each returns True when tab1 is currently showing that surface. They are cheap
# query_selector checks so classify_page() can decide the phase without guessing
# from the URL alone (the console and the community home share the justlo host).

async def _in_console(page, cfg) -> bool:
    """True when tab1 is on the ExtJS moderation console (Play/Pause present)."""
    try:
        if await page.query_selector(cfg.sel_play_btn) is not None:
            return True
        if await page.query_selector(cfg.sel_pause_btn) is not None:
            return True
    except Exception:
        pass
    return False


async def _ext_button_accessible(page, selector: str) -> bool:
    """Return whether an ExtJS toolbar button exists and is not disabled.

    ExtJS disables anchors with CSS classes instead of a native ``disabled``
    attribute, so Playwright's is_enabled() alone cannot distinguish the two
    toolbar states shown by Play/Pause.
    """
    try:
        return bool(await page.locator(selector).first.evaluate(
            """(el) => {
                const disabled = el.classList.contains('x-item-disabled') ||
                    el.classList.contains('x-disabled') ||
                    el.classList.contains('x-btn-disabled') ||
                    el.getAttribute('aria-disabled') === 'true';
                const style = window.getComputedStyle(el);
                return !disabled && style.display !== 'none' &&
                    style.visibility !== 'hidden';
            }"""
        ))
    except Exception:
        return False


async def _on_community(page, cfg) -> bool:
    """True when tab1 is on a logged-in community home.

    Most variants expose the Mod link directly. Justlo FR first exposes an eye
    control and only renders ``Alter Mod`` after that control is clicked, so the
    opener itself is also a valid logged-in marker.
    """
    try:
        if await page.query_selector(cfg.sel_mod_link) is not None:
            return True
        menu_selector = getattr(cfg, "sel_mod_menu_btn", "") or ""
        if menu_selector:
            menu_selector = menu_selector.format(username=cfg.username)
            return await page.query_selector(menu_selector) is not None
        return False
    except Exception:
        return False


async def _on_login(page, cfg) -> bool:
    """True when tab1 is logged out (the landing page / login form is reachable)."""
    try:
        # The `#login` form lives in the DOM of the landing page even while the
        # modal is hidden, so its presence (with no console around it) means we
        # are logged out and need to authenticate.
        return await page.query_selector(cfg.sel_login_user) is not None
    except Exception:
        return False


async def _chat_active(page, cfg) -> bool:
    """True when the console contains a dialog that still needs action.

    ExtJS can leave the previous client name in the profile panel after a moderator
    manually sends/transfers a dialog. A client name alone therefore creates a
    false PAGE_CHAT and leaves its approval card orphaned. A normal dialog has at
    least one pending row in the Unterhaltung grid; a FASA/queue task instead has
    a visible, meaningful queue label and may have zero rows.
    """
    try:
        return bool(await page.evaluate(
            """(s) => {
                const text = (el) => el ? (el.textContent || '').trim() : '';
                const client = text(document.querySelector(s.client));
                if (!client) return false;

                const grid = document.querySelector(s.grid);
                if (grid && grid.querySelector('.x-grid-row')) return true;

                const queue = document.querySelector(s.queue);
                if (!queue) return false;
                const style = window.getComputedStyle(queue);
                const visible = style.display !== 'none' && style.visibility !== 'hidden';
                const queueText = text(queue);
                return visible && !!queueText && queueText !== 'Keine Beschreibung vorhanden';
            }""",
            {
                "client": cfg.sel_client_username,
                "grid": cfg.sel_conv_grid,
                "queue": cfg.sel_queue_message,
            },
        ))
    except Exception:
        return False


async def classify_page(page, cfg) -> str:
    """Decide which justlo surface tab1 is currently on.

    Order matters: the console is checked first (Play/Pause are unique to it), so
    a loaded workspace is never mistaken for the community home. Only when we are
    NOT in the console do we look for the community 'Mod' link or the logged-out
    login form.
    """
    try:
        if await _in_console(page, cfg):
            return PAGE_CHAT if await _chat_active(page, cfg) else PAGE_WAITING
        if await _on_community(page, cfg):
            return PAGE_COMMUNITY
        if await _on_login(page, cfg):
            return PAGE_LOGIN
    except Exception:
        pass
    return PAGE_UNKNOWN


async def describe_page(page, cfg) -> tuple:
    """Return (state, url, title) for logging — the phase plus where we are."""
    state = await classify_page(page, cfg)
    url = ""
    title = ""
    try:
        url = page.url
        title = await page.title()
    except Exception:
        pass
    return state, url, title


# ── Individual navigation steps ─────────────────────────────────────────────────

async def _dismiss_popups(page):
    """Best-effort close of any promo / streak / profile pop-up (linduu).

    These overlays sit over the community home and can intercept clicks. Escape
    dismisses most of them; it's harmless when nothing is open. Never raises.
    """
    try:
        await page.keyboard.press("Escape")
        await asyncio.sleep(0.2)
        await page.keyboard.press("Escape")
    except Exception:
        pass


async def _do_login(page, cfg, tag: str):
    """Sign in with the nick / password form, whichever variant this site uses.

    linduu (cfg.login_url set) navigates to a dedicated login page. justlo
    (cfg.sel_login_link set) reveals a `#login` modal by clicking the header
    'Login' link first. Both then fill the user/pass fields and submit.
    """
    print(f"{tag}opening login + signing in as '{cfg.username}'...", flush=True)

    # linduu: go straight to the dedicated login page (the form is already there).
    login_url = getattr(cfg, "login_url", "") or ""
    if login_url:
        try:
            await page.goto(login_url, wait_until="domcontentloaded", timeout=30_000)
            await asyncio.sleep(1.0)
        except Exception:
            pass

    # justlo: reveal the modal via the 'Login' link (header/footer share it, so
    # the first match is enough). Skipped when sel_login_link is empty (linduu).
    if getattr(cfg, "sel_login_link", ""):
        link = page.locator(cfg.sel_login_link)
        try:
            if await link.count() > 0:
                await link.first.click()
        except Exception:
            pass

    await _dismiss_popups(page)

    # Persisted sessions may redirect /login straight to community or Mod.
    # A previously visible login form can disappear during that navigation.
    if await _in_console(page, cfg) or await _on_community(page, cfg):
        print(f"{tag}session already authenticated. URL: {page.url}", flush=True)
        return

    # Wait for the username input to be actionable, then fill + submit.
    user = page.locator(cfg.sel_login_user)
    try:
        await user.first.wait_for(state="visible", timeout=15_000)
    except Exception:
        if await _in_console(page, cfg) or await _on_community(page, cfg):
            print(f"{tag}authenticated redirect completed. URL: {page.url}", flush=True)
            return
        raise
    await user.first.fill(cfg.username)
    await page.locator(cfg.sel_login_pass).first.fill(cfg.password)
    await page.locator(cfg.sel_login_btn).first.click()

    # After submit the site navigates to the community home; wait for that.
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=20_000)
    except Exception:
        pass
    await asyncio.sleep(1.5)
    print(f"{tag}login submitted. URL: {page.url}", flush=True)


async def _open_console(page, cfg, tag: str, *, keep_popup: bool = False):
    """Reach the ExtJS moderation console from the community home.

    linduu (cfg.console_via_goto) hides 'Mod' inside a 'Mehr' dropdown and stacks
    pop-ups over the page, so it navigates straight to the console URL. justlo
    clicks the navbar 'Mod' link, falling back to the URL if it's not found.
    """
    await _dismiss_popups(page)
    if getattr(cfg, "console_via_goto", False):
        print(f"{tag}opening the moderation console at {cfg.mod_url}...", flush=True)
        await page.goto(cfg.mod_url, wait_until="domcontentloaded", timeout=30_000)
    else:
        menu_selector = getattr(cfg, "sel_mod_menu_btn", "") or ""
        if menu_selector:
            menu_selector = menu_selector.format(username=cfg.username)
            print(f"{tag}clicking the navbar eye control...", flush=True)
            opener = page.locator(menu_selector)
            await opener.first.wait_for(state="visible", timeout=15_000)
            await opener.first.click()

        print(f"{tag}clicking 'Mod' to open the moderation console...", flush=True)
        link = page.locator(cfg.sel_mod_link)
        try:
            await link.first.wait_for(state="visible", timeout=10_000)
            if keep_popup:
                await link.first.evaluate("(el) => el.closest('a')?.setAttribute('target', '_blank')")
                async with page.expect_popup(timeout=10_000) as opened:
                    await link.first.click()
                console = await opened.value
                await console.wait_for_load_state("domcontentloaded", timeout=20_000)
                toolbar = console.locator(f"{cfg.sel_play_btn}, {cfg.sel_pause_btn}")
                try:
                    await toolbar.first.wait_for(state="attached", timeout=10_000)
                except PlaywrightTimeout:
                    pass  # The caller can still navigate this tab to the console URL.
                return console
            # Justlo FR renders ``Alter Mod`` as a new-tab link. Keep the
            # normal Justlo/Linduu flow in one authoritative tab; otherwise the
            # bot can later match and scrape the leftover community page.
            await link.first.evaluate(
                """(el) => {
                    const anchor = el.closest('a') || el;
                    anchor.removeAttribute('target');
                    anchor.setAttribute('target', '_self');
                }"""
            )
            pages_before = set(page.context.pages)
            await link.first.click()
            await asyncio.sleep(0.5)
            # Defensive cleanup for sites whose click handler calls
            # window.open() directly and ignores the anchor target.
            popups = [candidate for candidate in page.context.pages if candidate not in pages_before]
            if popups:
                popup = popups[-1]
                popup_url = popup.url
                await popup.close()
                if popup_url and popup_url != "about:blank":
                    await page.goto(popup_url, wait_until="domcontentloaded", timeout=30_000)
        except Exception:
            print(f"{tag}'Mod' link not found — navigating to {cfg.mod_url}", flush=True)
            await page.goto(cfg.mod_url, wait_until="domcontentloaded", timeout=30_000)
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=20_000)
    except Exception:
        pass
    await asyncio.sleep(1.5)
    return page


async def press_play(page, cfg, tag: str = "") -> bool:
    """Ensure the console's dialog scanner is running.

    Pause being accessible is the authoritative running state. If Pause is
    disabled or absent, always click the outer ``#buttonTbPlay`` ExtJS control.
    Returns True once Pause becomes accessible, otherwise False.
    """
    try:
        play = page.locator(cfg.sel_play_btn)
        try:
            # The ExtJS toolbar is mounted after DOMContentLoaded. An immediate
            # count() after a reload races that render and incorrectly reports
            # that Play is missing, even though its stable id is present shortly
            # afterwards.
            await play.first.wait_for(state="attached", timeout=10_000)
        except Exception:
            print(f"{tag}'Play' button not found (already running?).", flush=True)
            return False

        # Running state shown by the console: Play disabled, Pause accessible.
        if await _ext_button_accessible(page, cfg.sel_pause_btn):
            return True

        print(f"{tag}Pause unavailable — pressing 'Play' to start the dialog scanner...", flush=True)
        # Click the outer anchor: that is the Ext.Component event target. Force
        # bypasses Playwright's native-button check; ExtJS uses CSS disabled
        # classes on an <a>, not a native disabled attribute.
        await play.first.click(timeout=10_000, force=True)

        # Confirm the toolbar flipped to its running state. A failed click returns
        # False so recovery can retry instead of claiming the scanner is active.
        for _ in range(20):
            if await _ext_button_accessible(page, cfg.sel_pause_btn):
                return True
            await asyncio.sleep(0.25)
        print(f"{tag}Play was clicked but Pause did not become accessible yet.", flush=True)
        return False
    except Exception as e:
        print(f"{tag}could not press Play: {e}", flush=True)
        return False


# ── Public entry points ─────────────────────────────────────────────────────────

async def login_justlo(page, cfg, platform: str = "", *, keep_popup: bool = False):
    """Bring tab1 to the moderation console with the scanner running.

    Idempotent: it inspects the current surface and runs only the steps still
    needed, so it doubles as the universal recovery action — call it from any
    state (logged out, community home, stray page) and it climbs back up to the
    console and presses Play.
    """
    tag = f"[{platform}] " if platform else ""

    # If we are nowhere useful, start from the top by loading the entry URL
    # (the dedicated login page when set, else the mod landing URL).
    state = await classify_page(page, cfg)
    if state in (PAGE_UNKNOWN,):
        entry = getattr(cfg, "login_url", "") or cfg.tab1_url
        print(f"{tag}on a stray page — navigating to {entry}", flush=True)
        await page.goto(entry, wait_until="domcontentloaded", timeout=30_000)
        await asyncio.sleep(1.5)
        state = await classify_page(page, cfg)

    # 1. Logged out -> authenticate, which lands us on the community home.
    if state == PAGE_LOGIN:
        await _do_login(page, cfg, tag)
        state = await classify_page(page, cfg)

    # 2. Community home -> open the console via the 'Mod' link.
    if state == PAGE_COMMUNITY:
        page = await _open_console(page, cfg, tag, keep_popup=keep_popup)
        state = await classify_page(page, cfg)

    # 3. In the console (WAITING/CHAT) -> make sure the scanner is running.
    if await _in_console(page, cfg):
        await press_play(page, cfg, tag)
        print(f"{tag}console ready. URL: {page.url}", flush=True)
    else:
        # Last resort: navigate straight to the console URL and press Play.
        print(f"{tag}console not reached via the UI — navigating to {cfg.mod_url}", flush=True)
        await page.goto(cfg.mod_url, wait_until="domcontentloaded", timeout=30_000)
        await asyncio.sleep(1.5)
        await press_play(page, cfg, tag)
    return page


async def go_console(page, cfg, platform: str = ""):
    """Recovery helper used by the loop: get back to a running console.

    Thin wrapper around login_justlo() kept as a separate name so the bot's
    intent reads clearly ('return to the console') at the call sites where the
    session has NOT dropped — login_justlo() still handles a dropped session
    transparently if it turns out we were logged out.
    """
    await login_justlo(page, cfg, platform)
