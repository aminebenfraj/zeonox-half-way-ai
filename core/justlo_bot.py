#!/usr/bin/env python3
"""
justlo chat automation core.

justlo is reached through the justlo.de landing page and driven inside the old
ExtJS moderation console at mod.justlo.de/community-mod/ — a DOM that matches
neither the React platforms (core/bot.py) nor the old xkuss PHP site
(core/xkuss_bot.py), so it gets its own bot. The chameleon (tab2) half is
identical to every other platform, so this module reuses the shared chameleon
login + the HTML serializer / reply-extractor JavaScript from core/bot.py.

Flow (matches the manual process):
  1. land on mod.justlo.de -> Login -> Einloggen -> click 'Mod' -> Play
  2. wait in the running console until a dialog is fed into the workspace
  3. every dialog is captured (conversation HTML) and pasted into chameleon —
     chameleon's own First Contact badge is the SOLE authority on whether to
     hand the dialog over. The local 'Unterhaltung' grid (sel_conv_grid) is no
     longer used to decide this: a slow-to-render grid was causing real,
     non-first-contact conversations to be handed off to another moderator and
     lost, instead of getting a real reply.
  3a. chameleon says NOT First Contact: Generate Reply -> paste the reply into
      the message box -> send (Abschicken), then wait for the next conversation
      to appear on its own ('Überspringen' is never pressed for a normal reply).
  3b. chameleon says First Contact: click 'Übergeben' and hand it to any other
      moderator in the popup (never our own account) -> OK; if no one else is
      listed, cancel the popup and press 'Überspringen' instead
  4. land on an unexpected page / logged out at any point -> re-run login_justlo()

Exit codes (used by launcher to decide restart):
  0 = setup failure or browser closed by the operator — do NOT restart
  1 = recoverable runtime crash / repeated errors     — DO restart
"""

import asyncio
import os
import random
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from playwright.async_api import (
    async_playwright,
    TimeoutError as PlaywrightTimeout,
    Error as PlaywrightError,
)

# Reuse the shared chameleon-side pieces — they are identical for every platform.
from core.bot import (
    _HTML_SERIALIZER_JS,
    _GET_QUALITY_FAILURE_JS,
    _GET_MANUAL_REVIEW_JS,
    _GET_SERVER_ERROR_JS,
    _IS_FIRST_CONTACT_JS,
    _is_fatal,
    _stop_after_browser_disconnect,
    _is_context_destroyed,
    ManualReviewLimitExceeded,
    log_sent_message,
    contains_banned_language,
    _wait_for_scrape_layout,
    pause_flag_path,
)
from core.login import chameleon_extractor_tab, chat_not_selected, login_chameleon
from core.launcher import is_cdp_ready, start_chrome, wait_for_cdp
from core.approval import (
    request_approval, wait_for_send_clearance, mark_sent, mark_failed,
    mark_skipped, report_status,
    ApprovalCancelled, ApprovalRejected, ApprovalSkipped,
)
from core.chameleon_data import read_extracted_data
from core.runtime_settings import apply_bot_workspace, get_runtime_settings
from core.send_delay import get_send_delay_seconds
from core.justlo_login import (
    login_justlo,
    go_console,
    press_play,
    describe_page,
    PAGE_LOGIN,
    PAGE_COMMUNITY,
    PAGE_CHAT,
    PAGE_WAITING,
    PAGE_UNKNOWN,
)

# The queue label ('#queue-message') tags follow-up ASA tasks like
# "[ ASA 3 ] 1 Tag letzte ASA" or "[ ASA 2 ] ...". For ASA 2 / ASA 3 we don't
# write a reply — we just nudge the client ('Anstupsen'). The \b before ASA keeps
# this from matching 'FASA' (a first-contact task, which has no number anyway).
_ASA_NUDGE_RE = re.compile(r"\bASA\s*[23]\b", re.IGNORECASE)

# Broader than _ASA_NUDGE_RE above: matches ANY ASA follow-up tag (including
# 'ASA 1', which — unlike ASA 2/3 — does get a written reply). Same \b guard
# against matching inside 'FASA'. Used only to label a reply on the approval
# dashboard as a follow-up vs. a regular dialog; it never changes bot behavior.
_ASA_ANY_RE = re.compile(r"\bASA\b", re.IGNORECASE)

POLL_INTERVAL    = 3    # seconds between idle checks
WAITING_REPLAY_INTERVAL = 90  # seconds with no dialog before re-pressing Play
UNKNOWN_RECOVER_INTERVAL = 30  # seconds between recovery attempts while stuck off the console
EXTRACT_TIMEOUT  = 30   # seconds to wait for the Generate Reply button
GENERATE_TIMEOUT = 90   # seconds to wait for the AI to finish
MAX_ERRORS       = 8    # consecutive errors before forced restart (exit 1)
TAB_RETRY_DELAY  = 5    # seconds between tab-search retries
TAB_MAX_RETRIES  = 6    # max tab-search retries before giving up


class SourceConversationChanged(RuntimeError):
    """The moderation console changed while its data was being copied."""

# Chameleon (tab2) selectors — constant across all platforms.
_SEL_EXTRACTOR_TAB = "button[role='tab']:has-text('Extractor')"
_SEL_HTML_TEXTAREA = "textarea[placeholder*='HTML-Quellcode']"
_SEL_EXTRACT_BTN   = "button:has-text('Daten extrahieren')"
_SEL_GEN_BTN       = "button:has-text('Antwort generieren')"
_SEL_INSTRUCTIONS  = "textarea[placeholder*='Etwas flirtender'], textarea[placeholder*='Thema XYZ']"
_SEL_COMBOBOX      = "button[role='combobox']"
_GET_CHAMELEON_REPLY_TYPE_JS = r"""() => {
  const normalizedText = (el) => (el.textContent || '')
    .replace(/\s+/g, ' ')
    .trim();
  const ownText = (el) => Array.from(el.childNodes)
    .filter((node) => node.nodeType === Node.TEXT_NODE)
    .map((node) => node.textContent || '')
    .join(' ')
    .replace(/\s+/g, ' ')
    .trim();
  const detectedRow = Array.from(document.querySelectorAll('div, span, p'))
    .find((el) => /^Erkannt\s*:?$/i.test(ownText(el)));
  if (!detectedRow) return '';

  // Only inspect the Chameleon result badge.  The same row also contains the
  // optional checkbox label "Stupser — als ASA schreiben"; reading the whole
  // row therefore turns every DIA into a false ASA Follow-up.
  const detected = Array.from(detectedRow.querySelectorAll('span, div, p'))
    .filter((el) => !el.closest('label, button'))
    .map(normalizedText)
    .find((text) => /^(?:DIA|ASA)\b/i.test(text)) || '';
  if (/\bASA\b/i.test(detected)) return 'ASA Follow-up';
  if (/\bDIA\b/i.test(detected)) return 'DIA';
  return '';
}"""

_GET_CONFIGURED_REPLY_JS = r"""(labels) => {
  const normalized = (value) => (value || '').replace(/\s+/g, ' ').trim();
  const key = (value) => normalized(value).toLocaleLowerCase();
  const wanted = (labels || []).map(key).filter(Boolean);
  const nodes = [...document.querySelectorAll('span, div, p')];
  let label = null;
  for (const candidate of wanted) {
    label = nodes.find((node) => key(node.textContent) === candidate);
    if (label) break;
  }
  if (!label) {
    for (const candidate of wanted) {
      // Chameleon may decorate and uppercase card titles, e.g.
      // "🇩🇪 ANTWORT (DEUTSCH)". Match the configured semantic label while
      // ignoring those presentation details. Restrict matches to an actual
      // result card and prefer the smallest node; otherwise a page-level div
      // that happens to contain the title wins before the title span itself.
      label = nodes
        .filter((node) => (
          key(node.textContent).includes(candidate)
          && node.closest('div[class*="rounded-2xl"]')
        ))
        .sort((left, right) => key(left.textContent).length - key(right.textContent).length)[0] || null;
      if (label) break;
    }
  }
  let section = label ? label.closest('div[class*="rounded-2xl"]') : null;
  let draftCard = false;
  if (!section) {
    // A successful guarded generation is sometimes rendered in Chameleon's
    // alternate amber draft card instead of the language-labelled cards.
    // Its first non-italic paragraph is the authoritative French reply; the
    // italic paragraph below it is only an English reference translation.
    const draft = nodes
      .filter((node) => (
        key(node.textContent).includes('entwurf (nicht freigegeben)')
        || key(node.textContent).includes('draft (not approved)')
      ))
      .sort((left, right) => key(left.textContent).length - key(right.textContent).length)[0] || null;
    let parent = draft;
    while (parent) {
      if (
        parent.tagName === 'DIV'
        && parent.querySelectorAll('p').length > 0
        && /qualit[aä]tspr[uü]fung|quality check/i.test(parent.textContent || '')
      ) {
        section = parent;
        draftCard = true;
        break;
      }
      parent = parent.parentElement;
    }
  }
  if (!section) return '';
  const paragraphs = [...section.querySelectorAll('p')];
  const reply = paragraphs.find((p) => {
    const text = normalized(p.textContent);
    const textKey = key(text);
    if (!text || wanted.some((candidate) => textKey.includes(candidate))) return false;
    if (draftCard) {
      const classes = String(p.className || '').toLocaleLowerCase();
      if (classes.includes('italic')) return false;
      if (/qualit[aä]tspr[uü]fung|bitte vor dem senden|quality check/i.test(text)) return false;
    }
    return true;
  });
  return reply ? normalized(reply.textContent) : '';
}"""

# Transfer ('Übergeben') popup — opened from tab1's toolbar on a First Contact so
# the dialog gets handed to another moderator instead of stalling the console.
# The popup window itself gets a fresh Ext auto-id every time it's opened
# (thia-userselectwnd-NNNN), so it's located structurally (the .x-window that
# contains the grid) rather than by that id. '#user-select-grid' is a stable
# itemId; its row grid gets a fresh auto-id too, so rows are queried through
# the stable grid id rather than '#gridview-NNNN-body'.
_SEL_TRANSFER_POPUP = ".x-window:has(#user-select-grid)"
_SEL_TRANSFER_ROWS  = "#user-select-grid .x-grid-row"
_SEL_SKIP_CONFIRM   = ".x-window:visible:has-text('Überspringen'):has-text('Sind Sie sicher?')"
_SEL_FAILURE_POPUP  = "div.x-message-box:visible"
_GET_TRANSFER_NAMES_JS = """() => {
  const rows = document.querySelectorAll('#user-select-grid .x-grid-row');
  return Array.from(rows).map((row) => {
    const cells = row.querySelectorAll('.x-grid-cell-inner');
    return cells.length ? (cells[cells.length - 1].textContent || '').trim() : '';
  });
}"""


def _transfer_excluded_accounts(current_username: str) -> set[str]:
    """Return every Justlo-family account that must never receive a handover."""
    return {
        name.strip().casefold()
        for name in (
            current_username,
            os.environ.get("JUSTLO_USERNAME", ""),
            os.environ.get("LINDUU_USERNAME", ""),
            os.environ.get("LINDUU_US_USERNAME", ""),
            os.environ.get("GNOXX_USERNAME", ""),
            os.environ.get("JUSTLO_FR_USERNAME", ""),
        )
        if name and name.strip()
    }

# Inject the HTML straight into the React-controlled chameleon textarea in ONE
# shot: native value setter + a single 'input' event so React picks it up without
# Playwright's focus/clear/type/verify sequence.
_PASTE_HTML_JS = """(payload) => {
  const ta = document.querySelector("textarea[placeholder*='HTML-Quellcode']");
  if (!ta) return false;
  const setter = Object.getOwnPropertyDescriptor(
    window.HTMLTextAreaElement.prototype, 'value').set;
  setter.call(ta, payload);
  ta.dispatchEvent(new Event('input', { bubbles: true }));
  return true;
}"""

# Chameleon's FR extractor expects the newer French moderation markup
# (``#chatconversations`` with ``chat-text-left/right`` bubbles), while
# justlo.fr currently serves the same ExtJS grid used by Justlo/Linduu. Build a
# temporary compatibility subtree from that real grid before serialization so
# the FR extractor receives the actual transcript instead of zero messages.
_PREPARE_FR_CHAMELEON_HTML_JS = r"""(selectors) => {
  document.getElementById('__zenox_fr_chameleon_adapter')?.remove();

  const clean = (value) => (value || '').replace(/\s+/g, ' ').trim();
  const root = document.createElement('section');
  root.id = '__zenox_fr_chameleon_adapter';
  root.style.display = 'none';

  const clientName = clean(document.querySelector(selectors.client)?.textContent);
  const fakeName = clean(document.querySelector(selectors.fake)?.textContent);

  const left = document.createElement('div');
  left.id = 'leftbox';
  const realUsername = document.createElement('span');
  realUsername.id = 'realusername';
  realUsername.textContent = clientName;
  left.appendChild(realUsername);

  const right = document.createElement('div');
  right.id = 'rightsidebox';
  const fakeInput = document.createElement('input');
  fakeInput.id = 'dbfake_username_full';
  fakeInput.value = fakeName;
  fakeInput.setAttribute('value', fakeName);
  const fakeUsername = document.createElement('span');
  fakeUsername.id = 'fakeusername';
  fakeUsername.textContent = fakeName;
  right.append(fakeInput, fakeUsername);

  const conversation = document.createElement('div');
  conversation.id = 'chatconversations';
  const records = [];
  document.querySelectorAll('[id^="gridview-"][id$="-body"]').forEach((body) => {
    body.querySelectorAll(':scope > tr.x-grid-data-row').forEach((header) => {
      const side = header.classList.contains('row-user')
        ? 'client'
        : header.classList.contains('row-moderator') ? 'fake' : '';
      if (!side) return;
      const messageRow = header.nextElementSibling;
      if (!messageRow || !messageRow.classList.contains('row-body')) return;
      const text = clean(messageRow.textContent);
      if (!text) return;
      const timestamp = clean(header.children[2]?.textContent);
      records.push({ side, text, timestamp });
    });
  });

  const unique = new Map();
  for (const record of records) {
    unique.set(`${record.side}|${record.timestamp}|${record.text}`, record);
  }
  const ordered = [...unique.values()].sort((leftRecord, rightRecord) =>
    leftRecord.timestamp.localeCompare(rightRecord.timestamp)
  );
  for (const record of ordered) {
    const bubble = document.createElement('div');
    bubble.className = record.side === 'client' ? 'chat-text-left' : 'chat-text-right';
    const message = document.createElement('span');
    message.className = 'next-line';
    message.textContent = record.text;
    const date = document.createElement('span');
    date.className = 'chat-date';
    date.textContent = record.timestamp;
    bubble.append(message, date);
    conversation.appendChild(bubble);
  }

  root.append(left, right, conversation);
  document.body.appendChild(root);
  return { messages: ordered.length, client: !!clientName, fake: !!fakeName };
}"""

_REMOVE_FR_CHAMELEON_HTML_JS = """() => {
  document.getElementById('__zenox_fr_chameleon_adapter')?.remove();
}"""

# The current Justlo FR workspace parses ExtJS, including profiles and tables.
# Adapt the serialized copy so the live console and its controls stay untouched.
_NORMALIZE_JUSTLO_FR_HTML_JS = r"""(html) => {
  const doc = new DOMParser().parseFromString(html, 'text/html');

  for (const [id, color] of [
    ['user-panel-body', 'rgb(204, 204, 255)'],
    ['moderator-user-panel-body', 'rgb(255, 204, 204)'],
  ]) {
    const panel = doc.getElementById(id);
    const username = panel?.querySelector('a.username');
    if (!username?.textContent.trim()) continue;
    // Re-serialize equivalent forms such as rgb(204,204,255) as well.
    panel.style.removeProperty('background-color');
    panel.style.backgroundColor = color;

    // The extractor identifies panels by color, profile link, and gallery
    // link. A profile can have no photos, so use an empty structural marker.
    if (!username.getAttribute('href')?.includes('/community/profile/show/username/')) {
      username.setAttribute('href', '/community/profile/show/username/' + encodeURIComponent(username.textContent.trim()));
    }
    if (!panel.querySelector('a[href*="/images/gallery/"]')) {
      const marker = doc.createElement('a');
      marker.setAttribute('href', '/images/gallery/');
      marker.hidden = true;
      panel.appendChild(marker);
    }
  }

  for (const [gridId, viewId] of [
    ['conversation-grid-body', 'gridview-1055'],
    ['history-grid-body', 'gridview-1068'],
  ]) {
    const view = doc.getElementById(gridId)?.querySelector('.x-grid-view');
    if (!view) continue;
    if (view.id !== viewId) {
      doc.getElementById(viewId)?.removeAttribute('id');
      view.id = viewId;
    }

    for (const [index, row] of [...view.querySelectorAll('tr.x-grid-data-row')].entries()) {
      if (!/^gridview-\d+-record-ext-record-\d+$/.test(row.id)) {
        row.id = `${viewId}-record-ext-record-${index + 1}`;
      }
      const cell = row.cells[2];
      const timestamp = cell?.textContent.trim() || '';
      const local = /^(\d{1,2})[/.](\d{1,2})[/.](\d{4})\s+(\d{2}:\d{2})(?::(\d{2}))?$/.exec(timestamp);
      const iso = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::(\d{2})(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?$/.exec(timestamp);
      if (local) {
        const [, day, month, year, time, seconds] = local;
        cell.textContent = `${year}-${month.padStart(2, '0')}-${day.padStart(2, '0')} ${time}:${seconds || '00'}`;
      } else if (iso) {
        const [, date, time, seconds] = iso;
        cell.textContent = `${date} ${time}:${seconds || '00'}`;
      }
    }
  }

  return doc.documentElement.outerHTML;
}"""


# ── Config ─────────────────────────────────────────────────────────────────────

@dataclass
class JustloConfig:
    platform: str = "Justlo"
    cdp_url:  str = "http://127.0.0.1:9229"
    profile:  str = "justlo"              # Chrome profile dir under profiles/
    tab1_pattern: str = "justlo"          # matches justlo.de AND mod.justlo.de
    tab2_pattern: str = "chamaleon-ai"    # substring matched against the chameleon tab URL

    # ── mod-site login flow ──────────────────────────────────────────────────
    # justlo and linduu land on the SAME ExtJS console but log in differently:
    #   justlo — mod.justlo.de opens a `#login` MODAL via a header 'Login' link.
    #   linduu — a dedicated login PAGE (login_url); no modal, and 'Mod' lives in
    #            a 'Mehr' dropdown so the console is reached by URL (console_via_goto).
    tab1_url: str = "https://mod.justlo.de"                 # entry / landing URL
    login_url: str = ""                                     # dedicated login page (linduu); "" = use tab1_url + modal
    mod_url:  str = "https://mod.justlo.de/community-mod/"    # the ExtJS console URL
    console_via_goto: bool = False                          # reach console by URL instead of clicking 'Mod'
    username: str = ""                                       # #login input[name='username']
    password: str = ""                                       # #login input[name='password']

    # ── chameleon AI (shared) ───────────────────────────────────────────────
    chameleon_email:    str = ""
    chameleon_password: str = ""
    chameleon_chat:     str = "Justlo/Linduu DE"
    chameleon_workspace_tab: str = "Extractor"
    chameleon_html_adapter: str = ""
    additional_instructions: str = ""
    # Chameleon can render more than one translated answer card.  The
    # Justlo-family bot used to hard-code ``Antwort (Deutsch)``; platform
    # variants can now name the card that is actually reviewed and sent.
    reply_language_labels: tuple[str, ...] = ("Antwort (Deutsch)",)
    # Legacy German Justlo-family queues use ASA 2/3 as nudge-only tasks.
    # Platform variants without that rule keep the normal reply workflow.
    asa_2_3_nudge_enabled: bool = True

    # ── justlo-specific selectors ────────────────────────────────────────────
    # landing page / login modal (`#login` form is unique to the logged-out page)
    sel_login_link: str = "a:has-text('Login')"
    sel_login_user: str = "#login input[name='username']"
    sel_login_pass: str = "#login input[name='password']"
    sel_login_btn:  str = "#login input[type='submit'][value='Einloggen']"
    # community home -> console
    # Some variants hide the mod link behind a separate navbar control (the
    # eye button on Justlo FR).  ``{username}`` is expanded at runtime.
    sel_mod_menu_btn: str = ""
    sel_mod_link:   str = "a[href*='community-mod']"
    # ExtJS moderation console
    sel_play_btn:   str = "#buttonTbPlay"
    sel_pause_btn:  str = "#buttonTbStop"
    sel_transfer_btn: str = "#buttonTbForward"          # 'Übergeben' (hand dialog to another moderator)
    sel_skip_btn:   str = "#buttonTbSkip"                # 'Überspringen' — fallback when the transfer popup has no one else to pick
    sel_textarea:   str = "textarea[name='message']"     # #textarea-1056-inputEl
    sel_send_btn:   str = "#button-1059"                 # 'Abschicken'
    sel_anstupsen_btn: str = "#button-1060"              # 'Anstupsen' (ASA 2 / ASA 3 nudge)
    # A loaded dialog fills the client (Kunde) panel with a REAL member; when the
    # console is idle the panel is blank (empty username link, age shows '(NaN)').
    # So a non-empty client username — NOT a message-grid row — marks a live dialog
    # (a FASA first-contact has a client but zero message rows).
    sel_client_username: str = "#user-panel a.username"           # the client (Kunde)
    sel_fake_username:   str = "#moderator-user-panel a.username"  # the fake account
    sel_queue_message:   str = "#queue-message"                   # FASA / queue task line
    # ``gridview-1055-body`` is an ExtJS-generated id and can shift when the
    # console creates components in a different order.  ``conversation-grid-body``
    # is the stable component id shared by Linduu, Linduu US, Gnoxx and Justlo FR.
    # Keep the generated selector only as a compatibility fallback for older
    # console builds. The grid is empty on a FASA/ASA queue task.
    sel_conv_grid:  str = "#conversation-grid-body, #gridview-1055-body"
    sel_conv_root:  str = "#panel-1012-body"             # serialized to chameleon (profiles + convo)


# ── Bot ────────────────────────────────────────────────────────────────────────

_PHASE_LABELS = {
    PAGE_LOGIN:     "LOGIN (logged out)",
    PAGE_COMMUNITY: "COMMUNITY (not in console yet)",
    PAGE_CHAT:      "IN A CONVERSATION",
    PAGE_WAITING:   "CONSOLE — WAITING FOR DIALOG",
    PAGE_UNKNOWN:   "UNKNOWN / stray page",
}


class JustloBot:
    def __init__(self, config: JustloConfig):
        self.cfg = apply_bot_workspace(config)
        self._last_phase = None   # last logged phase, so we only log on change
        self._last_sig   = None   # signature of the last conversation we handled

    def log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        print(f"[{ts}][{self.cfg.platform}] {msg}", flush=True)

    async def _wait_while_paused(self):
        flag = pause_flag_path(self.cfg.platform)
        if not flag.exists():
            return
        self.log("[PAUSE] Paused — waiting for resume...")
        await report_status(self.cfg.platform, "paused", "Paused from the dashboard", checkpoint="paused")
        while flag.exists():
            await asyncio.sleep(1)
        self.log("[PAUSE] Resumed — continuing.")

    async def _detect_phase(self, tab1, *, force_log: bool = False) -> str:
        """Classify tab1's phase and log it whenever it changes."""
        await self._dismiss_failure_popup(tab1)
        state, url, title = await describe_page(tab1, self.cfg)
        if force_log or state != self._last_phase:
            label = _PHASE_LABELS.get(state, state)
            self.log(f"[PHASE] {label}  |  {title[:60]!r}  {url[:80]}")
            self._last_phase = state
        return state

    # ── Chrome launch ────────────────────────────────────────────────────────

    def _ensure_chrome(self):
        """Make sure a Chrome with the right debugging port is up.

        Connects to an existing Chrome over CDP; if nothing is listening we launch
        a visible Chrome (per-platform profile) so the user can watch and finish
        any manual step (e.g. a captcha) if one ever appears.
        """
        port = int(self.cfg.cdp_url.rsplit(":", 1)[-1])
        if is_cdp_ready(port):
            self.log(f"Chrome already running on port {port}.")
            return

        base_dir = Path(__file__).resolve().parent.parent
        profile  = str(base_dir / "profiles" / self.cfg.profile)
        self.log(f"No Chrome on port {port} — launching a visible one (profile: {profile})...")
        try:
            start_chrome(profile, port)
        except FileNotFoundError as e:
            self.log(f"[ERROR] {e}")
            sys.exit(0)

        if wait_for_cdp(port, timeout=30):
            self.log(f"Chrome ready on port {port}.")
        else:
            self.log(f"[ERROR] Chrome did not come up on port {port} after 30s.")
            sys.exit(0)

    # ── Page / tab helpers ──────────────────────────────────────────────────

    async def _resolve_tabs(self, context, retries: int = TAB_MAX_RETRIES):
        """Re-query both tabs from the live context, matched by URL substring."""
        tab2_pattern = self.cfg.tab2_pattern
        for attempt in range(retries):
            pages = context.pages
            self.log(f"Tab search (attempt {attempt + 1}/{retries}) — {len(pages)} page(s) open.")
            tab1 = await self._select_platform_tab(context, close_duplicates=True)
            tab2 = next((p for p in pages if tab2_pattern in p.url), None)
            if tab1 and tab2:
                self.log(f"  Tab1 OK -> {tab1.url[:80]}")
                self.log(f"  Tab2 OK -> {tab2.url[:80]}")
                return tab1, tab2

            missing = []
            if not tab1:
                missing.append(f"tab1 (pattern: '{self.cfg.tab1_pattern}')")
            if not tab2:
                missing.append(f"tab2 (pattern: '{tab2_pattern}')")
            self.log(f"[WARN] Not found: {', '.join(missing)}")
            for p in pages:
                self.log(f"  open tab -> {p.url[:100]}")

            if attempt < retries - 1:
                self.log(f"[WARN] Retrying in {TAB_RETRY_DELAY}s...")
                await asyncio.sleep(TAB_RETRY_DELAY)

        self.log(f"[ERROR] Could not find required tabs after {retries} attempts.")
        return None, None

    async def _select_platform_tab(self, context, *, close_duplicates: bool = False):
        """Choose the one authoritative Justlo-family tab.

        ``Alter Mod`` can open the moderation console in a new tab while the
        community page remains open. A plain hostname match then sometimes
        selects the community page for scraping, producing an empty Chameleon
        conversation. Prefer a real moderation console (and especially one
        with a loaded chat), then close the redundant platform tabs.
        """
        matches = [
            page for page in context.pages
            if self.cfg.tab1_pattern.casefold() in page.url.casefold()
        ]
        if not matches:
            return None

        ranked = []
        state_rank = {
            PAGE_CHAT: 4,
            PAGE_WAITING: 3,
            PAGE_COMMUNITY: 2,
            PAGE_LOGIN: 1,
            PAGE_UNKNOWN: 0,
        }
        for index, page in enumerate(matches):
            url = page.url.casefold()
            console_url = "community-mod" in url
            try:
                state = await classify_page(page, self.cfg)
            except Exception:
                state = PAGE_UNKNOWN
            ranked.append(((1 if console_url else 0, state_rank.get(state, 0), -index), page))

        ranked.sort(key=lambda item: item[0], reverse=True)
        selected = ranked[0][1]
        if close_duplicates:
            for _, duplicate in ranked[1:]:
                if self.cfg.platform == "Justlo UK" and "community-mod" not in duplicate.url.casefold():
                    continue
                try:
                    self.log(f"Closing duplicate platform tab -> {duplicate.url[:80]}")
                    await duplicate.close()
                except PlaywrightError as error:
                    if _is_fatal(error):
                        raise
                    self.log(f"[WARN] Could not close duplicate platform tab: {error}")
        return selected

    async def _find_or_open_tab(self, context, url_pattern: str):
        if url_pattern == self.cfg.tab1_pattern:
            platform_tab = await self._select_platform_tab(
                context, close_duplicates=True,
            )
            if platform_tab is not None:
                return platform_tab
        for page in context.pages:
            if url_pattern in page.url:
                return page
        return await context.new_page()

    async def _wait_for_page_ready(self, page, state: str = "domcontentloaded", timeout: int = 15_000):
        try:
            await page.wait_for_load_state(state, timeout=timeout)
        except Exception:
            pass

    async def _safe_evaluate(self, page, script: str, arg=None, retries: int = 3) -> str:
        """Evaluate JS, retrying when the execution context is destroyed mid-call."""
        for attempt in range(retries):
            try:
                return await page.evaluate(script, arg)
            except PlaywrightError as e:
                if _is_context_destroyed(e) and attempt < retries - 1:
                    self.log(
                        f"[WARN] Execution context destroyed — waiting for page to "
                        f"stabilize (attempt {attempt + 1}/{retries - 1})"
                    )
                    await self._wait_for_page_ready(page, "domcontentloaded", 10_000)
                    await asyncio.sleep(2)
                else:
                    raise
        return ""

    # ── Chameleon (tab2) helpers ─────────────────────────────────────────────

    async def _is_chameleon_broken(self, tab2) -> bool:
        try:
            if "AgentWorkspace" not in tab2.url:
                return True
            zum_login = tab2.locator("button", has_text="Zum Login")
            return await zum_login.count() > 0
        except PlaywrightError as e:
            if _is_fatal(e):
                raise
            return False

    async def _fix_chameleon_only(self, tab2):
        self.log("[RECOVERY] Chameleon tab not on workspace — running fix...")
        await login_chameleon(
            tab2, self.cfg.chameleon_email, self.cfg.chameleon_password,
            self.cfg.platform, self.cfg.chameleon_chat,
        )
        await self._ensure_chat_selected(tab2)
        await self._ensure_extractor_tab_active(tab2)
        self.log("[RECOVERY] Chameleon fix done.")

    async def _is_chat_selected(self, tab2) -> bool:
        try:
            combobox = tab2.locator(_SEL_COMBOBOX)
            if await combobox.count() == 0:
                return False
            combo_text = (await combobox.first.inner_text()).strip()
            if chat_not_selected(combo_text):
                return False
            # Not just "some chat" — it must be OUR chat. Otherwise a stale/wrong
            # selection (e.g. a reload-race fallback pick) looks "fine" forever.
            return self.cfg.chameleon_chat.casefold() == combo_text.casefold()
        except PlaywrightError as e:
            if _is_fatal(e):
                raise
            return False

    async def _ensure_chat_selected(self, tab2) -> bool:
        if await self._is_chat_selected(tab2):
            return True
        chat = self.cfg.chameleon_chat
        self.log(f"[RECOVERY] Stuck on select screen — picking chat '{chat}'...")
        try:
            combobox = tab2.locator(_SEL_COMBOBOX)
            await combobox.first.click()
            await asyncio.sleep(0.5)
            option = tab2.get_by_role("option", name=chat, exact=True)
            try:
                await option.wait_for(state="visible", timeout=10_000)
                await option.first.click()
            except Exception:
                self.log(
                    f"[RECOVERY] Exact chat '{chat}' was not found — refusing "
                    "to select a different chat."
                )
                try:
                    await tab2.keyboard.press("Escape")
                except Exception:
                    pass
            await asyncio.sleep(1.5)
        except PlaywrightError as e:
            if _is_fatal(e):
                raise
            self.log(f"[WARN] Could not select chat: {e}")
            return False
        selected = await self._is_chat_selected(tab2)
        self.log(f"[RECOVERY] Chat selection {'OK' if selected else 'STILL STUCK'}.")
        return selected

    async def _ensure_extractor_tab_active(self, tab2) -> bool:
        try:
            tab_name = self.cfg.chameleon_workspace_tab or "Extractor"
            btn = await chameleon_extractor_tab(tab2, self.cfg.platform, tab_name)
            us_workspace = self.cfg.platform in {"Justlo US", "Justlo UK", "Linduu US"}
            try:
                await btn.wait_for(state="visible", timeout=5_000 if us_workspace else 15_000)
            except PlaywrightTimeout:
                available = await tab2.get_by_role("tab").all_text_contents()
                self.log(f"[WARN] Chameleon tab '{tab_name}' unavailable; available tabs: {available}")
                return False

            if await btn.get_attribute("data-state") != "active":
                await btn.click()
                await asyncio.sleep(0.5)
            active = await btn.get_attribute("data-state") == "active"
            if active and (us_workspace or self.cfg.platform == "Linduu"):
                await tab2.locator(_SEL_HTML_TEXTAREA).wait_for(state="visible", timeout=15_000)
                await tab2.locator(_SEL_EXTRACT_BTN).wait_for(state="visible", timeout=15_000)
            return active
        except PlaywrightError as e:
            if _is_fatal(e):
                raise
            self.log(f"[WARN] Could not activate extractor tab: {e}")
            return False

    async def _paste_and_extract(self, tab2, html: str):
        if not await self._ensure_chat_selected(tab2):
            raise RuntimeError(f"Wrong Chameleon chat; expected '{self.cfg.chameleon_chat}'")
        self.log(f"Switching to extractor tab and pasting {len(html):,} chars of HTML...")
        await report_status(
            self.cfg.platform, "extracting",
            f"Pasting and extracting {len(html):,} HTML characters",
            checkpoint="scraping_html",
        )
        await self._wait_for_page_ready(tab2, "domcontentloaded")
        if not await self._ensure_extractor_tab_active(tab2):
            raise RuntimeError("Chameleon extractor is unavailable; HTML was not submitted")

        textarea = tab2.locator(_SEL_HTML_TEXTAREA)
        self.log("Waiting for HTML textarea to be visible...")
        # Selecting a newly renamed Chameleon chat remounts its workspace.
        # A cold/restarted browser can take more than 15 seconds to expose the
        # textarea even though the correct chat and tab are already selected.
        await textarea.wait_for(state="visible", timeout=30_000)
        self.log("Textarea ready — injecting HTML...")
        await textarea.click()
        ok = await tab2.evaluate(_PASTE_HTML_JS, html)
        if not ok:
            self.log("[WARN] HTML textarea vanished before inject — falling back to fill().")
            await textarea.fill(html)
        await asyncio.sleep(0.3)
        self.log("Clicking 'Daten extrahieren'...")
        await tab2.locator(_SEL_EXTRACT_BTN).click()
        self.log("Extraction triggered — waiting for 'Generate Reply' button...")
        await tab2.locator(_SEL_GEN_BTN).wait_for(
            state="visible", timeout=EXTRACT_TIMEOUT * 1_000,
        )

    async def _is_first_contact(self, tab2) -> bool:
        try:
            return bool(await self._safe_evaluate(tab2, _IS_FIRST_CONTACT_JS))
        except PlaywrightError as e:
            if _is_fatal(e):
                raise
            self.log(f"[WARN] Could not check for First Contact: {e}")
            return False

    async def _get_chameleon_reply(self, tab2) -> str:
        labels = tuple(
            label.strip()
            for label in self.cfg.reply_language_labels
            if label and label.strip()
        )
        if not labels:
            labels = ("Antwort (Deutsch)",)
        return await self._safe_evaluate(tab2, _GET_CONFIGURED_REPLY_JS, list(labels))

    async def _generate_reply(self, tab2, regeneration_instruction: str = "") -> str:
        if not await self._is_chat_selected(tab2):
            raise RuntimeError("Chameleon workspace changed after extraction; refusing mismatched reply generation")
        old_reply = await self._get_chameleon_reply(tab2)
        gen_btn   = tab2.locator(_SEL_GEN_BTN)
        self.log(f"Waiting up to {EXTRACT_TIMEOUT}s for 'Generate Reply' button...")
        await gen_btn.wait_for(state="visible", timeout=EXTRACT_TIMEOUT * 1_000)
        self.log("'Generate Reply' button visible — clicking...")
        instruction = "\n".join(filter(None, (
            (self.cfg.additional_instructions or "").strip(),
            regeneration_instruction.strip(),
        )))
        try:
            instr = tab2.locator(_SEL_INSTRUCTIONS).first
            if instruction:
                await instr.wait_for(state="visible", timeout=10_000)
            if await instr.count() > 0:
                await instr.fill(instruction)
                if instruction:
                    inserted = (await instr.input_value()).strip()
                    if inserted != instruction.strip():
                        raise RuntimeError("Chameleon did not retain the requested instruction")
                    self.log(f"Chameleon Zusatzanweisungen set: {instruction}")
        except PlaywrightError as e:
            if _is_fatal(e):
                raise
            if instruction:
                raise RuntimeError(
                    "Could not fill Chameleon's 'Zusatzanweisungen (optional)' field"
                ) from e
            self.log(f"[WARN] Could not fill additional instructions: {e}")

        # Chameleon can refuse to produce a reply in three ways:
        #  - its quality check shows "Keine sichere Antwort erstellt"
        #  - it flags the request as needing a human ("... muss MANUELL
        #    beantwortet werden", e.g. an outing/doxxing attempt)
        #  - its backend just fails outright ("Fehler: SERVER_ERROR" /
        #    "Interner Fehler. Bitte erneut versuchen.")
        # Quality rejections are regenerated until a real reply appears.
        # Manual-review and backend errors retain their three-attempt cap.
        max_non_quality_failures = 3
        attempt = 0
        non_quality_failures = 0
        retry_count = 0
        last_warning = ""
        while True:
            attempt += 1
            await report_status(
                self.cfg.platform, "generating", f"Generating reply (attempt {attempt})",
                retry_count=retry_count, warning=last_warning, checkpoint="generating",
            )
            if attempt > 1:
                await gen_btn.wait_for(state="visible", timeout=EXTRACT_TIMEOUT * 1_000)
            await gen_btn.scroll_into_view_if_needed()
            await gen_btn.click()
            self.log(f"'Generate Reply' clicked (attempt {attempt}) — "
                     f"polling for AI response (timeout: {GENERATE_TIMEOUT}s)...")

            t_start       = asyncio.get_event_loop().time()
            last_progress = 0.0
            deadline      = t_start + GENERATE_TIMEOUT
            quality_failed = False
            manual_review = False
            server_error  = False
            server_error_text = ""

            while asyncio.get_event_loop().time() < deadline:
                try:
                    reply = await self._get_chameleon_reply(tab2)
                    if reply and reply != old_reply:
                        elapsed = asyncio.get_event_loop().time() - t_start
                        self.log(f"AI reply received in {elapsed:.1f}s: {reply[:80]}{'...' if len(reply) > 80 else ''}")
                        return reply

                    if await self._safe_evaluate(tab2, _GET_QUALITY_FAILURE_JS):
                        quality_failed = True
                        break

                    if await self._safe_evaluate(tab2, _GET_MANUAL_REVIEW_JS):
                        manual_review = True
                        break

                    server_error_text = await self._safe_evaluate(tab2, _GET_SERVER_ERROR_JS)
                    if server_error_text:
                        server_error = True
                        break
                except PlaywrightError as e:
                    if _is_fatal(e):
                        raise
                    self.log(f"[WARN] Error polling reply: {e}")

                elapsed = asyncio.get_event_loop().time() - t_start
                if elapsed - last_progress >= 15:
                    self.log(f"Still waiting for AI reply... ({elapsed:.0f}s elapsed, {GENERATE_TIMEOUT - elapsed:.0f}s remaining)")
                    await report_status(
                        self.cfg.platform, "generating", f"Waiting for Chameleon ({elapsed:.0f}s elapsed)",
                        retry_count=retry_count, warning=last_warning, checkpoint="generating",
                    )
                    last_progress = elapsed
                await asyncio.sleep(1)

            if not quality_failed and not manual_review and not server_error:
                raise RuntimeError(f"Timed out ({GENERATE_TIMEOUT}s) waiting for AI reply.")

            if quality_failed:
                retry_count += 1
                last_warning = "Keine sichere Antwort erstellt"
                self.log(f"[WARN] Quality check rejected the reply (attempt {attempt}): "
                         "'Keine sichere Antwort erstellt' — regenerating until a reply is available.")
                await report_status(
                    self.cfg.platform, "retrying", "Chameleon quality check rejected the reply",
                    retry_count=retry_count, warning=last_warning, checkpoint="generating",
                )
                await asyncio.sleep(2)
                continue
            if manual_review:
                non_quality_failures += 1
                retry_count += 1
                last_warning = "Chameleon requires manual review"
                self.log(f"[WARN] Chameleon flagged this request for manual review "
                         f"({non_quality_failures}/{max_non_quality_failures}) — retrying generation.")
            else:
                non_quality_failures += 1
                retry_count += 1
                last_warning = server_error_text
                self.log(f"[WARN] Chameleon returned an error banner ({server_error_text}) "
                         f"({non_quality_failures}/{max_non_quality_failures}) — retrying generation.")
            await report_status(
                self.cfg.platform, "retrying", "Retrying Chameleon generation",
                retry_count=retry_count, warning=last_warning, checkpoint="generating",
            )
            if non_quality_failures >= max_non_quality_failures:
                raise ManualReviewLimitExceeded(
                    "Chameleon still won't produce a reply after 3 attempts "
                    f"({'manual review' if manual_review else 'server error'})."
                )
            await asyncio.sleep(2)

    async def _get_approved_reply(self, tab1, tab2, reply_type: str = "", last_message: str = "",
                                   customer_message: str = "",
                                   client_profile: dict | None = None, fake_profile: dict | None = None,
                                   messages: list[dict] | None = None,
                                   expected_sig: str = "",
                                   initial_regeneration_instruction: str = "") -> tuple[str, str]:
        """Generate a reply and block on the approval dashboard before it may be
        sent. A rejection regenerates and resubmits until something is approved.
        ApprovalCancelled propagates to the caller (chat closed, or an operator
        clicked Cancel) so it can restart this chat's Chameleon job instead."""
        regeneration_instruction = initial_regeneration_instruction
        while True:
            await report_status(self.cfg.platform, "generating", "Generating a reply", checkpoint="generating")
            reply = await self._generate_reply(tab2, regeneration_instruction)
            regeneration_instruction = ""

            banned = contains_banned_language(reply)
            if banned:
                self.log(f"[GUARD] Reply contained banned language ('{banned}') — discarding, never shown, regenerating.")
                await report_status(self.cfg.platform, "recovering", f"blocked reply containing '{banned}'")
                continue

            self.log(f"Reply generated — awaiting approval: {reply[:80]}{'...' if len(reply) > 80 else ''}")
            approved, final_text, req_id = await request_approval(
                self.cfg.platform, reply,
                reply_type=reply_type,
                conversation_key=expected_sig,
                context=f"Chameleon workspace: {self.cfg.chameleon_chat}",
                last_message=last_message,
                customer_message=customer_message,
                client_profile=client_profile, fake_profile=fake_profile,
                messages=messages,
                chat_still_active=lambda: self._approval_chat_still_active(tab1, expected_sig),
            )
            if approved:
                self.log(f"[APPROVAL] Approved{' with edits' if final_text != reply else ''}.")
                return final_text, req_id
            regeneration_instruction = final_text or ""
            self.log("[APPROVAL] Rejected — regenerating a new reply...")

    # ── justlo (tab1) helpers ─────────────────────────────────────────────────

    async def _get_tab1_html(self, tab1) -> str:
        self.log("Capturing conversation HTML...")
        await report_status(
            self.cfg.platform, "extracting", "Scraping fresh conversation HTML",
            checkpoint="scraping_html",
        )
        t0 = asyncio.get_event_loop().time()
        # Use the supplied extension's Full Page mode exactly: no selector means
        # serialize document.body and wrap it in <html>...</html>. Passing the
        # workspace selector here produced a bare subtree, so the bot's capture
        # could never match HTML copied by the extension's Full Page button.
        # ExtJS renders the pending row first and hydrates the conversation
        # history immediately afterwards. Wait for the row set to settle so a
        # launch-time capture cannot hand Chameleon an empty history shell.
        previous_rows = -1
        stable_samples = 0
        for _ in range(10):
            rows = await tab1.evaluate(
                """() => Array.from(document.querySelectorAll('[role="row"]'))
                    .filter((row) => row.offsetParent !== null).length"""
            )
            if rows > 0 and rows == previous_rows:
                stable_samples += 1
                if stable_samples >= 2:
                    break
            else:
                stable_samples = 0
            previous_rows = rows
            await asyncio.sleep(0.25)
        await _wait_for_scrape_layout(tab1)
        adapter = getattr(self.cfg, "chameleon_html_adapter", "")
        if adapter == "fr_extjs":
            legacy_adapter = await self._safe_evaluate(
                tab1,
                _PREPARE_FR_CHAMELEON_HTML_JS,
                {
                    "client": self.cfg.sel_client_username,
                    "fake": self.cfg.sel_fake_username,
                },
            )
            self.log(
                "FR Chameleon adapter prepared "
                f"{int((legacy_adapter or {}).get('messages', 0))} conversation messages."
            )
        try:
            html = await self._safe_evaluate(tab1, _HTML_SERIALIZER_JS)
        finally:
            if adapter == "fr_extjs":
                await self._safe_evaluate(tab1, _REMOVE_FR_CHAMELEON_HTML_JS)
        if html and adapter == "justlo_fr_extjs":
            html = await self._safe_evaluate(tab1, _NORMALIZE_JUSTLO_FR_HTML_JS, html)
        elapsed = asyncio.get_event_loop().time() - t0
        if html:
            self.log(f"HTML captured: {len(html):,} chars in {elapsed:.1f}s.")
        else:
            self.log(f"[WARN] HTML capture returned empty string after {elapsed:.1f}s!")
        return html

    async def _conversation_sig(self, tab1) -> str:
        """Fingerprint the loaded dialog so we handle each one exactly once.

        The console keeps rendering the client/fake panels and an (often empty)
        message grid, so 'something is on screen' can't tell a NEW dialog from the
        one we just answered. The client member, the fake account, the queue/FASA
        task line AND the pending-message grid ('Unterhaltung', sel_conv_grid —
        empty on a FASA, one row holding the latest unanswered client message
        otherwise) together change when a new dialog — or a new message on the
        SAME client/fake pairing — is fed in, so we hash all four. Without the
        grid content, two different dialogs that happen to share the same
        client/fake/queue text (e.g. the same client messaging again with no
        queue label) would hash identically and the second one would silently
        never be processed. Returns '' when the panels are blank (the waiting room).
        """
        try:
            return (await tab1.evaluate(
                """(s) => {
                    const t = (sel) => {
                        const el = document.querySelector(sel);
                        return el ? (el.textContent || '').trim() : '';
                    };
                    const client = t(s.client);
                    if (!client) return '';   // waiting room — no client loaded
                    const grid = document.querySelector(s.convGrid);
                    const rows = grid ? Array.from(grid.querySelectorAll('.x-grid-row')) : [];
                    const gridText = rows.map(r => (r.textContent || '').trim()).join('~');
                    return [client, t(s.fake), t(s.queue), gridText].join('|');
                }""",
                {"client":   self.cfg.sel_client_username,
                 "fake":     self.cfg.sel_fake_username,
                 "queue":    self.cfg.sel_queue_message,
                 "convGrid": self.cfg.sel_conv_grid},
            ) or "").strip()
        except PlaywrightError as e:
            if _is_fatal(e):
                raise
            return ""

    async def _wait_for_dialog(self, tab1) -> str:
        """Wait in the running console until a NEW conversation appears.

        The UI always shows a conversation (fake account + client), so we don't
        just wait for 'a dialog' — we wait until the visible conversation differs
        from the last one we handled (self._last_sig). Returns PAGE_CHAT when a
        fresh conversation is on screen. If tab1 drifts off the console (logged
        out / community / stray page) it recovers by re-running login_justlo() and
        keeps waiting. Per the workflow it never presses 'Überspringen' — it only
        waits for the next conversation to arrive on its own.
        """
        self.log("Console running — waiting for a new conversation...")
        await report_status(self.cfg.platform, "waiting", "Waiting for a conversation", checkpoint="waiting")
        t_start     = asyncio.get_event_loop().time()
        last_report = t_start
        last_recover = t_start
        last_replay = t_start
        while True:
            await self._wait_while_paused()
            state = await self._detect_phase(tab1)
            if state == PAGE_CHAT:
                sig = await self._conversation_sig(tab1)
                if sig and sig != self._last_sig:
                    self.log(f"New conversation! (waited {asyncio.get_event_loop().time() - t_start:.0f}s)")
                    await report_status(self.cfg.platform, "chat_detected")
                    return PAGE_CHAT
                # Same conversation we already handled (or nothing loaded yet) —
                # keep waiting for the next one; do NOT skip.
            elif state == PAGE_WAITING:
                # ExtJS's authoritative scanner state is the Pause button: when
                # it is disabled/unavailable, Play is enabled and must be clicked.
                # Check every poll so a stopped scanner is recovered immediately,
                # not only after the old 90-second recovery interval.
                await press_play(tab1, self.cfg, f"[{self.cfg.platform}] ")
            if state == PAGE_LOGIN:
                return PAGE_LOGIN

            now = asyncio.get_event_loop().time()
            if state in (PAGE_UNKNOWN, PAGE_COMMUNITY) and now - last_recover >= UNKNOWN_RECOVER_INTERVAL:
                self.log("[RECOVERY] Off the console while waiting — re-opening the console...")
                await go_console(tab1, self.cfg, self.cfg.platform)
                last_recover = now
                last_replay = now
            elif state == PAGE_WAITING and now - last_replay >= WAITING_REPLAY_INTERVAL:
                # The scanner can stall after a dialog ends, so re-press Play.
                # Reload only if Play cannot be found/clicked: reloading directly
                # after a successful click cancels the scanner we just started.
                self.log(f"[RECOVERY] No dialog after {WAITING_REPLAY_INTERVAL}s — re-pressing Play...")
                play_found = await press_play(tab1, self.cfg, f"[{self.cfg.platform}] ")
                if not play_found:
                    self.log("[RECOVERY] Play unavailable — reloading the console once...")
                    try:
                        await tab1.reload(wait_until="domcontentloaded", timeout=30_000)
                        await press_play(tab1, self.cfg, f"[{self.cfg.platform}] ")
                    except PlaywrightError as e:
                        if _is_fatal(e):
                            raise
                        self.log(f"[WARN] Console reload failed: {e}")
                last_replay = now
                last_report = now
            elif now - last_report >= 30:
                self.log(f"Still waiting for a dialog... ({now - t_start:.0f}s)")
                await report_status(self.cfg.platform, "waiting", "Waiting for a conversation", checkpoint="waiting")
                last_report = now
            await asyncio.sleep(POLL_INTERVAL)

    async def _nudge_message_box(self, tab1):
        """Make the ExtJS message field re-evaluate so the send button enables.

        ExtJS validates the reply box from its own input handlers; fill() sets the
        value but may not fire every event the component listens for, so we click
        the field, press End (a real key event that doesn't change the text), then
        dispatch the synthetic input/change/keyup/keydown events for good measure.
        """
        try:
            textarea = tab1.locator(self.cfg.sel_textarea)
            await textarea.click()
            await textarea.press("End")
            await tab1.evaluate(
                """(sel) => {
                    const el = document.querySelector(sel);
                    if (!el) return;
                    for (const type of ['input', 'change', 'keyup', 'keydown']) {
                        el.dispatchEvent(new Event(type, { bubbles: true }));
                    }
                }""",
                self.cfg.sel_textarea,
            )
        except PlaywrightError as e:
            if _is_fatal(e):
                raise
            self.log(f"[WARN] Could not nudge the message box: {e}")

    async def _message_box_empty(self, tab1) -> bool:
        """True when the message field is empty — used to confirm a send landed
        (ExtJS clears the box after 'Abschicken')."""
        try:
            val = await tab1.eval_on_selector(
                self.cfg.sel_textarea, "el => (el.value || '').trim()"
            )
            return val == ""
        except PlaywrightError as e:
            if _is_fatal(e):
                raise
            return False

    async def _dismiss_failure_popup(self, tab1, *, timeout: int = 0) -> bool:
        """Dismiss the moderation console's blocking ``Failure`` message box.

        The console can raise this after a rejected send (most commonly its
        minimum-10-character validation).  Leaving the ExtJS message box open
        blocks every subsequent click, so detect it independently of generated
        component ids, press its exact OK control, and verify that it closed.
        """
        dialog = tab1.locator(_SEL_FAILURE_POPUP).last
        try:
            if timeout:
                await dialog.wait_for(state="visible", timeout=timeout)
            elif await dialog.count() == 0:
                return False

            text = (await dialog.inner_text()).strip()
            if not (
                re.search(r"\bFailure\b", text, re.IGNORECASE)
                or "mindestens 10 Zeichen" in text
            ):
                return False

            ok_inner = dialog.locator('span.x-btn-inner:text-is("OK")').last
            await ok_inner.wait_for(state="visible", timeout=3_000)
            ok_button = ok_inner.locator('xpath=ancestor::a[@role="button"][1]')
            await ok_button.click(force=True, timeout=3_000)
            await dialog.wait_for(state="hidden", timeout=3_000)
            self.log("[RECOVERY] Failure popup detected and dismissed with OK.")
            return True
        except PlaywrightTimeout:
            # A zero/short timeout is also used as a cheap popup probe.
            return False
        except PlaywrightError as e:
            if _is_fatal(e):
                raise
            self.log(f"[WARN] Could not dismiss the Failure popup: {e}")
            return False

    async def _is_asa_nudge(self, tab1) -> bool:
        """True when the queue task is an ASA 2 / ASA 3 follow-up.

        Those are answered with a nudge ('Anstupsen'), not a written reply, so the
        caller skips the whole chameleon step and just waits for the next dialog.
        """
        if not self.cfg.asa_2_3_nudge_enabled:
            return False
        try:
            txt = await tab1.evaluate(
                "(s) => { const el = document.querySelector(s);"
                " return el ? (el.textContent || '').trim() : ''; }",
                self.cfg.sel_queue_message,
            )
        except PlaywrightError as e:
            if _is_fatal(e):
                raise
            return False
        return bool(_ASA_NUDGE_RE.search(txt or ""))

    async def _queue_task_type(self, tab1) -> str:
        """Fallback classification from the platform queue label."""
        try:
            txt = await tab1.evaluate(
                "(s) => { const el = document.querySelector(s);"
                " return el ? (el.textContent || '').trim() : ''; }",
                self.cfg.sel_queue_message,
            )
        except PlaywrightError as e:
            if _is_fatal(e):
                raise
            txt = ""
        return "ASA Follow-up" if _ASA_ANY_RE.search(txt or "") else "DIA"

    async def _chameleon_reply_type(self, tab2) -> str:
        """Read Chameleon's authoritative Erkannt message-type badge."""
        try:
            reply_type = await self._safe_evaluate(tab2, _GET_CHAMELEON_REPLY_TYPE_JS)
        except PlaywrightError as e:
            if _is_fatal(e):
                raise
            self.log(f"[WARN] Could not read Chameleon message type: {e}")
            return ""
        if reply_type in {"ASA Follow-up", "DIA"}:
            self.log(f"Chameleon detected message type: {reply_type}")
            return reply_type
        return ""

    async def _click_anstupsen(self, tab1):
        """Press 'Anstupsen' to nudge the client (used for ASA 2 / ASA 3)."""
        await self._wait_while_paused()
        self.log("[ASA] ASA 2/3 reminder — clicking 'Anstupsen' (no reply generated).")
        btn = tab1.locator(self.cfg.sel_anstupsen_btn)
        await btn.scroll_into_view_if_needed()
        await btn.click()
        await asyncio.sleep(2)

    async def _confirm_skip_dialog(self, tab1, *, wait: bool = True) -> bool:
        """Click ``Ja`` in the visible Überspringen confirmation dialog."""
        confirm = tab1.locator(_SEL_SKIP_CONFIRM).last
        if wait:
            await confirm.wait_for(state="visible", timeout=10_000)
        elif await confirm.count() == 0 or not await confirm.is_visible():
            return False

        yes_btn = confirm.locator("a[role='button']:has-text('Ja')")
        await yes_btn.first.click()
        await confirm.wait_for(state="hidden", timeout=10_000)
        await asyncio.sleep(1.0)
        return True

    async def _handover_first_contact(self, tab1) -> str | None:
        """Click 'Übergeben' and hand a First Contact dialog to another moderator.

        Opens the transfer popup, picks any name in the list EXCEPT our own
        account (self.cfg.username), and confirms with 'OK'. This keeps the
        console moving on a First Contact instead of stalling on it, so the bot
        never has to sit and wait on a dialog it isn't going to write into.
        Returns ``"transferred"`` after a confirmed handover, ``"skipped"``
        when nobody else is available and Überspringen succeeds, or ``None``
        if the platform action fails.
        """
        await self._wait_while_paused()
        self.log("[FC] Clicking 'Übergeben' to hand the dialog to another moderator...")
        try:
            await tab1.bring_to_front()
            await tab1.locator(self.cfg.sel_transfer_btn).click()

            popup = tab1.locator(_SEL_TRANSFER_POPUP)
            rows = popup.locator(_SEL_TRANSFER_ROWS)
            await rows.first.wait_for(state="visible", timeout=10_000)

            names = await tab1.evaluate(_GET_TRANSFER_NAMES_JS)
            own = self.cfg.username
            excluded_accounts = _transfer_excluded_accounts(own)
            candidates = [
                i for i, name in enumerate(names)
                if name and name.strip().casefold() not in excluded_accounts
            ]

            if not candidates:
                self.log("[WARN] No eligible moderator in the transfer popup — "
                         "closing popup and pressing 'Überspringen' instead.")
                cancel_btn = popup.locator("a[role='button']:has-text('Abbrechen')")
                if await cancel_btn.count() > 0:
                    await cancel_btn.first.click()
                    await asyncio.sleep(0.5)
                await tab1.locator(self.cfg.sel_skip_btn).click()

                # Überspringen is not complete until its confirmation window
                # is accepted. Do not reset Chameleon or report waiting while
                # the modal is still holding the current conversation open.
                await self._confirm_skip_dialog(tab1)
                return "skipped"

            pick = random.choice(candidates)
            self.log(f"[FC] Handing dialog to '{names[pick]}' "
                     "(excluding all Justlo-family bot accounts).")
            await rows.nth(pick).click()
            await asyncio.sleep(0.3)

            ok_btn = popup.locator("a[role='button']:has-text('OK')")
            await ok_btn.first.click()
            await asyncio.sleep(1.5)
            return "transferred"
        except PlaywrightError as e:
            if _is_fatal(e):
                raise
            self.log(f"[WARN] Handover failed: {e}")
            return None

    async def _run_fc_exit_workflow(self, tab1, tab2, sig) -> str:
        """Transfer/skip the current dialog, reset Chameleon, then wait again.

        This is the single exit path used both for Chameleon-detected First
        Contacts and for the dashboard's Transfer / Skip action.
        """
        result = await self._handover_first_contact(tab1)
        if result is None:
            raise RuntimeError("Übergeben/Überspringen did not complete")

        await tab2.reload()
        await self._wait_for_page_ready(tab2, "domcontentloaded")
        # Reload is a React SPA remount — domcontentloaded fires long before
        # the combobox exists, so give it a moment to hydrate.
        try:
            await tab2.locator(_SEL_COMBOBOX).first.wait_for(
                state="visible", timeout=15_000
            )
        except Exception:
            pass
        await self._ensure_chat_selected(tab2)
        await self._ensure_extractor_tab_active(tab2)

        # Prevent the wait loop from selecting the same conversation again.
        self._last_sig = sig
        await report_status(
            self.cfg.platform,
            "waiting",
            "Waiting for a conversation",
            checkpoint="waiting",
        )
        self.log(
            "[WAIT] Conversation transferred — waiting for another conversation."
            if result == "transferred"
            else "[WAIT] Conversation skipped — waiting for another conversation."
        )
        return result

    async def _send_reply(self, tab1, reply: str, approval_id: str | None = None):
        await tab1.bring_to_front()
        textarea = tab1.locator(self.cfg.sel_textarea)
        send_cancel_revision = 0
        while True:
            await textarea.click()
            await textarea.fill(reply)
            await self._nudge_message_box(tab1)
            wait = get_send_delay_seconds(self.cfg.platform)
            self.log(f"Reply pasted ({len(reply)} chars) — sending in {wait}s...")
            updated_reply, send_cancel_revision = await wait_for_send_clearance(
                approval_id, self.cfg.platform, wait, send_cancel_revision
            )
            if updated_reply is None:
                break
            reply = updated_reply
            self.log("[APPROVAL] Send cancelled and approved again — re-pasting the latest reply.")
        # A pause toggled during the human-like delay must prevent the send.
        await self._wait_while_paused()

        try:
            send_btn = tab1.locator(self.cfg.sel_send_btn)
            await send_btn.scroll_into_view_if_needed()
            for attempt in range(2):
                await send_btn.click()
                await asyncio.sleep(2)

                # A validation failure is modal. Clear it first, restore the
                # approved text (the console may have blanked the field), then
                # retry once so the bot continues the interrupted send itself.
                rejected = await self._dismiss_failure_popup(tab1, timeout=750)
                if rejected:
                    if attempt == 1 or len(reply.strip()) < 10:
                        raise RuntimeError(
                            "The moderation console rejected the reply with its "
                            "minimum-10-character validation."
                        )
                    self.log("[RECOVERY] Re-pasting the approved reply and retrying send...")
                    await textarea.fill(reply)
                    await self._nudge_message_box(tab1)
                    await asyncio.sleep(1)
                    continue

                if await self._message_box_empty(tab1):
                    break
                if attempt == 1:
                    raise RuntimeError(
                        "Send did not register (message box still holds the reply) — "
                        "the 'Abschicken' button may be disabled by a character counter."
                    )

                self.log("[WARN] Message box not cleared after send — re-nudging and retrying once...")
                await self._nudge_message_box(tab1)
                await asyncio.sleep(1)
        except Exception as e:
            await mark_failed(approval_id, str(e))
            raise
        self.log(f"Sent: {reply[:80]}{'...' if len(reply) > 80 else ''}")
        log_sent_message(self.cfg.platform, reply)
        await mark_sent(approval_id)
        await report_status(self.cfg.platform, "sent", "Reply confirmed sent", checkpoint="sent")

    async def _get_approved_and_send(
        self, tab1, tab2, reply_type: str, extracted: dict, expected_sig: str,
    ) -> tuple[str, str]:
        """Keep post-cancel decisions inside the normal approval workflow."""
        regeneration_instruction = ""
        while True:
            reply, approval_id = await self._get_approved_reply(
                tab1, tab2, reply_type,
                extracted["last_message"], extracted["last_customer_message"],
                extracted["client_profile"], extracted["fake_profile"],
                extracted["messages"], expected_sig=expected_sig,
                initial_regeneration_instruction=regeneration_instruction,
            )
            await report_status(
                self.cfg.platform, "sending",
                "Pasting and sending the approved reply", checkpoint="sending",
            )
            try:
                await self._send_reply(tab1, reply, approval_id)
                return reply, approval_id
            except ApprovalRejected as rejected:
                regeneration_instruction = rejected.instruction
                self.log(
                    "[APPROVAL] Send cancelled, then reply rejected — "
                    "regenerating in Chameleon."
                )

    # ── Error recovery ───────────────────────────────────────────────────────

    async def _chat_still_active(self, tab1) -> bool:
        """True when tab1 is still sitting on a loaded dialog."""
        try:
            state, _url, _title = await describe_page(tab1, self.cfg)
            return state == PAGE_CHAT
        except PlaywrightError as e:
            if _is_fatal(e):
                raise
            return False

    async def _extract_current_conversation(self, tab1, tab2, expected_sig: str) -> dict:
        """Read only a Chameleon result that matches the captured source dialog."""
        for attempt in range(2):
            if not expected_sig or await self._conversation_sig(tab1) != expected_sig:
                raise SourceConversationChanged("Moderation conversation changed before capture")
            await tab1.bring_to_front()
            await self._wait_for_page_ready(tab1)
            identities = await tab1.evaluate(
                """(s) => ({
                    client: (document.querySelector(s.client)?.textContent || '').trim(),
                    fake: (document.querySelector(s.fake)?.textContent || '').trim(),
                    queue: (document.querySelector(s.queue)?.textContent || '').trim(),
                    pendingRows: document.querySelector(s.grid)?.querySelectorAll('.x-grid-data-row').length ?? -1
                })""",
                {"client": self.cfg.sel_client_username, "fake": self.cfg.sel_fake_username,
                 "queue": self.cfg.sel_queue_message, "grid": self.cfg.sel_conv_grid},
            )
            html = await self._get_tab1_html(tab1)
            if not html:
                raise RuntimeError("Moderation console returned empty conversation HTML")
            if await self._conversation_sig(tab1) != expected_sig:
                raise SourceConversationChanged("Moderation conversation changed during capture")

            def validate(extracted: dict) -> None:
                for side in ("fake", "client"):
                    expected = " ".join((identities.get(side) or "").split()).casefold()
                    profile = extracted[f"{side}_profile"]
                    actual = " ".join(str(profile.get("Username") or "").split()).casefold()
                    if (
                        self.cfg.platform == "Justlo UK"
                        and side == "client" and expected and not profile
                        and re.fullmatch(r"FASA\s*:\s*.+", identities.get("queue") or "", re.I)
                        and identities.get("pendingRows") == 0
                        and extracted.get("reply_type") == "FC"
                        and not any(extracted.get(key) for key in ("messages", "last_message", "last_customer_message"))
                    ):
                        # The US extractor can omit the entire customer profile
                        # on an empty UK First Contact task. Use its live link
                        # after the source and Chameleon agree on task and persona.
                        profile["Username"] = identities["client"]
                        self.log("Recovered omitted UK First Contact username from the verified console.")
                        continue
                    if not expected or expected != actual:
                        raise ValueError(f"Chameleon {side} profile does not match the loaded moderation conversation")

            await tab2.bring_to_front()
            await self._paste_and_extract(tab2, html)
            try:
                extracted = await read_extracted_data(tab2, validate=validate)
            except RuntimeError as error:
                if await self._conversation_sig(tab1) != expected_sig:
                    raise SourceConversationChanged("Moderation conversation changed during extraction") from error
                if attempt:
                    raise
                self.log("[RECOVERY] Chameleon result could not be verified; reloading its tab and recapturing.")
                await tab2.reload(wait_until="domcontentloaded", timeout=20_000)
                await tab2.locator(_SEL_COMBOBOX).first.wait_for(state="visible", timeout=15_000)
                continue
            if await self._conversation_sig(tab1) != expected_sig:
                raise SourceConversationChanged("Moderation conversation changed during extraction")
            return extracted

    async def _approval_chat_still_active(self, tab1, expected_sig: str) -> bool:
        """True only while the exact dialog submitted for approval is actionable.

        This catches both an empty console and manual work performed while the
        dashboard card is pending. Merely retaining the old client profile is not
        enough: classify_page() now requires a pending row or visible queue task,
        and the signature must still match the submitted conversation.
        """
        if not await self._chat_still_active(tab1):
            return False
        current_sig = await self._conversation_sig(tab1)
        return bool(current_sig and (not expected_sig or current_sig == expected_sig))

    async def _restart_chameleon_job(self, tab1, tab2, reason: str = "Workflow interrupted"):
        """Re-establish a clean chameleon state after a mid-cycle failure."""
        await report_status(
            self.cfg.platform, "retrying", reason,
            warning=reason, checkpoint="scraping_html",
        )
        self.log("[RECOVERY] Failure but chat still active — restarting Chameleon job "
                 "(re-copy HTML → paste → generate).")
        try:
            if await self._is_chameleon_broken(tab2):
                await self._fix_chameleon_only(tab2)
            await self._ensure_chat_selected(tab2)
        except PlaywrightError as e:
            if _is_fatal(e):
                raise
            self.log(f"[WARN] Chameleon health-fix during recovery failed: {e}")

    # ── Main entry point ─────────────────────────────────────────────────────

    async def run(self):
        # ── Make sure Chrome is up (launch a visible one if needed) ────────
        self._ensure_chrome()

        async with async_playwright() as p:
            # ── Connect to Chrome ──────────────────────────────────────────
            self.log(f"Connecting to Chrome at {self.cfg.cdp_url}...")
            await report_status(
                self.cfg.platform,
                "starting",
                "Connecting to the dedicated Chrome session",
                components={
                    "chrome": "checking",
                    "moderation_console": "checking",
                    "chameleon": "checking",
                    "api": "ok",
                },
            )
            browser = None
            for attempt in range(3):
                try:
                    browser = await p.chromium.connect_over_cdp(self.cfg.cdp_url, timeout=10_000)
                    self.log(f"Connected to Chrome. ({len(browser.contexts)} context(s))")
                    break
                except Exception as e:
                    if attempt < 2:
                        self.log(f"[WARN] CDP connect attempt {attempt + 1}/3 failed: {e} — retrying in 5s")
                        await asyncio.sleep(5)
                    else:
                        port = self.cfg.cdp_url.rsplit(":", 1)[-1]
                        self.log(f"[ERROR] Cannot connect to Chrome at {self.cfg.cdp_url}")
                        self.log(f"        Launch Chrome with: --remote-debugging-port={port}")
                        await report_status(
                            self.cfg.platform,
                            "error",
                            f"Cannot connect to Chrome on port {port}",
                            warning=str(e),
                            components={
                                "chrome": "error",
                                "moderation_console": "blocked",
                                "chameleon": "blocked",
                                "api": "ok",
                            },
                        )
                        sys.exit(0)

            context = browser.contexts[0]
            self.log(f"Browser context has {len(context.pages)} open page(s).")

            # ── Set up both tabs: login to justlo + chameleon ──────────────
            tab1 = await self._find_or_open_tab(context, self.cfg.tab1_pattern)
            # A popup left behind by an interrupted worker otherwise prevents
            # login/navigation from receiving clicks on startup.
            await self._dismiss_failure_popup(tab1)
            self.log("Logging in to justlo and opening the console (Play)...")
            try:
                tab1 = await login_justlo(
                    tab1, self.cfg, self.cfg.platform,
                    keep_popup=self.cfg.platform == "Justlo UK",
                )
            except Exception as error:
                await report_status(
                    self.cfg.platform,
                    "error",
                    f"Moderation console login failed: {error}",
                    warning=str(error),
                    components={
                        "chrome": "ok",
                        "moderation_console": "error",
                        "chameleon": "checking",
                        "api": "ok",
                    },
                )
                raise

            tab2 = await self._find_or_open_tab(context, self.cfg.tab2_pattern)
            self.log("Setting up chameleon tab...")
            try:
                await login_chameleon(
                    tab2, self.cfg.chameleon_email, self.cfg.chameleon_password,
                    self.cfg.platform, self.cfg.chameleon_chat,
                )
            except Exception as error:
                await report_status(
                    self.cfg.platform,
                    "error",
                    f"Chameleon login or chat selection failed: {error}",
                    warning=str(error),
                    components={
                        "chrome": "ok",
                        "moderation_console": "ok",
                        "chameleon": "error",
                        "api": "ok",
                    },
                )
                raise
            if not await self._ensure_chat_selected(tab2):
                await report_status(
                    self.cfg.platform,
                    "error",
                    f"Chameleon chat '{self.cfg.chameleon_chat}' was not selected",
                    components={
                        "chrome": "ok",
                        "moderation_console": "ok",
                        "chameleon": "error",
                        "api": "ok",
                    },
                )
                raise RuntimeError(
                    f"Chameleon chat '{self.cfg.chameleon_chat}' was not selected"
                )
            if not await self._ensure_extractor_tab_active(tab2):
                await report_status(
                    self.cfg.platform,
                    "error",
                    f"Chameleon workspace tab '{self.cfg.chameleon_workspace_tab}' is unavailable",
                    components={
                        "chrome": "ok",
                        "moderation_console": "ok",
                        "chameleon": "error",
                        "api": "ok",
                    },
                )
                raise RuntimeError(
                    f"Chameleon workspace tab '{self.cfg.chameleon_workspace_tab}' is unavailable"
                )

            # A worker restart can happen after Überspringen was clicked but
            # before its confirmation was accepted. Clear that exact modal so
            # the console can really return to its waiting scanner.
            if await self._confirm_skip_dialog(tab1, wait=False):
                self.log("[RECOVERY] Confirmed the pending Überspringen dialog with 'Ja'.")
                await report_status(
                    self.cfg.platform, "waiting", "Waiting for a conversation",
                    checkpoint="waiting",
                )

            await report_status(
                self.cfg.platform,
                "waiting",
                "All services ready; waiting for a conversation",
                checkpoint="waiting",
                components={
                    "chrome": "ok",
                    "moderation_console": "ok",
                    "chameleon": "ok",
                    "api": "ok",
                },
            )
            self.log("Both tabs ready. Bot running.\n")

            consecutive_errors = 0
            cycle = 0

            while True:
                try:
                    await self._wait_while_paused()
                    cycle += 1
                    t_cycle = asyncio.get_event_loop().time()
                    self.log(f"──── Cycle {cycle} ────")

                    tab1, tab2 = await self._resolve_tabs(context, retries=3)
                    if tab1 is None or tab2 is None:
                        self.log("[WARN] Tabs lost — waiting 10s before retry...")
                        await asyncio.sleep(10)
                        cycle -= 1
                        continue

                    # ── Decide what surface tab1 is on ─────────────────────
                    state = await self._detect_phase(tab1, force_log=True)

                    # Logged out, on the community home, or a stray page — climb
                    # back to a running console and re-evaluate next cycle.
                    if state in (PAGE_LOGIN, PAGE_COMMUNITY, PAGE_UNKNOWN):
                        self.log("[RECOVERY] Not on a live console — running login/nav to reach it...")
                        await login_justlo(tab1, self.cfg, self.cfg.platform)
                        cycle -= 1
                        continue

                    # In the console — wait until a NEW conversation appears (the
                    # UI always shows one, so this gates on the content changing;
                    # 'Überspringen' is never pressed).
                    await tab1.bring_to_front()
                    state = await self._wait_for_dialog(tab1)
                    if state == PAGE_LOGIN:
                        await login_justlo(tab1, self.cfg, self.cfg.platform)
                        cycle -= 1
                        continue
                    if state != PAGE_CHAT:
                        cycle -= 1
                        continue

                    # Fingerprint this conversation so we don't handle it twice.
                    sig = await self._conversation_sig(tab1)

                    # ── Always run the chameleon work — chameleon's own First
                    # Contact badge is the sole authority on handover. The local
                    # 'Unterhaltung' grid is NOT trusted to decide this on its own:
                    # a slow-to-render grid was causing real, non-first-contact
                    # conversations to be handed over to another moderator and lost.
                    # So every dialog is captured and pasted into chameleon, and only
                    # chameleon's verdict (checked below, after extraction) decides
                    # between handover and a normal reply.
                    await tab1.bring_to_front()
                    if await self._is_chameleon_broken(tab2):
                        await self._fix_chameleon_only(tab2)
                    await self._ensure_chat_selected(tab2)

                    try:
                        extracted = await self._extract_current_conversation(tab1, tab2, sig)
                    except SourceConversationChanged as error:
                        self.log(f"[RECOVERY] {error}; capturing the new conversation next.")
                        cycle -= 1
                        continue
                    reply_type = extracted.get("reply_type", "")
                    if reply_type not in {"DIA", "ASA Follow-up", "FC"}:
                        raise RuntimeError("Chameleon JSON has no recognized conversation type; refusing to guess")
                    is_fc = reply_type == "FC"
                    # Preserve ASA 2/3 nudges only after Chameleon confirms ASA;
                    # a local queue label alone no longer decides the type.
                    if reply_type == "ASA Follow-up" and await self._is_asa_nudge(tab1):
                        await tab1.bring_to_front()
                        await self._click_anstupsen(tab1)
                        self._last_sig = sig
                        cycle -= 1
                        continue
                    if not is_fc and not extracted["last_message"]:
                        raise RuntimeError("Chameleon conversation has no last message; refusing to generate without context")

                    fc_policy = get_runtime_settings(self.cfg.platform)["fc_contact_policy"]
                    if is_fc and fc_policy == "skip":
                        # Chameleon is the sole authority on First Contact — hand over
                        # only when it says so, never based on the local DOM grid.
                        self.log("[FC] Chameleon flagged First Contact — "
                                 "handing over via 'Übergeben'.")
                        await self._run_fc_exit_workflow(tab1, tab2, sig)
                        cycle -= 1
                        continue
                    if is_fc:
                        self.log("[FC] Chameleon flagged First Contact — Settings says "
                                 "to answer it as a normal conversation.")

                    try:
                        # Chameleon's JSON tab is the authoritative source. It
                        # exposes message_type (for example "DIA") separately
                        # from the optional "als ASA schreiben" checkbox, so it
                        # cannot be confused by unrelated text in the UI row.
                        reply_type = extracted.get("reply_type", "")
                        if reply_type:
                            self.log(f"Chameleon JSON message type: {reply_type}")
                        reply, approval_id = await self._get_approved_and_send(
                            tab1, tab2, reply_type, extracted, sig,
                        )
                    except ManualReviewLimitExceeded:
                        self.log("[RECOVERY] Chameleon kept flagging this request for manual "
                                 "review after 3 attempts — refreshing the chat (re-extracting "
                                 "into Chameleon; tab1 stays put so the loaded dialog isn't lost).")
                        await self._restart_chameleon_job(
                            tab1, tab2,
                            "Chameleon did not produce a usable reply after its guarded retries",
                        )
                        cycle -= 1
                        continue
                    except ApprovalSkipped as skipped:
                        self.log("[APPROVAL] Transfer/skip requested — trying 'Übergeben' first.")
                        try:
                            result = await self._run_fc_exit_workflow(tab1, tab2, sig)
                        except Exception as e:
                            await mark_failed(skipped.request_id, f"Transfer/skip failed: {e}")
                            raise
                        await mark_skipped(skipped.request_id, result=result)
                        cycle -= 1
                        continue
                    except ApprovalCancelled:
                        if await self._chat_still_active(tab1):
                            self.log("[APPROVAL] Cancelled or conversation changed — "
                                     "restarting Chameleon for the active dialog...")
                            await self._restart_chameleon_job(
                                tab1, tab2, "Approval was cancelled or the conversation changed"
                            )
                        else:
                            self.log("[APPROVAL] Stale approval removed — no conversation "
                                     "needs action; returning to Waiting.")
                            await report_status(
                                self.cfg.platform, "waiting", "Waiting for a conversation",
                                checkpoint="waiting",
                            )
                        cycle -= 1
                        continue
                    # Mark this conversation handled so we don't answer it again;
                    # the next cycle waits until a different conversation appears.
                    self._last_sig = sig

                    if consecutive_errors > 0:
                        self.log(f"Consecutive error counter reset (was {consecutive_errors}).")
                    consecutive_errors = 0

                    elapsed = asyncio.get_event_loop().time() - t_cycle
                    self.log(f"──── Cycle {cycle} complete in {elapsed:.1f}s ────\n")

                    # Answered — do NOT skip; wait for the next conversation to
                    # arrive on its own on the next cycle.
                    self.log("Reply sent — waiting for the next conversation.")

                except KeyboardInterrupt:
                    self.log("Stopped by user.")
                    sys.exit(0)

                except PlaywrightTimeout as e:
                    consecutive_errors += 1
                    self.log(
                        f"[WARN] Timeout ({type(e).__name__}): {e} — "
                        f"retrying in 15s (error {consecutive_errors}/{MAX_ERRORS})"
                    )
                    await report_status(self.cfg.platform, "error", str(e)[:200])
                    await asyncio.sleep(15)
                    if consecutive_errors >= MAX_ERRORS:
                        self.log(f"[FATAL] {MAX_ERRORS} consecutive errors — triggering restart")
                        sys.exit(1)
                    if await self._chat_still_active(tab1):
                        await self._restart_chameleon_job(
                            tab1, tab2, f"Timeout: {str(e)[:140]}"
                        )
                        cycle -= 1
                        continue

                except Exception as e:
                    if _is_fatal(e):
                        await _stop_after_browser_disconnect(
                            self.cfg.platform, self.log, e,
                        )
                    consecutive_errors += 1
                    self.log(
                        f"[WARN] {type(e).__name__}: {e} — "
                        f"retrying in 10s (error {consecutive_errors}/{MAX_ERRORS})"
                    )
                    await report_status(self.cfg.platform, "error", str(e)[:200])
                    await asyncio.sleep(10)
                    if consecutive_errors >= MAX_ERRORS:
                        self.log(f"[FATAL] {MAX_ERRORS} consecutive errors — triggering restart")
                        sys.exit(1)
                    if await self._chat_still_active(tab1):
                        await self._restart_chameleon_job(
                            tab1, tab2, f"{type(e).__name__}: {str(e)[:140]}"
                        )
                        cycle -= 1
                        continue
