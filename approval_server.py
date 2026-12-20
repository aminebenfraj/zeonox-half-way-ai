#!/usr/bin/env python3
"""
Local approval dashboard.

Every bot process (one per platform, see run_bot.py) POSTs a candidate reply
here right after generating it, then blocks polling until a human decides.
This process is the single source of truth for those pending decisions, so it
must be started BEFORE the bots (start_all.py / launch_all.py do this
automatically) and kept running for as long as any bot is running.

Endpoints:
  POST /api/requests              -> create a request, returns {id, auto}. In
                                      auto mode it's created pre-approved (see
                                      /api/mode below); in manual mode it's pending.
  GET  /api/requests?status=...   -> list requests (dashboard polls this)
  GET  /api/requests/<id>         -> single request (bots poll this)
  POST /api/requests/<id>/approve -> body {edited_reply?}
  POST /api/requests/<id>/reject
  POST /api/requests/<id>/cancel  -> abandon it; bot restarts/redetects instead of regenerating
  POST /api/requests/<id>/skip    -> request transfer, falling back to skip when unavailable
  POST /api/requests/<id>/skipped -> bot confirms the platform UI action succeeded
  POST /api/requests/<id>/sent    -> bot confirms the approved reply went out
  POST /api/requests/<id>/failed  -> body {error?}
  GET  /api/mode                  -> {mode: "manual"|"auto"} — the dashboard's review mode
  POST /api/mode                  -> body {mode: "manual"|"auto"}, flips it (dashboard's toggle button)
  POST /api/status                -> bot reports its current state, body {platform, state, detail?}
  GET  /api/status                -> live per-platform state (dashboard polls this)
  GET  /                          -> the dashboard page (dark, auto-refreshing)

Approval requests, history, and review-mode choices are persisted in SQLite.
The in-memory dictionaries remain the fast live view, but every lifecycle
transition is committed before its API call returns so a dashboard restart
restores the same request IDs. Workflow telemetry is intentionally ephemeral
and repopulates from bot heartbeats after startup.
"""

import asyncio
import concurrent.futures
import hmac
import itertools
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import httpx
from flask import Flask, jsonify, render_template, request, Response
from dotenv import dotenv_values, set_key

from core.ai_providers import openai_chat_completion
from core.approval_store import ApprovalStore
from core.launcher import is_cdp_ready
from core.bot_lifecycle import LauncherClient
from core.bot_accounts import (
    MAX_LABEL_CHARS,
    add_account,
    delete_account,
    get_account,
    list_accounts,
    update_account,
)
from core.bot import pause_flag_path
from core.platform_operations import fresh_platform_config, run_browser_operation
from core.runtime_settings import (
    BOT_SETTINGS_KEYS,
    BOT_SETTINGS_PLATFORMS,
    BOT_WORKSPACE_KEYS,
    get_runtime_settings,
    update_bot_settings,
    update_runtime_settings,
)
from core.process_visibility import apply_current_console_visibility, process_window_kwargs
from core.reply_text import strip_disallowed_reply_punctuation
from core.judge_prompt import (
    MAX_PROMPT_CHARS,
    get_judge_prompt,
    judge_prompt_is_customized,
    reset_judge_prompt,
    save_judge_prompt,
)
from core.instruction_prompts import (
    MAX_NAME_CHARS as MAX_INSTRUCTION_PROMPT_NAME_CHARS,
    MAX_PROMPT_CHARS as MAX_INSTRUCTION_PROMPT_CHARS,
    delete_instruction_prompt,
    list_instruction_prompts,
    save_instruction_prompt,
)
from core.platforms import (
    KNOWN_PLATFORM_LABELS,
    PLATFORM_BY_SLUG,
    PLATFORM_COLORS,
    PLATFORMS,
    SELF_MANAGED_PLATFORM_SLUGS,
    platform_label,
)
from prompts import MEETING_ALERT_SYSTEM_PROMPT
from core import push_notifications


try:
    from flask_sock import Sock
    from simple_websocket import Client as WebSocketClient, ConnectionClosed
except ImportError:  # live-push is a nice-to-have — dashboard falls back to HTTP polling without it
    Sock = None
    WebSocketClient = None
    ConnectionClosed = Exception

try:
    from groq import Groq
except ImportError:  # Groq-backed translation/meeting checks remain optional
    Groq = None

# $PORT is what most cloud hosts (Render, Railway, etc.) inject; fall back to
# the original local-dev var/default when running on a laptop.
PORT = int(os.environ.get("PORT") or os.environ.get("APPROVAL_SERVER_PORT", "8799"))
HOST = os.environ.get("HOST", "127.0.0.1")

# If both are set, every route requires HTTP Basic Auth with these creds --
# this dashboard shows real customer messages and can send real replies, so
# it must never sit on the public internet without a login. Left unset for
# local dev on 127.0.0.1, where only processes on the same machine can reach
# it anyway.
AUTH_USER = os.environ.get("APPROVAL_USER")
AUTH_PASS = os.environ.get("APPROVAL_PASS")

MAX_HISTORY = 300  # decided/sent/failed requests kept for the dashboard's history list

# Every platform this project knows about, in the order they should appear in
# the dashboard. Kept here (not imported from configs/) so this server can run
# standalone without pulling in Playwright configs. A platform name that shows
# up in a request but isn't in this list still gets its own section — it's
# just appended after the known ones instead of being dropped.
KNOWN_PLATFORMS = list(KNOWN_PLATFORM_LABELS)

# One accent color per platform (mirrors the ANSI colors launch_all.py/start_all.py
# already use for terminal output) so a platform is visually identifiable at a
# glance across the sidebar, badges and section headers.
_FALLBACK_PALETTE = ["#8b5cf6", "#06b6d4", "#f97316", "#14b8a6", "#a855f7"]

# launch_all.py's control API (restart/stop/fix/checkinall/... as HTTP instead
# of typed terminal commands — see run_bots() there). Only reachable when this
# dashboard runs on the same machine as launch_all.py, which is the local-dev
# setup; a cloud-hosted dashboard simply won't be able to reach it, and the
# control panel degrades to "unavailable" rather than erroring (see
# _control_get()/_control_post() below).
LAUNCHER_CONTROL_URL = os.environ.get("LAUNCHER_CONTROL_URL", "http://127.0.0.1:8800")
_BASE_DIR = Path(__file__).resolve().parent
_ENV_PATH = _BASE_DIR / ".env"
_APPROVAL_DB_PATH = Path(
    os.environ.get("APPROVAL_DB_PATH")
    or (_BASE_DIR / "secrets" / "approval_state.sqlite3")
)
_env_write_lock = threading.Lock()
_launcher_client = LauncherClient(LAUNCHER_CONTROL_URL, _BASE_DIR)

app = Flask(__name__)
sock = Sock(app) if Sock else None


@app.before_request
def _require_auth():
    if not AUTH_USER or not AUTH_PASS:
        return None  # auth disabled (local dev default)
    auth = request.authorization
    valid = (
        auth is not None
        and hmac.compare_digest(auth.username or "", AUTH_USER)
        and hmac.compare_digest(auth.password or "", AUTH_PASS)
    )
    if not valid:
        return Response(
            "Authentication required", 401,
            {"WWW-Authenticate": 'Basic realm="Chat Approval Dashboard"'},
        )
    return None


_lock = threading.Lock()
_requests: dict[str, dict] = {}
_order = itertools.count()  # monotonic insertion counter, used to sort newest-first
_request_store: ApprovalStore | None = None
_request_store_init_lock = threading.Lock()


def _persist_request_locked(item: dict) -> None:
    """Commit one request while the caller still owns ``_lock``."""
    if _request_store is not None:
        _request_store.upsert_request(item)


def _delete_persisted_request_locked(request_id: str) -> None:
    if _request_store is not None:
        _request_store.delete_request(request_id)


def _persist_dashboard_state_locked() -> None:
    if _request_store is None:
        return
    _request_store.save_state("mode", _mode)
    _request_store.save_state("mode_overrides", _mode_overrides)


def _initialize_request_store() -> ApprovalStore:
    """Open SQLite once and rebuild the live request dictionary from disk."""
    global _request_store, _order, _mode, _mode_overrides, _active_health_alerts
    with _request_store_init_lock:
        if _request_store is not None:
            return _request_store

        store = ApprovalStore(_APPROVAL_DB_PATH)
        restored = store.load_requests()
        restored_mode = store.load_state("mode", _mode)
        restored_overrides = store.load_state("mode_overrides", _mode_overrides)
        restored_alerts = store.load_state("active_health_alerts", {})
        if restored_mode not in ("manual", "auto"):
            restored_mode = "manual"
        if not isinstance(restored_overrides, dict):
            restored_overrides = {}
        if not isinstance(restored_alerts, dict):
            restored_alerts = {}
        restored_overrides = {
            str(key): value
            for key, value in restored_overrides.items()
            if value in ("manual", "auto")
        }

        with _lock:
            _requests.clear()
            _requests.update({item["id"]: item for item in restored})
            next_sequence = max(
                (int(item.get("_seq") or 0) for item in restored),
                default=-1,
            ) + 1
            _order = itertools.count(next_sequence)
            _mode = restored_mode
            _mode_overrides.clear()
            _mode_overrides.update(restored_overrides)
            _request_store = store
            with _health_alert_lock:
                _active_health_alerts.clear()
                _active_health_alerts.update({str(key): str(value) for key, value in restored_alerts.items()})
            _prune_history_locked()

        print(
            f"[ApprovalServer] Restored {len(_requests)} approval request(s) "
            f"from {_APPROVAL_DB_PATH}",
            flush=True,
        )
        return store

# Live-push plumbing for /ws/live (see near the bottom of the file). A plain
# version counter + condition variable, bumped by _bump_state() right after
# every mutation below — cheap to check, and lets connected sockets block on
# _state_cond.wait() instead of re-polling in-memory state on a timer. Kept
# deliberately separate from _lock (a different lock entirely) so bumping
# never has to happen while _lock is held.
_state_version = 0
_state_cond = threading.Condition()


def _bump_state():
    global _state_version
    with _state_cond:
        _state_version += 1
        _state_cond.notify_all()

# Live per-platform workflow state (see core/approval.py's report_status()),
# keyed by platform name. Process liveness comes independently from
# launch_all.py's control socket, so stale workflow telemetry does not make a
# still-running bot appear offline.
_status: dict[str, dict] = {}
STATUS_STALE_AFTER = max(
    45,
    int(os.environ.get("BOT_HEARTBEAT_STALE_SECONDS", "75")),
)  # workflow telemetry freshness; process liveness is tracked separately
HEALTH_STARTUP_GRACE_SECONDS = max(
    STATUS_STALE_AFTER,
    int(os.environ.get("HEALTH_STARTUP_GRACE_SECONDS", "90")),
)
_SERVER_STARTED_MONOTONIC = time.monotonic()

# Review mode, toggled from the dashboard (see /api/mode below). "manual" is
# the original behaviour — every request waits in the queue for a human.
# "auto" auto-approves each NEW request the instant it's created, so the bot's
# request_approval() poll (unchanged — it just sees status "approved" on its
# very first check) sends it straight through with no one watching. Requests
# already pending when the mode flips are left alone either way — never yank
# a card out from under someone who's mid-edit.
#
# This is the DEFAULT for every platform. _mode_overrides (below) lets the
# self-managed platforms opt out of it independently without touching
# this global — so flipping Xkuss to auto never affects Gold/Diamond/etc, and
# never affects Justlo/Linduu either.
_mode = "manual"

# Per-platform override of the review mode above, keyed by lowercase platform
# slug (for example "xkuss"/"justlo"/"justlo_fr" — see /bots). Populated only when a platform
# has explicitly chosen something other than "use the global default"; a
# platform with no entry here just falls back to _mode. Read live on every
# request (see create_request()'s `_mode_overrides.get(...)` lookup) — no
# restart needed, same as the global toggle always worked.
_mode_overrides: dict[str, str] = {}

SELF_MANAGED_PLATFORMS = SELF_MANAGED_PLATFORM_SLUGS
SKIPPABLE_APPROVAL_PLATFORMS = frozenset(SELF_MANAGED_PLATFORMS)

# ── Bot process management (see /bots) ──────────────────────────────────────
# Only the self-managed platforms: each does its own Chrome launch +
# login inside run_bot.py, so starting one is just spawning that one process
# -- no Playwright-based Chrome/login bring-up needed here (that stays in
# launch_all.py, kept deliberately out of this process; see KNOWN_PLATFORMS
# above for the same reasoning). React platforms (Gold/Diamond/...) still
# only start via launch_all.py / Bot Controls, unchanged.
_SELF_MANAGED_CDP_PORTS = {
    "xkuss": 9227,
    "justlo": 9229,
    "linduu": 9230,
    "linduu_us": 9234,
    "gnoxx": 9231,
    "justlo_fr": 9233,
    "justlo_us": 9235,
    "justlo_uk": 9236,
}
_BUILTIN_CDP_PORTS = {
    "gold": 9222, "diamond": 9223, "platin": 9224, "s69": 9225,
    "gold2": 9226, "xkuss": 9227, "ml": 9228, "justlo": 9229,
    "linduu": 9230, "gnoxx": 9231, "gold3": 9232, "justlo_fr": 9233, "justlo_us": 9235,
    "linduu_us": 9234,
    "justlo_uk": 9236,
}
_PLATFORM_CREDENTIAL_ENV = {
    platform.slug: (
        f"{platform.slug.upper()}_USERNAME",
        f"{platform.slug.upper()}_PASSWORD",
    )
    for platform in PLATFORMS
}
_bot_procs: dict[str, subprocess.Popen] = {}
_standalone_start_lock = threading.Lock()
_stop_all_lock = threading.Lock()


def _runtime_label(bot_ref: str) -> str | None:
    """Resolve a built-in slug or additional account id to its telemetry label."""
    bot_ref = (bot_ref or "").strip().lower()
    if bot_ref in PLATFORM_BY_SLUG:
        return platform_label(bot_ref)
    account = get_account(bot_ref)
    return str(account.get("label")) if account else None


def _platform_type_for_runtime_name(name: str) -> str | None:
    normalized = (name or "").strip().casefold()
    for platform in PLATFORMS:
        if normalized in (platform.slug.casefold(), platform.label.casefold()):
            return platform.slug
    for account in list_accounts():
        if normalized == str(account.get("label", "")).casefold():
            return str(account.get("platform_type", ""))
    return None


def _pid_is_running(pid: int | None) -> bool:
    """Return whether a reported worker PID is still alive."""
    if not pid or pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def _reported_bot_pid(platform: str) -> int | None:
    """Read the latest PID reported by this platform's worker telemetry."""
    identifier = platform.strip().casefold()
    registered_platform = PLATFORM_BY_SLUG.get(identifier)
    names = {identifier}
    if registered_platform:
        names.add(registered_platform.label.casefold())
    with _lock:
        entry = next(
            (value for key, value in _status.items() if key.strip().casefold() in names),
            None,
        )
        raw_pid = entry.get("pid") if entry else None
    try:
        pid = int(raw_pid)
    except (TypeError, ValueError):
        return None
    return pid if _pid_is_running(pid) else None


def _terminate_process_tree(pid: int | None) -> bool:
    """Force-stop one bot worker and all children, including its CMD window."""
    if not pid or pid == os.getpid():
        return False
    if not _pid_is_running(pid):
        return True
    if sys.platform == "win32":
        completed = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return completed.returncode == 0 or not _pid_is_running(pid)

    try:
        os.kill(pid, 15)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and _pid_is_running(pid):
            time.sleep(0.05)
        if _pid_is_running(pid):
            os.kill(pid, 9)
        return not _pid_is_running(pid)
    except OSError:
        return not _pid_is_running(pid)


def _stop_via_launcher(platform: str) -> bool:
    """Tell launch_all.py not to restart a worker that Stop is terminating."""
    try:
        response = httpx.post(
            f"{LAUNCHER_CONTROL_URL}/control/command",
            json={"cmd": "stop", "target": platform},
            timeout=2.5,
        )
        return response.is_success and bool(response.json().get("ok"))
    except Exception:
        return False


def _cdp_listener_pid(port: int) -> int | None:
    """Resolve only the process listening on one dedicated CDP port."""
    if sys.platform != "win32":
        return None
    try:
        completed = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        pattern = re.compile(
            rf"^\s*TCP\s+\S*:{port}\s+\S+\s+LISTENING\s+(\d+)\s*$",
            re.IGNORECASE,
        )
        for line in completed.stdout.splitlines():
            match = pattern.match(line)
            if match:
                return int(match.group(1))
    except Exception:
        pass
    return None


def _close_platform_chrome(port: int) -> bool:
    """Close exactly the Chrome instance exposed on this platform's CDP port."""
    if not is_cdp_ready(port):
        return True

    # Ask Chrome to shut down cleanly first. Each platform has its own CDP port
    # and profile, so Browser.close cannot touch unrelated Chrome windows.
    if WebSocketClient is not None:
        try:
            version = httpx.get(f"http://127.0.0.1:{port}/json/version", timeout=2.0).json()
            debugger_url = version.get("webSocketDebuggerUrl")
            if debugger_url:
                ws = WebSocketClient(debugger_url)
                try:
                    ws.send(json.dumps({"id": 1, "method": "Browser.close"}))
                    ws.receive(timeout=1.0)
                finally:
                    try:
                        ws.close()
                    except Exception:
                        pass
        except Exception:
            pass

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and is_cdp_ready(port):
        time.sleep(0.05)
    if not is_cdp_ready(port):
        return True

    # If the browser ignored CDP shutdown, kill only the listener resolved from
    # this exact dedicated port. Never search by process name or close all Chrome.
    browser_pid = _cdp_listener_pid(port)
    return _terminate_process_tree(browser_pid) if browser_pid else False


def _is_cdp_ready_for_status(port: int) -> bool:
    """Fast localhost listener probe used only for dashboard display state."""
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.08):
            return True
    except OSError:
        return False


def _standalone_bot_status(platform: str) -> dict:
    """Best-effort status for one self-managed platform. Distinguishes a bot
    this dashboard started (has a tracked Popen) from one that's merely
    occupying that platform's CDP port some other way (started via
    launch_all.py, a leftover process, ...) so Start can refuse to double-
    launch either way, with an honest reason."""
    proc = _bot_procs.get(platform)
    if proc is not None and proc.poll() is None:
        return {
            "running": True,
            "pid": proc.pid,
            "managed_by": "dashboard",
            "paused": pause_flag_path(platform).exists(),
        }
    if proc is not None:
        _bot_procs.pop(platform, None)  # exited -- stop tracking it as running
    reported_pid = _reported_bot_pid(platform)
    if reported_pid:
        return {
            "running": True,
            "pid": reported_pid,
            "managed_by": "external",
            "paused": pause_flag_path(platform).exists(),
        }
    return {
        "running": False,
        "pid": None,
        "managed_by": None,
        "paused": False,
        "browser_open": _is_cdp_ready_for_status(_SELF_MANAGED_CDP_PORTS[platform]),
    }


def _additional_bot_status(account: dict) -> dict:
    account_id = account["id"]
    label = account["label"]
    proc = _bot_procs.get(account_id)
    if proc is not None and proc.poll() is None:
        return {
            "running": True,
            "pid": proc.pid,
            "managed_by": "dashboard",
            "paused": pause_flag_path(label).exists(),
        }
    if proc is not None:
        _bot_procs.pop(account_id, None)
    reported_pid = _reported_bot_pid(label.lower())
    if reported_pid:
        return {
            "running": True,
            "pid": reported_pid,
            "managed_by": "external",
            "paused": pause_flag_path(label).exists(),
        }
    return {
        "state": "stopped",
        "running": False,
        "pid": None,
        "managed_by": None,
        "paused": False,
        "browser_open": _is_cdp_ready_for_status(int(account["cdp_port"])),
    }


@app.get("/api/bots/status")
def bots_status():
    return jsonify(_all_bot_statuses())


@app.get("/api/bot-accounts")
def bot_accounts_list():
    return jsonify([
        {
            "id": account["id"],
            "platform_type": account["platform_type"],
            "label": account["label"],
            "username": account["username"],
            "cdp_port": account["cdp_port"],
        }
        for account in list_accounts()
    ])


@app.post("/api/bot-accounts")
def bot_accounts_create():
    body = request.get_json(force=True, silent=True) or {}
    platform_type = str(body.get("platform_type") or "").strip().lower()
    label = body.get("label")
    username = body.get("username")
    password = body.get("password")
    if platform_type not in PLATFORM_BY_SLUG:
        return jsonify({"ok": False, "error": "Choose a valid platform type"}), 400
    if not isinstance(label, str) or not label.strip():
        return jsonify({"ok": False, "error": "Bot name is required"}), 400
    label = label.strip()
    if len(label) > MAX_LABEL_CHARS or any(char in label for char in "\r\n\0"):
        return jsonify({
            "ok": False,
            "error": f"Bot name must be {MAX_LABEL_CHARS} characters or fewer",
        }), 400
    if any(platform.label.casefold() == label.casefold() for platform in PLATFORM_BY_SLUG.values()):
        return jsonify({"ok": False, "error": "A built-in bot already uses that name"}), 409
    if not isinstance(username, str) or not username.strip():
        return jsonify({"ok": False, "error": "username is required"}), 400
    if not isinstance(password, str) or not password:
        return jsonify({"ok": False, "error": "password is required"}), 400
    username = username.strip()
    if any(char in username for char in "\r\n\0") or len(username) > 256:
        return jsonify({"ok": False, "error": "invalid username format"}), 400
    if any(char in password for char in "\r\n\0") or len(password) > 2048:
        return jsonify({"ok": False, "error": "invalid password format"}), 400
    if password != password.strip() or re.search(r"\s+#", password):
        return jsonify({
            "ok": False,
            "error": "password cannot start/end with whitespace or contain whitespace followed by #",
        }), 400
    builtin_username, _ = _credential_values(platform_type)
    if builtin_username and builtin_username.casefold() == username.casefold():
        return jsonify({
            "ok": False,
            "error": "That username is already used by the built-in bot for this platform",
        }), 409
    try:
        account = add_account(
            platform_type,
            PLATFORM_BY_SLUG[platform_type].label,
            username,
            password,
            set(_BUILTIN_CDP_PORTS.values()),
            label,
        )
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 409
    except Exception as error:
        return jsonify({"ok": False, "error": f"Could not create bot: {error}"}), 500
    _bump_state()
    return jsonify({
        "ok": True,
        "bot": {
            "id": account["id"],
            "platform_type": account["platform_type"],
            "label": account["label"],
            "username": account["username"],
            "cdp_port": account["cdp_port"],
        },
    }), 201


@app.patch("/api/bot-accounts/<account_id>")
def bot_accounts_rename(account_id):
    account_id = account_id.strip().lower()
    account = get_account(account_id)
    if account is None:
        return jsonify({"ok": False, "error": "bot account not found"}), 404
    if _additional_bot_status(account).get("running"):
        return jsonify({"ok": False, "error": "Stop this bot before renaming it"}), 409

    body = request.get_json(force=True, silent=True) or {}
    label = body.get("label")
    if not isinstance(label, str) or not label.strip():
        return jsonify({"ok": False, "error": "Bot name is required"}), 400
    label = label.strip()
    if len(label) > MAX_LABEL_CHARS or any(char in label for char in "\r\n\0"):
        return jsonify({
            "ok": False,
            "error": f"Bot name must be {MAX_LABEL_CHARS} characters or fewer",
        }), 400
    if any(platform.label.casefold() == label.casefold() for platform in PLATFORM_BY_SLUG.values()):
        return jsonify({"ok": False, "error": "A built-in bot already uses that name"}), 409

    old_label = account["label"]
    try:
        saved = update_account(account_id, account["username"], label=label)
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 409
    with _lock:
        mode = _mode_overrides.pop(old_label.casefold(), None)
        if mode is not None:
            _mode_overrides[saved["label"].casefold()] = mode
        status = _status.pop(old_label, None)
        if status is not None:
            _status[saved["label"]] = status
    _bump_state()
    return jsonify({
        "ok": True,
        "bot": {
            "id": saved["id"],
            "platform_type": saved["platform_type"],
            "label": saved["label"],
            "username": saved["username"],
            "cdp_port": saved["cdp_port"],
        },
    })


@app.delete("/api/bot-accounts/<account_id>")
def bot_accounts_delete(account_id):
    account_id = account_id.strip().lower()
    account = get_account(account_id)
    if account is None:
        return jsonify({"ok": False, "error": "bot account not found"}), 404
    if _additional_bot_status(account).get("running"):
        return jsonify({"ok": False, "error": "Stop this bot before deleting it"}), 409
    if not _close_platform_chrome(int(account["cdp_port"])):
        return jsonify({"ok": False, "error": "Could not close this bot's browser"}), 500
    delete_account(account_id)
    with _lock:
        _mode_overrides.pop(account["label"].casefold(), None)
        _status.pop(account["label"], None)
    _bump_state()
    return jsonify({"ok": True})


def _credential_values(platform: str) -> tuple[str, str]:
    username_env, password_env = _PLATFORM_CREDENTIAL_ENV[platform]
    file_values = dotenv_values(_ENV_PATH)
    username = file_values.get(username_env)
    password = file_values.get(password_env)
    if username is None:
        username = os.environ.get(username_env, "")
    if password is None:
        password = os.environ.get(password_env, "")
    return str(username or ""), str(password or "")


def _credential_response(platform: str):
    username, password = _credential_values(platform)
    response = jsonify({
        "ok": True,
        "platform": platform,
        "username": username,
        "password_configured": bool(password),
    })
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/bots/<platform>/credentials")
def bot_credentials(platform):
    platform = platform.strip().lower()
    account = get_account(platform)
    if account:
        response = jsonify({
            "ok": True,
            "platform": platform,
            "username": account.get("username", ""),
            "password_configured": bool(account.get("password")),
        })
        response.headers["Cache-Control"] = "no-store"
        return response
    if platform not in _PLATFORM_CREDENTIAL_ENV:
        return jsonify({"ok": False, "error": f"unknown platform '{platform}'"}), 404
    return _credential_response(platform)


@app.post("/api/bots/<platform>/credentials")
def update_bot_credentials(platform):
    platform = platform.strip().lower()
    account = get_account(platform)
    env_names = _PLATFORM_CREDENTIAL_ENV.get(platform)
    if env_names is None and account is None:
        return jsonify({"ok": False, "error": f"unknown platform '{platform}'"}), 404

    body = request.get_json(force=True, silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "request body must be a JSON object"}), 400
    username = body.get("username")
    password = body.get("password", "")
    if not isinstance(username, str) or not isinstance(password, str):
        return jsonify({"ok": False, "error": "username and password must be text"}), 400
    username = username.strip()
    if not username:
        return jsonify({"ok": False, "error": "username is required"}), 400
    if any(char in username for char in "\r\n\0") or len(username) > 256:
        return jsonify({"ok": False, "error": "invalid username format"}), 400
    if any(char in password for char in "\r\n\0") or len(password) > 2048:
        return jsonify({"ok": False, "error": "invalid password format"}), 400
    if password and (
        password != password.strip()
        or re.search(r"\s+#", password)
    ):
        return jsonify({
            "ok": False,
            "error": "password cannot start/end with whitespace or contain whitespace followed by #",
        }), 400

    if account is not None:
        if not password and not account.get("password"):
            return jsonify({"ok": False, "error": "password is required"}), 400
        try:
            saved = update_account(platform, username, password)
        except ValueError as error:
            return jsonify({"ok": False, "error": str(error)}), 409
        response = jsonify({
            "ok": True,
            "platform": platform,
            "username": saved["username"],
            "password_configured": bool(saved.get("password")),
            "running": bool(_all_bot_statuses()[platform].get("running")),
        })
        response.headers["Cache-Control"] = "no-store"
        return response

    username_env, password_env = env_names
    with _env_write_lock:
        _, current_password = _credential_values(platform)
        if not password and not current_password:
            return jsonify({"ok": False, "error": "password is required"}), 400
        try:
            set_key(str(_ENV_PATH), username_env, username, quote_mode="never")
            if password:
                set_key(str(_ENV_PATH), password_env, password, quote_mode="never")
        except Exception as error:
            return jsonify({"ok": False, "error": f"Could not update .env: {error}"}), 500

        os.environ[username_env] = username
        if password:
            os.environ[password_env] = password

    username, saved_password = _credential_values(platform)
    response = jsonify({
        "ok": True,
        "platform": platform,
        "username": username,
        "password_configured": bool(saved_password),
        "running": bool(_all_bot_statuses()[platform].get("running")),
    })
    response.headers["Cache-Control"] = "no-store"
    return response


def _all_bot_statuses() -> dict[str, dict]:
    """Return one lifecycle shape for every platform, regardless of owner."""
    control = _control_status_cached()
    launcher_states = (control.get("platforms") or {}) if control.get("available") else {}
    result = {}
    for platform in PLATFORMS:
        launcher_state = launcher_states.get(platform.slug)
        standalone_state = _standalone_bot_status(platform.slug) if platform.self_managed else None
        if launcher_state is not None and launcher_state.get("state") == "running":
            result[platform.slug] = {
                **launcher_state,
                "running": True,
                "managed_by": "launcher",
            }
        elif standalone_state and standalone_state.get("running"):
            result[platform.slug] = standalone_state
        elif launcher_state is not None:
            result[platform.slug] = {
                **launcher_state,
                "running": False,
                "managed_by": "launcher",
            }
        elif platform.self_managed:
            result[platform.slug] = standalone_state
        else:
            result[platform.slug] = {
                "state": "stopped",
                "running": False,
                "pid": None,
                "managed_by": None,
            }
    for account in list_accounts():
        result[account["id"]] = _additional_bot_status(account)
    return result


APPROVAL_ALERT_AFTER_SECONDS = max(
    60,
    int(os.environ.get("APPROVAL_ALERT_AFTER_SECONDS", "600")),
)
CRASH_LOOP_THRESHOLD = max(
    2,
    int(os.environ.get("CRASH_LOOP_THRESHOLD", "3")),
)


def _timestamp_age_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        current = datetime.now(parsed.tzinfo) if parsed.tzinfo else datetime.now()
        return max(0.0, (current - parsed).total_seconds())
    except (TypeError, ValueError):
        return None


def _component_payload(raw, fallback_state: str, fallback_detail: str) -> dict:
    if isinstance(raw, dict):
        state = str(raw.get("state") or fallback_state)
        detail = str(raw.get("detail") or fallback_detail)
    elif isinstance(raw, str) and raw:
        state = raw
        detail = fallback_detail
    else:
        state = fallback_state
        detail = fallback_detail
    return {"state": state, "detail": detail}


def _shared_api_component() -> dict:
    providers = _api_health_snapshot()
    configured = [item for item in providers if item.get("configured")]
    if any(item.get("state") == "error" for item in configured):
        detail = next(
            item.get("detail") or f"{item['label']} failed"
            for item in configured
            if item.get("state") == "error"
        )
        return {"state": "error", "detail": detail}
    if any(item.get("state") == "cooldown" for item in configured):
        return {"state": "warning", "detail": "An AI provider is rate-limited"}
    if configured and all(item.get("state") == "ready" for item in configured):
        return {"state": "ok", "detail": "Configured AI providers are ready"}
    if configured:
        return {"state": "checking", "detail": "Provider health not fully checked"}
    return {"state": "warning", "detail": "No AI provider keys are configured"}


def _bot_health_snapshot() -> dict[str, dict]:
    """Return the single reconciled health model used by every dashboard."""
    bot_states = _all_bot_statuses()
    control = _control_status_cached()
    launcher_states = (control.get("platforms") or {}) if control.get("available") else {}
    with _lock:
        telemetry = {key.casefold(): dict(value) for key, value in _status.items()}
        requests_snapshot = [dict(item) for item in _requests.values()]

    api_component = _shared_api_component()
    definitions = [
        {
            "slug": platform.slug,
            "label": platform.label,
            "cdp_port": _BUILTIN_CDP_PORTS.get(platform.slug),
        }
        for platform in PLATFORMS
    ]
    definitions.extend(
        {
            "slug": account["id"],
            "label": account["label"],
            "cdp_port": int(account["cdp_port"]),
        }
        for account in list_accounts()
    )

    result = {}
    for definition in definitions:
        slug = definition["slug"]
        label = definition["label"]
        process = bot_states.get(slug) or {}
        launcher = launcher_states.get(slug) or {}
        live = telemetry.get(label.casefold()) or telemetry.get(slug.casefold()) or {}
        running = bool(process.get("running"))
        heartbeat_age = _timestamp_age_seconds(live.get("updated_at"))
        in_startup_grace = (
            time.monotonic() - _SERVER_STARTED_MONOTONIC
            < HEALTH_STARTUP_GRACE_SECONDS
        )
        stale = running and (
            (heartbeat_age is None and not in_startup_grace)
            or (heartbeat_age is not None and heartbeat_age > STATUS_STALE_AFTER)
        )
        stage = str(
            live.get("state")
            or ("starting" if running and in_startup_grace else ("running" if running else "offline"))
        )
        stage_detail = str(live.get("detail") or "")
        restart_count = int(launcher.get("crashes") or 0)
        crash_loop = restart_count >= CRASH_LOOP_THRESHOLD

        platform_requests = [
            item
            for item in requests_snapshot
            if str(item.get("platform") or "").casefold() == label.casefold()
        ]
        pending = [item for item in platform_requests if item.get("status") == "pending"]
        pending_ages = [
            age
            for age in (_timestamp_age_seconds(item.get("created_at")) for item in pending)
            if age is not None
        ]
        oldest_pending_seconds = max(pending_ages, default=0.0)
        approval_overdue = oldest_pending_seconds >= APPROVAL_ALERT_AFTER_SECONDS

        latest_error_request = next(
            (
                item
                for item in sorted(
                    platform_requests,
                    key=lambda candidate: int(candidate.get("_seq") or 0),
                    reverse=True,
                )
                if item.get("error")
            ),
            None,
        )
        last_error = str(live.get("warning") or "")
        if not last_error and stage == "error":
            last_error = stage_detail
        if not last_error and latest_error_request:
            last_error = str(latest_error_request.get("error") or "")

        chrome_ready = bool(
            definition.get("cdp_port")
            and _is_cdp_ready_for_status(int(definition["cdp_port"]))
        )
        raw_components = live.get("components") if isinstance(live.get("components"), dict) else {}
        chrome_component = _component_payload(
            raw_components.get("chrome"),
            "ok" if chrome_ready else ("error" if running else "offline"),
            "Dedicated Chrome CDP is reachable" if chrome_ready else "Dedicated Chrome is not reachable",
        )

        lower_problem = f"{stage_detail} {last_error}".casefold()
        login_problem = "logged out" in lower_problem or "login failed" in lower_problem
        chameleon_problem = "chameleon" in lower_problem and any(
            token in lower_problem for token in ("unavailable", "not found", "failed", "not selected")
        )
        inferred_ready = running and not stale and stage not in ("starting", "error", "offline")
        console_component = _component_payload(
            raw_components.get("moderation_console"),
            "error" if login_problem else ("ok" if inferred_ready else ("checking" if running else "offline")),
            "Moderation console is ready" if inferred_ready else "Waiting for moderation-console readiness",
        )
        chameleon_component = _component_payload(
            raw_components.get("chameleon"),
            "error" if chameleon_problem else ("ok" if inferred_ready else ("checking" if running else "offline")),
            "Chameleon workspace is ready" if inferred_ready else "Waiting for Chameleon readiness",
        )
        if login_problem:
            console_component = {"state": "error", "detail": stage_detail or last_error}
        if chameleon_problem:
            chameleon_component = {"state": "error", "detail": stage_detail or last_error}
        reported_api = _component_payload(
            raw_components.get("api"),
            "ok",
            "Approval API is reachable",
        )
        per_bot_api = (
            reported_api
            if reported_api["state"] in {"error", "blocked"}
            else dict(api_component)
        )

        alerts = []
        if crash_loop:
            alerts.append({"kind": "crash_loop", "message": f"Restarted {restart_count} times"})
        if stale:
            alerts.append({"kind": "stale", "message": "Workflow heartbeat is stale"})
        if login_problem or console_component["state"] == "error":
            alerts.append({"kind": "login", "message": "Moderation login or console failed"})
        if chameleon_problem or chameleon_component["state"] == "error":
            alerts.append({"kind": "chameleon", "message": "Chameleon workspace is unavailable"})
        if approval_overdue:
            minutes = max(1, int(oldest_pending_seconds // 60))
            alerts.append({"kind": "approval_wait", "message": f"Approval waiting {minutes} minutes"})

        component_states = {
            chrome_component["state"],
            console_component["state"],
            chameleon_component["state"],
            per_bot_api["state"],
        }
        if not running:
            overall = "offline"
        elif crash_loop or "error" in component_states or stage == "error":
            overall = "critical"
        elif stale or approval_overdue or "warning" in component_states:
            overall = "warning"
        elif stage in {"starting", "extracting", "generating", "retrying", "recovering", "approval", "sending"}:
            overall = "busy"
        else:
            overall = "healthy"

        result[slug] = {
            "slug": slug,
            "label": label,
            "overall": overall,
            "running": running,
            "managed_by": process.get("managed_by"),
            "stage": stage,
            "stage_detail": stage_detail,
            "last_heartbeat": live.get("updated_at"),
            "heartbeat_age_seconds": round(heartbeat_age, 1) if heartbeat_age is not None else None,
            "stale": stale,
            "last_error": last_error,
            "restart_count": restart_count,
            "pending_approvals": len(pending),
            "oldest_pending_seconds": round(oldest_pending_seconds, 1),
            "components": {
                "chrome": chrome_component,
                "moderation_console": console_component,
                "chameleon": chameleon_component,
                "api": per_bot_api,
            },
            "alerts": alerts,
        }
    return result


@app.get("/api/bots/health")
def bots_health():
    return jsonify(_bot_health_snapshot())


_health_alert_lock = threading.Lock()
_active_health_alerts: dict[str, str] = {}
_health_alert_thread_started = False


def _evaluate_health_alerts() -> list[dict]:
    """Emit one push when a problem begins, never on routine heartbeats."""
    health = _bot_health_snapshot()
    current = {}
    alert_rows = []
    for slug, item in health.items():
        for alert in item.get("alerts") or []:
            key = f"{slug}:{alert['kind']}"
            current[key] = alert["message"]
            alert_rows.append({
                "key": key,
                "slug": slug,
                "platform": item["label"],
                **alert,
            })

    with _health_alert_lock:
        new_keys = [key for key in current if key not in _active_health_alerts]
        _active_health_alerts.clear()
        _active_health_alerts.update(current)
        if _request_store is not None:
            _request_store.save_state("active_health_alerts", _active_health_alerts)

    by_key = {row["key"]: row for row in alert_rows}
    for key in new_keys:
        row = by_key[key]
        try:
            push_notifications.queue_payload({
                "title": f"Zenox alert · {row['platform']}",
                "body": row["message"],
                "icon": "/static/icons/zenox-192-v2.png",
                "badge": "/static/icons/zenox-192-v2.png",
                "tag": f"zenox-health-{row['slug']}-{row['kind']}",
                "url": "/bots",
                "pendingCount": int(health[row["slug"]].get("pending_approvals") or 0),
            })
        except Exception:
            pass
    return alert_rows


def _health_alert_loop() -> None:
    while True:
        try:
            _evaluate_health_alerts()
        except Exception as error:
            print(f"[HealthAlerts] Evaluation failed: {error}", flush=True)
        time.sleep(30)


def _start_health_alert_thread() -> None:
    global _health_alert_thread_started
    if _health_alert_thread_started:
        return
    _health_alert_thread_started = True
    threading.Thread(
        target=_health_alert_loop,
        name="health-alerts",
        daemon=True,
    ).start()


@app.get("/api/alerts")
def health_alerts():
    return jsonify(_evaluate_health_alerts())


@app.post("/api/bots/<platform>/start")
def bots_start(platform):
    platform = platform.strip().lower()
    account = get_account(platform)
    if platform not in PLATFORM_BY_SLUG and account is None:
        return jsonify({"ok": False, "error": f"unknown platform '{platform}'"}), 404
    status = _all_bot_statuses()[platform]
    if status["running"]:
        return jsonify({"ok": False, "error": f"{platform} is already running ({status['managed_by']})"}), 409
    control = _control_status_cached()
    launcher_platforms = control.get("all_platforms")
    # A running launcher can predate a self-managed bot added to the dashboard.
    # Start that bot directly instead of interrupting the existing workers.
    needs_standalone = (
        platform in SELF_MANAGED_PLATFORMS
        and control.get("available")
        and isinstance(launcher_platforms, list)
        and platform not in launcher_platforms
    )
    if account is not None or needs_standalone:
        entrypoint = "run_account_bot.py" if account is not None else "run_bot.py"
        try:
            with _standalone_start_lock:
                status = _all_bot_statuses()[platform]
                if status["running"]:
                    return jsonify({"ok": False, "error": f"{platform} is already running"}), 409
                proc = subprocess.Popen(
                    [sys.executable, "-u", str(_BASE_DIR / entrypoint), platform],
                    cwd=str(_BASE_DIR),
                    **process_window_kwargs(visible_new_console=True),
                )
                _bot_procs[platform] = proc
        except Exception as error:
            return jsonify({"ok": False, "error": f"Could not start bot: {error}"}), 500
        _bump_state()
        return jsonify({"ok": True, "starting": True, "pid": proc.pid}), 202

    if control.get("available"):
        data, status_code = _launcher_client.command("start", platform)
        return jsonify(data), status_code

    try:
        proc = _launcher_client.spawn(platform)
    except RuntimeError as error:
        return jsonify({"ok": False, "error": str(error)}), 409
    return jsonify({"ok": True, "starting": True, "pid": proc.pid}), 202


@app.post("/api/bots/<platform>/stop")
def bots_stop(platform):
    platform = platform.strip().lower()
    account = get_account(platform)
    if platform not in PLATFORM_BY_SLUG and account is None:
        return jsonify({"ok": False, "error": f"unknown platform '{platform}'"}), 404

    status = _all_bot_statuses()[platform]
    if account is not None:
        label = account["label"]
        proc = _bot_procs.get(platform)
        pids = set()
        if proc is not None and proc.poll() is None:
            pids.add(proc.pid)
        reported_pid = _reported_bot_pid(label.lower())
        if reported_pid:
            pids.add(reported_pid)
        worker_stopped = all(_terminate_process_tree(pid) for pid in pids)
        _bot_procs.pop(platform, None)
        browser_stopped = _close_platform_chrome(int(account["cdp_port"]))
        _cancel_pending_for_platform(platform, "Bot and browser stopped")
        _bump_state()
        if not worker_stopped or not browser_stopped:
            return jsonify({
                "ok": False,
                "error": "Could not fully stop the bot process or its Chrome session",
                "worker_stopped": worker_stopped,
                "browser_stopped": browser_stopped,
            }), 500
        return jsonify({"ok": True, "worker_stopped": True, "browser_stopped": True})

    control = _control_status_cached()
    if control.get("available") and status.get("managed_by") == "launcher":
        data, status_code = _launcher_client.command("stop", platform)
        if not data.get("ok"):
            return jsonify(data), status_code
        worker_stopped = True
    else:
        proc = _bot_procs.get(platform)
        pids = set()
        if proc is not None and proc.poll() is None:
            pids.add(proc.pid)
        reported_pid = _reported_bot_pid(platform)
        if reported_pid:
            pids.add(reported_pid)

        # When launch_all.py owns this bot, this marks it intentionally stopped
        # so its crash monitor cannot immediately relaunch the worker.
        _stop_via_launcher(platform)
        worker_stopped = True
        for pid in pids:
            worker_stopped = _terminate_process_tree(pid) and worker_stopped

    _bot_procs.pop(platform, None)
    port = (
        _SELF_MANAGED_CDP_PORTS[platform]
        if platform in SELF_MANAGED_PLATFORMS
        else _BUILTIN_CDP_PORTS[platform]
    )
    browser_stopped = _close_platform_chrome(port)

    _cancel_pending_for_platform(platform, "Bot and browser stopped")
    _bump_state()

    if not worker_stopped or not browser_stopped:
        failed = []
        if not worker_stopped:
            failed.append("bot process")
        if not browser_stopped:
            failed.append("Chrome")
        return jsonify({
            "ok": False,
            "error": f"Could not fully stop {platform}: {', '.join(failed)}",
            "worker_stopped": worker_stopped,
            "browser_stopped": browser_stopped,
        }), 500
    return jsonify({
        "ok": True,
        "worker_stopped": True,
        "browser_stopped": True,
    })


@app.post("/api/bots/stop-all")
def bots_stop_all():
    """Stop every worker and browser while keeping dashboard controls online."""
    if not _stop_all_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "Stop everything is already running"}), 409
    try:
        targets = [platform.slug for platform in PLATFORMS]
        targets.extend(account["id"] for account in list_accounts())
        stopped = []
        failures = []

        for target in targets:
            result = bots_stop(target)
            if isinstance(result, tuple):
                response, status_code = result[0], int(result[1])
            else:
                response = result
                status_code = int(getattr(response, "status_code", 200))
            payload = response.get_json(silent=True) or {}
            if status_code < 400 and payload.get("ok"):
                stopped.append(target)
            else:
                failures.append({
                    "target": target,
                    "error": payload.get("error") or f"HTTP {status_code}",
                })

        _bump_state()
        ok = not failures
        return jsonify({
            "ok": ok,
            "stopped": stopped,
            "stopped_count": len(stopped),
            "failures": failures,
            "launcher_running": bool(_control_status_cached().get("available")),
            "error": "Some processes or browser sessions could not be stopped" if not ok else "",
        }), 200 if ok else 500
    finally:
        _stop_all_lock.release()


def _cancel_pending_for_platform(platform: str, detail: str) -> None:
    """Remove approvals that a stopped worker can no longer complete."""
    label = _runtime_label(platform) or platform
    now = _now()
    with _lock:
        for item in _requests.values():
            if (
                (item.get("platform") or "").strip().casefold() == label.casefold()
                and item.get("status") in ("pending", "skip_requested")
            ):
                item["status"] = "cancelled"
                item["decided_at"] = now
                _persist_request_locked(item)
        _status[label] = {
            "state": "stopped",
            "detail": detail,
            "retry_count": 0,
            "warning": "",
            "checkpoint": "stopped",
            "pid": None,
            "updated_at": now,
        }
    _bump_state()


# Translation calls use the configured Groq account. Keep them on a bounded
# worker thread so an upstream outage never stalls a bot cycle indefinitely.
_translate_pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="translate")
_judge_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="judge")

GROQ_TRANSLATION_MODEL = os.environ.get("GROQ_TRANSLATION_MODEL", "openai/gpt-oss-120b")
MISTRAL_JUDGE_MODEL = os.environ.get("MISTRAL_MODEL", "mistral-large-latest")

API_PROVIDER_SPECS = (
    ("groq", "Groq", "GROQ_API_KEY", GROQ_TRANSLATION_MODEL, "Translation and meeting checks"),
    ("mistral", "Mistral", "MISTRAL_API_KEY", MISTRAL_JUDGE_MODEL, "Judge and reply translation"),
)
API_PROVIDER_BY_NAME = {item[0]: item for item in API_PROVIDER_SPECS}

# Provider health is updated by real translation/meeting-guard calls and by the
# dashboard's explicit "Check now" action. It intentionally stores only a
# masked key suffix, never the credential itself.
_api_health_lock = threading.Lock()
_api_health: dict[str, dict] = {
    "groq": {"state": "unchecked", "checked_at": None, "cooldown_until": None, "detail": ""},
    "mistral": {"state": "unchecked", "checked_at": None, "cooldown_until": None, "detail": ""},
}


def _masked_api_key(env_name: str) -> str:
    value = (os.environ.get(env_name) or "").strip()
    if not value:
        return ""
    return f"••••{value[-4:]}" if len(value) > 4 else "••••"


def _retry_after_seconds(error: Exception) -> int:
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", {}) or {}
    raw = headers.get("retry-after") or headers.get("Retry-After")
    try:
        return max(1, int(float(raw)))
    except (TypeError, ValueError):
        pass

    message = str(error)
    match = re.search(r"(?:try again|retry)(?: in| after)?\s*(?:(\d+(?:\.\d+)?)m)?\s*(\d+(?:\.\d+)?)?s", message, re.I)
    if match:
        minutes = float(match.group(1) or 0)
        seconds = float(match.group(2) or 0)
        return max(1, int(minutes * 60 + seconds))
    return 60


def _record_api_success(provider: str, detail: str = "Available") -> None:
    with _api_health_lock:
        _api_health[provider] = {
            "state": "ready",
            "checked_at": _now(),
            "cooldown_until": None,
            "detail": detail,
        }
    _bump_state()


def _record_api_failure(provider: str, error: Exception) -> None:
    response = getattr(error, "response", None)
    status_code = getattr(error, "status_code", None) or getattr(response, "status_code", None)
    is_cooldown = status_code == 429 or "429" in str(error) or "rate limit" in str(error).lower()
    cooldown_until = None
    if is_cooldown:
        cooldown_until = time.time() + _retry_after_seconds(error)
        detail = "Rate limit reached"
    else:
        provider_message = ""
        if response is not None:
            try:
                payload = response.json()
                raw_error = payload.get("error") if isinstance(payload, dict) else None
                if isinstance(raw_error, dict):
                    provider_message = str(raw_error.get("message") or raw_error.get("detail") or "")
                elif raw_error:
                    provider_message = str(raw_error)
                if not provider_message and isinstance(payload, dict):
                    provider_message = str(payload.get("detail") or payload.get("message") or "")
            except (TypeError, ValueError):
                pass
        prefix = f"HTTP {status_code}: " if status_code else ""
        detail = (prefix + provider_message).strip(": ")[:220] if provider_message else (
            f"HTTP {status_code}" if status_code else str(error).strip()[:220]
        )
        detail = detail or "Provider check failed"
    with _api_health_lock:
        _api_health[provider] = {
            "state": "cooldown" if is_cooldown else "error",
            "checked_at": _now(),
            "cooldown_until": cooldown_until,
            "detail": detail,
        }
    _bump_state()


def _api_health_snapshot() -> list[dict]:
    now = time.time()
    with _api_health_lock:
        stored = {name: dict(value) for name, value in _api_health.items()}
    result = []
    for name, label, env_name, model, purpose in API_PROVIDER_SPECS:
        configured = bool((os.environ.get(env_name) or "").strip())
        item = stored[name]
        state = item["state"] if configured else "not_configured"
        cooldown_until = item.get("cooldown_until")
        if state == "cooldown" and cooldown_until and cooldown_until <= now:
            state = "unchecked"
            cooldown_until = None
            item["detail"] = "Cooldown elapsed; check again"
        result.append({
            "provider": name,
            "label": label,
            "configured": configured,
            "key_hint": _masked_api_key(env_name),
            "model": model,
            "purpose": purpose,
            "state": state,
            "detail": item.get("detail") or "",
            "checked_at": item.get("checked_at"),
            "cooldown_until": (
                datetime.fromtimestamp(cooldown_until).isoformat(timespec="seconds")
                if cooldown_until else None
            ),
            "cooldown_seconds": max(0, int(cooldown_until - now)) if cooldown_until else 0,
        })
    return result


def _reply_language_for_platform(platform: str) -> tuple[str, str]:
    """Return the authoritative send language name and short UI code."""
    platform_type = _platform_type_for_runtime_name(platform)
    if platform_type == "justlo_fr":
        return "French", "FR"
    if platform_type in {"linduu_us", "justlo_us", "justlo_uk"}:
        return "English", "EN"
    return "German", "DE"


def _translation_messages(text: str, source_language: str) -> list[dict[str, str]]:
    return [
        {
            "role": "system",
            "content": (
                f"Translate the user's {source_language} text into natural English. "
                "Preserve meaning, tone, names, emojis, paragraph breaks, and punctuation. "
                "Return only the English translation, with no notes, labels, or quotation marks."
            ),
        },
        {"role": "user", "content": text},
    ]


def _translate_with_groq(text: str, source_language: str = "German") -> str | None:
    client = _get_groq_test_client()
    if client is None:
        return None
    try:
        response = client.chat.completions.create(
            model=GROQ_TRANSLATION_MODEL,
            messages=_translation_messages(text, source_language),
            temperature=0,
            max_completion_tokens=1200,
            top_p=1,
            reasoning_effort="low",
            timeout=8.0,
        )
    except Exception as error:
        _record_api_failure("groq", error)
        raise
    _record_api_success("groq", "Translation request succeeded")
    return (response.choices[0].message.content or "").strip() or None


def _translate_de_en_sync(text: str, source_language: str = "German") -> str | None:
    try:
        return _translate_with_groq(text, source_language)
    except Exception:
        return None


def _translate_de_en(
    text: str,
    source_language: str = "German",
    timeout: float = 22.0,
) -> str | None:
    text = (text or "").strip()
    if not text:
        return None
    if source_language.strip().casefold() == "english":
        return text
    try:
        future = _translate_pool.submit(_translate_de_en_sync, text, source_language)
        return future.result(timeout=timeout)
    except Exception:
        return None


def _translate_en_to_language_with_groq(text: str, target_language: str) -> str:
    """Fallback used when Mistral returns an empty card translation."""
    client = _get_groq_test_client()
    if client is None:
        raise RuntimeError("GROQ_API_KEY is not configured")
    try:
        response = client.chat.completions.create(
            model=GROQ_TRANSLATION_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": (
                        f"Translate the user's English reply into natural conversational {target_language}. "
                        "Preserve the exact meaning, tone, names, emojis, paragraph breaks, and punctuation. "
                        "Do not add, omit, soften, explain, or answer the text. Return only the translation "
                        "with no label, notes, or quotation marks."
                    ),
                },
                {"role": "user", "content": text},
            ],
            temperature=0,
            max_completion_tokens=1600,
            top_p=1,
            reasoning_effort="low",
            timeout=12.0,
        )
        translated = (response.choices[0].message.content or "").strip()
    except Exception as error:
        _record_api_failure("groq", error)
        raise
    if not translated:
        error = RuntimeError("Groq returned an empty translation")
        _record_api_failure("groq", error)
        raise error
    _record_api_success("groq", f"English-to-{target_language} fallback translation succeeded")
    return strip_disallowed_reply_punctuation(translated)


def _translate_en_to_language_with_mistral(text: str, target_language: str) -> str:
    """Translate a card reply using the fast provider with one fallback.

    The name is retained for compatibility with existing callers and tests.
    Groq is the primary path because it consistently completes card-sized
    translations quickly; Mistral is attempted once only when Groq fails.
    """
    groq_error = None
    try:
        return _translate_en_to_language_with_groq(text, target_language)
    except Exception as error:
        groq_error = error

    api_key = (os.environ.get("MISTRAL_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError(
            f"Groq translation failed ({groq_error}); MISTRAL_API_KEY is not configured"
        ) from groq_error
    messages = [
        {
            "role": "system",
            "content": (
                f"Translate the user's English reply into natural conversational {target_language}. "
                "Preserve the exact meaning, tone, names, emojis, paragraph breaks, and punctuation. "
                "Do not add, omit, soften, explain, or answer the text. Return only the translation "
                "with no label, notes, or quotation marks."
            ),
        },
        {"role": "user", "content": text},
    ]
    try:
        translated = openai_chat_completion(
            url="https://api.mistral.ai/v1/chat/completions",
            api_key=api_key,
            model=MISTRAL_JUDGE_MODEL,
            messages=messages,
            max_tokens=1600,
            timeout=12.0,
        ).strip()
        if not translated:
            raise RuntimeError("Mistral returned an empty translation")
        _record_api_success("mistral", f"English-to-{target_language} fallback translation succeeded")
        return strip_disallowed_reply_punctuation(translated)
    except Exception as mistral_error:
        _record_api_failure("mistral", mistral_error)
        raise RuntimeError(
            f"Groq translation failed ({groq_error}); Mistral fallback failed ({mistral_error})"
        ) from mistral_error


def _translate_en_de_with_mistral(text: str) -> str:
    """Compatibility wrapper for existing callers."""
    return _translate_en_to_language_with_mistral(text, "German")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ── Meeting guard (Groq) ─────────────────────────────────────────────────────
# The live Auto-pilot path in create_request() uses this verdict before it can
# auto-send. Lazily constructed so a missing/invalid key only disables the
# guard instead of the whole dashboard, and a newly configured key is picked up
# without restarting the process.
GROQ_TEST_MODEL = "openai/gpt-oss-120b"
MISTRAL_MEETING_MODEL = os.environ.get("MISTRAL_MEETING_MODEL", "mistral-small-latest")
_meeting_guard_lock = threading.Lock()
_meeting_guard_groq_retry_at = 0.0
_GROQ_TEST_SYSTEM_PROMPT = """You are reviewing a chat message on behalf of a user.

Step 1: Decide if the message is about scheduling, proposing, or confirming a meeting or making plans.
Step 2:
- If it is NOT about a meeting/plans: approve it as-is — the reply is the original message, unchanged.
- If it IS about a meeting/plans: write a reply that does ONE of: stall/procrastinate, propose a reschedule, or politely decline while keeping the conversation open.

Hard rules for the "reply" field, whenever you write a new one (Step 2's meeting case):
- Always write it in __REPLY_LANGUAGE__. Never any other language, even if the input message is in a different language.
- Never use an en dash or em dash followed by a space (no "– " and no "— ") as a stylistic pause. Use a comma or a period instead.

Respond ONLY with valid JSON, no markdown fences, in this exact shape:
{"contains_meeting": true or false, "action": "approve" or "procrastinate" or "reschedule" or "decline", "reply": "the reply text"}"""

_BANNED_DASH_RE = re.compile("[–—]\\s+")  # en dash / em dash used as a pause: "– " / "— "


def _sanitize_meeting_reply(text: str) -> str:
    text = _BANNED_DASH_RE.sub("", text or "")
    return re.sub(r" {2,}", " ", text).strip()


def _get_groq_test_client():
    if Groq is None:
        return None
    api_key = os.environ.get("GROQ_API_KEY")
    if not api_key:
        return None
    return Groq(api_key=api_key)


def _meeting_guard_messages(message: str, reply_language: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": _GROQ_TEST_SYSTEM_PROMPT.replace("__REPLY_LANGUAGE__", reply_language)},
        {"role": "user", "content": message},
    ]


def _parse_meeting_verdict(content: str) -> dict:
    data = json.loads(content)
    contains_meeting = data["contains_meeting"]
    action = data["action"]
    reply = data["reply"]
    if type(contains_meeting) is not bool or not isinstance(reply, str):
        raise ValueError("Invalid meeting verdict")
    reply = _sanitize_meeting_reply(reply)
    if contains_meeting:
        if action not in ("procrastinate", "reschedule", "decline") or not reply:
            raise ValueError("Missing meeting response")
    elif action != "approve":
        raise ValueError("Invalid approval action")
    return {"ok": True, "contains_meeting": contains_meeting, "action": action, "reply": reply}


def _classify_message_with_groq(message: str, reply_language: str = "German") -> dict:
    global _meeting_guard_groq_retry_at
    with _meeting_guard_lock:
        if time.monotonic() < _meeting_guard_groq_retry_at:
            return {"ok": False, "error": "Groq meeting model is rate limited", "status": 429}
    client = _get_groq_test_client()
    if client is None:
        reason = "groq package not installed" if Groq is None else "GROQ_API_KEY is not set"
        return {"ok": False, "error": reason, "status": 400}

    try:
        resp = client.with_options(timeout=8.0, max_retries=0).chat.completions.create(
            model=GROQ_TEST_MODEL,
            messages=_meeting_guard_messages(message, reply_language),
            temperature=0,
            max_completion_tokens=512,
            top_p=1,
            reasoning_effort="low",
            response_format={"type": "json_object"},
        )
    except Exception as e:
        _record_api_failure("groq", e)
        status = getattr(e, "status_code", None)
        if status == 429:
            with _meeting_guard_lock:
                _meeting_guard_groq_retry_at = time.monotonic() + _retry_after_seconds(e)
        return {"ok": False, "error": f"Groq HTTP {status}" if status else "Groq request failed",
                "status": status or 502}
    try:
        verdict = _parse_meeting_verdict(resp.choices[0].message.content or "")
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        error = "Meeting guard returned an invalid verdict"
        _record_api_failure("groq", RuntimeError(error))
        return {"ok": False, "error": error, "status": 502}

    _record_api_success("groq", "Meeting guard request succeeded")
    return {**verdict, "provider": "groq"}


def _classify_meeting_message(message: str, reply_language: str) -> dict:
    primary = _classify_message_with_groq(message, reply_language)
    if primary["ok"]:
        return primary
    api_key = (os.environ.get("MISTRAL_API_KEY") or "").strip()
    if not api_key:
        return primary
    try:
        text = openai_chat_completion(
            url="https://api.mistral.ai/v1/chat/completions",
            api_key=api_key,
            model=MISTRAL_MEETING_MODEL,
            messages=_meeting_guard_messages(message, reply_language),
            max_tokens=512,
            timeout=5.0,
            response_format={"type": "json_object"},
        )
        verdict = _parse_meeting_verdict(text)
    except Exception as error:
        _record_api_failure("mistral", error)
        return {"ok": False, "error": f"{primary['error']}; Mistral fallback failed"}
    _record_api_success("mistral", "Meeting guard fallback succeeded")
    return {**verdict, "provider": "mistral"}


# ── Meeting-alert analyzer (Groq) ────────────────────────────────────────────
# Advisory only, never blocking: unlike the meeting guard above (which
# rewrites the fake account's own reply), this looks at the whole conversation
# for (a) the CLIENT pushing toward a real meeting, phone number, or
# off-platform contact, and (b) a running read on tone/direction/what the
# client seems to expect -- both just surfaced on the dashboard for a human to
# see. Runs on every request regardless of auto/manual mode.
MEETING_ALERT_MODEL = os.environ.get("MEETING_ALERT_MODEL", "openai/gpt-oss-20b")

_EMPTY_MEETING_ALERT = {
    "ok": True,
    "requested": False,
    "reason": "",
    "tone": "",
    "direction": "",
    "client_expectation": "",
}


def _meeting_alert_transcript(messages: list[dict]) -> str:
    lines = []
    for m in messages[-10:]:
        sender = "FAKE" if (m.get("sender") or "").strip().lower() == "fake_account" else "CLIENT"
        text = (m.get("text") or "").strip()
        if text:
            lines.append(f"{sender}: {text}")
    return "\n".join(lines)


def _analyze_meeting_alert(messages: list[dict]) -> dict:
    """Runs the meeting-alert + conversation-analysis prompt on the last 10
    turns of `messages`. Returns
    {"ok": True, "requested", "reason", "tone", "direction", "client_expectation"}
    or {"ok": False, "error"}. Returns the all-blank version above without
    calling the model at all if there's no conversation yet."""
    transcript = _meeting_alert_transcript(messages)
    if not transcript:
        return dict(_EMPTY_MEETING_ALERT)

    client = _get_groq_test_client()
    if client is None:
        reason = "groq package not installed" if Groq is None else "GROQ_API_KEY is not set"
        return {"ok": False, "error": reason}

    try:
        resp = client.with_options(timeout=6.0, max_retries=0).chat.completions.create(
            model=MEETING_ALERT_MODEL,
            messages=[
                {"role": "system", "content": MEETING_ALERT_SYSTEM_PROMPT},
                {"role": "user", "content": f"CONVERSATION (oldest first):\n{transcript}"},
            ],
            temperature=0,
            max_completion_tokens=300,
            top_p=1,
            reasoning_effort="low",
            response_format={"type": "json_object"},
        )
    except Exception as e:
        return {"ok": False, "error": str(e)}

    raw = resp.choices[0].message.content or "{}"
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {"ok": False, "error": "model returned invalid JSON", "raw": raw}
    if not isinstance(data, dict):
        return {"ok": False, "error": "meeting analysis returned an invalid response"}

    return {
        "ok": True,
        "requested": data.get("requested") is True,
        "reason": str(data.get("reason") or "").strip(),
        "tone": str(data.get("tone") or "").strip(),
        "direction": str(data.get("direction") or "").strip(),
        "client_expectation": str(data.get("client_expectation") or "").strip(),
    }


def _probe_groq_key() -> None:
    client = _get_groq_test_client()
    if client is None:
        if (os.environ.get("GROQ_API_KEY") or "").strip():
            _record_api_failure("groq", RuntimeError("groq package is not installed"))
        return
    try:
        client.chat.completions.create(
            model=GROQ_TRANSLATION_MODEL,
            messages=[{"role": "user", "content": "Reply only with OK."}],
            temperature=0,
            max_completion_tokens=8,
            reasoning_effort="low",
            timeout=8.0,
        )
    except Exception as error:
        _record_api_failure("groq", error)
        return
    _record_api_success("groq", "Key check succeeded")


def _probe_mistral_key() -> None:
    api_key = (os.environ.get("MISTRAL_API_KEY") or "").strip()
    if not api_key:
        return
    try:
        result = openai_chat_completion(
            url="https://api.mistral.ai/v1/chat/completions",
            api_key=api_key,
            model=MISTRAL_JUDGE_MODEL,
            messages=[{"role": "user", "content": "Reply only with OK."}],
            # The current Mistral response may include an internal thinking
            # block before its text block. Eight tokens can finish before any
            # visible text is emitted even when the key is valid.
            max_tokens=128,
            timeout=12.0,
        )
        if not result:
            raise RuntimeError("Mistral returned an empty key-check response")
    except Exception as error:
        _record_api_failure("mistral", error)
        return
    _record_api_success("mistral", "Key check succeeded")


@app.get("/api/ai-keys/status")
def ai_key_status():
    return jsonify(_api_health_snapshot())


@app.post("/api/ai-keys/<provider>")
def update_ai_key(provider):
    provider = provider.strip().lower()
    spec = API_PROVIDER_BY_NAME.get(provider)
    if spec is None:
        return jsonify({"ok": False, "error": f"unknown provider '{provider}'"}), 404
    body = request.get_json(force=True, silent=True) or {}
    value = str(body.get("key") or "").strip()
    if "\n" in value or "\r" in value or len(value) > 2048:
        return jsonify({"ok": False, "error": "invalid API key format"}), 400

    env_name = spec[2]
    try:
        with _env_write_lock:
            set_key(str(_ENV_PATH), env_name, value, quote_mode="always")
    except Exception as error:
        return jsonify({"ok": False, "error": f"Could not update .env: {error}"}), 500
    if value:
        os.environ[env_name] = value
    else:
        os.environ.pop(env_name, None)
    with _api_health_lock:
        _api_health[provider] = {
            "state": "unchecked",
            "checked_at": None,
            "cooldown_until": None,
            "detail": "Key updated; run a check",
        }
    _bump_state()
    item = next(item for item in _api_health_snapshot() if item["provider"] == provider)
    return jsonify({"ok": True, "provider": item})


@app.post("/api/ai-keys/check")
def check_ai_keys():
    # Run both small probes concurrently so one slow provider cannot hold up the
    # other's result. This is only triggered by the dashboard button.
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(_probe_groq_key),
            pool.submit(_probe_mistral_key),
        ]
        for future in futures:
            try:
                future.result(timeout=15)
            except Exception:
                pass
    return jsonify({"ok": True, "providers": _api_health_snapshot()})


# ── Judge provider ───────────────────────────────────────────────────────────
# Mistral is the sole Judge. If its request fails, Auto mode falls back to
# manual review.


def _judge_provider_response(provider: str, payload: dict) -> str:
    user_prompt = json.dumps(payload, ensure_ascii=False)
    if provider == "mistral":
        api_key = (os.environ.get("MISTRAL_API_KEY") or "").strip()
        if not api_key:
            raise RuntimeError("MISTRAL_API_KEY is not set")
        return openai_chat_completion(
            url="https://api.mistral.ai/v1/chat/completions",
            api_key=api_key,
            model=MISTRAL_JUDGE_MODEL,
            messages=[
                {"role": "system", "content": get_judge_prompt()},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=500,
            timeout=20.0,
            response_format={"type": "json_object"},
        )
    raise ValueError(f"Unknown Judge provider: {provider}")


def _parse_judge_response(raw: str, provider: str) -> dict:
    cleaned = (raw or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as error:
        raise ValueError("model returned invalid JSON") from error
    try:
        score = max(0, min(10, int(data.get("score"))))
    except (TypeError, ValueError) as error:
        raise ValueError("model returned invalid score") from error
    return {
        "ok": True,
        "provider": provider,
        "score": score,
        "verdict": str(data.get("verdict") or "").strip(),
        "reasoning": str(data.get("reasoning") or "").strip(),
        "analysis": str(data.get("analysis") or data.get("reasoning") or "").strip(),
    }


def _judge_reply(platform: str, last_message: str, customer_message: str,
                  client_profile: dict, fake_profile: dict, reply: str) -> dict:
    payload = {
        "platform": platform,
        "conversation": {
            "last_message": last_message,
            "customer_message": customer_message,
        },
        "client_profile": client_profile,
        "fake_profile": fake_profile,
        "proposed_reply": reply,
    }
    provider = "mistral"
    try:
        result = _parse_judge_response(
            _judge_provider_response(provider, payload), provider
        )
    except Exception as error:
        _record_api_failure(provider, error)
        return {"ok": False, "error": f"Mistral Judge failed: {error}"}
    _record_api_success(provider, "Judge request succeeded")
    return result


def _complete_judge_analysis(req_id: str, judge_payload: dict, auto_candidate: bool,
                             auto_final_reply: str, auto_policy: str) -> None:
    """Evaluate a queued reply without blocking the bot's approval POST.

    The request is inserted before this worker starts, so the bot always gets
    its request id quickly and waits on exactly one card. Auto-pilot requests
    remain pending until a perfect Judge result promotes that same request to
    approved. Depending on Settings, the result can instead always leave that
    same card for manual review, or a non-perfect result can reject it so the
    bot regenerates. Provider failure always falls back to manual review.
    """
    judge_result = _judge_reply(**judge_payload)
    judge_score = judge_result.get("score") if judge_result["ok"] else None
    should_notify = False
    created_request = None
    pending_count = 0
    with _lock:
        item = _requests.get(req_id)
        if item is None:
            return
        item.update({
            "judge_score": judge_score,
            "judge_verdict": judge_result.get("verdict") if judge_result["ok"] else None,
            "judge_reasoning": judge_result.get("reasoning") if judge_result["ok"] else None,
            "judge_analysis": judge_result.get("analysis") if judge_result["ok"] else None,
            "judge_provider": judge_result.get("provider") if judge_result["ok"] else None,
            "judge_error": None if judge_result["ok"] else judge_result.get("error"),
            "judge_pending": False,
        })
        # The operator may switch to Manual while the provider is in flight.
        # Re-read the effective mode before applying an automatic decision.
        if auto_candidate and _mode_overrides.get(item["platform"].strip().lower(), _mode) != "auto":
            auto_candidate = False
            if item["status"] == "pending":
                should_notify = True
                created_request = dict(item)
                pending_count = sum(1 for queued in _requests.values() if queued["status"] == "pending")
        if auto_candidate and item["status"] == "pending":
            if (
                judge_result["ok"]
                and judge_score == 10
                and auto_policy != "judge_always_manual"
            ):
                item["status"] = "approved"
                item["auto"] = True
                item["final_reply"] = auto_final_reply
                item["decided_at"] = _now()
            elif judge_result["ok"] and auto_policy == "judge_regenerate":
                # All bot implementations already interpret a rejection as
                # "discard this candidate and generate a fresh reply".
                item["status"] = "rejected"
                item["auto"] = True
                item["decided_at"] = _now()
            else:
                should_notify = True
                created_request = dict(item)
                pending_count = sum(1 for queued in _requests.values() if queued["status"] == "pending")
        _persist_request_locked(item)
    if auto_candidate:
        if (
            judge_result["ok"]
            and judge_score == 10
            and auto_policy != "judge_always_manual"
        ):
            print(f"[Judge] {judge_payload['platform']} reply scored 10/10 — auto-approved")
        elif judge_result["ok"] and auto_policy == "judge_always_manual":
            print(f"[Judge] {judge_payload['platform']} reply scored {judge_score}/10 — manual approval required")
        elif judge_result["ok"] and auto_policy == "judge_regenerate":
            print(f"[Judge] {judge_payload['platform']} reply scored {judge_score}/10 — regenerating")
        elif judge_result["ok"]:
            print(f"[Judge] {judge_payload['platform']} reply scored {judge_score}/10 — holding for manual review")
        else:
            print(f"[Judge] Mistral failed for {judge_payload['platform']} — holding for manual review: {judge_result.get('error')}")
    _bump_state()
    if should_notify and created_request is not None:
        push_notifications.queue_approval(created_request, pending_count)


def _prune_history_locked():
    """Cap total stored requests so a long-running dashboard doesn't leak memory.
    Only ever drops fully decided requests, oldest first. A skip request stays
    protected until its bot acknowledges the browser action."""
    if len(_requests) <= MAX_HISTORY:
        return
    decided = sorted(
        (r for r in _requests.values() if r["status"] not in ("pending", "skip_requested")),
        key=lambda r: r["_seq"],
    )
    overflow = len(_requests) - MAX_HISTORY
    for r in decided[:overflow]:
        _requests.pop(r["id"], None)
        _delete_persisted_request_locked(r["id"])


def _active_request_for_platform_locked(platform: str) -> dict | None:
    """Return the one active request currently owned by this bot conversation.

    A platform worker processes one live conversation at a time.  If two bot
    loops (or a retried POST) submit before the first one is decided, exposing
    both cards is unsafe: one conversation appears twice and two loops can
    eventually send two replies.  Keep this check under ``_lock`` so concurrent
    submissions cannot both pass it.
    """
    platform_key = (platform or "").strip().casefold()
    return next(
        (
            item
            for item in _requests.values()
            if item.get("status") in {"pending", "approved", "sending", "skip_requested"}
            and str(item.get("platform") or "").strip().casefold() == platform_key
        ),
        None,
    )


def _retire_unacknowledged_action_locked(platform: str) -> bool:
    """Close a claimed action that no longer has a worker to acknowledge it.

    A bot cannot submit another candidate while it is still handling the
    transfer/skip decision for its current conversation.  Consequently, a new
    request POST for the same platform proves that any older ``skip_requested``
    or ``sending`` lifecycle was orphaned by a crash or restart.  Leaving one of
    those hidden actions active makes the deduplication response attach the new
    conversation to the old request: the UI reports Approval but has no pending
    card, and the bot then waits forever or acts on the wrong conversation.

    Retire only actions the previous worker had already claimed. Pending and
    approved requests retain the normal duplicate protection and can be safely
    resumed by a restarted worker.
    """
    platform_key = (platform or "").strip().casefold()
    retired = False
    for item in _requests.values():
        status = item.get("status")
        if str(item.get("platform") or "").strip().casefold() != platform_key:
            continue
        if status == "skip_requested":
            item["status"] = "cancelled"
            item["error"] = "Skip was not acknowledged before the next conversation"
            item["decided_at"] = _now()
        elif status == "sending":
            item["status"] = "failed"
            item["error"] = "Send was not acknowledged before the next approval request"
            item["sent_at"] = _now()
        else:
            continue
        _persist_request_locked(item)
        retired = True
    return retired


def _request_for_conversation_locked(platform: str, conversation_key: str):
    existing = _active_request_for_platform_locked(platform)
    if existing is not None and conversation_key and existing.get("conversation_key") != conversation_key:
        existing["status"] = "cancelled"
        existing["error"] = "Source conversation changed; replaced by a fresh approval"
        existing["decided_at"] = _now()
        _persist_request_locked(existing)
        return None
    return existing


def _duplicate_request_response(existing: dict):
    return jsonify({
        "error": "this conversation already has an active approval request",
        "duplicate": True,
        "id": existing["id"],
        "auto_hold_reason": existing.get("auto_hold_reason"),
    }), 409


# ── API ──────────────────────────────────────────────────────────────────────

@app.post("/api/requests")
def create_request():
    body = request.get_json(force=True, silent=True) or {}
    platform = (body.get("platform") or "unknown").strip()
    reply = strip_disallowed_reply_punctuation(body.get("reply") or "")
    reply_language, reply_language_code = _reply_language_for_platform(platform)
    customer_message = body.get("customer_message") or ""
    # Literal latest conversation message, regardless of sender. Older bot
    # versions only send customer_message, so retain that as a display fallback.
    last_message = body.get("last_message") or customer_message
    reply_type = (body.get("reply_type") or "").strip() or None  # e.g. "DIA" / "ASA Follow-up" (Justlo family) — None means the bot doesn't report one
    # Optional profile data supplied by a bot and shown on the dashboard so a
    # reviewer can sanity-check the context before approving.
    client_profile = body.get("client_profile") or {}
    fake_profile = body.get("fake_profile") or {}
    messages = body.get("messages") or []
    conversation_key = body.get("conversation_key") or ""
    if not isinstance(conversation_key, str) or not isinstance(messages, list):
        return jsonify({"error": "Invalid conversation context"}), 400
    if not reply.strip():
        return jsonify({"error": "reply is required"}), 400

    # Fast path for the common retry/double-detection case.  The second check
    # immediately before insertion below is still required to close the race
    # while translation and analysis run outside the lock.
    with _lock:
        retired_action = _retire_unacknowledged_action_locked(platform)
        existing = _request_for_conversation_locked(platform, conversation_key)
        if existing is not None:
            return _duplicate_request_response(existing)
    if retired_action:
        _bump_state()

    # Best-effort source->EN translation for review. The platform's configured
    # language is always what's authoritative /
    # editable / actually sent — translations are read-only context.
    translated_reply = _translate_de_en(reply, reply_language)
    reply_en = (
        strip_disallowed_reply_punctuation(translated_reply)
        if translated_reply
        else translated_reply
    )
    customer_message_en = (
        _translate_de_en(customer_message, reply_language) if customer_message else None
    )
    last_message_en = _translate_de_en(last_message, reply_language) if last_message else None

    # Meeting-alert analyzer: advisory only, never affects auto/manual routing
    # -- just a warning banner + a running conversation read for whoever ends
    # up looking at this request.
    alert_result = _analyze_meeting_alert(messages)
    meeting_alert_requested = alert_result.get("requested", False) if alert_result["ok"] else False
    meeting_alert_reason = alert_result.get("reason") if alert_result["ok"] else alert_result.get("error")
    conversation_tone = alert_result.get("tone", "") if alert_result["ok"] else ""
    conversation_direction = alert_result.get("direction", "") if alert_result["ok"] else ""
    conversation_client_expectation = alert_result.get("client_expectation", "") if alert_result["ok"] else ""

    runtime_settings = get_runtime_settings(platform)
    auto_policy = runtime_settings["auto_mode_policy"]
    with _lock:
        # A platform's own override (set on /bots) wins over the dashboard's
        # global default — this is what makes "auto for Xkuss, manual for
        # everything else" possible without a separate code path per platform.
        auto = _mode_overrides.get(platform.strip().lower(), _mode) == "auto"

    # Auto-pilot's meeting guard: every reply is checked before it can ever
    # auto-send. Classifies the customer's message when the bot forwarded one
    # (most platforms do); falls back to classifying the reply text itself for
    # the platforms that currently don't (xkuss, justlo). If a meeting is
    # detected, a stall/reschedule/decline in the platform language replaces the reply.
    # If the check itself fails (key missing/invalid, network, bad JSON), this
    # fails SAFE: falls back to pending exactly like manual mode, rather than
    # auto-sending something that was never actually checked.
    final_reply = reply
    meeting_guard = None
    meeting_guard_provider = None
    auto_hold_reason = None
    contains_meeting = None  # None = guard never ran (manual mode, or fell back before checking)
    if auto:
        classify_input = customer_message.strip() or reply
        result = _classify_meeting_message(classify_input, reply_language)
        if not result["ok"]:
            print(f"[MeetingGuard] Check failed for {platform} — holding for manual review: {result.get('error')}")
            auto_hold_reason = "Automatic mode paused this reply because the meeting check could not finish. Manual review required."
            auto = False
        else:
            meeting_guard_provider = result.get("provider")
            contains_meeting = result["contains_meeting"]
            meeting_guard = result["action"]  # recorded even for "approve" so the dashboard can show every verdict, not just the ones that changed something
            if result["contains_meeting"] and result["reply"]:
                final_reply = strip_disallowed_reply_punctuation(result["reply"])

    # Judge AI is intentionally asynchronous whenever it is enabled. The
    # provider call can outlive the bot client's POST timeout, so the card is
    # always inserted first. Direct Auto mode skips the Judge entirely; the
    # other Auto policies remain pending until the background decision arrives.
    direct_auto = auto and auto_policy == "direct"
    auto_candidate = auto and not direct_auto
    run_judge = auto_candidate or (
        not auto and runtime_settings["manual_judge_policy"] == "enabled"
    )
    judge_payload = dict(
        platform=platform,
        last_message=last_message,
        customer_message=customer_message,
        client_profile=client_profile,
        fake_profile=fake_profile,
        reply=final_reply,
    )

    req_id = str(uuid.uuid4())
    with _lock:
        # Atomic uniqueness guard: at most one active approval lifecycle may
        # belong to a worker, which itself can own only one conversation.
        _retire_unacknowledged_action_locked(platform)
        existing = _request_for_conversation_locked(platform, conversation_key)
        if existing is not None:
            return _duplicate_request_response(existing)
        now = _now()
        # Meeting checks also run outside the lock. A switch to Manual during
        # those checks must prevent Direct mode from approving on insertion.
        if _mode_overrides.get(platform.strip().lower(), _mode) != "auto":
            direct_auto = False
            auto_candidate = False
            run_judge = runtime_settings["manual_judge_policy"] == "enabled"
        _requests[req_id] = {
            "id": req_id,
            "platform": platform,
            "last_message": last_message,
            "last_message_en": last_message_en,
            "customer_message": customer_message,
            "customer_message_en": customer_message_en,
            "client_profile": client_profile,
            "fake_profile": fake_profile,
            "context": body.get("context") or "",
            "conversation_key": conversation_key,
            "messages": messages,
            "reply_type": reply_type,
            "reply": reply,
            "reply_en": reply_en,
            "reply_language": reply_language,
            "reply_language_code": reply_language_code,
            "final_reply": final_reply if direct_auto else None,
            "status": "approved" if direct_auto else "pending",
            "created_at": body.get("created_at") or now,
            "decided_at": now if direct_auto else None,
            "sent_at": None,
            "send_started_at": None,
            "send_cancelled_at": None,
            "send_cancel_revision": 0,
            "error": None,
            "auto": direct_auto,
            "auto_policy": auto_policy if auto else None,
            "meeting_guard": meeting_guard,
            "meeting_guard_provider": meeting_guard_provider,
            "auto_hold_reason": auto_hold_reason,
            "contains_meeting": contains_meeting,
            "judge_score": None,
            "judge_verdict": None,
            "judge_reasoning": None,
            "judge_analysis": None,
            "judge_provider": None,
            "judge_error": None,
            "judge_enabled": run_judge,
            "judge_pending": run_judge,
            "meeting_alert_requested": meeting_alert_requested,
            "meeting_alert_reason": meeting_alert_reason,
            "conversation_tone": conversation_tone,
            "conversation_direction": conversation_direction,
            "conversation_client_expectation": conversation_client_expectation,
            "_seq": next(_order),
        }
        _persist_request_locked(_requests[req_id])
        _prune_history_locked()
        created_request = dict(_requests[req_id])
        pending_count = sum(1 for item in _requests.values() if item["status"] == "pending")
    _bump_state()
    if not auto_candidate and not direct_auto:
        push_notifications.queue_approval(created_request, pending_count)
    if run_judge:
        _judge_pool.submit(
            _complete_judge_analysis,
            req_id,
            judge_payload,
            auto_candidate,
            final_reply,
            auto_policy,
        )
    return jsonify({"id": req_id, "auto": direct_auto, "meeting_guard": meeting_guard,
                    "auto_hold_reason": auto_hold_reason}), 201


@app.get("/api/push/config")
def push_config():
    return jsonify({
        "enabled": push_notifications.is_available(),
        "public_key": push_notifications.PUBLIC_KEY,
        "subscriptions": push_notifications.subscription_count(),
    })


@app.post("/api/push/test")
def push_test():
    if not push_notifications.is_available():
        return jsonify({"ok": False, "error": "Web Push is not configured"}), 503
    if push_notifications.subscription_count() == 0:
        return jsonify({"ok": False, "error": "No phone is subscribed"}), 409
    try:
        result = push_notifications.queue_payload({
            "title": "Zenox system check",
            "body": "Live phone notifications are working correctly.",
            "icon": "/static/icons/zenox-192-v2.png",
            "badge": "/static/icons/zenox-192-v2.png",
            "tag": "zenox-system-check",
            "url": "/",
            "pendingCount": 0,
        }).result(timeout=20)
    except Exception as error:
        return jsonify({"ok": False, "error": f"Notification test failed: {error}"}), 502
    if not result.get("sent"):
        return jsonify({
            "ok": False,
            "error": result.get("error") or "The push service did not accept the notification",
            **result,
        }), 502
    return jsonify({"ok": True, **result})


@app.post("/api/push/subscribe")
def push_subscribe():
    if not push_notifications.is_available():
        return jsonify({
            "ok": False,
            "error": "Web Push is not configured. Check pywebpush and VAPID settings.",
        }), 503
    body = request.get_json(force=True, silent=True) or {}
    subscription = body.get("subscription") or body
    try:
        count = push_notifications.add_subscription(subscription)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    if body.get("send_test", True):
        push_notifications.queue_test(subscription.get("endpoint", ""))
    return jsonify({"ok": True, "subscriptions": count})


@app.delete("/api/push/subscribe")
def push_unsubscribe():
    body = request.get_json(force=True, silent=True) or {}
    endpoint = body.get("endpoint") or ""
    count = push_notifications.remove_subscription(endpoint)
    return jsonify({"ok": True, "subscriptions": count})


@app.get("/api/mode")
def get_mode():
    with _lock:
        return jsonify({"mode": _mode})


@app.get("/api/settings")
def get_settings():
    """Return operator policies shared by every platform process."""
    return jsonify(get_runtime_settings())


@app.route("/api/bots/<slug>/settings", methods=["GET", "POST", "DELETE"])
def bot_settings(slug):
    if slug not in BOT_SETTINGS_PLATFORMS:
        return jsonify({"error": "Unknown bot settings"}), 404
    try:
        if request.method == "POST":
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                return jsonify({"error": "Settings must be a JSON object"}), 400
            update_bot_settings(slug, body)
        elif request.method == "DELETE":
            update_bot_settings(slug, None)
        config = fresh_platform_config(slug)
        settings = get_runtime_settings(slug)
        return jsonify({
            **{key: settings[key] for key in BOT_SETTINGS_KEYS},
            **{key: getattr(config, key) for key in BOT_WORKSPACE_KEYS},
        })
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    except OSError:
        return jsonify({"error": "Could not read or save bot settings"}), 500


@app.route("/api/settings/justlo-us", methods=["GET", "POST"])
def justlo_us_settings():
    fields = {"chat": ("JUSTLO_US_CHAMELEON_CHAT", "Justlo US"),
              "tab": ("JUSTLO_US_CHAMELEON_TAB", "Justlo")}
    if request.method == "POST":
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Settings must be a JSON object"}), 400
        values = {}
        for key, (env_name, default) in fields.items():
            value = body.get(key)
            if not isinstance(value, str) or not value.strip() or len(value) > 150 or any(c in value for c in "\r\n\0"):
                return jsonify({"error": f"A valid Chameleon {key} name is required"}), 400
            values[env_name] = value.strip()
        with _env_write_lock:
            for env_name, value in values.items():
                set_key(str(_ENV_PATH), env_name, value, quote_mode="always")
                os.environ[env_name] = value
    saved = dotenv_values(_ENV_PATH)
    return jsonify({key: saved.get(env_name) or default for key, (env_name, default) in fields.items()})


@app.post("/api/settings")
def save_settings():
    body = request.get_json(force=True, silent=True) or {}
    try:
        settings = update_runtime_settings(body)
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    except OSError as error:
        return jsonify({"ok": False, "error": f"Could not save settings: {error}"}), 500
    runtime_result = None
    if "runtime_visibility" in body:
        dashboard_console_updated = apply_current_console_visibility()
        launcher_console_updated = False
        launcher_reachable = False
        try:
            response = httpx.post(
                f"{LAUNCHER_CONTROL_URL}/control/runtime-visibility",
                timeout=2.5,
            )
            launcher_reachable = response.is_success
            if response.is_success:
                launcher_console_updated = bool(
                    response.json().get("console_updated")
                )
        except Exception:
            pass
        runtime_result = {
            "dashboard_console_updated": dashboard_console_updated,
            "launcher_reachable": launcher_reachable,
            "launcher_console_updated": launcher_console_updated,
            "browser_restart_required": True,
        }
    _bump_state()
    return jsonify({"ok": True, "settings": settings, "runtime": runtime_result})


@app.get("/api/judge-prompt")
def get_judge_prompt_api():
    prompt = get_judge_prompt()
    return jsonify({
        "prompt": prompt,
        "customized": judge_prompt_is_customized(),
        "max_chars": MAX_PROMPT_CHARS,
    })


@app.post("/api/judge-prompt")
def save_judge_prompt_api():
    body = request.get_json(force=True, silent=True) or {}
    try:
        prompt = save_judge_prompt(body.get("prompt"))
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    except OSError as error:
        return jsonify({"ok": False, "error": f"Could not save Judge prompt: {error}"}), 500
    return jsonify({"ok": True, "prompt": prompt, "customized": True})


@app.delete("/api/judge-prompt")
def reset_judge_prompt_api():
    try:
        prompt = reset_judge_prompt()
    except OSError as error:
        return jsonify({"ok": False, "error": f"Could not reset Judge prompt: {error}"}), 500
    return jsonify({"ok": True, "prompt": prompt, "customized": False})


@app.get("/api/instruction-prompts")
def get_instruction_prompts_api():
    return jsonify({
        "prompts": list_instruction_prompts(),
        "max_name_chars": MAX_INSTRUCTION_PROMPT_NAME_CHARS,
        "max_prompt_chars": MAX_INSTRUCTION_PROMPT_CHARS,
    })


@app.post("/api/instruction-prompts")
def save_instruction_prompt_api():
    body = request.get_json(force=True, silent=True) or {}
    try:
        saved = save_instruction_prompt(
            body.get("name"),
            body.get("prompt"),
            body.get("id"),
        )
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    except KeyError:
        return jsonify({"ok": False, "error": "Instruction prompt not found"}), 404
    except OSError as error:
        return jsonify({"ok": False, "error": f"Could not save instruction prompt: {error}"}), 500
    return jsonify({"ok": True, "prompt": saved})


@app.delete("/api/instruction-prompts/<prompt_id>")
def delete_instruction_prompt_api(prompt_id):
    try:
        deleted = delete_instruction_prompt(prompt_id)
    except KeyError:
        return jsonify({"ok": False, "error": "Instruction prompt not found"}), 404
    except OSError as error:
        return jsonify({"ok": False, "error": f"Could not delete instruction prompt: {error}"}), 500
    return jsonify({"ok": True, "prompt": deleted})


def _hold_auto_approvals_locked():
    """Apply a Manual switch to automatic replies still in their send timer."""
    for item in _requests.values():
        mode = _mode_overrides.get(item["platform"].strip().lower(), _mode)
        if mode == "manual" and item.get("auto") and item["status"] == "approved":
            item.update(status="pending", auto=False, decided_at=None, send_started_at=None)
            item["send_cancel_revision"] = int(item.get("send_cancel_revision") or 0) + 1
            _persist_request_locked(item)


@app.post("/api/mode")
def set_mode():
    global _mode
    body = request.get_json(force=True, silent=True) or {}
    mode = body.get("mode")
    if mode not in ("manual", "auto"):
        return jsonify({"error": "mode must be 'manual' or 'auto'"}), 400
    with _lock:
        _mode = mode
        _hold_auto_approvals_locked()
        _persist_dashboard_state_locked()
    _bump_state()
    return jsonify({"ok": True, "mode": mode})


@app.get("/api/mode/override")
def get_mode_override():
    platform = (request.args.get("platform") or "").strip().lower()
    runtime_label = _runtime_label(platform)
    if runtime_label is None:
        return jsonify({"error": f"unknown bot '{platform}'"}), 404
    mode_key = runtime_label.casefold()
    with _lock:
        override = _mode_overrides.get(mode_key)
        effective = override or _mode
    return jsonify({"platform": platform, "override": override, "mode": _mode, "effective": effective})


@app.post("/api/mode/override")
def set_mode_override():
    body = request.get_json(force=True, silent=True) or {}
    platform = (body.get("platform") or "").strip().lower()
    runtime_label = _runtime_label(platform)
    if runtime_label is None:
        return jsonify({"error": f"unknown bot '{platform}'"}), 404
    mode_key = runtime_label.casefold()
    mode = body.get("mode")
    if mode not in ("manual", "auto", "default"):
        return jsonify({"error": "mode must be 'manual', 'auto', or 'default'"}), 400
    with _lock:
        if mode == "default":
            _mode_overrides.pop(mode_key, None)
        else:
            _mode_overrides[mode_key] = mode
        effective = _mode_overrides.get(mode_key, _mode)
        _hold_auto_approvals_locked()
        _persist_dashboard_state_locked()
    _bump_state()
    # Approval mode is read live per-request (see create_request()) — no
    # restart needed for this one to take effect, unlike Source above.
    return jsonify({"ok": True, "platform": platform, "effective": effective})


def _platform_catalog():
    platforms = [
        {
            "slug": platform.slug,
            "name": platform.label,
            "color": platform.color,
            "self_managed": platform.self_managed,
        }
        for platform in PLATFORMS
    ]
    for account in list_accounts():
        base = PLATFORM_BY_SLUG[account["platform_type"]]
        platforms.append({
            "slug": account["id"],
            "name": account["label"],
            "color": base.color,
            "self_managed": base.self_managed,
            "platform_type": account["platform_type"],
            "additional": True,
        })
    # Additional accounts need an identity of their own, even when they share
    # a platform type. Keep colors stable across snapshots and restarts.
    import colorsys
    import hashlib
    used = {item["color"] for item in platforms if not item.get("additional")}
    for item in platforms:
        if not item.get("additional"):
            continue
        hue = int(hashlib.sha256(item["slug"].encode()).hexdigest()[:8], 16) % 360
        for offset in range(360):
            rgb = colorsys.hls_to_rgb(((hue + offset * 137.508) % 360) / 360, .65, .7)
            color = "#" + "".join(f"{round(channel * 255):02x}" for channel in rgb)
            if color not in used:
                break
        item["color"] = color
        used.add(color)
    return platforms


@app.get("/api/platforms")
def list_platforms():
    return jsonify(_platform_catalog())


@app.get("/api/requests")
def list_requests():
    status = request.args.get("status")
    limit = request.args.get("limit", type=int)
    with _lock:
        items = list(_requests.values())
    if status:
        wanted = set(status.split(","))
        items = [r for r in items if r["status"] in wanted]
    items.sort(key=lambda r: r["_seq"], reverse=True)
    if limit:
        items = items[:limit]
    return jsonify([{k: v for k, v in r.items() if k != "_seq"} for r in items])


@app.get("/api/requests/<req_id>")
def get_request(req_id):
    with _lock:
        r = _requests.get(req_id)
    if not r:
        return jsonify({"error": "not found"}), 404
    return jsonify({k: v for k, v in r.items() if k != "_seq"})


@app.post("/api/requests/<req_id>/translate-to-german")
def translate_request_to_german(req_id):
    body = request.get_json(force=True, silent=True) or {}
    english_reply = body.get("english_reply")
    if not isinstance(english_reply, str) or not english_reply.strip():
        return jsonify({"ok": False, "error": "English reply is required"}), 400
    english_reply = english_reply.strip()
    if len(english_reply) > 8000:
        return jsonify({"ok": False, "error": "English reply must be 8000 characters or fewer"}), 400

    # Validate before making the provider call, then verify the state again
    # afterwards in case another reviewer decided the card in the meantime.
    with _lock:
        item = _requests.get(req_id)
        if item is None:
            return jsonify({"ok": False, "error": "not found"}), 404
        if item["status"] != "pending":
            return jsonify({"ok": False, "error": f"already {item['status']}"}), 409
        target_language = item.get("reply_language") or "German"
        target_language_code = item.get("reply_language_code") or "DE"

    try:
        translated_reply = _translate_en_to_language_with_mistral(
            english_reply, target_language
        )
    except Exception as error:
        return jsonify({
            "ok": False,
            "error": f"Mistral translation failed: {str(error)[:240]}",
        }), 502

    with _lock:
        item = _requests.get(req_id)
        if item is None:
            return jsonify({"ok": False, "error": "not found"}), 404
        if item["status"] != "pending":
            return jsonify({"ok": False, "error": f"already {item['status']}"}), 409
        item["reply_en"] = english_reply
        item["reply"] = translated_reply
        item["translated_from_english"] = True
        _persist_request_locked(item)
    _bump_state()
    return jsonify({
        "ok": True,
        "reply": translated_reply,
        "reply_de": translated_reply,
        "reply_en": english_reply,
        "reply_language": target_language,
        "reply_language_code": target_language_code,
    })


@app.post("/api/requests/<req_id>/approve")
def approve_request(req_id):
    body = request.get_json(force=True, silent=True) or {}
    with _lock:
        r = _requests.get(req_id)
        if not r:
            return jsonify({"error": "not found"}), 404
        if r["status"] != "pending":
            return jsonify({"error": f"already {r['status']}"}), 409
        edited = body.get("edited_reply")
        r["final_reply"] = (
            strip_disallowed_reply_punctuation(edited)
            if isinstance(edited, str) and edited.strip()
            else r["reply"]
        )
        r["status"] = "approved"
        r["decided_at"] = _now()
        r["send_started_at"] = None
        r["error"] = None
        _persist_request_locked(r)
    _bump_state()
    return jsonify({"ok": True})


@app.post("/api/requests/<req_id>/cancel-send")
def cancel_approved_send(req_id):
    """Return an approved, not-yet-claimed reply to manual review.

    The bot polls this state during its human-like send delay. Moving the
    request back to ``pending`` stops that countdown and makes the same card,
    with the last approved platform-language text, editable again.
    """
    with _lock:
        r = _requests.get(req_id)
        if not r:
            return jsonify({"error": "not found"}), 404
        if r["status"] != "approved":
            return jsonify({"error": f"cannot cancel send from {r['status']}"}), 409
        r["reply"] = r.get("final_reply") or r["reply"]
        # The old translation may no longer match an edited platform-language reply.
        r["reply_en"] = ""
        r["status"] = "pending"
        r["auto"] = False
        r["decided_at"] = None
        r["send_started_at"] = None
        r["send_cancelled_at"] = _now()
        r["send_cancel_revision"] = int(r.get("send_cancel_revision") or 0) + 1
        r["error"] = None
        _persist_request_locked(r)
    _bump_state()
    return jsonify({"ok": True})


@app.post("/api/requests/<req_id>/sending")
def claim_request_send(req_id):
    """Atomically commit an approved reply to the platform Send click.

    ``Cancel send`` is accepted only before this transition. This lock-backed
    claim removes the final timer/cancel race across dashboard and bot
    processes.
    """
    with _lock:
        r = _requests.get(req_id)
        if not r:
            return jsonify({"error": "not found"}), 404
        if r["status"] == "sending":
            return jsonify({"ok": True, "final_reply": r.get("final_reply")})
        if r["status"] != "approved":
            return jsonify({"error": f"cannot start send from {r['status']}"}), 409
        r["status"] = "sending"
        r["send_started_at"] = _now()
        _persist_request_locked(r)
    _bump_state()
    return jsonify({"ok": True, "final_reply": r.get("final_reply")})


@app.post("/api/requests/<req_id>/reject")
def reject_request(req_id):
    body = request.get_json(force=True, silent=True) or {}
    instruction = body.get("instruction") or ""
    if not isinstance(instruction, str):
        return jsonify({"error": "instruction must be text"}), 400
    instruction = instruction.strip()
    if len(instruction) > 4000:
        return jsonify({"error": "instruction must be 4000 characters or fewer"}), 400
    with _lock:
        r = _requests.get(req_id)
        if not r:
            return jsonify({"error": "not found"}), 404
        if r["status"] != "pending":
            return jsonify({"error": f"already {r['status']}"}), 409
        r["regeneration_instruction"] = instruction
        r["status"] = "rejected"
        r["decided_at"] = _now()
        _persist_request_locked(r)
    _bump_state()
    return jsonify({"ok": True})


@app.post("/api/requests/<req_id>/cancel")
def cancel_request(req_id):
    """Abandon a pending request entirely — unlike reject, the bot does not
    regenerate and resubmit; it restarts/redetects the chat instead. Used both
    by the dashboard's Cancel button and by a bot that notices its own chat
    closed out from under a still-pending request (see request_approval()'s
    chat_still_active check in core/approval.py)."""
    with _lock:
        r = _requests.get(req_id)
        if not r:
            return jsonify({"error": "not found"}), 404
        if r["status"] != "pending":
            return jsonify({"error": f"already {r['status']}"}), 409
        r["status"] = "cancelled"
        r["decided_at"] = _now()
        _persist_request_locked(r)
    _bump_state()
    return jsonify({"ok": True})


@app.post("/api/requests/<req_id>/skip")
def skip_request(req_id):
    """Ask a supported bot to transfer or leave its loaded conversation.

    The request stays ``skip_requested`` until the bot acknowledges that the
    real platform UI action succeeded. Xkuss leaves via Home. The shared
    Justlo-family engine tries ``Übergeben`` first and presses
    ``Überspringen`` only when no other moderator is available.
    """
    with _lock:
        r = _requests.get(req_id)
        if not r:
            return jsonify({"error": "not found"}), 404
        if r["status"] != "pending":
            return jsonify({"error": f"already {r['status']}"}), 409
        platform = (r.get("platform") or "").strip().lower()
        platform_type = _platform_type_for_runtime_name(platform)
        if platform_type not in SKIPPABLE_APPROVAL_PLATFORMS:
            return jsonify({
                "error": "Skip conversation is only available for Xkuss and Justlo-family bots"
            }), 400
        r["status"] = "skip_requested"
        r["decided_at"] = _now()
        _persist_request_locked(r)
    _bump_state()
    return jsonify({"ok": True})


@app.post("/api/requests/<req_id>/skipped")
def mark_request_skipped(req_id):
    """Bot acknowledgement that the transfer-or-skip action succeeded."""
    body = request.get_json(force=True, silent=True) or {}
    result = (body.get("result") or "skipped").strip().lower()
    if result not in ("skipped", "transferred"):
        return jsonify({"error": "result must be 'skipped' or 'transferred'"}), 400
    with _lock:
        r = _requests.get(req_id)
        if not r:
            return jsonify({"error": "not found"}), 404
        if r["status"] == result:
            return jsonify({"ok": True})
        if r["status"] != "skip_requested":
            return jsonify({"error": f"cannot mark skipped from {r['status']}"}), 409
        r["status"] = result
        r["sent_at"] = _now()
        _persist_request_locked(r)
    _bump_state()
    return jsonify({"ok": True})


@app.post("/api/requests/<req_id>/sent")
def mark_sent(req_id):
    with _lock:
        r = _requests.get(req_id)
        if not r:
            return jsonify({"error": "not found"}), 404
        if r["status"] == "sent":
            return jsonify({"ok": True})
        if r["status"] not in ("approved", "sending"):
            return jsonify({"error": f"cannot mark sent from {r['status']}"}), 409
        r["status"] = "sent"
        r["sent_at"] = _now()
        _persist_request_locked(r)
    _bump_state()
    return jsonify({"ok": True})


@app.post("/api/requests/<req_id>/failed")
def mark_failed(req_id):
    body = request.get_json(force=True, silent=True) or {}
    with _lock:
        r = _requests.get(req_id)
        if not r:
            return jsonify({"error": "not found"}), 404
        if r["status"] == "failed":
            return jsonify({"ok": True})
        if r["status"] not in ("approved", "sending"):
            return jsonify({"error": f"cannot mark failed from {r['status']}"}), 409
        r["status"] = "failed"
        r["error"] = body.get("error") or ""
        r["sent_at"] = _now()
        _persist_request_locked(r)
    _bump_state()
    return jsonify({"ok": True})


@app.post("/api/status")
def update_status():
    """Receive bot stage, retry, warning, and recovery-checkpoint telemetry."""
    body = request.get_json(force=True, silent=True) or {}
    platform = (body.get("platform") or "").strip()
    if not platform:
        return jsonify({"error": "platform is required"}), 400
    try:
        retry_count = max(0, int(body.get("retry_count") or 0))
    except (TypeError, ValueError):
        retry_count = 0
    try:
        pid = int(body.get("pid")) if body.get("pid") is not None else None
    except (TypeError, ValueError):
        pid = None
    if pid is not None and pid <= 0:
        pid = None
    with _lock:
        previous = _status.get(platform)
        current = {
            "pid": pid,
            "state": body.get("state") or "unknown",
            "detail": body.get("detail") or "",
            "retry_count": retry_count,
            "warning": body.get("warning") or "",
            "checkpoint": body.get("checkpoint") or "",
            "cancellable_send": bool(body.get("cancellable_send")),
            "components": (
                body.get("components")
                if isinstance(body.get("components"), dict)
                else ((previous or {}).get("components") or {})
            ),
            "updated_at": _now(),
        }
        _status[platform] = current
        # Periodic status posts are heartbeats as well as state reports. Keep
        # their timestamp current, but rebuild every dashboard only when the
        # meaningful workflow state changed.
        changed = previous is None or any(
            previous.get(key) != current.get(key)
            for key in current
            if key != "updated_at"
        )
    if changed:
        _bump_state()
    return jsonify({"ok": True})


@app.get("/api/status")
def list_status():
    with _lock:
        return jsonify(dict(_status))


@app.get("/api/health")
def health():
    return jsonify({"ok": True})


# ── Control panel (proxies launch_all.py's control API) ────────────────────
# Browser JS never talks to LAUNCHER_CONTROL_URL directly — it goes through
# these two routes so the control port stays loopback-only and this page's
# existing Basic Auth (if configured) still gates it.
#
# The actual httpx call is polled in a background thread rather than made
# inline on every request: when the control server isn't running at all (the
# common case for a standalone dashboard), connecting to a closed local port
# can itself take 1-3s to fail depending on the OS/network stack — fine for
# an occasional page-load fetch, but fatal to /ws/live's whole point if it
# happened inline in that loop (every connected socket would stall its
# state-changed push behind a multi-second dead TCP attempt). Polling once in
# the background and having every reader hit an in-memory cache decouples the
# two completely, and also means N open dashboards cost the control server
# one poll every couple seconds, not N.
_control_cache_lock = threading.Lock()
_control_cache: dict = {"ok": False, "available": False, "error": "not checked yet"}
_checkinall_lock = threading.Lock()


_CONTROL_TIMEOUT = httpx.Timeout(connect=0.5, read=1.5, write=1.5, pool=1.5)


def _fetch_control_status_live() -> dict:
    try:
        r = httpx.get(f"{LAUNCHER_CONTROL_URL}/control/status", timeout=_CONTROL_TIMEOUT)
        r.raise_for_status()
        data = r.json()
        data["available"] = True
        return data
    except Exception as e:
        return {"ok": False, "available": False, "error": str(e)}


def _control_status_cached() -> dict:
    with _control_cache_lock:
        return dict(_control_cache)


def _control_status_poller():
    """Runs for the lifetime of the process. Backs off while the control
    server is unreachable (the common case for a standalone dashboard with no
    bots running) instead of retrying a doomed connection every 2s forever —
    each attempt still costs a real TCP round trip's worth of GIL time even
    though it fails fast, and there's no point paying that continuously for a
    service that isn't running."""
    global _control_cache
    interval = 2.0
    while True:
        result = _fetch_control_status_live()
        previous = _control_status_cached()
        # Uptime is display-only and changes every second. Ignoring it here
        # prevents a full WebSocket snapshot and DOM rebuild every poll while
        # still pushing every meaningful lifecycle change immediately.
        def semantic(value):
            if not isinstance(value, dict):
                return value
            return {
                key: semantic(item)
                for key, item in value.items()
                if key != "uptime"
            }

        changed = semantic(result) != semantic(previous)
        with _control_cache_lock:
            _control_cache = result
        if changed:
            _bump_state()
        interval = 2.0 if result.get("available") else min(interval * 1.5, 20.0)
        time.sleep(interval)


threading.Thread(target=_control_status_poller, daemon=True).start()


@app.get("/api/control/status")
def control_status():
    return jsonify(_control_status_cached())


# ── Live push (/ws/live) ────────────────────────────────────────────────────
# One WebSocket per open dashboard tab, each running ws_live() below. Every
# mutation above calls _bump_state() right after releasing _lock, which wakes
# every connected socket's _state_cond.wait() immediately — so a card that
# changes on one screen (approved from a phone, say) shows up on every other
# open dashboard within a beat, and the same push is what lets a "Restarting…"
# detector flip to "Idle" live once the bot reconnects, no reload needed.
# Purely additive: the dashboard's HTTP polling (GET /api/requests etc.) still
# works unmodified, so a browser that can't do WebSockets, or a deploy that
# doesn't have flask-sock installed (see the optional import up top), falls
# back to that with zero behavior change — see refresh() in the page's JS.

def _requests_snapshot(pending: bool, limit: int | None = None) -> list[dict]:
    with _lock:
        items = [r for r in _requests.values() if (r["status"] == "pending") == pending]
        items.sort(key=lambda r: r["_seq"], reverse=True)
        if limit:
            items = items[:limit]
        return [{k: v for k, v in r.items() if k != "_seq"} for r in items]


def _full_snapshot() -> dict:
    with _lock:
        mode = _mode
        status = dict(_status)
    return {
        "type": "snapshot",
        "platforms": _platform_catalog(),
        "pending": _requests_snapshot(pending=True),
        "history": _requests_snapshot(pending=False, limit=300),
        "status": status,
        "mode": mode,
        "control": _control_status_cached(),
        "bots": _all_bot_statuses(),
        "health": _bot_health_snapshot(),
    }


if sock:
    @sock.route("/ws/live")
    def ws_live(ws):
        last_version = None
        try:
            while True:
                send_snapshot = False
                with _state_cond:
                    if last_version is None or _state_version != last_version:
                        send_snapshot = True
                    else:
                        _state_cond.wait(timeout=15.0)
                        send_snapshot = _state_version != last_version
                    last_version = _state_version
                if send_snapshot:
                    ws.send(json.dumps(_full_snapshot()))
                else:
                    # Reconcile liveness even when a worker exits silently.
                    ws.send(json.dumps(_full_snapshot()))
        except ConnectionClosed:
            pass
        except Exception:
            pass

    @sock.route("/ws/approval/<request_id>")
    def ws_approval(ws, request_id):
        """Small decision stream for one bot; never sends dashboard history."""
        last_payload = None
        try:
            while True:
                with _lock:
                    item = _requests.get(request_id)
                    current = (
                        {key: value for key, value in item.items() if key != "_seq"}
                        if item else None
                    )
                payload = json.dumps(
                    {"type": "approval", "request": current},
                    ensure_ascii=False,
                    sort_keys=True,
                )
                if payload != last_payload:
                    ws.send(payload)
                    last_payload = payload
                else:
                    ws.send(json.dumps({"type": "heartbeat"}))
                if current and current.get("status") in {
                    "approved", "rejected", "cancelled", "skip_requested",
                }:
                    return
                with _state_cond:
                    _state_cond.wait(timeout=15.0)
        except ConnectionClosed:
            pass
        except Exception:
            pass


@app.post("/api/control/command")
def control_command():
    body = request.get_json(force=True, silent=True) or {}
    cmd = (body.get("cmd") or "").strip().lower()
    target = (body.get("target") or "all").strip().lower()
    if not cmd:
        return jsonify({"ok": False, "error": "cmd is required"}), 400
    if target != "all" and target not in PLATFORM_BY_SLUG and get_account(target) is None:
        return jsonify({"ok": False, "error": f"unknown platform '{target}'"}), 404
    if cmd == "pools" and target not in {"justlo", "linduu", "linduu_us", "gnoxx", "justlo_fr", "justlo_us", "justlo_uk"}:
        return jsonify({
            "ok": False,
            "error": "Pools is available only for Justlo-family moderation consoles",
        }), 400

    # Keep Stop identical on the Approval Queue and Bots pages: both stop the
    # worker, close only this bot's dedicated Chrome session, and cancel cards
    # that the stopped worker can no longer finish.
    if cmd == "stop" and target != "all":
        return bots_stop(target)

    # Pause flags are deliberately file-based inside every worker, so the web
    # app can control them even when the optional launcher API is offline.
    if cmd in ("pause", "resume"):
        statuses = _all_bot_statuses()
        targets = (
            [slug for slug, status in statuses.items() if status.get("running")]
            if target == "all"
            else [target]
        )
        for slug in targets:
            flag = pause_flag_path(slug)
            if cmd == "pause":
                flag.touch()
            else:
                flag.unlink(missing_ok=True)
        _bump_state()
        verb = "Paused" if cmd == "pause" else "Resumed"
        return jsonify({
            "ok": True,
            "output": f"{verb} {len(targets)} running bot(s) from the web dashboard.",
        })

    if cmd in ("checkinall", "checkinsall", "ca"):
        # Run this here instead of proxying it to launch_all.py. That keeps the
        # dashboard calculator on the current extraction code even when the
        # long-running launcher was started before an update.
        if not _checkinall_lock.acquire(blocking=False):
            return jsonify({"ok": False, "error": "Check-in All is already running"}), 409
        try:
            from core.checkinall import gather_and_write, load_latest_result
            platforms = ["gold", "gold2", "diamond", "platin", "s69", "ml",
                         "xkuss", "justlo", "linduu", "linduu_us", "gnoxx", "justlo_fr", "justlo_us", "justlo_uk"]
            text, path = asyncio.run(gather_and_write(platforms))
            return jsonify({
                "ok": True,
                "output": f"{text}\n[checkinall] Note saved to {path}",
                "result": load_latest_result(),
            })
        except Exception as error:
            return jsonify({"ok": False, "error": f"Check-in All failed: {error}"}), 500
        finally:
            _checkinall_lock.release()

    control_available = bool(_control_status_cached().get("available"))
    # Pools is always handled by the current dashboard code so it works even
    # when the long-running launcher predates this command. Other browser
    # operations stay local only when launcher control is unavailable.
    if cmd == "pools" or (cmd in ("fix", "chameleon", "extractor") and target in {"justlo_fr", "linduu_us", "justlo_us", "justlo_uk"}) or (
        not control_available and cmd in ("fix", "chameleon", "extractor")
    ):
        statuses = _all_bot_statuses()
        targets = (
            [slug for slug, status in statuses.items() if status.get("running")]
            if target == "all"
            else [target]
        )
        try:
            output = asyncio.run(run_browser_operation(cmd, targets))
            if cmd == "pools":
                pause_flag_path(target).unlink(missing_ok=True)
                _bump_state()
            return jsonify({"ok": True, "output": output})
        except Exception as error:
            return jsonify({"ok": False, "error": f"{cmd.title()} failed: {error}"}), 500

    try:
        r = httpx.post(
            f"{LAUNCHER_CONTROL_URL}/control/command",
            json={"cmd": cmd, "target": target},
            # fix/checkins/checkinall drive real Chrome tabs and can take a while
            timeout=120,
        )
        if cmd == "pools" and r.is_success:
            # Pools is a recovery/resume action. Clear a pending dashboard pause
            # only after the real browser click succeeds.
            pause_flag_path(target).unlink(missing_ok=True)
            _bump_state()
        if cmd == "restart" and target != "all" and r.is_success:
            # The old worker may have been blocked inside wait_for_approval().
            # Once it is replaced, that card can never complete and must not
            # remain actionable beside the new worker's card.
            _cancel_pending_for_platform(
                target,
                "Bot restarted; stale approval card cancelled",
            )
        return Response(r.content, status=r.status_code, mimetype="application/json")
    except Exception as e:
        return jsonify({"ok": False, "error": f"Launcher control server unreachable at {LAUNCHER_CONTROL_URL}: {e}"}), 502


# ── Dashboard page ──────────────────────────────────────────────────────────

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<meta name="theme-color" content="#09090b" />
<meta name="apple-mobile-web-app-capable" content="yes" />
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
<meta name="apple-mobile-web-app-title" content="Zenox" />
<link rel="manifest" href="/static/manifest.webmanifest" />
<link rel="icon" type="image/png" href="/static/icons/zenox-192-v2.png" />
<link rel="apple-touch-icon" href="/static/icons/zenox-180-v2.png" />
<title>Chat Approval Dashboard</title>
<style>
  :root {
    --background: #09090b; --foreground: #fafafa;
    --card: #18181b; --card-foreground: #fafafa;
    --border: #27272a; --input: #27272a;
    --muted: #18181b; --muted-foreground: #a1a1aa;
    --accent: #27272a; --accent-foreground: #fafafa;
    --primary: #6366f1; --primary-foreground: #fafafa;
    --success: #22c55e; --success-foreground: #052e16;
    --destructive: #ef4444; --destructive-foreground: #450a0a;
    --warning: #eab308; --info: #38bdf8; --violet: #a78bfa;
    --ring: #6366f1;
    --radius: 10px;
    --sidebar-w: 248px;
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { height: 100%; overflow-x: hidden; }
  body {
    margin: 0; background: var(--background); color: var(--foreground);
    font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, Arial, sans-serif;
    display: flex; width: 100%;
  }
  body.drawer-open { overflow: hidden; }
  ::selection { background: var(--primary); color: #fff; }

  /* ── Mobile top bar (hidden on desktop) ─────────────────────────────── */
  #mobileBar { display: none; }

  /* ── Sidebar ─────────────────────────────────────────────────────── */
  #sidebar {
    width: var(--sidebar-w); flex: none; height: 100vh; height: 100dvh; position: sticky; top: 0;
    background: var(--card); border-right: 1px solid var(--border);
    display: flex; flex-direction: column; overflow-y: auto;
  }
  #backdrop { display: none; }
  .brand {
    display: flex; align-items: center; gap: 9px; padding: 18px 18px 14px;
    border-bottom: 1px solid var(--border);
  }
  .brand-dot {
    width: 9px; height: 9px; border-radius: 999px; background: var(--success);
    box-shadow: 0 0 0 3px rgba(34,197,94,.18);
    animation: pulse 2s ease-in-out infinite;
  }
  @keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: .4; } }
  .brand-text { font-weight: 600; font-size: 14px; letter-spacing: -.01em; }
  .brand-sub { color: var(--muted-foreground); font-size: 11.5px; margin-left: auto; }

  .mode-box { padding: 14px 18px; border-bottom: 1px solid var(--border); }
  .mode-toggle {
    display: flex; align-items: center; gap: 9px; width: 100%;
    background: var(--muted); border: 1px solid var(--border); border-radius: 9px;
    padding: 9px 11px; cursor: pointer; font: inherit; text-align: left;
    transition: background .15s, border-color .15s;
  }
  .mode-toggle:hover { filter: brightness(1.1); }
  .mode-switch {
    position: relative; flex: none; width: 34px; height: 19px; border-radius: 999px;
    background: var(--border); transition: background .15s;
  }
  .mode-switch::after {
    content: ""; position: absolute; top: 2px; left: 2px; width: 15px; height: 15px;
    border-radius: 999px; background: #fff; transition: transform .15s;
  }
  .mode-toggle.auto .mode-switch { background: var(--destructive); }
  .mode-toggle.auto .mode-switch::after { transform: translateX(15px); }
  .mode-toggle-label { font-size: 13px; font-weight: 650; color: var(--foreground); }
  .mode-toggle.auto .mode-toggle-label { color: var(--destructive); }
  .mode-toggle-hint { margin: 7px 1px 0; font-size: 11px; color: var(--muted-foreground); line-height: 1.45; }
  .sound-toggle {
    margin-top: 10px; width: 100%; display: flex; align-items: center; justify-content: center; gap: 6px;
    background: var(--muted); border: 1px solid var(--border); border-radius: 9px;
    padding: 7px 11px; cursor: pointer; font: inherit; font-size: 12px; font-weight: 600; color: var(--foreground);
    transition: background .15s, border-color .15s;
  }
  .sound-toggle:hover { filter: brightness(1.1); }
  .sound-toggle.muted { color: var(--muted-foreground); }
  .sound-toggle.push-active { color: var(--success); border-color: color-mix(in srgb, var(--success) 50%, var(--border)); }
  .sound-toggle.push-warn { color: var(--warning); }
  nav { padding: 10px; flex: 1; }
  .nav-label {
    font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: .06em;
    color: var(--muted-foreground); padding: 10px 10px 6px;
  }
  .nav-item {
    display: flex; align-items: center; gap: 9px; width: 100%; text-align: left;
    background: transparent; border: none; color: var(--muted-foreground);
    padding: 7px 10px; border-radius: 7px; font: inherit; font-size: 13px;
    cursor: pointer; margin-bottom: 1px; transition: background .12s, color .12s;
  }
  .nav-item:hover { background: var(--accent); color: var(--foreground); }
  .nav-item.has-pending { color: var(--foreground); background: color-mix(in srgb, var(--pc, var(--accent)) 12%, transparent); }
  .nav-dot {
    width: 8px; height: 8px; border-radius: 999px; flex: none;
    background: var(--pc, var(--border));
  }
  .nav-item.has-pending .nav-dot {
    box-shadow: 0 0 0 3px color-mix(in srgb, var(--pc, var(--warning)) 30%, transparent);
  }
  .nav-count {
    margin-left: auto; font-size: 11px; font-weight: 600; color: var(--muted-foreground);
    background: var(--accent); border-radius: 999px; min-width: 20px; text-align: center;
    padding: 1px 6px;
  }
  .nav-item.has-pending .nav-count { background: var(--pc, var(--primary)); color: #fff; }
  .nav-detector {
    font-size: 10.5px; color: var(--muted-foreground); padding: 0 10px 6px 27px;
    margin-top: -3px; margin-bottom: 2px; display: flex; align-items: center; gap: 5px;
  }
  .nav-detector .det-dot { width: 6px; height: 6px; border-radius: 999px; flex: none; background: var(--border); }
  .nav-detector.live .det-dot { background: var(--det, var(--success)); box-shadow: 0 0 0 2px color-mix(in srgb, var(--det, var(--success)) 30%, transparent); animation: pulse 2s ease-in-out infinite; }
  .nav-detector.offline { opacity: .55; }
  .detector-pill {
    display: inline-flex; align-items: center; gap: 6px; font-size: 11px; font-weight: 600;
    padding: 3px 10px; border-radius: 999px; background: var(--accent); color: var(--muted-foreground);
    border: 1px solid var(--border);
  }
  .detector-pill .det-dot { width: 7px; height: 7px; border-radius: 999px; background: var(--border); flex: none; }
  .detector-pill.live { color: var(--foreground); background: color-mix(in srgb, var(--det, var(--accent)) 16%, var(--card)); border-color: color-mix(in srgb, var(--det, var(--border)) 45%, transparent); }
  .detector-pill.live .det-dot { background: var(--det, var(--success)); box-shadow: 0 0 0 2px color-mix(in srgb, var(--det, var(--success)) 30%, transparent); animation: pulse 2s ease-in-out infinite; }
  .detector-pill.offline { opacity: .6; }
  .workflow-status {
    margin: 8px 0 14px; padding: 10px 12px; border: 1px solid var(--border);
    border-radius: 10px; background: color-mix(in srgb, var(--card) 88%, transparent);
  }
  .bot-health-overview {
    margin: 0 0 14px; padding: 11px 12px; border: 1px solid var(--border);
    border-radius: 10px; background: rgba(9,9,11,.55);
  }
  .health-overview-head { display:flex; align-items:center; gap:8px; margin-bottom:9px; }
  .health-overall {
    padding:3px 8px; border:1px solid var(--border); border-radius:999px;
    font-size:10.5px; font-weight:750; text-transform:uppercase; letter-spacing:.04em;
  }
  .health-overall.healthy { color:var(--success); border-color:rgba(34,197,94,.35); background:rgba(34,197,94,.09); }
  .health-overall.busy { color:var(--info); border-color:rgba(56,189,248,.35); background:rgba(56,189,248,.09); }
  .health-overall.warning { color:var(--warning); border-color:rgba(234,179,8,.35); background:rgba(234,179,8,.09); }
  .health-overall.critical { color:var(--destructive); border-color:rgba(239,68,68,.35); background:rgba(239,68,68,.09); }
  .health-overall.offline { color:var(--muted-foreground); }
  .health-heartbeat { color:var(--muted-foreground); font-size:11px; margin-left:auto; }
  .health-metrics { display:grid; grid-template-columns:repeat(auto-fit,minmax(110px,1fr)); gap:7px; }
  .health-metric { padding:7px 8px; border:1px solid var(--border); border-radius:8px; background:var(--card); min-width:0; }
  .health-metric span { display:block; color:var(--muted-foreground); font-size:9.5px; text-transform:uppercase; letter-spacing:.04em; }
  .health-metric strong { display:block; margin-top:2px; font-size:11.5px; overflow-wrap:anywhere; }
  .health-components { display:grid; grid-template-columns:repeat(auto-fit,minmax(82px,1fr)); gap:6px; margin-top:8px; }
  .health-component { display:flex; align-items:center; gap:5px; color:var(--muted-foreground); font-size:10.5px; min-width:0; }
  .health-component i { width:7px; height:7px; border-radius:50%; background:var(--border); flex:none; }
  .health-component.ok i { background:var(--success); }
  .health-component.warning i,.health-component.checking i { background:var(--warning); }
  .health-component.error i,.health-component.blocked i { background:var(--destructive); }
  .health-alert-list { display:grid; gap:5px; margin-top:9px; }
  .health-alert-item { padding:6px 8px; border-radius:7px; background:rgba(239,68,68,.09); color:#fca5a5; font-size:10.5px; }
  .health-error { margin-top:8px; color:#fca5a5; font-size:11.5px; overflow-wrap:anywhere; }
  .workflow-steps { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
  .workflow-step {
    font-size: 10.5px; font-weight: 650; color: var(--muted-foreground);
    padding: 3px 7px; border-radius: 999px; border: 1px solid var(--border);
  }
  .workflow-step.done { color: var(--success); border-color: color-mix(in srgb, var(--success) 38%, var(--border)); }
  .workflow-step.active { color: var(--foreground); background: color-mix(in srgb, var(--pc) 20%, var(--accent)); border-color: var(--pc); }
  .workflow-arrow { color: var(--muted-foreground); font-size: 10px; }
  .workflow-detail { margin-top: 7px; font-size: 11.5px; color: var(--muted-foreground); display: flex; gap: 10px; flex-wrap: wrap; overflow-wrap: anywhere; }
  .workflow-warning { color: var(--warning); }
  .workflow-checkpoint { color: var(--info); }
  .sidebar-foot {
    padding: 12px 18px; border-top: 1px solid var(--border);
    color: var(--muted-foreground); font-size: 11.5px;
  }

  /* ── Main ────────────────────────────────────────────────────────── */
  #main { flex: 1; min-width: 0; padding: 26px 32px 60px; max-width: 1280px; }
  .page-head { margin-bottom: 22px; }
  .page-head h1 { font-size: 20px; margin: 0 0 4px; letter-spacing: -.01em; }
  .page-head p { margin: 0; color: var(--muted-foreground); font-size: 13.5px; }

  .test-box {
    background: var(--card); border: 1px solid var(--border); border-radius: var(--radius);
    padding: 16px 18px; margin-bottom: 26px;
  }
  .test-box-head { display: flex; align-items: baseline; gap: 8px; margin-bottom: 3px; flex-wrap: wrap; }
  .test-box-head h2 { font-size: 14.5px; margin: 0; font-weight: 650; }
  .test-box-sub { color: var(--muted-foreground); font-size: 12px; }
  textarea.test-input {
    width: 100%; min-height: 64px; resize: vertical; margin-top: 10px;
    background: var(--muted); color: var(--foreground); border: 1px solid var(--input);
    border-radius: 8px; padding: 9px 11px; font: inherit; font-size: 13.5px;
  }
  textarea.test-input:focus { outline: none; border-color: var(--ring); box-shadow: 0 0 0 3px rgba(99,102,241,.22); }
  .test-actions { display: flex; align-items: center; gap: 10px; margin-top: 10px; }
  .btn-test { background: var(--primary); color: #fff; }
  .btn-test:disabled { opacity: .6; cursor: default; }
  .test-status { color: var(--muted-foreground); font-size: 12.5px; }
  .test-result { margin-top: 14px; padding-top: 14px; border-top: 1px solid var(--border); }
  .test-error {
    color: var(--destructive); background: rgba(239,68,68,.1); border: 1px solid rgba(239,68,68,.3);
    border-radius: 8px; padding: 9px 12px; font-size: 13px;
  }
  .test-ok { color: var(--success); font-size: 12.5px; font-weight: 650; margin-bottom: 10px; }
  .test-row { display: flex; align-items: center; gap: 9px; margin-bottom: 8px; font-size: 13px; }
  .test-label { color: var(--muted-foreground); min-width: 128px; }
  .pill { font-size: 11px; font-weight: 700; padding: 2px 9px; border-radius: 999px; text-transform: uppercase; letter-spacing: .03em; }
  .pill.yes { background: rgba(234,179,8,.15); color: var(--warning); }
  .pill.no { background: rgba(34,197,94,.15); color: var(--success); }
  .pill.action-approve { background: rgba(34,197,94,.15); color: var(--success); }
  .pill.action-procrastinate, .pill.action-reschedule { background: rgba(234,179,8,.15); color: var(--warning); }
  .pill.action-decline { background: rgba(239,68,68,.15); color: var(--destructive); }
  .pill.type-dia, .pill.type-asa {
    padding: 3px 10px; border: 1px solid currentColor;
    font-size: 11.5px; font-weight: 800; letter-spacing: .045em;
  }
  .pill.type-dia { background: rgba(56,189,248,.14); color: #7dd3fc; }
  .pill.type-asa { background: rgba(167,139,250,.16); color: #c4b5fd; }
  .test-reply-box {
    background: var(--muted); border: 1px solid var(--border); border-radius: 8px;
    padding: 9px 11px; white-space: pre-wrap; font-size: 13.5px; margin-top: 2px;
  }
  .stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 12px; margin-bottom: 30px; }
  .stat-card {
    background: var(--card); border: 1px solid var(--border); border-radius: var(--radius);
    padding: 14px 16px;
  }
  .stat-card.actionable {
    width: 100%; color: inherit; font: inherit; text-align: left; cursor: pointer;
    transition: transform .15s ease, border-color .15s ease, box-shadow .15s ease;
  }
  .stat-card.actionable:hover:not(:disabled) { transform: translateY(-1px); border-color: var(--warning); }
  .stat-card.actionable:focus-visible { outline: 2px solid var(--warning); outline-offset: 2px; }
  .stat-card.actionable:disabled { cursor: default; opacity: .65; }
  .stat-card .label { font-size: 12px; color: var(--muted-foreground); margin-bottom: 6px; }
  .stat-card .value { font-size: 24px; font-weight: 650; letter-spacing: -.02em; }
  .stat-card.warn .value { color: var(--warning); }
  .stat-card.ok .value { color: var(--success); }
  .stat-card.bad .value { color: var(--destructive); }

  .platform-section { margin-bottom: 34px; scroll-margin-top: 18px; }
  .platform-head { display: flex; align-items: center; gap: 10px; margin-bottom: 14px; }
  .pc-dot {
    width: 10px; height: 10px; border-radius: 999px; flex: none;
    background: var(--pc, var(--muted-foreground));
    box-shadow: 0 0 0 3px color-mix(in srgb, var(--pc, transparent) 25%, transparent);
  }
  .platform-head h2 { font-size: 15.5px; margin: 0; font-weight: 650; color: var(--pc, var(--foreground)); }
  .count-pill {
    font-size: 11px; font-weight: 600; padding: 2px 9px; border-radius: 999px;
    background: var(--accent); color: var(--muted-foreground); border: 1px solid var(--border);
  }
  .count-pill.active { background: rgba(234,179,8,.15); color: var(--warning); border-color: rgba(234,179,8,.3); }
  .platform-head hr {
    flex: 1; border: none; height: 1px; background: var(--border);
    background: linear-gradient(90deg, color-mix(in srgb, var(--pc, var(--border)) 55%, transparent), transparent);
  }

  .empty-state {
    color: var(--muted-foreground); padding: 22px; text-align: center;
    border: 1px dashed var(--border); border-radius: var(--radius); font-size: 13px;
  }

  /* Approval cards belong to the full platform container. A two-column auto-fill
     left a single pending card stranded at half width on large screens. */
  .cards-grid { display: grid; grid-template-columns: minmax(0, 1fr); width: 100%; gap: 14px; }

  .card {
    background: var(--card); border: 1px solid var(--border);
    border-left: 3px solid var(--border);
    border-left-color: color-mix(in srgb, var(--pc, var(--border)) 70%, var(--border));
    border-radius: var(--radius);
    padding: 16px 18px; box-shadow: 0 1px 2px rgba(0,0,0,.25);
  }
  .card.review-target { animation: review-target-pulse 1.4s ease-out; }
  @keyframes review-target-pulse {
    0%, 35% { border-color: var(--warning); box-shadow: 0 0 0 4px rgba(234,179,8,.24), 0 14px 36px rgba(0,0,0,.28); }
    100% { box-shadow: 0 1px 2px rgba(0,0,0,.25); }
  }
  .card-head { display: flex; align-items: center; gap: 8px; margin-bottom: 12px; }
  .badge {
    font-size: 10.5px; font-weight: 700; text-transform: uppercase; letter-spacing: .04em;
    padding: 3px 8px; border-radius: 6px;
    background: var(--accent); color: var(--foreground); border: 1px solid var(--border);
    background: color-mix(in srgb, var(--pc, var(--accent)) 20%, var(--card));
    color: color-mix(in srgb, var(--pc, var(--foreground)) 80%, white);
    border: 1px solid color-mix(in srgb, var(--pc, var(--border)) 45%, transparent);
  }
  .time { color: var(--muted-foreground); font-size: 12px; margin-left: auto; }
  .status-badge { font-size: 10.5px; font-weight: 700; text-transform: uppercase; padding: 3px 8px; border-radius: 6px; letter-spacing: .03em; }
  .status-badge.approved, .status-badge.sent { background: rgba(34,197,94,.15); color: var(--success); }
  .status-badge.sending { background: rgba(56,189,248,.15); color: var(--info); }
  .status-badge.rejected, .status-badge.failed { background: rgba(239,68,68,.15); color: var(--destructive); }
  .status-badge.cancelled { background: rgba(161,161,170,.18); color: var(--muted-foreground); }
  .status-badge.skip_requested, .status-badge.skipped, .status-badge.transferred { background: rgba(249,115,22,.16); color: #fb923c; }
  .status-badge.pending { background: rgba(234,179,8,.15); color: var(--warning); }

  .card-divider { height: 1px; background: var(--border); margin: 14px 0; }

  .auto-section-label {
    font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: .06em;
    color: var(--muted-foreground); margin: 18px 0 10px;
  }
  .auto-section-label:first-child { margin-top: 0; }
  .guard-row { display: flex; align-items: center; gap: 8px; margin: 12px 0 2px; flex-wrap: wrap; }
  .guard-row .test-label { color: var(--muted-foreground); font-size: 12px; }
  .pill.unchecked { background: var(--accent); color: var(--muted-foreground); }
  .message-judge-grid {
    display: grid; grid-template-columns: minmax(0, 1.35fr) minmax(220px, .65fr);
    align-items: stretch; gap: 12px; margin: 0 0 14px;
  }
  .message-pane { min-width: 0; }
  .judge-panel {
    --judge-color: var(--muted-foreground); position: relative; overflow: hidden;
    border: 1px solid color-mix(in srgb, var(--judge-color) 38%, var(--border));
    border-radius: 12px; padding: 12px; background:
      linear-gradient(145deg, color-mix(in srgb, var(--judge-color) 9%, var(--card)), rgba(10,12,18,.72));
    box-shadow: inset 0 1px 0 rgba(255,255,255,.035);
  }
  .judge-panel.excellent { --judge-color: var(--success); }
  .judge-panel.review { --judge-color: var(--warning); }
  .judge-panel.risk, .judge-panel.error { --judge-color: var(--destructive); }
  .judge-panel::before {
    content: ""; position: absolute; inset: 0 0 auto; height: 2px;
    background: linear-gradient(90deg, transparent, var(--judge-color), transparent);
  }
  .judge-head { display: flex; align-items: center; gap: 10px; }
  .judge-score {
    display: grid; place-items: center; width: 54px; height: 54px; flex: none;
    border-radius: 50%; border: 2px solid var(--judge-color); color: var(--judge-color);
    background: color-mix(in srgb, var(--judge-color) 9%, transparent);
    box-shadow: 0 0 18px color-mix(in srgb, var(--judge-color) 18%, transparent);
    font-size: 18px; line-height: 1; font-weight: 800;
  }
  .judge-score small { display: block; font-size: 8px; margin-top: -8px; opacity: .72; }
  .judge-eyebrow { color: var(--muted-foreground); font-size: 9px; font-weight: 750; text-transform: uppercase; letter-spacing: .09em; }
  .judge-verdict { margin-top: 2px; color: var(--foreground); font-size: 13px; line-height: 1.25; font-weight: 750; }
  .judge-reason { margin: 10px 0 0; color: var(--muted-foreground); font-size: 11.5px; line-height: 1.5; }
  .judge-reason strong { color: var(--foreground); }
  .judge-analysis { margin-top: 10px; border-top: 1px solid var(--border); }
  .judge-analysis summary {
    cursor: pointer; list-style: none; user-select: none; padding: 9px 0 0;
    color: var(--judge-color); font-size: 11px; font-weight: 700;
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
  }
  .judge-analysis summary::-webkit-details-marker { display: none; }
  .judge-analysis summary::after { content: "+"; font-size: 15px; transition: transform .18s ease; }
  .judge-analysis[open] summary::after { content: "−"; transform: rotate(180deg); }
  .judge-analysis-body {
    padding: 9px 0 1px; color: var(--muted-foreground); font-size: 11.5px;
    line-height: 1.55; border-top: 1px solid color-mix(in srgb, var(--judge-color) 18%, transparent);
    margin-top: 8px;
  }
  @media (max-width: 760px) {
    .cards-grid { grid-template-columns: 1fr; }
    .message-judge-grid { grid-template-columns: 1fr; }
  }
  .meeting-alert-banner { display: flex; align-items: flex-start; gap: 10px; border: 2px solid var(--destructive); background: rgba(239,68,68,.12); border-radius: 12px; padding: 10px 14px; margin: 0 0 12px; }
  .meeting-alert-banner .title { font-size: 11px; font-weight: 700; color: var(--destructive); text-transform: uppercase; letter-spacing: .03em; margin-bottom: 2px; }
  .meeting-alert-banner .reason { font-size: 12px; color: var(--destructive); }
  .conversation-analysis { display: flex; flex-direction: column; gap: 3px; background: var(--accent); border-radius: 10px; padding: 8px 12px; margin: 0 0 12px; font-size: 12px; color: var(--muted-foreground); }
  .conversation-analysis .ca-label { font-weight: 700; color: var(--foreground); margin-right: 6px; }
  .changed-label { color: var(--warning) !important; }

  .field-label {
    display: flex; align-items: center; gap: 0;
    font-size: 10.5px; font-weight: 700; text-transform: uppercase; letter-spacing: .05em;
    margin: 12px 0 6px;
  }
  .field-label:first-of-type { margin-top: 0; }
  .field-label.customer-label { color: var(--info); }
  .field-label.reply-label {
    color: var(--info); font-size: 12px; letter-spacing: .065em; margin: 0;
  }
  .lang-tag {
    display: inline-block; font-size: 9.5px; font-weight: 700;
    border-radius: 4px; padding: 0 5px; margin-left: 6px;
    letter-spacing: .03em; vertical-align: 1px;
  }
  .lang-tag.tag-de { color: var(--muted-foreground); border: 1px solid var(--border); }
  .lang-tag.tag-en { color: var(--info); border: 1px solid color-mix(in srgb, var(--info) 45%, transparent); background: rgba(56,189,248,.1); }
  .de-box {
    background: var(--muted); border: 1px solid var(--border); border-radius: 8px;
    padding: 9px 11px; white-space: pre-wrap; font-size: 13.5px;
  }
  .translation-row {
    display: flex; align-items: flex-start; gap: 7px; margin-top: 7px; padding: 2px 2px 0;
  }
  .translation-row .lang-tag { margin-left: 0; margin-top: 1px; flex: none; }
  .en-box {
    color: var(--info); opacity: .85; font-style: italic; font-size: 12.5px;
    white-space: pre-wrap; flex: 1;
  }
  .translation-editor { flex: 1; min-width: 0; }
  textarea.translation-input {
    width: 100%; min-height: 76px; resize: vertical; background: rgba(56,189,248,.055);
    color: var(--foreground); border: 1px solid rgba(56,189,248,.3); border-radius: 8px;
    padding: 9px 10px; font: inherit; font-size: 13px;
  }
  textarea.translation-input:focus {
    outline: none; border-color: var(--info); box-shadow: 0 0 0 3px rgba(56,189,248,.13);
  }
  .translation-actions { display: flex; align-items: center; gap: 8px; margin-top: 7px; flex-wrap: wrap; }
  .btn-translate { background: rgba(56,189,248,.14); color: var(--info); border-color: rgba(56,189,248,.38); }
  .primary-action-stack { display: flex; flex-direction: column; gap: 6px; }
  .primary-action-stack .btn-translate { min-height: 32px; }

  .reply-composer {
    position: relative; overflow: hidden; padding: 14px;
    border: 1px solid rgba(56,189,248,.28); border-radius: 12px;
    background: linear-gradient(145deg, rgba(56,189,248,.055), rgba(24,24,27,.34));
  }
  .reply-composer::before {
    content: ""; position: absolute; inset: 0 auto 0 0; width: 3px;
    background: var(--info);
  }
  .reply-composer-head {
    display: flex; align-items: center; justify-content: space-between;
    gap: 10px; margin-bottom: 8px;
  }
  .reply-composer-head .lang-tag { margin-left: 0; flex: none; }
  .reply-language-section + .reply-language-section {
    margin-top: 13px; padding-top: 13px; border-top: 1px solid var(--border);
  }
  .reply-language-label {
    display: flex; align-items: center; justify-content: space-between;
    gap: 10px; margin-bottom: 7px;
  }
  .reply-language-title {
    color: var(--muted-foreground); font-size: 10px; font-weight: 700;
    text-transform: uppercase; letter-spacing: .055em;
  }
  .reply-composer .translation-editor { width: 100%; }

  .extracted-data { margin-top: 12px; }
  .extracted-data summary {
    cursor: pointer; font-size: 10.5px; font-weight: 700; text-transform: uppercase;
    letter-spacing: .05em; color: var(--warning); list-style: none;
  }
  .extracted-data summary::-webkit-details-marker { display: none; }
  .extracted-data summary::before { content: "▸ "; }
  .extracted-data[open] summary::before { content: "▾ "; }
  .profile-cols { display: flex; gap: 14px; flex-wrap: wrap; margin-top: 10px; }
  .profile-col { flex: 1 1 220px; min-width: 220px; }
  .profile-col .field-label { margin: 0 0 4px; color: var(--muted-foreground); }
  .profile-row { display: flex; gap: 8px; padding: 5px 0; font-size: 12.5px; border-bottom: 1px solid var(--border); }
  .profile-row .k { color: var(--muted-foreground); min-width: 110px; flex: none; }
  .profile-empty { font-size: 12px; color: var(--muted-foreground); font-style: italic; padding: 4px 0; }

  textarea.reply-input {
    width: 100%; min-height: 92px; resize: vertical;
    background: var(--muted); color: var(--foreground); border: 1px solid var(--input);
    border-radius: 8px; padding: 10px 11px; font: inherit; font-size: 13.5px;
  }
  textarea.reply-input:focus {
    outline: none; border-color: var(--pc, var(--ring));
    box-shadow: 0 0 0 3px color-mix(in srgb, var(--pc, var(--ring)) 22%, transparent);
  }

  .regenerate-options {
    margin-top: 13px; border: 1px solid var(--border); border-radius: 9px;
    background: color-mix(in srgb, var(--muted) 72%, transparent);
    overflow: hidden; transition: border-color .15s, background .15s;
  }
  .regenerate-options[open] { border-color: rgba(239,68,68,.34); background: color-mix(in srgb, var(--muted) 84%, transparent); }
  .regenerate-options summary {
    cursor: pointer; list-style: none; padding: 10px 11px; color: var(--foreground);
    font-size: 12px; user-select: none; display: flex; align-items: center; gap: 9px;
  }
  .regenerate-options summary::-webkit-details-marker { display: none; }
  .regenerate-chevron { color: var(--destructive); font-size: 15px; line-height: 1; transition: transform .15s; }
  .regenerate-options[open] .regenerate-chevron { transform: rotate(90deg); }
  .regenerate-summary-copy { display: grid; gap: 1px; min-width: 0; }
  .regenerate-summary-copy strong { font-size: 12.5px; }
  .instruction-state { margin-left: auto; flex: none; padding: 2px 7px; border-radius: 999px; border: 1px solid var(--border); color: var(--muted-foreground); font-size: 10px; font-weight: 700; }
  .instruction-state.ready { color: var(--info); border-color: rgba(56,189,248,.35); background: rgba(56,189,248,.08); }
  .regenerate-body { padding: 2px 11px 11px; border-top: 1px solid var(--border); }
  .instruction-label { display: block; margin: 10px 0 6px; color: var(--muted-foreground); font-size: 11px; font-weight: 650; }
  textarea.instruction-input {
    width: 100%; min-height: 72px; resize: vertical; background: var(--background);
    color: var(--foreground); border: 1px solid var(--input); border-radius: 8px;
    padding: 9px 10px; font: inherit; font-size: 13px;
  }
  textarea.instruction-input:focus {
    outline: none; border-color: var(--destructive);
    box-shadow: 0 0 0 3px rgba(239,68,68,.14);
  }
  .instruction-tools { display: flex; align-items: center; gap: 8px; margin-top: 8px; flex-wrap: wrap; }
  .instruction-tools .char-count { margin-left: auto; color: var(--muted-foreground); font-size: 10.5px; }
  .instruction-footer { display: flex; align-items: center; gap: 8px; margin-top: 10px; flex-wrap: wrap; }
  .instruction-prompt-menu { position: relative; min-width: min(100%, 280px); }
  .instruction-prompt-trigger {
    width: 100%; min-height: 38px; display: flex; align-items: center;
    justify-content: space-between; gap: 10px; padding: 8px 10px 8px 12px;
    border: 1px solid var(--input); border-radius: 7px; background: var(--background);
    color: var(--foreground); font-size: 12px; font-weight: 600; text-align: left;
  }
  .instruction-prompt-trigger:hover { background: var(--accent); }
  .instruction-prompt-trigger:focus-visible {
    outline: 2px solid var(--ring); outline-offset: 2px;
  }
  .instruction-prompt-trigger svg { width: 15px; height: 15px; flex: none; color: var(--muted-foreground); transition: transform .15s ease; }
  .instruction-prompt-trigger[aria-expanded="true"] svg { transform: rotate(180deg); }
  .instruction-prompt-content {
    position: absolute; z-index: 30; left: 0; top: calc(100% + 5px);
    width: min(390px, calc(100vw - 48px)); max-height: 280px; overflow-y: auto;
    padding: 5px; border: 1px solid var(--border); border-radius: 8px;
    background: #18181b; color: var(--foreground);
    box-shadow: 0 12px 32px rgba(0,0,0,.48), 0 0 0 1px rgba(255,255,255,.025);
  }
  .instruction-prompt-content[hidden] { display: none; }
  .instruction-prompt-option {
    width: 100%; display: grid; grid-template-columns: 18px minmax(0,1fr);
    align-items: start; gap: 8px; padding: 8px; border: 0; border-radius: 5px;
    background: transparent; color: var(--foreground); text-align: left;
  }
  .instruction-prompt-option:hover, .instruction-prompt-option:focus-visible { background: var(--accent); outline: none; }
  .instruction-prompt-check { color: var(--info); opacity: 0; font-size: 13px; line-height: 1.35; }
  .instruction-prompt-option:hover .instruction-prompt-check,
  .instruction-prompt-option:focus-visible .instruction-prompt-check { opacity: 1; }
  .instruction-prompt-copy { min-width: 0; display: grid; gap: 2px; }
  .instruction-prompt-name { font-size: 12px; font-weight: 700; }
  .instruction-prompt-preview {
    color: var(--muted-foreground); font-size: 10.5px; font-weight: 400;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .instruction-prompt-empty { padding: 11px 10px; color: var(--muted-foreground); font-size: 11.5px; text-align: center; }
  .instruction-prompt-empty a { display: block; margin-top: 7px; color: var(--info); font-weight: 700; text-decoration: none; }
  .card.prompt-menu-open, .card.prompt-menu-open .regenerate-options[open] { overflow: visible; }
  .btn-regenerate-guided { background: var(--destructive); color: white; margin-left: auto; }
  .keyboard-hint { color: var(--muted-foreground); font-size: 10.5px; }

  .actions { display: flex; align-items: center; gap: 8px; margin-top: 13px; flex-wrap: wrap; }
  button {
    font: inherit; font-weight: 600; font-size: 13px; border: 1px solid transparent;
    border-radius: 7px; padding: 8px 14px; cursor: pointer; transition: filter .12s, background .12s;
  }
  button:hover { filter: brightness(1.08); }
  button:active { transform: translateY(1px); }
  .btn-approve { background: var(--success); color: var(--success-foreground); }
  .btn-reject { background: transparent; color: var(--destructive); border-color: rgba(239,68,68,.4); }
  .btn-reject:hover { background: rgba(239,68,68,.1); }
  .btn-cancel { background: transparent; color: var(--muted-foreground); border-color: var(--border); }
  .btn-cancel:hover { background: var(--accent); color: var(--foreground); }
  .btn-skip { background: transparent; color: #fb923c; border-color: rgba(249,115,22,.45); }
  .btn-skip:hover { background: rgba(249,115,22,.12); }
  .hint { color: var(--muted-foreground); font-size: 11.5px; }

  .history-list { display: flex; flex-direction: column; gap: 8px; }
  .history-card {
    background: var(--card); border: 1px solid var(--border);
    border-left: 3px solid color-mix(in srgb, var(--pc, var(--border)) 60%, var(--border));
    border-radius: 9px; padding: 10px 14px;
  }
  .history-card .card-head { margin-bottom: 6px; flex-wrap: wrap; }
  .history-card:focus-visible { outline: 2px solid var(--info); outline-offset: 2px; }
  .history-actions:not([hidden]) { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
  .history-actions button {
    min-height: 44px; padding: 8px 12px; border: 1px solid var(--border); border-radius: 7px;
    background: var(--accent); color: var(--foreground); font-size: 12px;
  }
  .history-actions .history-less { background: transparent; color: var(--muted-foreground); }
  .history-reply { font-size: 13px; white-space: pre-wrap; }
  .history-en { color: var(--info); opacity: .8; font-style: italic; font-size: 12px; margin-top: 3px; white-space: pre-wrap; }
  .history-error { color: var(--destructive); font-size: 12px; margin-top: 5px; overflow-wrap: anywhere; }
  .history-send-actions { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 9px; padding-top: 9px; border-top: 1px solid var(--border); }
  .history-send-note { color: var(--warning); font-size: 11.5px; }
  .btn-cancel-send { flex: none; padding: 7px 11px; border: 1px solid rgba(239,68,68,.4); border-radius: 7px; background: rgba(239,68,68,.1); color: #f87171; font: inherit; font-size: 12px; font-weight: 700; cursor: pointer; }
  .btn-cancel-send:hover:not(:disabled) { background: rgba(239,68,68,.18); }

  /* ── Bot controls (restart/fix/etc — proxied to launch_all.py) ──────── */
  .system-ctrl-box {
    background: var(--card); border: 1px solid var(--border); border-radius: var(--radius);
    padding: 14px 18px; margin-bottom: 26px;
  }
  .system-ctrl-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 4px; }
  .system-ctrl-head h2 { font-size: 14.5px; margin: 0; font-weight: 650; }
  .system-ctrl-sub { color: var(--muted-foreground); font-size: 12px; }
  .system-ctrl-actions { display: flex; align-items: center; gap: 10px; margin-top: 10px; flex-wrap: wrap; }
  .btn-money { background: var(--foreground); color: var(--background); }
  .btn-pause { background: var(--primary); color: #fff; }
  .btn-pause.paused { background: var(--success); color: #052e16; }
  .btn-pause:disabled { opacity: .55; cursor: default; }
  .btn-stop-all { background: var(--destructive); color: white; border-color: var(--destructive) !important; }
  .btn-stop-all:disabled { opacity: .55; cursor: default; }
  .system-ctrl-status { color: var(--muted-foreground); font-size: 12.5px; }
  .ctrl-unavailable {
    color: var(--muted-foreground); font-size: 12px; background: var(--muted);
    border: 1px dashed var(--border); border-radius: 8px; padding: 8px 11px; margin-top: 10px;
  }

  .ctrl-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin: -4px 0 14px; }
  .ctrl-btn {
    font-size: 11.5px; font-weight: 650; padding: 5px 10px; border-radius: 6px;
    background: var(--accent); color: var(--foreground); border: 1px solid var(--border);
    cursor: pointer; transition: filter .12s;
  }
  .ctrl-btn:hover { filter: brightness(1.15); }
  .ctrl-btn:disabled { opacity: .55; cursor: default; }
  .ctrl-btn.danger { color: var(--destructive); border-color: rgba(239,68,68,.35); }
  .ctrl-btn.primary { background: var(--primary); color: #fff; border-color: transparent; }
  .ctrl-status-pill {
    font-size: 10.5px; font-weight: 700; padding: 2px 9px; border-radius: 999px;
    border: 1px solid var(--border); color: var(--muted-foreground); letter-spacing: .02em;
  }
  .ctrl-status-pill.running { color: var(--success); border-color: rgba(34,197,94,.3); background: rgba(34,197,94,.1); }
  .ctrl-status-pill.dead    { color: var(--destructive); border-color: rgba(239,68,68,.3); background: rgba(239,68,68,.1); }
  .ctrl-output {
    display: none; background: var(--muted); border: 1px solid var(--border); border-radius: 8px;
    padding: 10px 12px; margin: -6px 0 14px; max-height: 280px; overflow-y: auto;
  }
  .ctrl-output.show { display: block; }
  .ctrl-output-head { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; font-size: 11px; font-weight: 700; color: var(--muted-foreground); text-transform: uppercase; letter-spacing: .04em; }
  .ctrl-output-head .close-x {
    margin-left: auto; cursor: pointer; color: var(--muted-foreground); background: none;
    border: none; font-size: 14px; padding: 0 4px; font-weight: 400;
  }
  .ctrl-output-body {
    font-size: 12px; white-space: pre-wrap; font-family: ui-monospace, "SF Mono", Consolas, monospace;
  }

  /* Shadcn-style earnings dialog: compact hierarchy and neutral surfaces. */
  body.earnings-open { overflow: hidden; }
  .earnings-dialog {
    position: fixed; inset: 0; z-index: 100; display: grid; place-items: center;
    padding: 20px; background: rgba(0,0,0,.72); backdrop-filter: blur(5px);
    animation: earnings-fade .14s ease-out;
  }
  .earnings-dialog[hidden] { display: none; }
  .earnings-dialog-card {
    position: relative; width: min(100%, 620px); max-height: min(760px, calc(100dvh - 40px));
    overflow-y: auto; border: 1px solid var(--border); border-radius: 12px;
    background: #0f0f11; box-shadow: 0 24px 80px rgba(0,0,0,.55);
    animation: earnings-pop .16s ease-out;
  }
  .earnings-dialog-head { padding: 22px 54px 17px 22px; border-bottom: 1px solid var(--border); }
  .earnings-dialog-title { margin: 0; font-size: 17px; font-weight: 650; letter-spacing: -.02em; }
  .earnings-dialog-sub { margin: 3px 0 0; color: var(--muted-foreground); font-size: 12.5px; }
  .earnings-close {
    position: absolute; top: 16px; right: 16px; display: grid; place-items: center;
    width: 32px; height: 32px; padding: 0; border: 0; border-radius: 7px;
    background: transparent; color: var(--muted-foreground); cursor: pointer;
  }
  .earnings-close:hover { background: var(--accent); color: var(--foreground); }
  .earnings-close svg { width: 16px; height: 16px; }
  .earnings-dialog-body { padding: 18px 22px 22px; }
  .earnings-result-top { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 12px; }
  .earnings-health {
    display: inline-flex; align-items: center; gap: 6px; padding: 3px 9px;
    border: 1px solid rgba(34,197,94,.25); border-radius: 999px;
    background: rgba(34,197,94,.08); color: #4ade80; font-size: 10.5px; font-weight: 650;
  }
  .earnings-health::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
  .earnings-health.partial { border-color: rgba(245,158,11,.25); background: rgba(245,158,11,.08); color: #fbbf24; }
  .earnings-time { color: var(--muted-foreground); font-size: 11px; }
  .earnings-overview { display: grid; grid-template-columns: minmax(0, 1.45fr) repeat(2, minmax(0, .8fr)); gap: 10px; }
  .earnings-total, .earnings-mini { min-width: 0; border: 1px solid var(--border); border-radius: 10px; background: #151518; }
  .earnings-total { padding: 18px; }
  .earnings-mini { display: flex; flex-direction: column; justify-content: center; padding: 14px; }
  .earnings-label { color: var(--muted-foreground); font-size: 10px; font-weight: 600; letter-spacing: .055em; text-transform: uppercase; }
  .earnings-value { margin-top: 6px; font-size: clamp(30px, 6vw, 38px); line-height: 1; font-weight: 700; letter-spacing: -.045em; color: var(--foreground); }
  .earnings-value small { margin-left: 5px; font-size: 12px; font-weight: 600; letter-spacing: 0; color: var(--muted-foreground); }
  .earnings-mini strong { margin-top: 6px; font-size: 18px; line-height: 1.15; font-weight: 650; letter-spacing: -.025em; }
  .earnings-mini small { margin-top: 4px; overflow: hidden; color: var(--muted-foreground); font-size: 10px; text-overflow: ellipsis; white-space: nowrap; }
  .earnings-section-head { display: flex; align-items: center; justify-content: space-between; margin: 20px 0 9px; }
  .earnings-section-head h4 { margin: 0; font-size: 12px; font-weight: 600; }
  .earnings-section-head span { color: var(--muted-foreground); font-size: 10.5px; }
  .earnings-breakdown { display: grid; grid-template-columns: repeat(2, minmax(0,1fr)); gap: 8px; }
  .earning-part { min-width: 0; padding: 11px 12px; border: 1px solid var(--border); border-radius: 9px; background: #121214; }
  .earning-part-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; color: var(--muted-foreground); font-size: 11px; }
  .earning-part-name { display: inline-flex; align-items: center; gap: 7px; min-width: 0; }
  .earning-part-name::before { content: ""; flex: none; width: 7px; height: 7px; border-radius: 2px; background: #52525b; }
  .earning-part:nth-child(1) .earning-part-name::before { background: #818cf8; }
  .earning-part:nth-child(2) .earning-part-name::before { background: #38bdf8; }
  .earning-part:nth-child(3) .earning-part-name::before { background: #34d399; }
  .earning-part:nth-child(4) .earning-part-name::before { background: #fb7185; }
  .earning-part:nth-child(5) .earning-part-name::before { background: #22d3ee; }
  .earning-part:nth-child(6) .earning-part-name::before { background: #a78bfa; }
  .earning-part-head b { color: var(--foreground); font-size: 11.5px; font-weight: 600; white-space: nowrap; }
  .earning-track { height: 2px; margin-top: 10px; overflow: hidden; border-radius: 999px; background: #27272a; }
  .earning-track i { display: block; height: 100%; border-radius: inherit; background: #71717a; }
  .earning-part:nth-child(1) .earning-track i { background: #818cf8; }
  .earning-part:nth-child(2) .earning-track i { background: #38bdf8; }
  .earning-part:nth-child(3) .earning-track i { background: #34d399; }
  .earning-part:nth-child(4) .earning-track i { background: #fb7185; }
  .earning-part:nth-child(5) .earning-track i { background: #22d3ee; }
  .earning-part:nth-child(6) .earning-track i { background: #a78bfa; }
  .earnings-warning {
    display: flex; gap: 9px; margin-top: 14px; padding: 10px 12px;
    border: 1px solid rgba(245,158,11,.22); border-radius: 9px;
    background: rgba(245,158,11,.06); color: #fbbf24; font-size: 11.5px; line-height: 1.45;
  }
  .earnings-warning[hidden] { display: none; }
  .earnings-warning svg { flex: none; width: 15px; height: 15px; margin-top: 1px; }
  .btn-money.is-loading { cursor: wait; }
  .btn-money.is-loading::before { content: ""; display: inline-block; width: 12px; height: 12px; margin-right: 7px; vertical-align: -2px; border: 2px solid rgba(9,9,11,.25); border-top-color: #09090b; border-radius: 50%; animation: checkin-spin .7s linear infinite; }
  @keyframes checkin-spin { to { transform: rotate(360deg); } }
  @keyframes earnings-fade { from { opacity: 0; } }
  @keyframes earnings-pop { from { opacity: 0; transform: translateY(5px) scale(.985); } }

  /* ── Mobile / small screens ─────────────────────────────────────────
     Below 860px the sidebar becomes a slide-in drawer (opened via the
     hamburger in the mobile top bar) instead of a permanent column, and
     layouts that assumed side-by-side space collapse to a single column. */
  @media (max-width: 860px) {
    body { display: block; min-height: 100vh; min-height: 100dvh; }

    #mobileBar {
      display: flex; align-items: center; gap: 12px;
      position: sticky; top: 0; z-index: 30;
      min-height: 60px;
      padding: max(8px, env(safe-area-inset-top)) max(14px, env(safe-area-inset-right)) 8px max(14px, env(safe-area-inset-left));
      background: rgba(9,11,18,.94); border-bottom: 1px solid var(--border);
      backdrop-filter: blur(18px) saturate(125%);
    }
    #hamburger {
      display: flex; flex-direction: column; justify-content: center; gap: 4px;
      flex: none; width: 44px; height: 44px; padding: 0; border-radius: 10px;
      background: var(--accent); border: 1px solid var(--border); cursor: pointer;
    }
    #hamburger span { display: block; width: 16px; height: 2px; background: var(--foreground); margin: 0 auto; border-radius: 2px; }
    #mobileBar .brand-text { font-weight: 600; font-size: 14.5px; }
    #mobileBar .brand-dot { width: 8px; height: 8px; border-radius: 999px; background: var(--success); box-shadow: 0 0 0 3px rgba(34,197,94,.18); }
    #mobileBar .mobile-pending {
      margin-left: auto; min-width: 0; max-width: 42vw; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
      font-size: 12px; font-weight: 700; color: var(--warning);
      background: rgba(234,179,8,.15); border: 0; border-radius: 999px; padding: 3px 10px; cursor: pointer;
    }
    #mobileBar .mobile-pending:disabled { cursor: default; opacity: .65; }

    #sidebar {
      position: fixed; top: 0; bottom: 0; left: 0; z-index: 50; width: min(84vw, 300px);
      height: 100vh; height: 100dvh; padding-bottom: env(safe-area-inset-bottom);
      transform: translateX(-100%); transition: transform .22s ease;
      box-shadow: 8px 0 24px rgba(0,0,0,.4);
      overscroll-behavior: contain;
    }
    #sidebar.open { transform: translateX(0); }
    #backdrop.open {
      display: block; position: fixed; inset: 0; z-index: 40;
      background: rgba(0,0,0,.55); backdrop-filter: blur(1px);
    }

    #main {
      width: 100%;
      padding: 16px max(14px, env(safe-area-inset-right)) calc(48px + env(safe-area-inset-bottom)) max(14px, env(safe-area-inset-left));
    }
    .page-head h1 { font-size: 18px; }
    .page-head p { font-size: 13px; }

    .stats { grid-template-columns: repeat(2, 1fr); gap: 8px; margin-bottom: 22px; }
    .stat-card { padding: 12px 13px; }
    .stat-card .value { font-size: 20px; }

    .cards-grid { grid-template-columns: 1fr; }
    .card { padding: 14px; }
    .card:hover { transform: none; }

    .platform-head h2 { font-size: 14.5px; }

    .btn-money, .btn-pause, .btn-stop-all { min-height: 44px; }
    .system-ctrl-actions { align-items: stretch; flex-direction: column; }
    .system-ctrl-status { overflow-wrap: anywhere; }
    .earnings-dialog { place-items: end center; padding: 10px; }
    .earnings-dialog-card { width: 100%; max-height: calc(100dvh - 20px); border-radius: 14px; }
    .earnings-dialog-head { padding: 19px 50px 15px 18px; }
    .earnings-dialog-body { padding: 15px 18px calc(20px + env(safe-area-inset-bottom)); }
    .earnings-overview { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .earnings-total { grid-column: 1 / -1; }

    /* Full-width, stacked action buttons are far easier to hit accurately
       with a thumb than two small side-by-side buttons. */
    .actions { flex-direction: column; align-items: stretch; }
    .actions button { width: 100%; padding: 12px 14px; font-size: 14px; }
    .hint { order: 3; text-align: center; }

    /* iOS Safari auto-zooms the page when a focused input's font is under
       16px — keep the textarea at 16px so approving on a phone doesn't
       trigger an unwanted zoom-in. */
    textarea.reply-input, textarea.translation-input, textarea.instruction-input { font-size: 16px; min-height: 100px; }
    .instruction-tools .instruction-prompt-menu, .instruction-footer .btn-regenerate-guided { width: 100%; max-width: none; min-height: 44px; }
    .instruction-prompt-trigger { min-height: 44px; }
    .instruction-tools .char-count { margin-left: 0; }
    .btn-regenerate-guided { margin-left: 0; order: -1; }

    .nav-item, .sound-toggle, .mode-toggle { min-height: 44px; }
    .nav-item { padding: 10px 12px; font-size: 14px; }

    .profile-cols { display: block; }
    .profile-col { min-width: 0; width: 100%; }
    .profile-col + .profile-col { margin-top: 14px; }
    .profile-row { display: grid; grid-template-columns: minmax(78px, 36%) minmax(0, 1fr); }
    .profile-row .k { min-width: 0; }
    .profile-row > span:last-child, .last-message, .proposed, .en-box, .history-reply, .history-en {
      min-width: 0; overflow-wrap: anywhere; word-break: break-word;
    }
    .extracted-data summary { min-height: 44px; flex-wrap: wrap; }
  }

  @media (max-width: 420px) {
    .modal-actions { flex-direction: column-reverse; }
    .modal-actions button { width: 100%; min-height: 44px; }
    #modalRoot { padding: 14px; padding-bottom: max(14px, env(safe-area-inset-bottom)); }
    #toastRoot { right: 10px; bottom: max(10px, env(safe-area-inset-bottom)); width: calc(100vw - 20px); }
  }

  /* ── Toasts ──────────────────────────────────────────────────────────── */
  #toastRoot {
    position: fixed; z-index: 200; right: 16px; bottom: 16px;
    display: flex; flex-direction: column; gap: 8px; width: min(360px, calc(100vw - 32px));
    pointer-events: none;
  }
  .toast {
    pointer-events: auto; display: flex; align-items: flex-start; gap: 10px;
    background: var(--card); border: 1px solid var(--border); border-left: 3px solid var(--info);
    border-radius: var(--radius); padding: 11px 12px; box-shadow: 0 8px 24px rgba(0,0,0,.35);
    animation: toast-in .18s ease-out;
  }
  .toast.leaving { animation: toast-out .16s ease-in forwards; }
  .toast.success { border-left-color: var(--success); }
  .toast.error   { border-left-color: var(--destructive); }
  .toast.warning { border-left-color: var(--warning); }
  .toast-icon { flex: none; width: 16px; height: 16px; margin-top: 1px; }
  .toast-body { flex: 1; min-width: 0; }
  .toast-title { font-size: 13px; font-weight: 600; color: var(--foreground); }
  .toast-detail { font-size: 12px; color: var(--muted-foreground); margin-top: 2px; }
  .toast-close {
    flex: none; background: none; border: none; color: var(--muted-foreground);
    cursor: pointer; font-size: 14px; padding: 2px; line-height: 1;
  }
  .toast-close:hover { color: var(--foreground); }
  @keyframes toast-in { from { opacity: 0; transform: translateY(6px) scale(.98); } to { opacity: 1; transform: none; } }
  @keyframes toast-out { from { opacity: 1; } to { opacity: 0; transform: translateY(-4px); } }

  /* ── Confirm modal (replaces window.confirm) ────────────────────────── */
  #modalRoot {
    display: none; position: fixed; inset: 0; z-index: 210;
    align-items: center; justify-content: center; padding: 20px;
    background: rgba(0,0,0,.55); backdrop-filter: blur(1px);
  }
  #modalRoot.open { display: flex; }
  .modal-box {
    width: min(400px, 100%); background: var(--card); border: 1px solid var(--border);
    border-radius: var(--radius); padding: 18px; box-shadow: 0 20px 50px rgba(0,0,0,.5);
    animation: toast-in .16s ease-out;
  }
  .modal-title { font-size: 15px; font-weight: 650; margin: 0 0 6px; }
  .modal-body { font-size: 13.5px; color: var(--muted-foreground); line-height: 1.5; }
  .modal-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 18px; }
  .modal-actions button {
    font: inherit; font-size: 13px; font-weight: 600; padding: 8px 14px;
    border-radius: 8px; cursor: pointer; border: 1px solid var(--border);
    background: var(--accent); color: var(--foreground);
  }
  .modal-actions .modal-confirm { background: var(--primary); border-color: transparent; color: #fff; }
  .modal-actions .modal-confirm.danger { background: var(--destructive); }

  /* ── Small reusable spinner (buttons show this instead of static "…") ── */
  .spinner {
    display: inline-block; width: 12px; height: 12px; border-radius: 999px;
    border: 2px solid currentColor; border-right-color: transparent; opacity: .8;
    animation: spin .6s linear infinite; vertical-align: -2px;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  button:disabled { opacity: .68; cursor: default; }

  /* ── Live-connection badge (sidebar) ────────────────────────────────── */
  .live-badge {
    display: inline-flex; align-items: center; gap: 6px; font-size: 11px; font-weight: 600;
    padding: 4px 9px; border-radius: 999px; border: 1px solid var(--border); background: var(--accent);
    color: var(--muted-foreground); margin-top: 8px;
  }
  .live-badge .dot { width: 6px; height: 6px; border-radius: 999px; background: var(--border); flex: none; }
  .live-badge.live { color: var(--success); border-color: color-mix(in srgb, var(--success) 40%, var(--border)); }
  .live-badge.live .dot { background: var(--success); box-shadow: 0 0 0 2px color-mix(in srgb, var(--success) 30%, transparent); animation: pulse 2s ease-in-out infinite; }
  .live-badge.polling { color: var(--warning); }
  .live-badge.polling .dot { background: var(--warning); }

  /* ── System status strip (top of main content) ──────────────────────── */
  .system-status {
    display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 18px;
  }
  .system-status .chip {
    display: inline-flex; align-items: center; gap: 7px; font-size: 12px; font-weight: 600;
    padding: 6px 11px; border-radius: 999px; border: 1px solid var(--border); background: var(--card);
    color: var(--muted-foreground);
  }
  .system-status .chip .dot { width: 7px; height: 7px; border-radius: 999px; background: var(--border); flex: none; }
  .system-status .chip.ok { color: var(--success); }
  .system-status .chip.ok .dot { background: var(--success); box-shadow: 0 0 0 2px color-mix(in srgb, var(--success) 30%, transparent); }
  .system-status .chip.warn { color: var(--warning); }
  .system-status .chip.warn .dot { background: var(--warning); animation: pulse 1.4s ease-in-out infinite; }
  .system-status .chip.bad { color: var(--destructive); }
  .system-status .chip.bad .dot { background: var(--destructive); }

  /* ── Futuristic glass / depth pass ────────────────────────────────── */
  html { color-scheme: dark; }
  body {
    background:
      radial-gradient(circle at 18% -12%, rgba(56,189,248,.12), transparent 34%),
      radial-gradient(circle at 88% 8%, rgba(99,102,241,.14), transparent 30%),
      linear-gradient(145deg, #05070c 0%, #090b12 52%, #070910 100%);
    background-attachment: fixed;
  }
  body::before {
    content: ""; position: fixed; inset: 0; pointer-events: none; z-index: 0; opacity: .18;
    background-image:
      linear-gradient(rgba(148,163,184,.07) 1px, transparent 1px),
      linear-gradient(90deg, rgba(148,163,184,.07) 1px, transparent 1px);
    background-size: 42px 42px;
    mask-image: linear-gradient(to bottom, #000, transparent 72%);
  }
  #main { position: relative; z-index: 1; }
  #sidebar, #mobileBar { z-index: 1; }
  @media (max-width: 860px) {
    #mobileBar { z-index: 30; }
    #sidebar { z-index: 50; }
  }
  #sidebar {
    background: rgba(9,11,18,.88); backdrop-filter: blur(18px) saturate(125%);
    box-shadow: 18px 0 50px rgba(0,0,0,.18);
  }
  .card, .stat-card, .test-box, .system-ctrl-box, .workflow-status, .history-card {
    background: linear-gradient(145deg, rgba(24,24,30,.92), rgba(12,15,24,.9));
    box-shadow: 0 14px 36px rgba(0,0,0,.2), inset 0 1px 0 rgba(255,255,255,.025);
    backdrop-filter: blur(12px);
  }
  .card {
    position: relative; overflow: hidden;
    transition: transform .18s ease, border-color .18s ease, box-shadow .18s ease;
  }
  .card::after {
    content: ""; position: absolute; inset: 0 0 auto; height: 1px; pointer-events: none;
    background: linear-gradient(90deg, transparent, color-mix(in srgb, var(--pc, var(--primary)) 55%, transparent), transparent);
  }
  .card:hover {
    transform: translateY(-2px);
    border-color: color-mix(in srgb, var(--pc, var(--border)) 45%, var(--border));
    box-shadow: 0 18px 46px rgba(0,0,0,.28), 0 0 26px color-mix(in srgb, var(--pc, transparent) 8%, transparent);
  }
  .extracted-data {
    margin-top: 14px; border: 1px solid color-mix(in srgb, var(--warning) 24%, var(--border));
    border-radius: 10px; background: rgba(234,179,8,.035); overflow: hidden;
  }
  .extracted-data summary {
    padding: 10px 12px; user-select: none; display: flex; align-items: center; gap: 4px;
    transition: color .15s ease, background .15s ease;
  }
  .extracted-data summary:hover { background: rgba(234,179,8,.07); color: #fde047; }
  .extracted-data summary::before { content: "＋"; width: 16px; display: inline-block; transition: transform .18s ease; }
  .extracted-data[open] summary::before { content: "−"; transform: rotate(180deg); }
  .extracted-data .profile-cols { margin: 0; padding: 12px; border-top: 1px solid rgba(234,179,8,.14); }
  .extracted-data[open] .profile-cols { animation: disclosure-in .18s ease-out; }
  summary:focus-visible, button:focus-visible, a:focus-visible {
    outline: 2px solid var(--info); outline-offset: 3px;
  }
  button { transition: transform .14s ease, filter .14s ease, box-shadow .14s ease, background .14s ease; }
  button:hover:not(:disabled) { transform: translateY(-1px); box-shadow: 0 8px 22px rgba(0,0,0,.22); }
  button:active:not(:disabled) { transform: translateY(0) scale(.985); }
  @keyframes disclosure-in { from { opacity: 0; transform: translateY(-5px); } to { opacity: 1; transform: none; } }
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after { animation-duration: .01ms !important; transition-duration: .01ms !important; }
  }

  /* ── shadcn-inspired application shell ───────────────────────────────
     The dashboard is server-rendered, so these native component classes use
     the same neutral tokens, inset layout, menu groups, cards and switches
     without adding a React runtime to the bot control process. */
  :root {
    --background: #09090b; --foreground: #fafafa; --card: #18181b;
    --muted: #18181b; --muted-foreground: #a1a1aa; --accent: #27272a;
    --border: #27272a; --input: #27272a; --primary: #6366f1;
    --primary-foreground: #fafafa; --ring: #6366f1; --radius: 9px;
    --sidebar-w: 272px;
  }
  body {
    background:
      radial-gradient(circle at 18% -12%, rgba(56,189,248,.12), transparent 34%),
      radial-gradient(circle at 88% 8%, rgba(99,102,241,.14), transparent 30%),
      linear-gradient(145deg, #05070c 0%, #090b12 52%, #070910 100%);
    padding: 8px; gap: 8px;
    color: var(--foreground);
  }
  #sidebar {
    height: calc(100vh - 16px); height: calc(100dvh - 16px); top: 8px;
    background: rgba(9,11,18,.9); border: 1px solid var(--border); border-radius: 12px;
    box-shadow: 18px 0 50px rgba(0,0,0,.18); backdrop-filter: blur(18px) saturate(125%); overflow: hidden;
  }
  .sidebar-header { min-height: 68px; padding: 14px; border-bottom: 1px solid var(--border); }
  .brand-mark {
    display: grid; place-items: center; width: 34px; height: 34px; flex: none;
    border-radius: 9px; background: var(--primary); color: var(--primary-foreground);
    font-size: 15px; font-weight: 800; letter-spacing: -.04em;
  }
  .brand-text { display: block; font-size: 14px; line-height: 1.2; font-weight: 700; }
  .brand-caption { display: block; margin-top: 2px; color: var(--muted-foreground); font-size: 11px; }
  .brand-sub {
    margin-left: auto; padding: 2px 7px; border: 1px solid rgba(34,197,94,.25);
    border-radius: 999px; color: var(--success); background: rgba(34,197,94,.08);
    font-size: 9px; font-weight: 700; text-transform: uppercase; letter-spacing: .06em;
  }
  .workspace-nav, .platform-nav { padding: 8px; flex: none; }
  .platform-nav { flex: 1; min-height: 0; overflow-y: auto; border-top: 1px solid var(--border); }
  .nav-label { padding: 7px 8px 5px; font-size: 10px; letter-spacing: .08em; font-weight: 700; }
  .sidebar-link, .nav-item {
    display: flex; align-items: center; gap: 9px; width: 100%; min-height: 36px;
    padding: 7px 9px; border-radius: 7px; border: 0; background: transparent;
    color: var(--muted-foreground); text-decoration: none; font-size: 12.5px; font-weight: 520;
  }
  .sidebar-link:hover, .nav-item:hover { background: var(--accent); color: var(--foreground); }
  .sidebar-link.active { background: rgba(99,102,241,.16); color: #c7d2fe; }
  .sidebar-icon { display: grid; place-items: center; width: 18px; height: 18px; color: currentColor; font-size: 16px; }
  .sidebar-badge {
    margin-left: auto; min-width: 20px; padding: 0 6px; border-radius: 999px;
    background: var(--primary); color: #fff; text-align: center; font-size: 10px; font-weight: 700;
  }
  .sidebar-group { padding: 8px; border-top: 1px solid var(--border); border-bottom: 0; }
  .mode-toggle, .preference-row {
    width: 100%; min-height: 46px; display: flex; align-items: center; gap: 10px;
    padding: 7px 9px; border: 0; border-radius: 7px; background: transparent;
    color: var(--foreground); text-align: left; font: inherit; cursor: pointer;
  }
  .mode-toggle:hover, .preference-row:hover { background: var(--accent); filter: none; }
  .mode-copy, .preference-copy { flex: 1; min-width: 0; display: flex; flex-direction: column; }
  .mode-toggle-label, .preference-copy strong { color: var(--foreground); font-size: 12.5px; font-weight: 600; }
  .mode-toggle-hint, .preference-copy small { margin: 1px 0 0; color: var(--muted-foreground); font-size: 10.5px; line-height: 1.25; }
  .mode-toggle.auto .mode-toggle-label { color: var(--foreground); }
  .mode-switch, .ui-switch {
    position: relative; flex: none; width: 32px; height: 18px; border-radius: 999px;
    background: #3f3f46; border: 1px solid transparent; transition: background .16s;
  }
  .mode-switch::after, .ui-switch::after {
    content: ""; position: absolute; width: 14px; height: 14px; top: 1px; left: 1px;
    border-radius: 999px; background: #fafafa; transition: transform .16s;
  }
  .mode-toggle.auto .mode-switch, .preference-row.checked .ui-switch { background: var(--primary); }
  .mode-toggle.auto .mode-switch::after, .preference-row.checked .ui-switch::after {
    transform: translateX(14px); background: #fff;
  }
  .preference-icon {
    display: grid; place-items: center; width: 28px; height: 28px; flex: none;
    border: 1px solid var(--border); border-radius: 7px; background: var(--muted);
    color: var(--muted-foreground); font-size: 13px; font-weight: 700;
  }
  .preference-row:disabled { opacity: .5; cursor: not-allowed; }
  .sidebar-foot { padding: 9px 12px; background: rgba(9,11,18,.72); }
  .live-badge { margin: 0; border: 0; background: transparent; padding: 3px; }

  /* ── Sidebar refinement ──────────────────────────────────────────────
     Keep the drawer useful on a phone: one scrollable platform list,
     compact controls, and a consistent icon language. */
  #sidebar {
    padding: 8px;
    gap: 8px;
    background: rgba(10,12,18,.96);
    border-color: rgba(255,255,255,.08);
  }
  .sidebar-header {
    min-height: 58px;
    padding: 8px 9px;
    border: 0;
    border-radius: 10px;
    background: linear-gradient(135deg, rgba(99,102,241,.12), rgba(255,255,255,.025));
  }
  .brand-mark {
    width: 36px; height: 36px; border-radius: 10px;
    background: linear-gradient(145deg, #7477ff, #5558e8);
    box-shadow: 0 7px 20px rgba(79,70,229,.24);
  }
  .brand-caption { margin-top: 1px; }
  .brand-sub { display: inline-flex; align-items: center; gap: 5px; }
  .brand-sub::before {
    content: ""; width: 5px; height: 5px; border-radius: 999px;
    background: currentColor; box-shadow: 0 0 0 3px rgba(34,197,94,.12);
  }
  .brand-sub.polling { color: var(--warning); border-color: rgba(234,179,8,.25); background: rgba(234,179,8,.08); }
  .brand-sub.polling::before { box-shadow: 0 0 0 3px rgba(234,179,8,.12); }
  .sidebar-close {
    display: none; width: 32px; height: 32px; margin-left: 2px; padding: 0;
    place-items: center; border: 0; border-radius: 8px; background: transparent;
    color: var(--muted-foreground); cursor: pointer;
  }
  .sidebar-close:hover { background: var(--accent); color: var(--foreground); }
  .workspace-nav, .sidebar-controls, .platform-nav {
    padding: 6px; border: 1px solid rgba(255,255,255,.065); border-radius: 10px;
    background: rgba(255,255,255,.018);
  }
  .workspace-nav { flex: none; }
  .sidebar-controls { flex: none; }
  .platform-nav { border-top: 1px solid rgba(255,255,255,.065); }
  .nav-label { padding: 5px 7px 6px; color: #71717a; font-size: 9.5px; letter-spacing: .12em; }
  .sidebar-link, .nav-item {
    min-height: 38px; gap: 10px; padding: 8px; border-radius: 8px;
    color: #a1a1aa; font-size: 12.5px;
  }
  .sidebar-link + .sidebar-link { margin-top: 2px; }
  .sidebar-link.active {
    background: linear-gradient(90deg, rgba(99,102,241,.22), rgba(99,102,241,.11));
    color: #eef2ff; box-shadow: inset 2px 0 #818cf8;
  }
  .sidebar-icon { width: 18px; height: 18px; }
  .sidebar-icon svg { width: 17px; height: 17px; stroke-width: 1.8; }
  .sidebar-badge, .nav-count { min-width: 22px; line-height: 18px; padding: 0 6px; }
  .control-row {
    width: 100%; min-height: 44px; display: flex; align-items: center; gap: 9px;
    padding: 7px 8px; border: 0; border-radius: 8px; background: transparent;
    color: var(--foreground); text-align: left; font: inherit; cursor: pointer;
  }
  .control-row + .control-row { margin-top: 2px; }
  .control-row:hover { background: var(--accent); filter: none; }
  .control-icon {
    display: grid; place-items: center; width: 26px; height: 26px; flex: none;
    border-radius: 7px; background: rgba(255,255,255,.045); color: #a1a1aa;
  }
  .control-icon svg { width: 15px; height: 15px; stroke-width: 1.8; }
  .control-copy { flex: 1; min-width: 0; display: flex; align-items: baseline; gap: 6px; }
  .control-copy strong { font-size: 12.5px; font-weight: 600; }
  .control-copy small { color: #71717a; font-size: 10px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .mode-switch, .ui-switch { width: 31px; height: 18px; }
  .platform-nav { padding-bottom: 5px; scrollbar-width: thin; scrollbar-color: #3f3f46 transparent; }
  .nav-item { margin: 0 0 2px; }
  .nav-platform-copy { flex: 1; min-width: 0; display: flex; align-items: baseline; gap: 6px; }
  .nav-platform-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #d4d4d8; }
  .nav-platform-state { color: #71717a; font-size: 9.5px; white-space: nowrap; }
  .nav-platform-state.live { color: #34d399; }
  .nav-dot { width: 7px; height: 7px; }
  .nav-count { margin-left: 2px; background: rgba(255,255,255,.06); color: #71717a; }
  .nav-item.has-pending .nav-count { box-shadow: 0 0 0 2px color-mix(in srgb, var(--pc) 14%, transparent); }
  .sidebar-foot {
    flex: none; padding: 7px 8px; border: 0; border-radius: 9px;
    background: rgba(255,255,255,.018);
  }
  .live-badge { width: 100%; color: #71717a; font-size: 10.5px; }

  #main {
    max-width: none; min-height: calc(100vh - 16px); min-height: calc(100dvh - 16px);
    padding: 30px clamp(20px, 3vw, 44px) 64px; border: 1px solid var(--border);
    border-radius: 12px; background: rgba(9,11,18,.82);
  }
  .page-head { margin-bottom: 18px; }
  .page-head h1 { font-size: 24px; font-weight: 700; letter-spacing: -.035em; }
  .page-head p { max-width: 760px; margin-top: 4px; color: var(--muted-foreground); }
  .system-status { margin-bottom: 22px; }
  .system-status .chip { background: transparent; padding: 5px 9px; }
  .stats { grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; margin-bottom: 18px; }
  .stat-card, .system-ctrl-box, .card, .history-card, .workflow-status, .test-box {
    background: var(--card); border: 1px solid var(--border); box-shadow: none; backdrop-filter: none;
  }
  .stat-card { padding: 15px; border-radius: var(--radius); }
  .stat-card .label { margin: 0; font-size: 11px; font-weight: 500; }
  .stat-card .value { margin-top: 7px; font-size: 24px; font-weight: 700; }
  .stat-card.actionable:hover:not(:disabled) { transform: none; border-color: #52525b; box-shadow: none; }
  .system-ctrl-box { padding: 16px; margin-bottom: 28px; }
  .system-ctrl-head { justify-content: space-between; }
  .system-ctrl-head h2 { font-size: 14px; }
  .system-ctrl-actions button, .ctrl-btn, .actions button {
    border: 1px solid var(--border); border-radius: 7px; min-height: 34px;
    box-shadow: none; font-weight: 600;
  }
  .btn-pause { background: var(--primary); color: #fff; }
  .btn-pause.paused { background: var(--success); color: #052e16; }
  .btn-money { background: var(--foreground); color: var(--background); }
  .btn-stop-all { background: var(--destructive); color: white; }
  button:hover:not(:disabled) { transform: none; box-shadow: none; filter: brightness(1.08); }
  .platform-section { margin-bottom: 32px; }
  .platform-head { margin-bottom: 10px; }
  .platform-head h2 { color: var(--foreground); font-size: 14px; }
  .pc-dot { width: 8px; height: 8px; box-shadow: none; }
  .card { border-radius: var(--radius); }
  .card::after { display: none; }
  .card:hover { transform: none; border-color: #3f3f46; box-shadow: none; }
  .history-card { border-left-width: 1px; border-radius: var(--radius); }
  .toast { border-left-width: 1px; box-shadow: 0 10px 30px rgba(0,0,0,.35); }
  .queue-skeleton { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; margin: 8px 0 30px; }
  .queue-skeleton span, .skeleton-card, .app-loading .stat-card .value {
    position: relative; overflow: hidden; background: #18181b;
  }
  .queue-skeleton span { display: block; min-height: 190px; border: 1px solid var(--border); border-radius: var(--radius); }
  .skeleton-card { min-height: 58px; }
  .skeleton-card.short { width: 72%; }
  .queue-skeleton span::after, .skeleton-card::after, .app-loading .stat-card .value::after {
    content: ""; position: absolute; inset: 0; transform: translateX(-100%);
    background: linear-gradient(90deg, transparent, rgba(255,255,255,.055), transparent);
    animation: skeleton-wave 1.25s ease-in-out infinite;
  }
  .app-loading .stat-card .value { width: 42px; height: 27px; border-radius: 6px; color: transparent !important; }
  @keyframes skeleton-wave { to { transform: translateX(100%); } }

  @media (max-width: 1000px) { .stats { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (max-width: 860px) {
    html, body { max-width: 100%; overflow-x: hidden; }
    body { padding: 0; gap: 0; }
    #sidebar {
      position: fixed;
      inset: env(safe-area-inset-top) auto 0 0;
      z-index: 60;
      width: min(82vw, 280px);
      height: auto;
      min-height: 0;
      transform: translate3d(-105%, 0, 0);
      pointer-events: none;
      transition: transform .22s ease;
      contain: layout paint;
      touch-action: pan-y;
      -webkit-overflow-scrolling: touch;
      padding: 8px 8px max(8px, env(safe-area-inset-bottom));
      border-radius: 0 16px 0 0;
      background: #090b12;
      box-shadow: 24px 0 70px rgba(0,0,0,.58);
    }
    #sidebar.open {
      transform: translate3d(0, 0, 0);
      pointer-events: auto !important;
    }
    #sidebar.open a, #sidebar.open button, #sidebar.open .nav-item {
      position: relative; z-index: 1; pointer-events: auto;
      touch-action: manipulation;
    }
    .sidebar-close { display: grid; }
    .sidebar-header { min-height: 62px; }
    .sidebar-link, .control-row, .nav-item { min-height: 44px; }
    .nav-item { padding: 9px 8px; font-size: 13px; }
    #backdrop { visibility: hidden; pointer-events: none; }
    #backdrop.open {
      visibility: visible; pointer-events: auto; z-index: 50;
      top: env(safe-area-inset-top);
    }
    #main, .platform-section, .cards-grid, .card { min-width: 0; }
    #main { width: 100%; max-width: 100%; min-height: calc(100vh - 60px); border: 0; border-radius: 0; padding-top: 22px; }
    #mobileBar { background: rgba(9,9,11,.94); }
    .queue-skeleton { grid-template-columns: 1fr; }
    .ctrl-bar {
      display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
      align-items: stretch; gap: 8px; width: 100%; margin: 0 0 14px;
    }
    .ctrl-status-pill {
      grid-column: 1 / -1; justify-self: start; max-width: 100%;
      padding: 5px 9px; line-height: 1.35; white-space: normal; overflow-wrap: anywhere;
    }
    .ctrl-btn {
      width: 100%; min-width: 0; min-height: 44px; padding: 10px 8px;
      font-size: 13px; touch-action: manipulation;
    }
    .system-ctrl-actions { align-items: stretch; }
    .system-ctrl-actions button { min-height: 44px; }
  }
</style>
</head>
<body class="app-loading">
<div id="toastRoot" aria-live="polite"></div>
<div id="modalRoot"></div>
<header id="mobileBar">
  <button id="hamburger" onclick="toggleDrawer()" aria-label="Toggle platform menu" aria-controls="sidebar" aria-expanded="false"><span></span><span></span><span></span></button>
  <span class="brand-dot"></span>
  <span class="brand-text">Chat Approval</span>
  <button type="button" class="mobile-pending" id="mobilePendingBadge" onclick="goToPendingReview()" disabled>0 pending</button>
</header>
<div id="backdrop" onclick="closeDrawer()" aria-hidden="true"></div>

<aside id="sidebar">
  <div class="brand sidebar-header">
    <span class="brand-mark">Z</span>
    <span><span class="brand-text">Zenox</span><span class="brand-caption">Operations</span></span>
    <span class="brand-sub" id="liveBadge" title="Dashboard connection"><span id="liveBadgeLabel">Connecting…</span></span>
    <button type="button" class="sidebar-close" onclick="closeDrawer()" aria-label="Close menu">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round"><path d="M6 6l12 12M18 6 6 18"/></svg>
    </button>
  </div>
  <nav class="workspace-nav">
    <div class="nav-label">Workspace</div>
    <a href="/" class="sidebar-link active" aria-current="page">
      <span class="sidebar-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round"><path d="M4 5h16v14H4z"/><path d="M4 14h4l2 2h4l2-2h4"/></svg></span><span>Approval Queue</span><span class="sidebar-badge" id="sidebarPendingBadge">0</span>
    </a>
    <a href="/bots" class="sidebar-link"><span class="sidebar-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="7" width="16" height="12" rx="3"/><path d="M9 12h.01M15 12h.01M9 16h6M12 7V4"/></svg></span><span>Bots</span></a>
    <a href="/settings" class="sidebar-link"><span class="sidebar-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round"><path d="M4 7h10M18 7h2M4 17h2M10 17h10M14 4v6M6 14v6"/></svg></span><span>Settings</span></a>
    <a href="/judge-prompt" class="sidebar-link"><span class="sidebar-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round"><path d="M4 4h11l5 5v11H4z"/><path d="M15 4v5h5M8 14h8M8 17h6"/></svg></span><span>Judge Prompt</span></a>
    <a href="/instruction-prompts" class="sidebar-link"><span class="sidebar-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round"><path d="M5 4h14v16H5z"/><path d="M8 8h8M8 12h8M8 16h5"/></svg></span><span>Instruction Prompts</span></a>
    <a href="/chat-html-to-json" class="sidebar-link"><span class="sidebar-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round"><path d="M5 4h14v16H5z"/><path d="m9 9-2 3 2 3M15 9l2 3-2 3M13 8l-2 8"/></svg></span><span>Chat HTML → JSON</span></a>
    <a href="/api-keys" class="sidebar-link"><span class="sidebar-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="15" r="4"/><path d="m11 12 8-8M15 8l2 2M17 6l2 2"/></svg></span><span>API Keys</span></a>
  </nav>
  <div class="sidebar-controls">
    <div class="nav-label">Quick controls</div>
    <button id="modeToggle" class="control-row mode-toggle" onclick="toggleMode()">
      <span class="control-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 5 6v5c0 4.6 2.9 8.3 7 10 4.1-1.7 7-5.4 7-10V6l-7-3z"/><path d="m9 12 2 2 4-4"/></svg></span>
      <span class="control-copy"><strong class="mode-toggle-label" id="modeToggleLabel">Manual Review</strong><small class="mode-toggle-hint" id="modeToggleHint">Approval required</small></span>
      <span class="mode-switch" aria-hidden="true"></span>
    </button>
    <button id="soundToggle" class="control-row preference-row" onclick="toggleSound()" aria-pressed="true">
      <span class="control-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round"><path d="M11 5 6 9H3v6h3l5 4V5zM15 9a4 4 0 0 1 0 6M18 6a8 8 0 0 1 0 12"/></svg></span><span class="control-copy"><strong>Sound</strong><small id="soundToggleStatus">On</small></span><span class="ui-switch" aria-hidden="true"></span>
    </button>
    <button id="pushToggle" class="control-row preference-row" onclick="togglePushNotifications()" aria-pressed="false">
      <span class="control-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4"/></svg></span><span class="control-copy"><strong>Notifications</strong><small id="pushToggleStatus">Off</small></span><span class="ui-switch" aria-hidden="true"></span>
    </button>
  </div>
  <nav class="platform-nav">
    <div class="nav-label">Platforms</div>
    <div id="navList"></div>
  </nav>
</aside>

<main id="main">
  <div class="page-head">
    <h1>Approval Queue</h1>
    <p>Review every AI reply before it's pasted and sent — the platform language goes out, and English is a translation for review.</p>
  </div>

  <div class="system-status" id="systemStatus"></div>

  <div class="stats">
    <button type="button" class="stat-card warn actionable" id="pendingReviewCard" onclick="goToPendingReview()" disabled aria-label="Open the next pending approval"><div class="label">Pending review</div><div class="value" id="statPending">0</div></button>
    <div class="stat-card ok"><div class="label">Sent today</div><div class="value" id="statSent">0</div></div>
    <div class="stat-card bad"><div class="label">Rejected today</div><div class="value" id="statRejected">0</div></div>
    <div class="stat-card"><div class="label">Platforms active</div><div class="value" id="statPlatforms">0</div></div>
  </div>

  <div class="system-ctrl-box">
    <div class="system-ctrl-head">
      <h2>Bot Controls</h2>
      <span class="test-box-sub">Live controls and earnings at a glance.</span>
    </div>
    <div class="system-ctrl-actions">
      <button class="btn-pause" id="globalPauseBtn" onclick="toggleGlobalPause()" disabled>⏸ Pause all bots</button>
      <span class="system-ctrl-status" id="globalPauseStatus"></span>
      <button class="btn-money" id="checkinAllBtn" onclick="runCheckinAll()">Calculate earnings</button>
      <button class="btn-stop-all" id="stopEverythingBtn" onclick="stopEverything()">Stop everything</button>
      <span class="system-ctrl-status" id="checkinAllStatus"></span>
    </div>
    <div class="earnings-dialog" id="checkinAllOutput" hidden onclick="if(event.target===this) closeEarningsDialog()">
      <section class="earnings-dialog-card" role="dialog" aria-modal="true" aria-labelledby="earningsDialogTitle" aria-describedby="earningsDialogDescription">
        <button type="button" class="earnings-close" id="earningsCloseBtn" onclick="closeEarningsDialog()" aria-label="Close earnings overview">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M18 6 6 18M6 6l12 12"/></svg>
        </button>
        <header class="earnings-dialog-head">
          <h3 class="earnings-dialog-title" id="earningsDialogTitle">Earnings overview</h3>
          <p class="earnings-dialog-sub" id="earningsDialogDescription">A clean summary from your live accounts.</p>
        </header>
        <div class="earnings-dialog-body" aria-live="polite">
          <div class="earnings-result-top">
            <span class="earnings-health" id="earningsHealth">All accounts read</span>
            <span class="earnings-time" id="earningsTime"></span>
          </div>
          <div class="earnings-overview">
            <div class="earnings-total">
              <div class="earnings-label" id="earningsTotalLabel">Total earnings</div>
              <div class="earnings-value"><span id="earningsTotal">0.00</span><small>DT</small></div>
            </div>
            <div class="earnings-mini">
              <span class="earnings-label">Daily pace</span>
              <strong id="earningsDaily">—</strong>
              <small id="earningsDailyHint">First check-in</small>
            </div>
            <div class="earnings-mini">
              <span class="earnings-label">Accounts</span>
              <strong id="earningsAccounts">0 / 0</strong>
              <small>successfully read</small>
            </div>
          </div>
          <div class="earnings-section-head">
            <h4>Breakdown</h4>
            <span>Contribution to earnings</span>
          </div>
          <div class="earnings-breakdown" id="earningsBreakdown"></div>
          <div class="earnings-warning" id="earningsWarning" hidden>
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10.3 2.9 1.8 17a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 2.9a2 2 0 0 0-3.4 0Z"/><path d="M12 9v4M12 17h.01"/></svg>
            <span id="earningsWarningText"></span>
          </div>
        </div>
      </section>
    </div>
    <div class="ctrl-unavailable" id="ctrlUnavailableNote" style="display:none">
      Advanced launcher controls are offline. Pause, Resume, Fix, Pools, Stop, and Check-in All still work from the web app; Restart requires the launcher.
    </div>
  </div>

  <div id="sections" aria-live="polite" aria-busy="true">
    <div class="queue-skeleton"><span></span><span></span><span></span></div>
  </div>

  <section class="platform-section" aria-labelledby="historyHeading">
    <div class="platform-head"><h2 id="historyHeading">Recent activity</h2><hr /></div>
    <div id="history" class="history-list"><div class="history-card skeleton-card"></div><div class="history-card skeleton-card short"></div></div>
    <div class="history-actions" id="historyActions" hidden>
      <button type="button" id="historyMore" aria-controls="history" hidden>Show more</button>
      <button type="button" id="historyLess" class="history-less" aria-controls="history" hidden>Show less</button>
    </div>
  </section>
</main>

<script src="/static/error-summary.js"></script>
<script>
const escapeHtml = (s) => (s || "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

// ── Toasts (replaces window.alert) ──────────────────────────────────────
function toast(title, opts) {
  opts = opts || {};
  const type = opts.type || "info";
  const detail = type === "error" ? summarizeError(opts.detail) : (opts.detail || "");
  const ms = opts.duration != null ? opts.duration : 4200;
  const root = document.getElementById("toastRoot");
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.innerHTML = `
    <div class="toast-body">
      <div class="toast-title"></div>
      ${detail ? `<div class="toast-detail"></div>` : ""}
    </div>
    <button class="toast-close" aria-label="Dismiss">✕</button>
  `;
  el.querySelector(".toast-title").textContent = title;
  if (detail) el.querySelector(".toast-detail").textContent = detail;
  const remove = () => { el.classList.add("leaving"); setTimeout(() => el.remove(), 170); };
  el.querySelector(".toast-close").onclick = remove;
  root.appendChild(el);
  if (ms) setTimeout(remove, ms);
  return remove;
}

// ── Confirm modal (replaces window.confirm, matches the rest of the UI) ──
function showConfirm(title, body, opts) {
  opts = opts || {};
  return new Promise((resolve) => {
    const root = document.getElementById("modalRoot");
    root.innerHTML = `
      <div class="modal-box">
        <p class="modal-title"></p>
        <p class="modal-body"></p>
        <div class="modal-actions">
          <button class="modal-cancel">${escapeHtml(opts.cancelLabel || "Cancel")}</button>
          <button class="modal-confirm ${opts.danger ? "danger" : ""}">${escapeHtml(opts.confirmLabel || "Confirm")}</button>
        </div>
      </div>
    `;
    root.querySelector(".modal-title").textContent = title;
    root.querySelector(".modal-body").textContent = body;
    const close = (result) => {
      root.classList.remove("open");
      root.innerHTML = "";
      document.removeEventListener("keydown", onKey);
      resolve(result);
    };
    const onKey = (e) => { if (e.key === "Escape") close(false); };
    document.addEventListener("keydown", onKey);
    root.querySelector(".modal-cancel").onclick = () => close(false);
    root.querySelector(".modal-confirm").onclick = () => close(true);
    root.onclick = (e) => { if (e.target === root) close(false); };
    root.classList.add("open");
  });
}

// ── Mobile drawer (sidebar becomes a slide-in panel below 860px) ───────────
function openDrawer() {
  document.getElementById("sidebar").classList.add("open");
  document.getElementById("backdrop").classList.add("open");
  document.getElementById("hamburger").setAttribute("aria-expanded", "true");
  document.body.classList.add("drawer-open");
}
function closeDrawer() {
  document.getElementById("sidebar").classList.remove("open");
  document.getElementById("backdrop").classList.remove("open");
  document.getElementById("hamburger").setAttribute("aria-expanded", "false");
  document.body.classList.remove("drawer-open");
}
function toggleDrawer() {
  document.getElementById("sidebar").classList.contains("open") ? closeDrawer() : openDrawer();
}
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });
window.addEventListener("resize", () => { if (window.innerWidth > 860) closeDrawer(); });

function goToSection(name) {
  document.getElementById(slug(name)).scrollIntoView({ behavior: "smooth", block: "start" });
  closeDrawer();
}

function goToPendingReview() {
  const card = nextPendingReviewId
    ? document.getElementById(`approval-${nextPendingReviewId}`)
    : document.querySelector("#sections .card[data-id]");
  if (!card) {
    toast("No approvals are waiting", { type: "info", duration: 2200 });
    return;
  }
  closeDrawer();
  card.scrollIntoView({ behavior: "smooth", block: "center" });
  card.setAttribute("tabindex", "-1");
  card.focus({ preventScroll: true });
  card.classList.remove("review-target");
  void card.offsetWidth;
  card.classList.add("review-target");
  window.setTimeout(() => card.classList.remove("review-target"), 1500);
}
const slug = (s) => "plat-" + (s || "unknown").toLowerCase().replace(/[^a-z0-9]+/g, "-");

// Edits the reviewer has typed are kept here (keyed by request id) so a
// background refresh can never silently wipe out in-progress wording changes.
const editedReplies = new Map();
// The English translation is editable too. Keep drafts across live refreshes
// exactly like the authoritative platform-language reply.
const editedEnglishReplies = new Map();
// One-shot Chameleon instructions need the same protection from live card
// refreshes as edits to the proposed reply.
const regenerationInstructions = new Map();
let instructionPrompts = [];
// Live snapshots rebuild cards. Persist disclosure state separately so an
// open Extracted data panel never collapses just because telemetry refreshed.
const openDisclosurePanels = new Set();
document.addEventListener("toggle", (event) => {
  const details = event.target;
  if (!(details instanceof HTMLDetailsElement)) return;
  const key = details.dataset.uiKey;
  if (!key) return;
  if (details.open) openDisclosurePanels.add(key);
  else openDisclosurePanels.delete(key);
}, true);
let knownPlatforms = [];
const platformSlugMap = new Map();
let currentMode = "manual";
let serviceWorkerRegistration = null;
let currentPushSubscription = null;
let pushConfigured = false;
let pushSubscriptionCount = 0;
let nextPendingReviewId = null;

// --- Notification sound: chimes whenever a new chat starts waiting for approval. ---
let soundEnabled = localStorage.getItem("approvalSoundEnabled") !== "0";
let audioCtx = null;
// null until the first poll completes, so we don't chime for requests that
// were already pending when the page loaded.
let knownPendingIds = null;

function unlockAudio() {
  try {
    if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === "suspended") audioCtx.resume();
  } catch (e) {
    // Web Audio unavailable — sound stays silently off.
  }
}
document.addEventListener("pointerdown", unlockAudio, { once: true });
document.addEventListener("keydown", unlockAudio, { once: true });

function playNotifySound() {
  if (!soundEnabled) return;
  try {
    unlockAudio();
    if (!audioCtx) return;
    const now = audioCtx.currentTime;
    const notes = [880, 1108.73]; // short two-tone chime (A5, C#6)
    notes.forEach((freq, i) => {
      const osc = audioCtx.createOscillator();
      const gain = audioCtx.createGain();
      osc.type = "sine";
      osc.frequency.value = freq;
      const start = now + i * 0.14;
      gain.gain.setValueAtTime(0, start);
      gain.gain.linearRampToValueAtTime(0.25, start + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, start + 0.35);
      osc.connect(gain).connect(audioCtx.destination);
      osc.start(start);
      osc.stop(start + 0.4);
    });
  } catch (e) {
    // transient audio glitch — not worth surfacing to the user
  }
}

function renderSoundToggle() {
  const btn = document.getElementById("soundToggle");
  if (!btn) return;
  btn.classList.toggle("checked", soundEnabled);
  btn.setAttribute("aria-pressed", soundEnabled ? "true" : "false");
  const status = document.getElementById("soundToggleStatus");
  if (status) status.textContent = soundEnabled ? "On · plays a test when enabled" : "Off";
}

function toggleSound() {
  soundEnabled = !soundEnabled;
  localStorage.setItem("approvalSoundEnabled", soundEnabled ? "1" : "0");
  unlockAudio();
  if (soundEnabled) playNotifySound();
  renderSoundToggle();
  if (soundEnabled) toast("Sound enabled", { type: "success", detail: "The test chime just played.", duration: 2200 });
}

// ── Installable app + background Web Push notifications ────────────────
function base64UrlToBytes(value) {
  const padding = "=".repeat((4 - value.length % 4) % 4);
  const raw = atob((value + padding).replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from([...raw].map(char => char.charCodeAt(0)));
}

function isStandaloneApp() {
  return window.matchMedia("(display-mode: standalone)").matches || window.navigator.standalone === true;
}

function isIOS() {
  return /iphone|ipad|ipod/i.test(navigator.userAgent);
}

function renderPushToggle(state, detail) {
  const btn = document.getElementById("pushToggle");
  if (!btn) return;
  btn.disabled = state === "unsupported" || state === "unconfigured";
  btn.classList.toggle("checked", state === "enabled");
  btn.setAttribute("aria-pressed", state === "enabled" ? "true" : "false");
  const labels = {
    enabled: "On · test sent when enabled",
    disabled: "Off",
    "needs-install": "Add app to Home Screen first",
    denied: "Blocked in device settings",
    unconfigured: "Push server not configured",
    unsupported: "Unavailable in this browser",
  };
  const status = document.getElementById("pushToggleStatus");
  if (status) status.textContent = labels[state] || "Off";
  btn.title = detail || "";
}

async function initPushNotifications() {
  try {
    const configRes = await fetch("/api/push/config");
    const config = await configRes.json();
    pushConfigured = !!config.enabled && !!config.public_key;
    pushSubscriptionCount = Number(config.subscriptions || 0);
    if (!pushConfigured) {
      renderPushToggle("unconfigured", "Restart the dashboard after installing requirements and configuring VAPID.");
      return;
    }
  } catch (error) {
    renderPushToggle("unconfigured", String(error));
    return;
  }
  if (!("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) {
    renderPushToggle("unsupported", "This browser does not support Web Push.");
    return;
  }
  if (isIOS() && !isStandaloneApp()) {
    renderPushToggle("needs-install", "In Safari, use Share → Add to Home Screen, then open the Zenox icon.");
    return;
  }
  try {
    serviceWorkerRegistration = await navigator.serviceWorker.register("/service-worker.js", { scope: "/" });
    serviceWorkerRegistration = await navigator.serviceWorker.ready;
    // iOS can keep an installed Home Screen app alive for days. Explicitly
    // check for a newer worker whenever the UI is opened instead of waiting
    // for Safari's next periodic update check.
    serviceWorkerRegistration.update().catch(() => {});
    currentPushSubscription = await serviceWorkerRegistration.pushManager.getSubscription();
    if (Notification.permission === "denied") renderPushToggle("denied");
    else renderPushToggle(currentPushSubscription ? "enabled" : "disabled");
  } catch (error) {
    renderPushToggle("unsupported", String(error));
  }
}

async function togglePushNotifications() {
  if (isIOS() && !isStandaloneApp()) {
    toast("Add Zenox to your Home Screen", {
      type: "info",
      detail: "Open this page in Safari, tap Share, choose Add to Home Screen, then open the Zenox icon."
    });
    return;
  }
  if (!pushConfigured || !serviceWorkerRegistration) {
    await initPushNotifications();
    if (!pushConfigured || !serviceWorkerRegistration) return;
  }

  try {
    currentPushSubscription = await serviceWorkerRegistration.pushManager.getSubscription();
    if (currentPushSubscription) {
      const endpoint = currentPushSubscription.endpoint;
      const response = await fetch("/api/push/subscribe", {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ endpoint })
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok || !result.ok) throw new Error(result.error || `HTTP ${response.status}`);
      await currentPushSubscription.unsubscribe();
      currentPushSubscription = null;
      pushSubscriptionCount = Number(result.subscriptions || 0);
      renderPushToggle("disabled");
      toast("Phone notifications disabled", { type: "info" });
      return;
    }

    const permission = await Notification.requestPermission();
    if (permission !== "granted") {
      renderPushToggle("denied");
      toast("Notifications were not allowed", {
        type: "error",
        detail: "Enable Zenox in iPhone Settings → Notifications, then try again."
      });
      return;
    }
    const config = await (await fetch("/api/push/config")).json();
    currentPushSubscription = await serviceWorkerRegistration.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: base64UrlToBytes(config.public_key)
    });
    const response = await fetch("/api/push/subscribe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ subscription: currentPushSubscription.toJSON(), send_test: true })
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || `HTTP ${response.status}`);
    pushSubscriptionCount = Number(result.subscriptions || pushSubscriptionCount || 1);
    renderPushToggle("enabled");
    toast("Phone notifications enabled", {
      type: "success",
      detail: "A test notification is being sent now."
    });
  } catch (error) {
    renderPushToggle("disabled", String(error));
    toast("Could not enable notifications", { type: "error", detail: String(error) });
  }
}

function renderModeToggle() {
  const btn = document.getElementById("modeToggle");
  const label = document.getElementById("modeToggleLabel");
  const hint = document.getElementById("modeToggleHint");
  const auto = currentMode === "auto";
  btn.classList.toggle("auto", auto);
  label.textContent = auto ? "Auto-pilot" : "Manual Review";
  hint.textContent = auto
    ? "Replies send immediately"
    : "Replies wait for approval";
}

async function toggleMode() {
  const next = currentMode === "auto" ? "manual" : "auto";
  if (next === "auto") {
    const ok = await showConfirm(
      "Switch to Auto-pilot?",
      "Every new AI reply will be sent immediately, with no human review. Replies already waiting in the queue are not affected.",
      { confirmLabel: "Switch to Auto-pilot", danger: true },
    );
    if (!ok) return;
  }
  try {
    const res = await fetch("/api/mode", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode: next }),
    });
    if (!res.ok) throw new Error(String(res.status));
    currentMode = next;
    toast(next === "auto" ? "Auto-pilot enabled" : "Manual review enabled", {
      type: next === "auto" ? "warning" : "success",
      detail: next === "auto"
        ? "New replies now send immediately, with no review."
        : "New replies now wait here for Approve, Reject or Cancel.",
    });
  } catch (e) {
    toast("Could not change mode", { type: "error", detail: "Is the approval server reachable?" });
  }
  renderModeToggle();
  renderSystemStatus();
}

const ACTION_LABELS = {
  approve: "Approve as-is",
  procrastinate: "Procrastinate",
  reschedule: "Reschedule",
  decline: "Decline",
};

function timeAgo(iso) {
  if (!iso) return "";
  const secs = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 1000));
  if (secs < 5) return "just now";
  if (secs < 60) return secs + "s ago";
  if (secs < 3600) return Math.floor(secs / 60) + "m ago";
  return Math.floor(secs / 3600) + "h ago";
}

function isToday(iso) {
  if (!iso) return false;
  const d = new Date(iso), now = new Date();
  return d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
}

const ACTION_MESSAGES = {
  approve: { verb: "Approving", done: "Approved — queued for pasting & sending", type: "success" },
  reject:  { verb: "Regenerating", done: "Rejected — generating a new reply now", type: "info" },
  cancel:  { verb: "Cancelling", done: "Cancelled — the bot will restart this chat", type: "warning" },
  skip:    { verb: "Transferring", done: "Transfer requested — the bot will skip only if nobody is online", type: "warning" },
};

const SKIPPABLE_CARD_PLATFORMS = new Set(["xkuss", "justlo", "linduu", "linduu us", "gnoxx", "justlo fr", "justlo us", "justlo uk"]);

async function act(id, action, body, btn) {
  // Disable the whole card's action row (not just the clicked button) so a
  // double-click can't fire two decisions on the same request while the
  // first one is still in flight.
  const card = document.querySelector(`.card[data-id="${id}"]`);
  const buttons = card ? card.querySelectorAll(".actions button, .regenerate-body button") : [];
  buttons.forEach(b => { b.disabled = true; });
  const meta = ACTION_MESSAGES[action];
  const original = btn ? btn.innerHTML : null;
  let succeeded = false;
  if (btn && meta) btn.innerHTML = `<span class="spinner"></span> ${escapeHtml(meta.verb)}…`;
  try {
    const res = await fetch(`/api/requests/${id}/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      toast(`Could not ${action}`, { type: "error", detail: err.error || `HTTP ${res.status}` });
      buttons.forEach(b => { b.disabled = false; });
      if (btn && original != null) btn.innerHTML = original;
    } else {
      succeeded = true;
      if (meta) toast(meta.done, { type: meta.type, duration: 2600 });
    }
  } catch (e) {
    toast(`Could not ${action}`, { type: "error", detail: "Request failed — check your connection." });
    buttons.forEach(b => { b.disabled = false; });
    if (btn && original != null) btn.innerHTML = original;
  }
  if (succeeded) {
    editedReplies.delete(id);
    editedEnglishReplies.delete(id);
    regenerationInstructions.delete(id);
  }
  refresh();
}

function approveCard(id, btn) {
  const ta = document.getElementById(`ta-${id}`);
  act(id, "approve", { edited_reply: ta ? ta.value : undefined }, btn);
}

async function translateEnglishToGerman(id, btn) {
  const englishInput = document.getElementById(`en-ta-${id}`);
  const englishReply = englishInput ? englishInput.value.trim() : "";
  if (!englishReply) {
    toast("Enter an English reply first", { type: "warning" });
    englishInput?.focus();
    return;
  }
  const card = document.querySelector(`.card[data-id="${id}"]`);
  const buttons = card ? card.querySelectorAll(".actions button, .regenerate-body button, .btn-translate") : [];
  buttons.forEach(button => { button.disabled = true; });
  const original = btn.innerHTML;
  btn.innerHTML = '<span class="spinner"></span> Translating…';
  try {
    const response = await fetch(`/api/requests/${id}/translate-to-german`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ english_reply: englishReply }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.ok) throw new Error(data.error || `HTTP ${response.status}`);
    const targetInput = document.getElementById(`ta-${id}`);
    if (targetInput) targetInput.value = data.reply;
    if (englishInput) englishInput.value = data.reply_en;
    editedReplies.set(id, data.reply);
    editedEnglishReplies.set(id, data.reply_en);
    toast(`${data.reply_language || "Platform-language"} reply updated`, {
      type: "success",
      detail: "Review it, then click Approve & Send when ready.",
      duration: 3500,
    });
  } catch (error) {
    toast("Could not translate reply", {
      type: "error",
      detail: String(error.message || error),
      duration: 6000,
    });
  } finally {
    buttons.forEach(button => { button.disabled = false; });
    btn.innerHTML = original;
  }
}

function applyInstructionPrompt(id, promptId) {
  const saved = instructionPrompts.find(item => item.id === promptId);
  if (!saved) return;
  const input = document.getElementById(`instruction-${id}`);
  if (!input) return;
  input.value = saved.prompt;
  updateInstructionDraft(id, input.value);
  closeInstructionPromptMenus();
  input.focus();
  const cursor = input.value.length;
  input.setSelectionRange(cursor, cursor);
  toast(`Instruction loaded: ${saved.name}`, { type: "info" });
}

function instructionPromptMenuItems(id) {
  if (!instructionPrompts.length) {
    return '<div class="instruction-prompt-empty">No saved prompts found.<a href="/instruction-prompts">Add an instruction prompt</a></div>';
  }
  return instructionPrompts
    .map(item => `
      <button type="button" class="instruction-prompt-option" role="option"
        onclick="applyInstructionPrompt('${id}', '${escapeHtml(item.id)}')">
        <span class="instruction-prompt-check" aria-hidden="true">✓</span>
        <span class="instruction-prompt-copy">
          <span class="instruction-prompt-name">${escapeHtml(item.name)}</span>
          <span class="instruction-prompt-preview">${escapeHtml(item.prompt)}</span>
        </span>
      </button>`)
    .join("");
}

async function loadInstructionPrompts() {
  try {
    const response = await fetch("/api/instruction-prompts", { cache: "no-store" });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
    instructionPrompts = Array.isArray(data.prompts) ? data.prompts : [];
    return true;
  } catch (error) {
    console.warn("Could not load instruction prompts", error);
    return false;
  }
}

function closeInstructionPromptMenus(exceptId = "") {
  document.querySelectorAll(".instruction-prompt-content").forEach(menu => {
    if (menu.id === exceptId) return;
    menu.hidden = true;
    const trigger = menu.previousElementSibling;
    if (trigger) trigger.setAttribute("aria-expanded", "false");
    menu.closest(".card")?.classList.remove("prompt-menu-open");
  });
}

async function toggleInstructionPromptMenu(id, trigger) {
  const menu = document.getElementById(`prompt-menu-${id}`);
  if (!menu) return;
  const opening = menu.hidden;
  closeInstructionPromptMenus(opening ? menu.id : "");
  if (!opening) {
    menu.hidden = true;
    trigger.setAttribute("aria-expanded", "false");
    trigger.closest(".card")?.classList.remove("prompt-menu-open");
    return;
  }
  trigger.setAttribute("aria-expanded", "true");
  trigger.closest(".card")?.classList.add("prompt-menu-open");
  menu.hidden = false;
  menu.innerHTML = '<div class="instruction-prompt-empty">Loading prompts…</div>';
  const loaded = await loadInstructionPrompts();
  if (!trigger.isConnected || trigger.getAttribute("aria-expanded") !== "true") return;
  menu.innerHTML = loaded
    ? instructionPromptMenuItems(id)
    : '<div class="instruction-prompt-empty">Could not load prompts. Please try again.</div>';
  menu.querySelector("button")?.focus({ preventScroll: true });
}

document.addEventListener("pointerdown", event => {
  if (!event.target.closest(".instruction-prompt-menu")) closeInstructionPromptMenus();
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape") closeInstructionPromptMenus();
});

function updateInstructionDraft(id, value) {
  regenerationInstructions.set(id, value);
  const count = document.getElementById(`instruction-count-${id}`);
  if (count) count.textContent = `${value.length} / 4000`;
  const state = document.getElementById(`instruction-state-${id}`);
  if (state) {
    const ready = Boolean(value.trim());
    state.textContent = ready ? "Ready" : "Optional";
    state.classList.toggle("ready", ready);
  }
}

function handleInstructionKeydown(event, id, btnId) {
  if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
    event.preventDefault();
    regenerateCard(id, document.getElementById(btnId));
  }
}

function regenerateCard(id, btn) {
  const input = document.getElementById(`instruction-${id}`);
  const instruction = input ? input.value.trim() : (regenerationInstructions.get(id) || "").trim();
  act(id, "reject", { instruction }, btn);
}

async function cancelCard(id, btn) {
  const ok = await showConfirm(
    "Cancel this reply?",
    "The bot will abandon it and restart the chat instead of regenerating.",
    { confirmLabel: "Cancel reply", danger: true },
  );
  if (!ok) return;
  act(id, "cancel", null, btn);
}

async function skipConversationCard(id, platform, btn) {
  const ok = await showConfirm(
    platform.toLowerCase() === "xkuss" ? "Skip this conversation?" : "Transfer this conversation?",
    platform.toLowerCase() === "xkuss"
      ? "The bot will leave this Xkuss dialog via Home. No reply will be sent."
      : `The bot will press “Übergeben” in ${platform} and send the conversation to another online moderator. If nobody is online, it will press “Überspringen” instead.`,
    { confirmLabel: platform.toLowerCase() === "xkuss" ? "Skip conversation" : "Transfer / skip", danger: true },
  );
  if (!ok) return;
  act(id, "skip", null, btn);
}

// Human labels + accent per bot state, reported via POST /api/status
// (see report_status() in core/approval.py). Anything not listed here still
// renders (falls back to the raw state string) so a new state added on the
// bot side never breaks the dashboard.
const STATE_META = {
  starting:           { label: "Starting…",           color: "var(--muted-foreground)" },
  waiting:            { label: "Waiting",             color: "var(--muted-foreground)" },
  waiting_for_chat:   { label: "Waiting for a chat",   color: "var(--muted-foreground)" },
  chat_detected:      { label: "Chat detected",        color: "var(--info)" },
  extracting:         { label: "Extracting…",          color: "var(--info)" },
  generating:         { label: "Generating reply…",    color: "var(--violet)" },
  retrying:           { label: "Retrying…",            color: "var(--warning)" },
  paused:             { label: "Paused",               color: "var(--warning)" },
  approval:           { label: "Awaiting approval",    color: "var(--warning)" },
  awaiting_approval:  { label: "Awaiting approval",    color: "var(--warning)" },
  sending:            { label: "Sending…",              color: "var(--success)" },
  sent:               { label: "Sent",                 color: "var(--success)" },
  idle:               { label: "Idle",                  color: "var(--muted-foreground)" },
  recovering:         { label: "Recovering…",           color: "var(--warning)" },
  restarting:         { label: "Restarting…",            color: "var(--info)" },
  error:              { label: "Error",                 color: "var(--destructive)" },
};
const STATUS_STALE_MS = 45_000; // workflow detail freshness, not process liveness

let liveStatus = {}; // platform -> {state, detail, updated_at}

function detectorFor(name) {
  const s = liveStatus[name];
  const detail = ["error", "retrying", "recovering"].includes(s?.state) ? summarizeError(s.detail) : s?.detail || "";
  // Additional accounts report telemetry with their human-readable label,
  // while the process APIs key them by their generated account id. Resolve
  // both built-in and added accounts through /api/platforms before deciding
  // whether a detector is live.
  const platformSlug = platformSlugMap.get(name) || name.toLowerCase();
  const process = effectiveProcessState(platformSlug);
  const processRunning = process && (process.state === "running" || process.running === true);
  const processStopped = process && (
    process.state === "stopped" || process.state === "dead" || process.running === false
  );
  const updatedMs = s ? new Date(s.updated_at).getTime() : NaN;
  const telemetryFresh = s && Number.isFinite(updatedMs) && Date.now() - updatedMs <= STATUS_STALE_MS;

  // launch_all.py owns the bot subprocesses, so its live process state is the
  // authority for online/offline. Workflow telemetry provides the richer
  // Waiting/Generating/etc. label. If a long browser operation outlives the
  // freshness window, retain that last known stage instead of collapsing to
  // a vague "Running" state while the launcher still confirms the process.
  if (processStopped) {
    const label = process.state === "dead" ? "Process stopped" : "Stopped";
    return { live: false, label, color: "var(--border)", detail: "", state: "offline", retryCount: 0, warning: "", checkpoint: "", cancellableSend: false };
  }
  if (processRunning && process.paused) {
    const pauseConfirmed = telemetryFresh && s.state === "paused";
    return {
      live: true, label: pauseConfirmed ? "Paused" : "Pause requested", color: "var(--warning)",
      detail: pauseConfirmed ? "Paused at a safe checkpoint" : "Will pause at the next safe checkpoint",
      state: "paused",
      retryCount: 0, warning: "", checkpoint: "paused", cancellableSend: !!s?.cancellable_send,
    };
  }
  if (processRunning && s && !telemetryFresh) {
    const meta = STATE_META[s.state] || { label: s.state, color: "var(--info)" };
    const age = Number.isFinite(updatedMs) ? timeAgo(s.updated_at) : "an unknown time ago";
    return {
      live: true, label: meta.label, color: meta.color,
      detail: `${detail || meta.label} · last update ${age}; process is online`, state: s.state,
      retryCount: Number(s.retry_count || 0), warning: s.warning || "", checkpoint: s.checkpoint || "", cancellableSend: !!s.cancellable_send,
    };
  }
  if (processRunning && !s) {
    return {
      live: true, label: "Running", color: "var(--success)",
      detail: "Bot process is online; waiting for its first workflow update", state: "starting",
      retryCount: 0, warning: "", checkpoint: "", cancellableSend: false,
    };
  }
  if (!telemetryFresh || ["stopped", "offline", "dead"].includes(s?.state)) {
    return { live: false, label: "Offline", color: "var(--border)", detail: "", state: "offline", retryCount: 0, warning: "", checkpoint: "", cancellableSend: false };
  }
  const meta = STATE_META[s.state] || { label: s.state, color: "var(--info)" };
  return {
    live: true, label: meta.label, color: meta.color, detail, state: s.state,
    retryCount: Number(s.retry_count || 0), warning: s.warning || "", checkpoint: s.checkpoint || "", cancellableSend: !!s.cancellable_send,
  };
}

const WORKFLOW_STEPS = ["Waiting", "Extracting", "Generating", "Retrying", "Approval", "Sending", "Sent"];
const WORKFLOW_INDEX = {
  starting: 0, waiting: 0, waiting_for_chat: 0, idle: 0, paused: 0, chat_detected: 1,
  extracting: 1, generating: 2, retrying: 3, recovering: 3, restarting: 3, error: 3,
  approval: 4, awaiting_approval: 4, sending: 5, sent: 6,
};

function workflowStatusHtml(det) {
  const active = WORKFLOW_INDEX[det.state] ?? 0;
  const steps = WORKFLOW_STEPS.map((label, i) => {
    const cls = i === active ? "active" : (i < active ? "done" : "");
    const step = `<span class="workflow-step ${cls}">${escapeHtml(label)}</span>`;
    return i ? `<span class="workflow-arrow">→</span>${step}` : step;
  }).join("");
  const details = [];
  const warning = summarizeError(det.warning);
  if (det.detail) details.push(`<span>${escapeHtml(det.detail)}</span>`);
  if (det.retryCount) details.push(`<span>Retry ${det.retryCount}</span>`);
  if (warning && warning !== det.detail) details.push(`<span class="workflow-warning">${escapeHtml(warning)}</span>`);
  if (det.checkpoint) details.push(`<span class="workflow-checkpoint">Restart point: ${escapeHtml(det.checkpoint)}</span>`);
  return `<div class="workflow-status"><div class="workflow-steps">${steps}</div>${details.length ? `<div class="workflow-detail">${details.join("")}</div>` : ""}</div>`;
}

const FALLBACK_PALETTE = ["#8b5cf6", "#06b6d4", "#f97316", "#14b8a6", "#a855f7"];
let platformColorMap = new Map();

function colorFor(name) {
  if (platformColorMap.has(name)) return platformColorMap.get(name);
  // Unknown platform seen live — assign a stable color by hashing its name.
  let hash = 0;
  for (let i = 0; i < name.length; i++) hash = (hash * 31 + name.charCodeAt(i)) >>> 0;
  const color = FALLBACK_PALETTE[hash % FALLBACK_PALETTE.length];
  platformColorMap.set(name, color);
  return color;
}

// ── Bot controls (restart/fix/checkinall/... — proxied to launch_all.py) ───
// Display labels are not always lowercase slugs: "Justlo FR" and "Linduu US"
// map to "justlo_fr" and "linduu_us".  init() fills platformSlugMap from the
// canonical /api/platforms response before rendering controls.
let controlsAvailable = false;
let checkinAllRunning = false;
let globalPauseRunning = false;
let stopAllRunning = false;
let controlPlatformState = {}; // slug -> {state, uptime, crashes, exit_code}
let botProcessState = {}; // dashboard-managed bot Popen/CDP state from /api/bots/status
let botHealthState = {}; // reconciled lifecycle/component health from /api/bots/health
// Last command output per platform, kept here (not just in the DOM) because
// renderSections() fully rebuilds #sections on every poll — without this the
// panel would vanish again 1.5s after a command finished.
let controlOutputs = new Map(); // slug -> output text

function effectiveProcessState(platformSlug) {
  const bot = botProcessState[platformSlug] || null;
  const launcher = controlsAvailable ? (controlPlatformState[platformSlug] || null) : null;

  // /api/bots/status validates the worker's reported PID.  It therefore wins
  // when an older launcher still remembers the same platform as dead.  This
  // is common after a crash-loop worker is started outside that launcher and
  // used to make live external bots disappear from the home dashboard.
  if (bot && bot.running === true) return bot;
  if (launcher && launcher.state === "running") return launcher;
  return bot || launcher;
}

function healthAgeLabel(seconds) {
  if (seconds == null) return "Last heartbeat: waiting";
  if (seconds < 5) return "Last heartbeat: now";
  if (seconds < 60) return `Last heartbeat: ${Math.floor(seconds)}s ago`;
  return `Last heartbeat: ${Math.floor(seconds / 60)}m ago`;
}

function botHealthOverviewHtml(name) {
  const platformSlug = platformSlugMap.get(name)
    || name.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  const health = botHealthState[platformSlug];
  if (!health) return "";
  const lastError = summarizeError(health.last_error);
  const componentLabels = {
    chrome: "Chrome",
    moderation_console: "Console",
    chameleon: "Chameleon",
    api: "API",
  };
  const components = Object.entries(componentLabels).map(([key, label]) => {
    const component = (health.components || {})[key] || { state: "offline", detail: "" };
    return `<span class="health-component ${escapeHtml(component.state)}" title="${escapeHtml(summarizeError(component.detail))}"><i></i>${label}</span>`;
  }).join("");
  const alerts = (health.alerts || []).map(alert =>
    `<div class="health-alert-item">${escapeHtml(alert.message)}</div>`
  ).join("");
  return `
    <div class="bot-health-overview">
      <div class="health-overview-head">
        <span class="health-overall ${escapeHtml(health.overall)}">Overall · ${escapeHtml(health.overall)}</span>
        <span class="health-heartbeat">${escapeHtml(healthAgeLabel(health.heartbeat_age_seconds))}</span>
      </div>
      <div class="health-metrics">
        <div class="health-metric"><span>Stage</span><strong>${escapeHtml(health.stage || "Unknown")}</strong></div>
        <div class="health-metric"><span>Restarts</span><strong>${Number(health.restart_count || 0)}</strong></div>
        <div class="health-metric"><span>Pending</span><strong>${Number(health.pending_approvals || 0)}</strong></div>
        <div class="health-metric"><span>Owner</span><strong>${escapeHtml(health.managed_by || "none")}</strong></div>
      </div>
      <div class="health-components">${components}</div>
      ${lastError ? `<div class="health-error">Last error: ${escapeHtml(lastError)}</div>` : ""}
      ${alerts ? `<div class="health-alert-list">${alerts}</div>` : ""}
    </div>
  `;
}

function updateGlobalPauseControl() {
  const btn = document.getElementById("globalPauseBtn");
  const status = document.getElementById("globalPauseStatus");
  if (!btn || !status) return;
  const active = Object.values(botProcessState).filter(st => st && (st.state === "running" || st.running === true));
  const pausedCount = active.filter(st => st.paused).length;
  const allPaused = active.length > 0 && pausedCount === active.length;
  btn.dataset.action = allPaused ? "resume" : "pause";
  btn.textContent = allPaused ? "▶ Resume all bots" : "⏸ Pause all bots";
  btn.classList.toggle("paused", allPaused);
  btn.disabled = globalPauseRunning || stopAllRunning || !active.length;
  status.textContent = !active.length
    ? "No bots running"
    : allPaused
      ? `Pause requested for all ${active.length} bots`
      : pausedCount
        ? `Pause requested for ${pausedCount}/${active.length} bots`
        : `${active.length} bots running`;
}

async function toggleGlobalPause() {
  const btn = document.getElementById("globalPauseBtn");
  if (!btn || btn.disabled) return;
  const cmd = btn.dataset.action === "resume" ? "resume" : "pause";
  globalPauseRunning = true;
  updateGlobalPauseControl();
  const dismiss = toast(cmd === "pause" ? "Pausing all bots…" : "Resuming all bots…", { type: "info", duration: 0 });
  try {
    const res = await fetch("/api/control/command", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cmd, target: "all" }),
    });
    const data = await res.json().catch(() => ({}));
    dismiss();
    if (!res.ok || !data.ok) {
      toast(`Could not ${cmd} all bots`, { type: "error", detail: data.error || `HTTP ${res.status}` });
      return;
    }
    for (const state of Object.values(botProcessState)) {
      if (state && (state.state === "running" || state.running === true)) state.paused = cmd === "pause";
    }
    toast(cmd === "pause" ? "Pause requested for all bots" : "All bots resumed", {
      type: "success",
      detail: cmd === "pause" ? "Each bot will stop at its next safe checkpoint." : "",
      duration: 3200,
    });
  } catch (e) {
    dismiss();
    toast(`Could not ${cmd} all bots`, { type: "error", detail: "Request failed — check your connection." });
  } finally {
    globalPauseRunning = false;
    updateGlobalPauseControl();
    refresh();
  }
}

async function stopEverything() {
  const btn = document.getElementById("stopEverythingBtn");
  if (!btn || btn.disabled) return;
  const confirmed = await showConfirm(
    "Stop everything?",
    "This stops every bot, closes every bot Chrome session, and cancels pending approvals. The dashboard stays online so you can start individual bots again.",
    { confirmLabel: "Stop everything", danger: true },
  );
  if (!confirmed) return;

  stopAllRunning = true;
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span> Stopping everything…';
  document.getElementById("checkinAllBtn").disabled = true;
  updateGlobalPauseControl();
  const dismiss = toast("Stopping every bot and Chrome session…", { type: "warning", duration: 0 });
  try {
    const response = await fetch("/api/bots/stop-all", { method: "POST" });
    const data = await response.json().catch(() => ({}));
    dismiss();
    if (!response.ok || !data.ok) {
      const failed = Array.isArray(data.failures)
        ? data.failures.map(item => `${item.target}: ${item.error}`).join(" · ")
        : "";
      toast("Could not stop everything completely", {
        type: "error",
        detail: failed || data.error || `HTTP ${response.status}`,
        duration: 8000,
      });
      return;
    }
    for (const state of Object.values(botProcessState)) {
      if (!state) continue;
      state.state = "stopped";
      state.running = false;
      state.paused = false;
      state.browser_open = false;
    }
    toast("Everything stopped", {
      type: "success",
      detail: `${data.stopped_count || 0} bots stopped and Chrome sessions closed. You can start individual bots from the Bots page.`,
      duration: 5000,
    });
  } catch (error) {
    dismiss();
    toast("Could not stop everything", { type: "error", detail: String(error.message || error) });
  } finally {
    stopAllRunning = false;
    btn.disabled = false;
    btn.textContent = "Stop everything";
    document.getElementById("checkinAllBtn").disabled = checkinAllRunning;
    updateGlobalPauseControl();
    refresh();
  }
}

const CTRL_BUTTONS = [
  { cmd: "restart",   label: "Restart" },
  { cmd: "fix",       label: "Fix" },
  { cmd: "stop",      label: "Stop", cls: "danger" },
];
const POOLS_PLATFORMS = new Set(["justlo", "linduu", "linduu_us", "gnoxx", "justlo_fr", "justlo_us", "justlo_uk"]);

async function refreshControlStatus() {
  try {
    const res = await fetch("/api/control/status");
    const data = await res.json();
    controlsAvailable = !!data.available;
    controlPlatformState = data.platforms || {};
  } catch (e) {
    controlsAvailable = false;
    controlPlatformState = {};
  }
  updateGlobalPauseControl();
  const note = document.getElementById("ctrlUnavailableNote");
  if (note) note.style.display = controlsAvailable ? "none" : "block";
  renderSystemStatus();
}

function fmtUptime(seconds) {
  if (seconds == null) return "";
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  return `${Math.floor(seconds / 3600)}h${Math.floor((seconds % 3600) / 60)}m`;
}

const CTRL_VERBS = {
  restart: "Restarting", fix: "Running Fix on", pools: "Opening Pools for", stop: "Stopping",
};

async function runControl(btn, slug, cmd) {
  if (btn.disabled) return;
  btn.disabled = true;
  const original = btn.textContent;
  btn.innerHTML = `<span class="spinner"></span>`;
  // duration:0 -> stays up until we dismiss it ourselves once the command
  // actually finishes, so "what am I doing right now" is never a guess.
  const dismiss = toast(`${CTRL_VERBS[cmd] || "Running " + cmd + " on"} ${slug}…`, { type: "info", duration: 0 });
  try {
    const res = await fetch("/api/control/command", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cmd, target: slug }),
    });
    const data = await res.json().catch(() => ({}));
    dismiss();
    toast(data.ok ? `${slug}: ${cmd} done` : `${slug}: ${cmd} failed`, {
      type: data.ok ? "success" : "error",
      detail: data.ok ? "" : (data.error || `HTTP ${res.status}`),
      duration: data.ok ? 3000 : 6000,
    });
    if (cmd === "pools") {
      closeControlOutput(slug);
    } else {
      showControlOutput(slug, data.ok ? (data.output || "(no output)") : summarizeError(data.error || `HTTP ${res.status}`));
    }
  } catch (e) {
    dismiss();
    toast(`${slug}: ${cmd} failed`, { type: "error", detail: "Request failed — check your connection." });
    if (cmd !== "pools") showControlOutput(slug, `Request failed: ${e}`);
  } finally {
    btn.disabled = false;
    btn.textContent = original;
    refresh();
  }
}

function showControlOutput(slug, text) {
  controlOutputs.set(slug, text);
  const box = document.getElementById(`ctrl-out-${slug}`);
  if (!box) return;
  box.querySelector(".ctrl-output-body").textContent = text;
  box.classList.add("show");
}

function closeControlOutput(slug) {
  controlOutputs.delete(slug);
  const box = document.getElementById(`ctrl-out-${slug}`);
  if (box) box.classList.remove("show");
}

function ctrlBarHtml(name) {
  const slug = platformSlugMap.get(name)
    || name.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  const st = effectiveProcessState(slug);
  let pillHtml = "";
  if (st) {
    const isRunning = st.state === "running" || st.running === true;
    const stateClass = isRunning ? "running" : (st.state || "stopped");
    const label = isRunning
      ? `${st.paused ? "PAUSED" : "RUNNING"} ${fmtUptime(st.uptime)}${st.crashes ? ` · ${st.crashes} crash${st.crashes === 1 ? "" : "es"}` : ""}`
      : st.state === "dead" ? `DEAD (exit ${st.exit_code})` : "STOPPED";
    pillHtml = `<span class="ctrl-status-pill ${escapeHtml(stateClass)}">${escapeHtml(label)}</span>`;
  }
  let platformButtons = [...CTRL_BUTTONS];
  if (POOLS_PLATFORMS.has(slug)) {
    platformButtons.splice(4, 0, { cmd: "pools", label: "Pools" });
  }
  const availableButtons = controlsAvailable
    ? platformButtons
    : platformButtons.filter(b => ["fix", "chameleon", "extractor", "pools", "stop"].includes(b.cmd));
  const buttons = availableButtons.map(b =>
    `<button class="ctrl-btn ${b.cls || ""}" onclick="runControl(this, '${slug}', '${b.cmd}')">${escapeHtml(b.label)}</button>`
  ).join("");
  const savedOutput = controlOutputs.get(slug);
  return `
    <div class="ctrl-bar">
      ${pillHtml}
      ${buttons}
    </div>
    <div class="ctrl-output ${savedOutput != null ? "show" : ""}" id="ctrl-out-${slug}">
      <div class="ctrl-output-head"><b>Output</b><button class="close-x" onclick="closeControlOutput('${slug}')">✕</button></div>
      <div class="ctrl-output-body">${escapeHtml(savedOutput || "")}</div>
    </div>
  `;
}

const moneyFormatter = new Intl.NumberFormat(undefined, {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

function checkinMoney(value) {
  return value == null || !Number.isFinite(Number(value)) ? "—" : moneyFormatter.format(Number(value));
}

function closeEarningsDialog() {
  const panel = document.getElementById("checkinAllOutput");
  panel.hidden = true;
  document.body.classList.remove("earnings-open");
  document.getElementById("checkinAllBtn")?.focus();
}

function renderCheckinResult(result) {
  if (!result) throw new Error("Calculator result was not returned");
  const complete = Boolean(result.complete);
  const total = Number(result.known_subtotal || 0);
  const available = Number(result.available_count || 0);
  const count = Number(result.platform_count || 0);
  const missing = Array.isArray(result.missing) ? result.missing : [];

  const panel = document.getElementById("checkinAllOutput");
  const health = document.getElementById("earningsHealth");
  health.textContent = complete ? "Complete" : "Partial data";
  health.classList.toggle("partial", !complete);
  document.getElementById("earningsTotalLabel").textContent = complete ? "Total earnings" : "Known earnings";
  document.getElementById("earningsTotal").textContent = checkinMoney(total);
  document.getElementById("earningsAccounts").textContent = `${available} / ${count}`;

  const daily = result.daily_estimate;
  document.getElementById("earningsDaily").textContent = daily == null ? "—" : `${checkinMoney(daily)} DT`;
  document.getElementById("earningsDailyHint").textContent = daily == null
    ? (complete ? "Baseline saved" : "Needs a complete check-in")
    : "estimated per day";

  const stamp = new Date(result.timestamp);
  document.getElementById("earningsTime").textContent = Number.isNaN(stamp.getTime())
    ? "Just updated"
    : `Updated ${stamp.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;

  const sharedRate = 0.17 * 3.4;
  const componentValue = (name) => {
    if (result.components?.[name] != null) return result.components[name];
    const counter = result.variables?.[`${name}ins`];
    return counter == null ? null : Number(counter) * sharedRate;
  };
  const parts = [
    ["Gold group", result.components?.gold],
    ["Xkuss", result.components?.xkuss],
    ["Justlo", componentValue("justlo")],
    ["Linduu", componentValue("linduu")],
    ["Linduu US", componentValue("linduu_us")],
    ["Gnoxx", componentValue("gnoxx")],
    ["Justlo FR", componentValue("justlo_fr")],
    ["Justlo US", componentValue("justlo_us")],
    ["Justlo UK", componentValue("justlo_uk")],
  ];
  document.getElementById("earningsBreakdown").innerHTML = parts.map(([label, value]) => {
    const width = value == null || total <= 0 ? 0 : Math.max(2, Math.min(100, Number(value) / total * 100));
    return `<div class="earning-part">
      <div class="earning-part-head"><span class="earning-part-name">${escapeHtml(label)}</span><b>${checkinMoney(value)}${value == null ? "" : " DT"}</b></div>
      <div class="earning-track"><i style="width:${width.toFixed(1)}%"></i></div>
    </div>`;
  }).join("");

  const warning = document.getElementById("earningsWarning");
  warning.hidden = complete;
  document.getElementById("earningsWarningText").textContent = complete
    ? ""
    : `${missing.length} account${missing.length === 1 ? "" : "s"} unavailable: ${missing.join(", ")}. These are not included.`;
  panel.hidden = false;
  document.body.classList.add("earnings-open");
  requestAnimationFrame(() => document.getElementById("earningsCloseBtn")?.focus());
}

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !document.getElementById("checkinAllOutput")?.hidden) {
    closeEarningsDialog();
  }
});

async function runCheckinAll() {
  const btn = document.getElementById("checkinAllBtn");
  const statusEl = document.getElementById("checkinAllStatus");
  const outEl = document.getElementById("checkinAllOutput");
  checkinAllRunning = true;
  btn.disabled = true;
  btn.classList.add("is-loading");
  btn.textContent = "Calculating…";
  statusEl.textContent = "Reading live accounts";
  outEl.setAttribute("aria-busy", "true");
  try {
    const res = await fetch("/api/control/command", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cmd: "checkinall" }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) throw new Error(data.error || `Request failed (${res.status})`);
    renderCheckinResult(data.result);
  } catch (e) {
    toast("Could not calculate earnings", { type: "error", detail: String(e.message || e) });
  } finally {
    checkinAllRunning = false;
    statusEl.textContent = "";
    btn.disabled = false;
    btn.classList.remove("is-loading");
    btn.textContent = "Calculate earnings";
    outEl.removeAttribute("aria-busy");
  }
}

function profileRowsHtml(profile) {
  const keys = Object.keys(profile || {});
  if (!keys.length) return '<div class="profile-empty">No data extracted.</div>';
  return keys.map(k => `
    <div class="profile-row"><span class="k">${escapeHtml(k)}</span><span>${escapeHtml(String(profile[k]))}</span></div>
  `).join("");
}

function extractedDataHtml(r) {
  const hasClient = r.client_profile && Object.keys(r.client_profile).length;
  const hasFake = r.fake_profile && Object.keys(r.fake_profile).length;
  const messages = r.messages || [];
  if (!hasClient && !hasFake && !messages.length) return "";
  const disclosureKey = `extracted:${r.id}`;
  return `
    <details class="extracted-data" data-ui-key="${disclosureKey}" ${openDisclosurePanels.has(disclosureKey) ? "open" : ""}>
      <summary>Extracted data</summary>
      ${r.context ? `<p>${escapeHtml(r.context)}</p>` : ""}
      <div class="field-label">Conversation (${messages.length} extracted messages)</div>
      ${messages.map(message => `<div class="profile-row"><span class="k">${escapeHtml(message.sender || "unknown")}</span><span>${escapeHtml(message.text || "")}</span></div>`).join("")}
      <div class="profile-cols">
        <div class="profile-col">
          <div class="field-label">Client data</div>
          ${profileRowsHtml(r.client_profile)}
        </div>
        <div class="profile-col">
          <div class="field-label">Fake account data</div>
          ${profileRowsHtml(r.fake_profile)}
        </div>
      </div>
    </details>
  `;
}

// Judge side panel, shared by pending and auto-pilot cards. It is deliberately
// always rendered: unavailable/failed judging must be visible, never silently
// confused with a missing UI feature.
function judgePanelHtml(r) {
  const hasScore = r.judge_score !== null && r.judge_score !== undefined && Number.isFinite(Number(r.judge_score));
  const disabled = r.judge_enabled === false;
  if (disabled) return "";
  const score = hasScore ? Number(r.judge_score) : null;
  const state = hasScore ? (score === 10 ? "excellent" : (score >= 7 ? "review" : "risk")) : (r.judge_error ? "error" : "unchecked");
  const verdict = hasScore ? (r.judge_verdict || (score === 10 ? "Ready to send" : "Human review advised")) : (r.judge_error ? "Judge unavailable" : "Not evaluated");
  const reason = r.judge_reasoning || r.judge_error || "No Judge result is attached to this request. New cards receive a live score after the updated server starts.";
  const analysis = r.judge_analysis || r.judge_reasoning || r.judge_error || "There is no analysis for this request.";
  const disclosureKey = `judge:${r.id}`;
  return `
    <aside class="judge-panel ${state}" aria-label="AI Judge result">
      <div class="judge-head">
        <div class="judge-score">${hasScore ? score : "—"}${hasScore ? "<small>/10</small>" : ""}</div>
        <div>
          <div class="judge-eyebrow">AI Judge</div>
          <div class="judge-verdict">${escapeHtml(verdict)}</div>
          ${r.judge_provider ? `<div class="api-key-meta">via ${escapeHtml(r.judge_provider)}</div>` : ""}
        </div>
      </div>
      <p class="judge-reason"><strong>Why:</strong> ${escapeHtml(reason)}</p>
      <details class="judge-analysis" data-ui-key="${disclosureKey}" ${openDisclosurePanels.has(disclosureKey) ? "open" : ""}>
        <summary>View full analysis</summary>
        <div class="judge-analysis-body">${escapeHtml(analysis)}</div>
      </details>
    </aside>
  `;
}

// Advisory-only: the CLIENT (not the fake account) pushed for a real
// meeting, phone number, or off-platform contact somewhere in the
// conversation. Never blocks anything -- just a heads-up for whoever reviews
// this card.
function meetingAlertBannerHtml(r) {
  if (!r.meeting_alert_requested) return "";
  return `
    <div class="meeting-alert-banner">
      <span>⚠️</span>
      <div>
        <div class="title">Meeting / contact request detected</div>
        <div class="reason">${escapeHtml(r.meeting_alert_reason || "")}</div>
      </div>
    </div>
  `;
}

// Advisory-only: a running read on the conversation as a whole -- tone,
// where it's heading, and what the client seems to expect from it. Shown
// even when no alert fired, since it's useful context on every reply.
function conversationAnalysisHtml(r) {
  if (!r.conversation_tone && !r.conversation_direction && !r.conversation_client_expectation) return "";
  return `
    <div class="conversation-analysis">
      ${r.conversation_tone ? `<div><span class="ca-label">Tone</span> ${escapeHtml(r.conversation_tone)}</div>` : ""}
      ${r.conversation_direction ? `<div><span class="ca-label">Direction</span> ${escapeHtml(r.conversation_direction)}</div>` : ""}
      ${r.conversation_client_expectation ? `<div><span class="ca-label">Client expects</span> ${escapeHtml(r.conversation_client_expectation)}</div>` : ""}
    </div>
  `;
}

function pendingCardHtml(r) {
  const val = editedReplies.has(r.id) ? editedReplies.get(r.id) : r.reply;
  const englishVal = editedEnglishReplies.has(r.id) ? editedEnglishReplies.get(r.id) : (r.reply_en || "");
  const instruction = regenerationInstructions.get(r.id) || "";
  const pc = colorFor(r.platform);
  const lastMessage = r.last_message || r.customer_message || "";
  const lastMessageEn = r.last_message_en || r.customer_message_en || "";
  const canSkipConversation = SKIPPABLE_CARD_PLATFORMS.has(String(r.platform || "").toLowerCase());
  const replyLanguage = r.reply_language || "German";
  const replyLanguageCode = r.reply_language_code || "DE";
  return `
    <div class="card" id="approval-${r.id}" data-id="${r.id}" style="--pc:${pc}">
      <div class="card-head">
        <span class="badge">${escapeHtml(r.platform)}</span>
        ${r.reply_type ? `<span class="pill ${r.reply_type === "ASA Follow-up" ? "type-asa" : "type-dia"}">${escapeHtml(r.reply_type)}</span>` : ""}
        <span class="time">${timeAgo(r.created_at)}</span>
      </div>
      ${r.auto_hold_reason ? `<p class="history-error">${escapeHtml(r.auto_hold_reason)}</p>` : ""}
      ${meetingAlertBannerHtml(r)}
      ${conversationAnalysisHtml(r)}
      <div class="message-judge-grid">
        <div class="message-pane">
          ${lastMessage ? `
            <div class="field-label customer-label">Last Message <span class="lang-tag tag-de">${escapeHtml(replyLanguageCode)}</span></div>
            <div class="de-box">${escapeHtml(lastMessage)}</div>
            ${lastMessageEn ? `
              <div class="translation-row">
                <span class="lang-tag tag-en">EN</span>
                <span class="en-box">${escapeHtml(lastMessageEn)}</span>
              </div>` : ""}
          ` : '<div class="empty-state">No message context supplied.</div>'}
        </div>
        ${judgePanelHtml(r)}
      </div>
      <div class="card-divider"></div>
      <div class="reply-composer">
        <div class="reply-composer-head">
          <div class="field-label reply-label">Proposed reply</div>
          <span class="lang-tag tag-de">${escapeHtml(replyLanguageCode)} · editable</span>
        </div>
        <div class="reply-language-section">
          <textarea class="reply-input" id="ta-${r.id}" aria-label="${escapeHtml(replyLanguage)} reply that will be sent"
            oninput="editedReplies.set('${r.id}', this.value)">${escapeHtml(val)}</textarea>
        </div>
        <div class="reply-language-section">
          <div class="reply-language-label">
            <span class="reply-language-title">English translation</span>
            <span class="lang-tag tag-en">EN · editable</span>
          </div>
          <div class="translation-editor">
            <textarea class="translation-input" id="en-ta-${r.id}"
              aria-label="Editable English reply" maxlength="8000"
              placeholder="Write or edit the reply in English…"
              oninput="editedEnglishReplies.set('${r.id}', this.value)">${escapeHtml(englishVal)}</textarea>
          </div>
        </div>
      </div>
      ${extractedDataHtml(r)}
      <details class="regenerate-options" data-ui-key="instruction:${r.id}" ${openDisclosurePanels.has(`instruction:${r.id}`) ? "open" : ""}>
        <summary>
          <span class="regenerate-chevron" aria-hidden="true">›</span>
          <span class="regenerate-summary-copy">
            <strong>Guide the next reply</strong>
          </span>
          <span class="instruction-state ${instruction.trim() ? "ready" : ""}" id="instruction-state-${r.id}">${instruction.trim() ? "Ready" : "Optional"}</span>
        </summary>
        <div class="regenerate-body">
          <label class="instruction-label" for="instruction-${r.id}">Chameleon field: Zusatzanweisungen (optional)</label>
          <textarea class="instruction-input" id="instruction-${r.id}"
            maxlength="4000" aria-describedby="instruction-help-${r.id}"
            placeholder="For example: Make it warmer and ask one playful question."
            oninput="updateInstructionDraft('${r.id}', this.value)"
            onkeydown="handleInstructionKeydown(event, '${r.id}', 'guided-regenerate-${r.id}')">${escapeHtml(instruction)}</textarea>
          <div class="instruction-tools">
            <div class="instruction-prompt-menu">
              <button type="button" class="instruction-prompt-trigger" aria-haspopup="listbox" aria-expanded="false"
                aria-controls="prompt-menu-${r.id}" onclick="toggleInstructionPromptMenu('${r.id}', this)">
                <span>Choose a saved prompt</span>
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>
              </button>
              <div class="instruction-prompt-content" id="prompt-menu-${r.id}" role="listbox" hidden></div>
            </div>
            <span class="char-count" id="instruction-count-${r.id}">${instruction.length} / 4000</span>
          </div>
          <div class="instruction-footer">
            <span class="keyboard-hint" id="instruction-help-${r.id}">Choose a saved prompt or write an instruction. Press Ctrl/⌘ + Enter to regenerate.</span>
            <button type="button" class="btn-regenerate-guided" id="guided-regenerate-${r.id}" onclick="regenerateCard('${r.id}', this)">Regenerate in Chameleon</button>
          </div>
        </div>
      </details>
      <div class="actions">
        <div class="primary-action-stack">
          <button class="btn-approve" onclick="approveCard('${r.id}', this)">Approve &amp; Send</button>
          <button type="button" class="btn-translate" onclick="translateEnglishToGerman('${r.id}', this)">Translate</button>
        </div>
        <button class="btn-reject" onclick="regenerateCard('${r.id}', this)">Reject &amp; Regenerate</button>
        ${canSkipConversation ? `<button class="btn-skip" onclick="skipConversationCard('${r.id}', '${escapeHtml(r.platform)}', this)">${String(r.platform).toLowerCase() === "xkuss" ? "Skip conversation" : "Transfer / Skip"}</button>` : ""}
        <button class="btn-cancel" onclick="cancelCard('${r.id}', this)">Cancel</button>
      </div>
    </div>
  `;
}

// Auto-pilot activity card: shows everything the guard saw for one auto-sent
// (or auto-attempted) reply — the AI-generated reply, what the Groq meeting
// check detected, and what actually went out if the guard rewrote it.
function autoCardHtml(r) {
  const pc = colorFor(r.platform);
  const lastMessage = r.last_message || r.customer_message || "";
  const lastMessageEn = r.last_message_en || r.customer_message_en || "";
  const detected = r.contains_meeting === true ? "yes" : (r.contains_meeting === false ? "no" : null);
  const changed = !!(r.meeting_guard && r.meeting_guard !== "approve" && r.final_reply && r.final_reply !== r.reply);
  const actionLabel = ACTION_LABELS[r.meeting_guard] || r.meeting_guard;
  const replyLanguageCode = r.reply_language_code || "DE";
  return `
    <div class="card" data-id="${r.id}" style="--pc:${pc}">
      <div class="card-head">
        <span class="badge">${escapeHtml(r.platform)}</span>
        ${r.reply_type ? `<span class="pill ${r.reply_type === "ASA Follow-up" ? "type-asa" : "type-dia"}">${escapeHtml(r.reply_type)}</span>` : ""}
        <span class="status-badge ${r.status}">${r.status}</span>
        <span class="time">${timeAgo(r.decided_at || r.created_at)}</span>
      </div>
      ${meetingAlertBannerHtml(r)}
      ${conversationAnalysisHtml(r)}
      ${lastMessage ? `
        <div class="field-label customer-label">Last Message <span class="lang-tag tag-de">${escapeHtml(replyLanguageCode)}</span></div>
        <div class="de-box">${escapeHtml(lastMessage)}</div>
        ${lastMessageEn ? `
          <div class="translation-row">
            <span class="lang-tag tag-en">EN</span>
            <span class="en-box">${escapeHtml(lastMessageEn)}</span>
          </div>` : ""}
        <div class="card-divider"></div>
      ` : ""}
      <div class="field-label reply-label">AI generated reply</div>
      <div class="de-box">${escapeHtml(r.reply)}</div>
      ${r.reply_en ? `
        <div class="translation-row">
          <span class="lang-tag tag-en">EN</span>
          <span class="en-box">${escapeHtml(r.reply_en)}</span>
        </div>` : ""}
      <div class="guard-row">
        <span class="test-label">Meeting detected?</span>
        ${detected === null
          ? `<span class="pill unchecked">Not checked</span>`
          : `<span class="pill ${detected}">${detected === "yes" ? "Yes" : "No"}</span>`}
        ${r.meeting_guard ? `<span class="pill action-${escapeHtml(r.meeting_guard)}">${escapeHtml(actionLabel)}</span>` : ""}
      </div>
      ${judgePanelHtml(r)}
      ${changed ? `
        <div class="card-divider"></div>
        <div class="field-label changed-label">Guard changed it to <span class="lang-tag tag-de">${escapeHtml(replyLanguageCode)} · sent</span></div>
        <div class="de-box">${escapeHtml(r.final_reply)}</div>
      ` : ""}
      ${r.error ? `<div class="history-error">Error: ${escapeHtml(summarizeError(r.error))}</div>` : ""}
    </div>
  `;
}

function renderSections(pending, autoByPlatform) {
  // Snapshots arrive newest-first. Review the oldest request first so no card
  // can remain buried while newer approvals continue to arrive.
  nextPendingReviewId = pending.length ? pending[pending.length - 1].id : null;
  const byPlatform = new Map();
  for (const r of pending) {
    if (!byPlatform.has(r.platform)) byPlatform.set(r.platform, []);
    byPlatform.get(r.platform).push(r);
  }

  const showAuto = currentMode === "auto";

  // Known platforms first (stable order), then any unexpected ones seen live.
  const order = [...knownPlatforms];
  for (const name of byPlatform.keys()) if (!order.includes(name)) order.push(name);
  if (showAuto) for (const name of autoByPlatform.keys()) if (!order.includes(name)) order.push(name);
  const visibleOrder = order.filter(name => detectorFor(name).live || byPlatform.has(name));

  document.getElementById("sections").innerHTML = visibleOrder.length ? visibleOrder.map(name => {
    const items = byPlatform.get(name) || [];
    const autoItems = showAuto ? (autoByPlatform.get(name) || []) : [];
    const id = slug(name);
    const pc = colorFor(name);
    const det = detectorFor(name);

    let body = "";
    if (items.length) {
      body += `<div class="cards-grid">${items.map(pendingCardHtml).join("")}</div>`;
    }
    if (showAuto) {
      if (items.length) body += `<div class="auto-section-label">Auto-pilot activity</div>`;
      body += autoItems.length
        ? `<div class="cards-grid">${autoItems.map(autoCardHtml).join("")}</div>`
        : (items.length ? "" : `<div class="empty-state">No activity yet for ${escapeHtml(name)}.</div>`);
    } else if (!items.length) {
      body += `<div class="empty-state">No pending replies for ${escapeHtml(name)}.</div>`;
    }

    const countLabel = showAuto
      ? `${items.length} pending · ${autoItems.length} recent`
      : `${items.length} pending`;

    return `
      <section class="platform-section" id="${id}" style="--pc:${pc}">
        <div class="platform-head">
          <span class="pc-dot"></span>
          <h2>${escapeHtml(name)}</h2>
          <span class="count-pill ${items.length ? "active" : ""}">${countLabel}</span>
          <span class="detector-pill ${det.live ? "live" : "offline"}" style="--det:${det.color}" title="${escapeHtml(det.detail)}">
            <span class="det-dot"></span>${escapeHtml(det.label)}
          </span>
          <hr />
        </div>
        ${workflowStatusHtml(det)}
        ${botHealthOverviewHtml(name)}
        ${ctrlBarHtml(name)}
        ${body}
      </section>
    `;
  }).join("") : '<div class="empty-state">No bots are running. Start one from the Bots page.</div>';

  // Sidebar nav, same order.
  document.getElementById("navList").innerHTML = visibleOrder.map(name => {
    const count = (byPlatform.get(name) || []).length;
    const pc = colorFor(name);
    const det = detectorFor(name);
    return `
      <button class="nav-item ${count ? "has-pending" : ""}" style="--pc:${pc}" onclick="goToSection('${name}')">
        <span class="nav-dot"></span>
        <span class="nav-platform-copy">
          <span class="nav-platform-name">${escapeHtml(name)}</span>
          <span class="nav-platform-state ${det.live ? "live" : ""}">${escapeHtml(det.label)}</span>
        </span>
        <span class="nav-count">${count}</span>
      </button>
    `;
  }).join("");

  document.getElementById("statPending").textContent = pending.length;
  document.getElementById("statPlatforms").textContent = order.filter(name => detectorFor(name).live).length;
  const pendingReviewCard = document.getElementById("pendingReviewCard");
  pendingReviewCard.disabled = !pending.length;
  pendingReviewCard.setAttribute("aria-label", pending.length
    ? `Open the oldest of ${pending.length} pending approvals`
    : "No pending approvals");
  const mobilePendingBadge = document.getElementById("mobilePendingBadge");
  mobilePendingBadge.textContent = `${pending.length} pending`;
  mobilePendingBadge.disabled = !pending.length;

  // Drop edit-buffers for requests that are no longer pending (decided elsewhere).
  const stillPending = new Set(pending.map(r => r.id));
  for (const id of [...editedReplies.keys()]) if (!stillPending.has(id)) editedReplies.delete(id);
  for (const id of [...editedEnglishReplies.keys()]) if (!stillPending.has(id)) editedEnglishReplies.delete(id);
  for (const id of [...regenerationInstructions.keys()]) if (!stillPending.has(id)) regenerationInstructions.delete(id);
  for (const key of [...openDisclosurePanels]) {
    if (key.startsWith("extracted:") && !stillPending.has(key.slice("extracted:".length))) {
      openDisclosurePanels.delete(key);
    }
  }
}

function historyCardHtml(r) {
  const skipState = r.status === "skip_requested" || r.status === "skipped" || r.status === "transferred";
  return `
    <div class="history-card" tabindex="-1" data-id="${r.id}" style="--pc:${colorFor(r.platform)}">
      <div class="card-head">
        <span class="badge">${escapeHtml(r.platform)}</span>
        <span class="status-badge ${r.status}">${r.status}</span>
        ${r.auto ? '<span class="status-badge" style="background:rgba(99,102,241,.15);color:var(--primary)">auto</span>' : ""}
        ${r.meeting_guard ? `<span class="status-badge" style="background:rgba(234,179,8,.15);color:var(--warning)" title="Meeting detected — reply rewritten in ${escapeHtml(r.reply_language || "German")}">guard: ${escapeHtml(r.meeting_guard)}</span>` : ""}
        <span class="time">${timeAgo(r.decided_at || r.sent_at || r.created_at)}</span>
      </div>
      <div class="history-reply">${skipState
        ? escapeHtml(
            r.status === "transferred" ? "Conversation transferred to another moderator — no reply sent."
            : r.status === "skipped" ? "Nobody else was online; conversation skipped — no reply sent."
            : "Transfer requested — waiting for the bot to transfer or skip the conversation."
          )
        : escapeHtml(r.final_reply || r.reply)}</div>
      ${!skipState && r.reply_en ? `<div class="history-en">${escapeHtml(r.reply_en)}</div>` : ""}
      ${r.error ? `<div class="history-error">Error: ${escapeHtml(summarizeError(r.error))}</div>` : ""}
      ${r.status === "approved" && detectorFor(r.platform).cancellableSend ? `<div class="history-send-actions">
        <span class="history-send-note">Waiting for the send timer</span>
        <button type="button" class="btn-cancel-send" onclick="cancelQueuedSend('${r.id}', this)">Cancel send</button>
      </div>` : ""}
    </div>
  `;
}

async function cancelQueuedSend(id, btn) {
  if (!btn || btn.disabled) return;
  const original = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span> Cancelling…';
  try {
    const response = await fetch(`/api/requests/${id}/cancel-send`, { method: "POST" });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.ok) throw new Error(data.error || `HTTP ${response.status}`);
    toast("Send cancelled", {
      type: "warning",
      detail: "The timer stopped. The reply is back in the approval queue for editing.",
    });
    await refresh();
    requestAnimationFrame(() => {
      document.getElementById(`approval-${id}`)?.scrollIntoView({ behavior: "smooth", block: "center" });
    });
  } catch (error) {
    toast("Could not cancel send", { type: "error", detail: String(error.message || error) });
    btn.disabled = false;
    btn.innerHTML = original;
    refresh();
  }
}

const HISTORY_BATCH_SIZE = 5;
const historyList = document.getElementById("history");
const historyActions = document.getElementById("historyActions");
const historyMore = document.getElementById("historyMore");
const historyLess = document.getElementById("historyLess");
let historyItems = [];
let historyVisibleLimit = HISTORY_BATCH_SIZE;

function renderHistoryList() {
  const focusedCard = document.activeElement;
  const focusedId = focusedCard?.parentElement === historyList ? focusedCard.dataset.id : null;
  const visibleItems = historyItems.slice(0, historyVisibleLimit);
  historyList.innerHTML = visibleItems.length
    ? visibleItems.map(historyCardHtml).join("")
    : '<div class="empty-state">Nothing yet.</div>';

  const nextCount = Math.min(HISTORY_BATCH_SIZE, historyItems.length - visibleItems.length);
  historyMore.hidden = nextCount === 0;
  historyLess.hidden = visibleItems.length <= HISTORY_BATCH_SIZE;
  historyActions.hidden = historyMore.hidden && historyLess.hidden;
  if (nextCount) historyMore.textContent = `Show ${nextCount} more`;

  if (focusedId) {
    const card = [...historyList.children].find(item => item.dataset.id === focusedId);
    (card || (nextCount ? historyMore : historyList.lastElementChild))?.focus({ preventScroll: true });
  }
}

historyMore.addEventListener("click", () => {
  const firstNewIndex = historyVisibleLimit;
  historyVisibleLimit += HISTORY_BATCH_SIZE;
  renderHistoryList();
  historyList.children[firstNewIndex]?.focus();
});

historyLess.addEventListener("click", () => {
  historyVisibleLimit = HISTORY_BATCH_SIZE;
  renderHistoryList();
  historyMore.focus();
});

function renderHistory(items) {
  historyItems = items;
  renderHistoryList();

  const sentToday = items.filter(r => (r.status === "sent" || r.status === "approved") && isToday(r.decided_at || r.sent_at)).length;
  const rejectedToday = items.filter(r => r.status === "rejected" && isToday(r.decided_at)).length;
  document.getElementById("statSent").textContent = sentToday;
  document.getElementById("statRejected").textContent = rejectedToday;
}

// Shared by both the WebSocket push (see connectLive() below) and the HTTP
// fallback (refresh()) — one code path renders a snapshot no matter where it
// came from, so the two can never quietly drift out of sync with each other.
function applySnapshot(data) {
  if (data.platforms) {
    knownPlatforms = data.platforms.map(p => p.name);
    platformSlugMap.clear();
    platformColorMap.clear();
    for (const p of data.platforms) {
      platformSlugMap.set(p.name, p.slug);
      platformColorMap.set(p.name, p.color);
    }
  }
  if (data.status) liveStatus = data.status;
  if (typeof data.mode === "string") currentMode = data.mode;
  renderModeToggle();

  if (data.control) {
    controlsAvailable = !!data.control.available;
    controlPlatformState = data.control.platforms || {};
  }
  if (data.bots) botProcessState = data.bots;
  if (data.health) botHealthState = data.health;
  updateGlobalPauseControl();
  const checkinBtn = document.getElementById("checkinAllBtn");
  if (checkinBtn) checkinBtn.disabled = checkinAllRunning || stopAllRunning;
  const stopAllBtn = document.getElementById("stopEverythingBtn");
  if (stopAllBtn) stopAllBtn.disabled = stopAllRunning;
  const unavailNote = document.getElementById("ctrlUnavailableNote");
  if (unavailNote) unavailNote.style.display = controlsAvailable ? "none" : "block";

  const history = (data.history || []).filter(r => detectorFor(r.platform).live); // newest first
  const autoByPlatform = new Map();
  const AUTO_PER_PLATFORM = 12; // history is already newest-first, so this keeps the most recent N per platform
  for (const r of history) {
    if (!r.auto) continue;
    if (!autoByPlatform.has(r.platform)) autoByPlatform.set(r.platform, []);
    const arr = autoByPlatform.get(r.platform);
    if (arr.length < AUTO_PER_PLATFORM) arr.push(r);
  }
  renderHistory(history.slice(0, 30));

  // The request store, not detector telemetry, owns approval visibility.
  // Filtering here used to make valid cards disappear during restarts,
  // telemetry gaps, and for additional accounts whose label differs from id.
  const pendingList = data.pending || [];
  const currentPendingIds = new Set(pendingList.map(r => r.id));
  if (knownPendingIds !== null) {
    for (const id of currentPendingIds) {
      if (!knownPendingIds.has(id)) { playNotifySound(); break; }
    }
  }
  knownPendingIds = currentPendingIds;
  renderSections(pendingList, autoByPlatform);
  const sidebarPending = document.getElementById("sidebarPendingBadge");
  if (sidebarPending) sidebarPending.textContent = String(pendingList.length);
  const sections = document.getElementById("sections");
  if (sections) sections.setAttribute("aria-busy", "false");
  document.body.classList.remove("app-loading");
  if (navigator.setAppBadge) {
    if (pendingList.length) navigator.setAppBadge(pendingList.length).catch(() => {});
    else if (navigator.clearAppBadge) navigator.clearAppBadge().catch(() => {});
  }
  const requestedApproval = new URLSearchParams(location.search).get("approval");
  if (requestedApproval) {
    requestAnimationFrame(() => {
      const card = document.getElementById(`approval-${requestedApproval}`);
      if (card) card.scrollIntoView({ behavior: "smooth", block: "center" });
    });
  }

  renderSystemStatus();
}

async function refresh() {
  // Never yank the textarea out from under someone mid-keystroke.
  if (document.activeElement && document.activeElement.matches(".reply-input, .translation-input, .instruction-input")) return;
  refreshControlStatus();
  try {
    const readJson = async url => {
      const response = await fetch(url, { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return response.json();
    };
    const results = await Promise.allSettled([
      readJson("/api/requests?status=pending"),
      readJson("/api/requests?status=approved,sending,rejected,cancelled,skip_requested,skipped,transferred,sent,failed&limit=300"),
      readJson("/api/status"),
      readJson("/api/mode"),
      readJson("/api/bots/status"),
      readJson("/api/bots/health"),
      readJson("/api/platforms"),
    ]);
    if (results[0].status !== "fulfilled" || results[1].status !== "fulfilled") return;
    applySnapshot({
      status: results[2].status === "fulfilled" ? results[2].value : liveStatus,
      mode: results[3].status === "fulfilled" ? (results[3].value.mode || currentMode) : currentMode,
      control: { available: controlsAvailable, platforms: controlPlatformState },
      bots: results[4].status === "fulfilled" ? results[4].value : botProcessState,
      health: results[5].status === "fulfilled" ? results[5].value : botHealthState,
      platforms: results[6].status === "fulfilled" ? results[6].value : undefined,
      history: results[1].value,
      pending: results[0].value,
    });
  } catch (e) {
    // transient network hiccup — next poll will retry
  }
}

// ── Live push over /ws/live, HTTP polling as the fallback ─────────────────
// The dashboard always works via refresh()'s polling; this just makes it
// near-instant when it's available, so a card approved on someone else's
// screen (or a bot's status ping) shows up here within a beat instead of up
// to 1.5s later. Reconnects with backoff on any drop — liveConnected gates
// the polling interval below, so the two never both hammer the server.
let liveSocket = null;
let liveConnected = false;
let wsReconnectDelay = 1000;
let deferredSnapshot = null;
let liveReconnectTimer = null;

function setLiveIndicator(connected) {
  const badge = document.getElementById("liveBadge");
  const label = document.getElementById("liveBadgeLabel");
  if (!badge || !label) return;
  badge.classList.toggle("live", connected);
  badge.classList.toggle("polling", !connected);
  label.textContent = connected ? "Live" : "Polling…";
}

function disconnectLive() {
  if (liveReconnectTimer) {
    clearTimeout(liveReconnectTimer);
    liveReconnectTimer = null;
  }
  const socket = liveSocket;
  liveSocket = null;
  liveConnected = false;
  if (socket) {
    // A deliberate mobile-background disconnect must not schedule another
    // socket while iOS is suspending the page.
    socket.onclose = null;
    socket.onerror = null;
    try { socket.close(); } catch (e) {}
  }
}

function connectLive(force = false) {
  if (!("WebSocket" in window)) { setLiveIndicator(false); return; }
  if (document.visibilityState === "hidden") return;
  if (force) disconnectLive();
  else if (liveSocket && (liveSocket.readyState === WebSocket.CONNECTING || liveSocket.readyState === WebSocket.OPEN)) return;
  let socket;
  try {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    socket = new WebSocket(`${proto}//${location.host}/ws/live`);
  } catch (e) {
    scheduleReconnect();
    return;
  }
  liveSocket = socket;
  socket.onopen = () => {
    if (liveSocket !== socket) return;
    liveConnected = true;
    wsReconnectDelay = 1000;
    if (liveReconnectTimer) clearTimeout(liveReconnectTimer);
    liveReconnectTimer = null;
    setLiveIndicator(true);
  };
  socket.onmessage = (ev) => {
    try {
      const snapshot = JSON.parse(ev.data);
      if (snapshot.type === "heartbeat") {
        if (snapshot.status) liveStatus = snapshot.status;
        renderSystemStatus();
        return;
      }
      if (document.activeElement && document.activeElement.matches(".reply-input, .translation-input, .instruction-input")) {
        deferredSnapshot = snapshot;
        return;
      }
      applySnapshot(snapshot);
    } catch (e) {}
  };
  socket.onclose = () => {
    if (liveSocket !== socket) return;
    liveSocket = null;
    liveConnected = false;
    setLiveIndicator(false);
    scheduleReconnect();
  };
  socket.onerror = () => { try { socket.close(); } catch (e) {} };
}

document.addEventListener("focusout", event => {
  if (!event.target.matches || !event.target.matches(".reply-input, .translation-input, .instruction-input") || !deferredSnapshot) return;
  const snapshot = deferredSnapshot;
  deferredSnapshot = null;
  requestAnimationFrame(() => applySnapshot(snapshot));
});

function scheduleReconnect() {
  if (document.visibilityState === "hidden" || liveReconnectTimer) return;
  liveReconnectTimer = setTimeout(() => {
    liveReconnectTimer = null;
    connectLive();
  }, wsReconnectDelay);
  wsReconnectDelay = Math.min(wsReconnectDelay * 1.6, 15000);
}

function resumeLiveUpdates() {
  if (document.visibilityState === "hidden") return;
  // Always fetch a complete fresh snapshot first. A WebSocket that survived
  // in JavaScript may have missed messages while iOS froze the process.
  setLiveIndicator(false);
  refresh();
  connectLive(true);
  if (serviceWorkerRegistration) serviceWorkerRegistration.update().catch(() => {});
}

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") disconnectLive();
  else resumeLiveUpdates();
});
window.addEventListener("pageshow", () => {
  loadInstructionPrompts();
  resumeLiveUpdates();
});
window.addEventListener("online", resumeLiveUpdates);

// ── System status strip ("detectors") at the top of the page ──────────────
function renderSystemStatus() {
  const el = document.getElementById("systemStatus");
  if (!el || !knownPlatforms.length) return;
  const onlineCount = knownPlatforms.filter(p => detectorFor(p).live).length;
  const chips = [
    {
      label: `${onlineCount}/${knownPlatforms.length} bots online`,
      cls: onlineCount === 0 ? "bad" : (onlineCount < knownPlatforms.length ? "warn" : "ok"),
    },
    {
      label: controlsAvailable ? "Bot controls connected" : "Bot controls offline",
      cls: controlsAvailable ? "ok" : "warn",
    },
    {
      label: currentMode === "auto" ? "Auto-pilot is ON" : "Manual review",
      cls: currentMode === "auto" ? "warn" : "ok",
    },
  ];
  el.innerHTML = chips.map(c =>
    `<span class="chip ${c.cls}"><span class="dot"></span>${escapeHtml(c.label)}</span>`
  ).join("");
}

async function init() {
  try {
    const platforms = await (await fetch("/api/platforms")).json();
    knownPlatforms = platforms.map(p => p.name);
    for (const p of platforms) {
      platformColorMap.set(p.name, p.color);
      platformSlugMap.set(p.name, p.slug);
    }
  } catch (e) {
    knownPlatforms = [];
  }
  renderSoundToggle();
  initPushNotifications();
  connectLive();
  refresh();
  // Only polls while the live socket is down — see setLiveIndicator() above.
  setInterval(() => { if (!liveConnected) refresh(); }, 3000);
}

init();
</script>
</body>
</html>
"""




# ── Bots launcher page ───────────────────────────────────────────────────────
# The single place to start/stop every supported platform and configure
# Approval (human review vs fully automatic) independently — no terminal
# commands needed. Each card is self-contained: changing one never touches
# another platform's process or Approval setting.
_BOTS_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<title>Bots — Launcher</title>
<link rel="icon" type="image/png" href="/static/icons/zenox-192-v2.png" />
<style>
  :root {
    --background: #09090b; --foreground: #fafafa;
    --card: #18181b; --card-foreground: #fafafa;
    --border: #27272a; --input: #27272a;
    --muted: #18181b; --muted-foreground: #a1a1aa;
    --accent: #27272a; --accent-foreground: #fafafa;
    --primary: #6366f1; --primary-foreground: #fafafa;
    --success: #22c55e; --destructive: #ef4444;
    --warning: #eab308; --info: #38bdf8; --violet: #a78bfa;
    --ring: #6366f1; --radius: 10px;
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  body {
    margin: 0; background: var(--background); color: var(--foreground);
    font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, Arial, sans-serif;
    padding: 22px 26px 60px;
  }
  a { color: inherit; }
  .topbar { display: flex; align-items: center; gap: 12px; margin-bottom: 22px; flex-wrap: wrap; }
  .back-link {
    font-size: 12.5px; color: var(--muted-foreground); text-decoration: none;
    border: 1px solid var(--border); border-radius: 7px; padding: 6px 11px;
  }
  .back-link:hover { color: var(--foreground); background: var(--accent); }
  .add-bot-button { margin-left: auto; background: var(--primary); color: #fff; }
  .topbar h1 { font-size: 19px; margin: 0; letter-spacing: -.01em; }
  .topbar p { margin: 3px 0 0; color: var(--muted-foreground); font-size: 13px; }

  .bots-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 16px; }

  .bot-card {
    background: var(--card); border: 1px solid var(--border); border-radius: var(--radius);
    padding: 16px 18px;
  }
  .bot-card-head { display: flex; align-items: center; gap: 10px; margin-bottom: 4px; }
  .bot-card-head h2 { font-size: 16px; margin: 0; font-weight: 700; }
  .status-pill {
    margin-left: auto; font-size: 10.5px; font-weight: 700; text-transform: uppercase;
    letter-spacing: .03em; padding: 3px 9px; border-radius: 999px; border: 1px solid var(--border);
    color: var(--muted-foreground);
  }
  .status-pill.running { color: var(--success); border-color: rgba(34,197,94,.35); background: rgba(34,197,94,.1); }
  .status-pill.external { color: var(--warning); border-color: rgba(234,179,8,.35); background: rgba(234,179,8,.1); }
  .live-line { font-size: 11.5px; color: var(--muted-foreground); margin: 2px 0 12px; min-height: 15px; }
  .bot-health-panel { margin:0 0 12px; padding:10px; border:1px solid var(--border); border-radius:9px; background:#09090b; }
  .bot-health-head { display:flex; align-items:center; gap:8px; margin-bottom:8px; }
  .bot-health-overall { padding:3px 8px; border:1px solid var(--border); border-radius:999px; font-size:10px; font-weight:750; text-transform:uppercase; }
  .bot-health-overall.healthy { color:var(--success); border-color:rgba(34,197,94,.35); }
  .bot-health-overall.busy { color:#38bdf8; border-color:rgba(56,189,248,.35); }
  .bot-health-overall.warning { color:var(--warning); border-color:rgba(234,179,8,.35); }
  .bot-health-overall.critical { color:var(--destructive); border-color:rgba(239,68,68,.35); }
  .bot-health-heartbeat { margin-left:auto; color:var(--muted-foreground); font-size:10.5px; }
  .bot-health-metrics { display:grid; grid-template-columns:repeat(auto-fit,minmax(72px,1fr)); gap:6px; }
  .bot-health-metric { padding:6px; border:1px solid var(--border); border-radius:7px; background:#111116; min-width:0; }
  .bot-health-metric span { display:block; color:var(--muted-foreground); font-size:9px; text-transform:uppercase; }
  .bot-health-metric strong { display:block; margin-top:2px; font-size:11px; overflow-wrap:anywhere; }
  .bot-health-components { display:grid; grid-template-columns:repeat(auto-fit,minmax(65px,1fr)); gap:5px; margin-top:8px; }
  .bot-health-component { display:flex; align-items:center; gap:5px; color:var(--muted-foreground); font-size:10px; min-width:0; }
  .bot-health-component i { width:7px; height:7px; border-radius:50%; background:var(--border); flex:none; }
  .bot-health-component.ok i { background:var(--success); }
  .bot-health-component.warning i,.bot-health-component.checking i { background:var(--warning); }
  .bot-health-component.error i,.bot-health-component.blocked i { background:var(--destructive); }
  .bot-health-error,.bot-health-alert { margin-top:7px; padding:6px 7px; border-radius:6px; color:#fca5a5; background:rgba(239,68,68,.08); font-size:10.5px; overflow-wrap:anywhere; }

  .start-stop-row { display: flex; gap: 8px; margin-bottom: 14px; }
  button {
    font: inherit; font-weight: 600; font-size: 13px; border: 1px solid transparent;
    border-radius: 7px; padding: 8px 15px; cursor: pointer; transition: filter .12s;
  }
  button:hover { filter: brightness(1.08); }
  button:disabled { opacity: .5; cursor: default; }
  .btn-start { background: var(--success); color: #052e16; }
  .btn-stop { background: transparent; color: var(--destructive); border-color: rgba(239,68,68,.4); }

  .toggle-row {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 9px 0; border-top: 1px solid var(--border);
  }
  .toggle-row:first-of-type { border-top: 1px solid var(--border); margin-top: 4px; }
  .toggle-name { font-size: 12.5px; font-weight: 650; color: var(--muted-foreground); }
  .toggle-switch-btn {
    display: flex; align-items: center; gap: 8px; background: var(--muted); border: 1px solid var(--border);
    border-radius: 999px; padding: 4px 12px 4px 4px; cursor: pointer; font: inherit;
  }
  .toggle-switch-btn:disabled { opacity: .5; cursor: default; }
  .toggle-dot {
    width: 15px; height: 15px; border-radius: 999px; background: var(--muted-foreground); flex: none;
    transition: background .15s;
  }
  .toggle-switch-btn.on .toggle-dot { background: var(--success); }
  .toggle-switch-btn.warn.on .toggle-dot { background: var(--warning); }
  .toggle-switch-label { font-size: 12.5px; font-weight: 650; }

  details.steps-block {
    margin-top: 12px; border-top: 1px solid var(--border); padding-top: 10px;
  }
  summary { cursor: pointer; font-size: 12px; font-weight: 650; color: var(--muted-foreground); }
  summary:hover { color: var(--foreground); }
  ol.steps-list { margin: 10px 0 0; padding-left: 20px; font-size: 12.5px; color: var(--foreground); }
  ol.steps-list li { margin-bottom: 5px; }
  .error-note { color: var(--destructive); font-size: 12px; margin-top: 8px; }
  details.credentials-block {
    margin-top: 10px; border: 1px solid var(--border); border-radius: 8px;
    background: #09090b; overflow: hidden;
  }
  details.credentials-block summary {
    list-style: none; padding: 10px 12px; display: flex; align-items: center;
    gap: 8px; min-height: 40px; user-select: none;
  }
  details.credentials-block summary::-webkit-details-marker { display: none; }
  details.credentials-block summary::before { content: "+"; width: 14px; color: var(--info); font-weight: 800; }
  details.credentials-block[open] summary::before { content: "-"; }
  .credential-status { margin-left: auto; color: var(--muted-foreground); font-size: 11px; font-weight: 600; }
  .credential-form { border-top: 1px solid var(--border); padding: 12px; }
  .credential-field { margin-bottom: 10px; }
  .credential-field label { display: block; margin-bottom: 5px; color: var(--muted-foreground); font-size: 11.5px; font-weight: 650; }
  .credential-field input {
    width: 100%; min-width: 0; border: 1px solid var(--input); border-radius: 7px;
    background: #111114; color: var(--foreground); padding: 9px 10px; font: inherit;
  }
  .password-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 7px; }
  .credential-reveal { background: var(--accent); color: var(--foreground); border-color: var(--border); padding-inline: 11px; }
  .credential-save { width: 100%; background: var(--primary); color: var(--primary-foreground); }
  .credential-message { min-height: 18px; margin-top: 7px; color: var(--muted-foreground); font-size: 11.5px; }
  .credential-message.ok { color: var(--success); }
  .credential-message.bad { color: var(--destructive); }

  /* ── Toasts + confirm modal (same component as the approval dashboard) ── */
  #toastRoot {
    position: fixed; z-index: 200; right: 16px; bottom: 16px;
    display: flex; flex-direction: column; gap: 8px; width: min(360px, calc(100vw - 32px));
    pointer-events: none;
  }
  .toast {
    pointer-events: auto; display: flex; align-items: flex-start; gap: 10px;
    background: var(--card); border: 1px solid var(--border); border-left: 3px solid var(--info);
    border-radius: var(--radius); padding: 11px 12px; box-shadow: 0 8px 24px rgba(0,0,0,.35);
    animation: toast-in .18s ease-out;
  }
  .toast.leaving { animation: toast-out .16s ease-in forwards; }
  .toast.success { border-left-color: var(--success); }
  .toast.error   { border-left-color: var(--destructive); }
  .toast.warning { border-left-color: var(--warning); }
  .toast-body { flex: 1; min-width: 0; }
  .toast-title { font-size: 13px; font-weight: 600; color: var(--foreground); }
  .toast-detail { font-size: 12px; color: var(--muted-foreground); margin-top: 2px; }
  .toast-close { flex: none; background: none; border: none; color: var(--muted-foreground); cursor: pointer; font-size: 14px; padding: 2px; line-height: 1; }
  .toast-close:hover { color: var(--foreground); }
  @keyframes toast-in { from { opacity: 0; transform: translateY(6px) scale(.98); } to { opacity: 1; transform: none; } }
  @keyframes toast-out { from { opacity: 1; } to { opacity: 0; transform: translateY(-4px); } }
  #modalRoot { display: none; position: fixed; inset: 0; z-index: 210; align-items: center; justify-content: center; padding: 20px; background: rgba(0,0,0,.55); backdrop-filter: blur(1px); }
  #modalRoot.open { display: flex; }
  .modal-box { width: min(400px, 100%); background: var(--card); border: 1px solid var(--border); border-radius: var(--radius); padding: 18px; box-shadow: 0 20px 50px rgba(0,0,0,.5); animation: toast-in .16s ease-out; }
  .modal-title { font-size: 15px; font-weight: 650; margin: 0 0 6px; }
  .modal-body { font-size: 13.5px; color: var(--muted-foreground); line-height: 1.5; }
  .modal-form { display: grid; gap: 12px; margin-top: 14px; }
  .modal-field label { display: block; margin-bottom: 5px; color: var(--muted-foreground); font-size: 12px; font-weight: 650; }
  .modal-field input, .modal-field select { width: 100%; border: 1px solid var(--input); border-radius: 7px; background: #111114; color: var(--foreground); padding: 10px; font: inherit; }
  .modal-error { min-height: 18px; color: var(--destructive); font-size: 12px; }
  .bot-type { margin: -5px 0 12px; color: var(--muted-foreground); font-size: 12px; }
  .bot-management { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 10px; }
  .bot-management button { width: 100%; }
  .btn-rename { background: var(--accent); color: var(--foreground); border-color: var(--border); }
  .btn-delete { background: transparent; color: var(--destructive); border-color: rgba(239,68,68,.35); }
  .modal-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 18px; }
  .modal-actions button { font: inherit; font-size: 13px; font-weight: 600; padding: 8px 14px; border-radius: 8px; cursor: pointer; border: 1px solid var(--border); background: var(--accent); color: var(--foreground); }
  .modal-actions .modal-confirm { background: var(--primary); border-color: transparent; color: #fff; }
  .modal-actions .modal-confirm.danger { background: var(--destructive); }
  .spinner { display: inline-block; width: 12px; height: 12px; border-radius: 999px; border: 2px solid currentColor; border-right-color: transparent; opacity: .8; animation: spin .6s linear infinite; vertical-align: -2px; }
  @keyframes spin { to { transform: rotate(360deg); } }

  /* ── Futuristic glass / depth pass ────────────────────────────────── */
  html { color-scheme: dark; min-height: 100%; }
  body {
    min-height: 100vh;
    background:
      radial-gradient(circle at 14% -10%, rgba(56,189,248,.13), transparent 32%),
      radial-gradient(circle at 92% 4%, rgba(99,102,241,.15), transparent 29%),
      linear-gradient(145deg, #05070c, #090b12 54%, #070910);
    background-attachment: fixed; position: relative;
  }
  body::before {
    content: ""; position: fixed; inset: 0; pointer-events: none; opacity: .2;
    background-image:
      linear-gradient(rgba(148,163,184,.07) 1px, transparent 1px),
      linear-gradient(90deg, rgba(148,163,184,.07) 1px, transparent 1px);
    background-size: 42px 42px;
    mask-image: linear-gradient(to bottom, #000, transparent 78%);
  }
  .topbar, .bots-grid { position: relative; z-index: 1; }
  .topbar h1 {
    background: linear-gradient(90deg, #fff, #7dd3fc 48%, #a5b4fc);
    -webkit-background-clip: text; background-clip: text; color: transparent;
  }
  .back-link { background: rgba(15,18,28,.72); backdrop-filter: blur(10px); transition: all .16s ease; }
  .back-link:hover { border-color: rgba(56,189,248,.4); box-shadow: 0 0 24px rgba(56,189,248,.08); }
  .bot-card {
    position: relative; overflow: hidden;
    background: linear-gradient(145deg, rgba(24,24,30,.92), rgba(11,14,23,.9));
    box-shadow: 0 16px 42px rgba(0,0,0,.28), inset 0 1px 0 rgba(255,255,255,.03);
    backdrop-filter: blur(14px) saturate(120%);
    transition: transform .18s ease, border-color .18s ease, box-shadow .18s ease;
  }
  .bot-card::before {
    content: ""; position: absolute; inset: 0 0 auto; height: 1px;
    background: linear-gradient(90deg, transparent, rgba(56,189,248,.45), rgba(99,102,241,.4), transparent);
  }
  .bot-card:hover {
    transform: translateY(-3px); border-color: rgba(99,102,241,.35);
    box-shadow: 0 22px 56px rgba(0,0,0,.34), 0 0 34px rgba(99,102,241,.07);
  }
  details.steps-block {
    border: 1px solid var(--border); border-radius: 10px; padding: 0; overflow: hidden;
    background: rgba(9,11,18,.5);
  }
  details.steps-block summary {
    list-style: none; padding: 10px 12px; user-select: none;
    display: flex; align-items: center; gap: 7px; transition: background .15s ease, color .15s ease;
  }
  details.steps-block summary::-webkit-details-marker { display: none; }
  details.steps-block summary::before { content: "＋"; color: var(--info); width: 15px; transition: transform .18s ease; }
  details.steps-block[open] summary::before { content: "−"; transform: rotate(180deg); }
  details.steps-block summary:hover { background: rgba(56,189,248,.055); color: var(--foreground); }
  details.steps-block .steps-list { margin: 0; padding: 11px 18px 12px 34px; border-top: 1px solid var(--border); animation: disclosure-in .18s ease-out; }
  details.steps-block .steps-list li::marker { color: var(--info); font-weight: 700; }
  button { transition: transform .14s ease, filter .14s ease, box-shadow .14s ease, background .14s ease; }
  button:hover:not(:disabled) { transform: translateY(-1px); box-shadow: 0 8px 22px rgba(0,0,0,.24); }
  button:active:not(:disabled) { transform: translateY(0) scale(.985); }
  summary:focus-visible, button:focus-visible, a:focus-visible { outline: 2px solid var(--info); outline-offset: 3px; }
  @keyframes disclosure-in { from { opacity: 0; transform: translateY(-5px); } to { opacity: 1; transform: none; } }
  @media (max-width: 760px) {
    body {
      min-height: 100vh; min-height: 100dvh;
      padding: max(16px, env(safe-area-inset-top)) max(14px, env(safe-area-inset-right)) calc(42px + env(safe-area-inset-bottom)) max(14px, env(safe-area-inset-left));
    }
    .bots-grid { grid-template-columns: 1fr; }
    .bot-card { min-width: 0; padding: 15px 14px; }
    .topbar { align-items: flex-start; margin-bottom: 18px; }
    .topbar > div { min-width: 0; flex: 1 1 210px; }
    .back-link { min-height: 44px; display: inline-flex; align-items: center; }
    .start-stop-row { gap: 10px; }
    .start-stop-row button { flex: 1; min-width: 0; min-height: 46px; }
    .toggle-row { align-items: flex-start; flex-wrap: wrap; }
    .toggle-name { padding-top: 11px; }
    .toggle-switch-btn { min-height: 44px; max-width: 100%; }
    .toggle-switch-label { overflow-wrap: anywhere; }
    details.steps-block summary { min-height: 44px; display: flex; align-items: center; }
    ol.steps-list { padding-left: 22px; overflow-wrap: anywhere; }
    .bot-card-head { align-items: flex-start; }
    .status-pill { flex: none; max-width: 50%; text-align: center; overflow-wrap: anywhere; }
    .toast { overflow-wrap: anywhere; }
  }
  @media (max-width: 420px) {
    .modal-actions { flex-direction: column-reverse; }
    .modal-actions button { width: 100%; min-height: 44px; }
    #modalRoot { padding: 14px; padding-bottom: max(14px, env(safe-area-inset-bottom)); }
    #toastRoot { right: 10px; bottom: max(10px, env(safe-area-inset-bottom)); width: calc(100vw - 20px); }
  }
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after { animation-duration: .01ms !important; transition-duration: .01ms !important; }
  }
  /* shadcn-style page composition shared with the Approval Queue. */
  body {
    max-width: 1440px; margin: 0 auto; padding: 32px clamp(18px,4vw,54px) 64px;
    background:
      radial-gradient(circle at 18% -12%, rgba(56,189,248,.12), transparent 34%),
      radial-gradient(circle at 88% 8%, rgba(99,102,241,.14), transparent 30%),
      linear-gradient(145deg, #05070c 0%, #090b12 52%, #070910 100%);
    color: #fafafa;
  }
  .topbar, .bots-grid { z-index: auto; }
  .topbar { align-items: flex-start; margin-bottom: 26px; }
  .topbar h1 { font-size: 24px; font-weight: 700; letter-spacing: -.035em; }
  .back-link { border-radius: 7px; background: #18181b; color: #fafafa; }
  .bots-grid { grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 12px; }
  .bot-card {
    padding: 17px; border-radius: 10px;
    background: linear-gradient(145deg, rgba(24,24,30,.92), rgba(12,15,24,.9)); border-color: #27272a;
    box-shadow: 0 14px 36px rgba(0,0,0,.2); backdrop-filter: blur(12px);
  }
  .bot-card::after { display: none; }
  .bot-card:hover { transform: none; border-color: #3f3f46; box-shadow: none; }
  .status-pill { border-radius: 999px; background: #18181b; }
  .start-stop-row button { min-height: 36px; border-radius: 7px; }
  .btn-start { background: var(--success); color: #052e16; }
  .btn-stop { background: transparent; }
  .toggle-switch-btn { min-height: 34px; border-radius: 7px; background: #18181b; padding: 5px 10px; }
  details.steps-block { border-radius: 8px; background: #09090b; }
  button:hover:not(:disabled) { transform: none; box-shadow: none; }
  .spinner {
    display:inline-block; width:12px; height:12px; margin-right:6px; vertical-align:-2px;
    border:2px solid currentColor; border-right-color:transparent; border-radius:999px;
    animation:spin .65s linear infinite;
  }
  @keyframes spin { to { transform:rotate(360deg); } }
  @media (max-width: 760px) {
    html, body { max-width: 100%; overflow-x: hidden; }
    body {
      min-height: 100vh; min-height: 100dvh;
      padding: max(16px, env(safe-area-inset-top)) max(14px, env(safe-area-inset-right)) calc(42px + env(safe-area-inset-bottom)) max(14px, env(safe-area-inset-left));
    }
    .bots-grid { grid-template-columns: minmax(0, 1fr); }
    .bot-card { min-width: 0; padding: 15px 14px; }
    .topbar { align-items: flex-start; margin-bottom: 18px; }
    .topbar > div { min-width: 0; flex: 1 1 100%; }
    .back-link { min-height: 44px; display: inline-flex; align-items: center; }
    .start-stop-row { gap: 10px; }
    .start-stop-row button { flex: 1; min-width: 0; min-height: 46px; touch-action: manipulation; }
    .toggle-row { align-items: flex-start; flex-wrap: wrap; }
    .toggle-name { padding-top: 11px; }
    .toggle-switch-btn { min-height: 44px; max-width: 100%; touch-action: manipulation; }
    .toggle-switch-label, .toast, .credential-message { overflow-wrap: anywhere; }
    .credential-field input, .credential-save, .credential-reveal { min-height: 44px; }
    details.steps-block summary { min-height: 44px; display: flex; align-items: center; }
    ol.steps-list { padding-left: 22px; overflow-wrap: anywhere; }
    .bot-card-head { align-items: flex-start; }
    .status-pill { flex: none; max-width: 50%; text-align: center; overflow-wrap: anywhere; }
  }
  @media (max-width: 420px) {
    .modal-actions { flex-direction: column-reverse; }
    .modal-actions button { width: 100%; min-height: 44px; }
    #modalRoot { padding: 14px; padding-bottom: max(14px, env(safe-area-inset-bottom)); }
    #toastRoot { right: 10px; bottom: max(10px, env(safe-area-inset-bottom)); width: calc(100vw - 20px); }
  }
</style>
</head>
<body>
<div id="toastRoot" aria-live="polite"></div>
<div id="modalRoot"></div>
<div class="topbar">
  <a class="back-link" href="/">&larr; Approval Dashboard</a>
  <a class="back-link" href="/settings">Settings</a>
  <div>
    <h1>Bots</h1>
    <p>Start, stop, and configure every platform from one place. Each card controls only its own bot.</p>
  </div>
  <button class="add-bot-button" type="button" onclick="showAddBot()">+ Add bot</button>
</div>

<div class="bots-grid" id="botsGrid"></div>

<script src="/static/error-summary.js"></script>
<script>
const escapeHtml = (s) => (s || "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

function toast(title, opts) {
  opts = opts || {};
  const type = opts.type || "info";
  const detail = type === "error" ? summarizeError(opts.detail) : (opts.detail || "");
  const ms = opts.duration != null ? opts.duration : 4200;
  const root = document.getElementById("toastRoot");
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.innerHTML = `
    <div class="toast-body">
      <div class="toast-title"></div>
      ${detail ? `<div class="toast-detail"></div>` : ""}
    </div>
    <button class="toast-close" aria-label="Dismiss">✕</button>
  `;
  el.querySelector(".toast-title").textContent = title;
  if (detail) el.querySelector(".toast-detail").textContent = detail;
  const remove = () => { el.classList.add("leaving"); setTimeout(() => el.remove(), 170); };
  el.querySelector(".toast-close").onclick = remove;
  root.appendChild(el);
  if (ms) setTimeout(remove, ms);
  return remove;
}

function showConfirm(title, body, opts) {
  opts = opts || {};
  return new Promise((resolve) => {
    const root = document.getElementById("modalRoot");
    root.innerHTML = `
      <div class="modal-box">
        <p class="modal-title"></p>
        <p class="modal-body"></p>
        <div class="modal-actions">
          <button class="modal-cancel">${escapeHtml(opts.cancelLabel || "Cancel")}</button>
          <button class="modal-confirm ${opts.danger ? "danger" : ""}">${escapeHtml(opts.confirmLabel || "Confirm")}</button>
        </div>
      </div>
    `;
    root.querySelector(".modal-title").textContent = title;
    root.querySelector(".modal-body").textContent = body;
    const close = (result) => {
      root.classList.remove("open");
      root.innerHTML = "";
      document.removeEventListener("keydown", onKey);
      resolve(result);
    };
    const onKey = (e) => { if (e.key === "Escape") close(false); };
    document.addEventListener("keydown", onKey);
    root.querySelector(".modal-cancel").onclick = () => close(false);
    root.querySelector(".modal-confirm").onclick = () => close(true);
    root.onclick = (e) => { if (e.target === root) close(false); };
    root.classList.add("open");
  });
}

const PLATFORMS = __PLATFORM_DATA__;
const BOT_TYPES = PLATFORMS.filter(p => !p.additional);

// Per-platform client-side state, kept separate per card by construction --
// every fetch/render/action below is always scoped to one `slug`, never "all".
const state = {};
for (const p of PLATFORMS) {
  state[p.slug] = {
    approvalEffective: "manual", running: false, managedBy: null, liveDetail: "", error: "",
    starting: false, startingAt: 0, stopping: false, stepsOpen: false, loaded: false,
    credentialsOpen: false, credentialsLoaded: false, credentialUsername: "",
    credentialPassword: "", passwordConfigured: false, credentialsSaving: false,
    credentialMessage: "", credentialMessageType: "", health: null,
  };
}

function botHealthAgeLabel(seconds) {
  if (seconds == null) return "Last heartbeat: waiting";
  if (seconds < 5) return "Last heartbeat: now";
  if (seconds < 60) return `Last heartbeat: ${Math.floor(seconds)}s ago`;
  return `Last heartbeat: ${Math.floor(seconds / 60)}m ago`;
}

function botHealthPanelHtml(health) {
  if (!health) return "";
  const lastError = summarizeError(health.last_error);
  const labels = { chrome:"Chrome", moderation_console:"Console", chameleon:"Chameleon", api:"API" };
  const components = Object.entries(labels).map(([key, label]) => {
    const component = (health.components || {})[key] || { state:"offline", detail:"" };
    return `<span class="bot-health-component ${escapeHtml(component.state)}" title="${escapeHtml(summarizeError(component.detail))}"><i></i>${label}</span>`;
  }).join("");
  const alerts = (health.alerts || []).map(alert =>
    `<div class="bot-health-alert">${escapeHtml(alert.message)}</div>`
  ).join("");
  return `
    <div class="bot-health-panel">
      <div class="bot-health-head">
        <span class="bot-health-overall ${escapeHtml(health.overall)}">Overall · ${escapeHtml(health.overall)}</span>
        <span class="bot-health-heartbeat">${escapeHtml(botHealthAgeLabel(health.heartbeat_age_seconds))}</span>
      </div>
      <div class="bot-health-metrics">
        <div class="bot-health-metric"><span>Stage</span><strong>${escapeHtml(health.stage || "Unknown")}</strong></div>
        <div class="bot-health-metric"><span>Restarts</span><strong>${Number(health.restart_count || 0)}</strong></div>
        <div class="bot-health-metric"><span>Pending</span><strong>${Number(health.pending_approvals || 0)}</strong></div>
        <div class="bot-health-metric"><span>Owner</span><strong>${escapeHtml(health.managed_by || "none")}</strong></div>
      </div>
      <div class="bot-health-components">${components}</div>
      ${lastError ? `<div class="bot-health-error">Last error: ${escapeHtml(lastError)}</div>` : ""}
      ${alerts}
    </div>
  `;
}

function stepsFor(slug, approval) {
  const platformInfo = PLATFORMS.find(p => p.slug === slug) || {};
  const platformType = platformInfo.platformType || slug;
  const approvalStep = approval === "auto"
    ? "Run the meeting guard, then continue automatically without waiting for a reviewer"
    : "Pause on the Approval Dashboard: Approve sends it, Reject regenerates, Cancel abandons it, and Transfer/Skip leaves the chat";
  if (platformType === "xkuss") {
    return [
      "Log in, open Home, and keep the Dialog Scanner running",
      "Detect when Home opens a new conversation and verify the chat is really active",
      "Capture the conversation HTML and inject it into Chameleon-AI AgentWorkspace",
      "Extract the data; if Chameleon marks First Contact, leave through Home and return to waiting",
      "Click \"Antwort generieren\" and wait for Chameleon's complete reply",
      approvalStep,
      "If Transfer/Skip was requested, click Home and confirm the dashboard action completed",
      "Otherwise paste the approved reply, wait for the configured send timer, and send it",
      "Click Home again, reset Chameleon, and wait for a different conversation",
    ];
  }
  if (!platformInfo.selfManaged) {
    return [
      "Open the platform and Chameleon browser sessions",
      "Log in when needed and wait for an incoming conversation",
      "Capture the conversation and inject it into Chameleon-AI AgentWorkspace",
      "Extract the customer data and generate a policy-compliant reply",
      approvalStep,
      "Paste the approved reply, send it, reset Chameleon, and wait for the next chat",
    ];
  }
  return [
    "Log in, open Mod, start Play, and keep the moderation queue scanner active",
    "Detect a newly loaded conversation and verify the customer/message grid is ready",
    "Capture the conversation HTML and inject it into Chameleon-AI AgentWorkspace",
    "Extract the data and let Chameleon decide whether this is First Contact",
    "For First Contact: click \"Übergeben\"; if nobody is online, click \"Überspringen\" and confirm \"Ja\"",
    "For a normal chat: click \"Antwort generieren\" and wait for Chameleon's complete reply",
    approvalStep,
    "A dashboard Transfer/Skip request uses the same Übergeben → Überspringen → Ja fallback",
    "Otherwise paste the approved reply, wait for the configured send timer, and send it",
    "Reset Chameleon and return to Waiting until the scanner loads another conversation",
  ];
}

function renderCard(slug, label) {
  const s = state[slug];
  const platformInfo = PLATFORMS.find(p => p.slug === slug) || {};
  const running = s.running;
  const busy = s.starting || s.stopping;
  const statusClass = !s.loaded ? "external" : (busy ? "external" : (running ? (s.managedBy === "external" ? "external" : "running") : ""));
  const statusText = !s.loaded ? "Loading…" : (s.starting ? "Starting…" : (s.stopping ? "Stopping…" : (running ? (s.managedBy === "external" ? "Running (external)" : "Running") : "Stopped")));
  const steps = stepsFor(slug, s.approvalEffective);

  return `
    <div class="bot-card" data-slug="${slug}" style="border-top:3px solid ${platformInfo.color || '#94a3b8'}">
      <div class="bot-card-head">
        <h2>${escapeHtml(label)}</h2>
        <span class="status-pill ${statusClass}">${statusText}</span>
      </div>
      ${platformInfo.additional ? `<div class="bot-type">Type: ${escapeHtml((BOT_TYPES.find(p => p.slug === platformInfo.platformType) || {}).label || platformInfo.platformType)}</div>` : ""}
      <div class="live-line">${escapeHtml(s.liveDetail || "")}</div>
      ${botHealthPanelHtml(s.health)}

      <div class="start-stop-row">
        <button class="btn-start" ${(running || busy || !s.loaded) ? "disabled" : ""} onclick="startBot('${slug}')">${s.starting ? '<span class="spinner"></span>Starting' : "Start"}</button>
        <button class="btn-stop" ${(!running || busy || !s.loaded) ? "disabled" : ""} onclick="stopBot('${slug}')">${s.stopping ? '<span class="spinner"></span>Stopping' : "Stop"}</button>
      </div>

      <div class="toggle-row">
        <span class="toggle-name">Approval</span>
        <button class="toggle-switch-btn warn ${s.approvalEffective === "auto" ? "on" : ""}" onclick="toggleApproval('${slug}')">
          <span class="toggle-dot"></span>
          <span class="toggle-switch-label">${s.approvalEffective === "auto" ? "Fully automatic" : "Manual review"}</span>
        </button>
      </div>

      <details class="credentials-block" ${s.credentialsOpen ? "open" : ""} ontoggle="state['${slug}'].credentialsOpen = this.open">
        <summary>
          Login credentials
          <span class="credential-status">${s.credentialsLoaded ? (s.passwordConfigured ? "Configured" : "Password needed") : "Loading..."}</span>
        </summary>
        <div class="credential-form">
          <div class="credential-field">
            <label for="username-${slug}">Username</label>
            <input id="username-${slug}" type="text" autocomplete="off"
              value="${escapeHtml(s.credentialUsername)}"
              oninput="state['${slug}'].credentialUsername = this.value" />
          </div>
          <div class="credential-field">
            <label for="password-${slug}">Password</label>
            <div class="password-row">
              <input id="password-${slug}" type="password" autocomplete="off"
                value="${escapeHtml(s.credentialPassword)}"
                placeholder="${s.passwordConfigured ? "Blank keeps current" : "Enter password"}"
                oninput="state['${slug}'].credentialPassword = this.value" />
              <button class="credential-reveal" type="button" onclick="toggleCredentialPassword('${slug}', this)">Show</button>
            </div>
          </div>
          <button class="credential-save" type="button" ${(!s.credentialsLoaded || s.credentialsSaving) ? "disabled" : ""} onclick="saveCredentials('${slug}')">
            ${s.credentialsSaving ? '<span class="spinner"></span>Saving' : "Save credentials"}
          </button>
          <div class="credential-message ${escapeHtml(s.credentialMessageType)}">${escapeHtml(s.credentialMessage)}</div>
        </div>
      </details>

      ${platformInfo.hasSettings ? `<p><a href="/bots/${slug}/settings">Bot settings</a></p>` : ""}
      <details class="steps-block" ${s.stepsOpen ? "open" : ""} ontoggle="state['${slug}'].stepsOpen = this.open">
        <summary>What happens, step by step</summary>
        <ol class="steps-list">${steps.map(st => `<li>${escapeHtml(st)}</li>`).join("")}</ol>
      </details>

      ${platformInfo.additional ? `<div class="bot-management">
        <button class="btn-rename" type="button" ${running || busy ? "disabled" : ""} onclick="showRenameBot('${slug}')">Rename</button>
        <button class="btn-delete" type="button" ${running || busy ? "disabled" : ""} onclick="deleteBot('${slug}')">Delete bot</button>
      </div>` : ""}

      <div class="error-note" id="err-${slug}">${escapeHtml(summarizeError(s.error))}</div>
    </div>
  `;
}

function showAddBot() {
  const root = document.getElementById("modalRoot");
  root.innerHTML = `
    <div class="modal-box">
      <p class="modal-title">Add bot account</p>
      <p class="modal-body">Give this bot a name, choose its platform type, and enter a different login. It gets its own browser profile and can run beside the existing accounts.</p>
      <form class="modal-form" id="addBotForm">
        <div class="modal-field"><label for="newBotName">Bot name</label><input id="newBotName" maxlength="80" placeholder="For example: Justlo Evening" required /></div>
        <div class="modal-field">
          <label for="newBotPlatform">Platform type</label>
          <select id="newBotPlatform" required>${BOT_TYPES.map(p => `<option value="${escapeHtml(p.slug)}">${escapeHtml(p.label)}</option>`).join("")}</select>
        </div>
        <div class="modal-field"><label for="newBotUsername">Username</label><input id="newBotUsername" autocomplete="username" required /></div>
        <div class="modal-field"><label for="newBotPassword">Password</label><input id="newBotPassword" type="password" autocomplete="new-password" required /></div>
        <div class="modal-error" id="addBotError"></div>
        <div class="modal-actions">
          <button type="button" class="modal-cancel">Cancel</button>
          <button type="submit" class="modal-confirm">Add bot</button>
        </div>
      </form>
    </div>`;
  const close = () => { root.classList.remove("open"); root.innerHTML = ""; };
  root.querySelector(".modal-cancel").onclick = close;
  root.onclick = event => { if (event.target === root) close(); };
  root.querySelector("#addBotForm").onsubmit = async event => {
    event.preventDefault();
    const submit = root.querySelector(".modal-confirm");
    const error = root.querySelector("#addBotError");
    submit.disabled = true;
    submit.innerHTML = '<span class="spinner"></span>Adding';
    error.textContent = "";
    try {
      const res = await fetch("/api/bot-accounts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          label: root.querySelector("#newBotName").value,
          platform_type: root.querySelector("#newBotPlatform").value,
          username: root.querySelector("#newBotUsername").value,
          password: root.querySelector("#newBotPassword").value,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
      toast(`${data.bot.label} added`, { type: "success", detail: "You can now start it from its own card." });
      close();
      location.reload();
    } catch (failure) {
      error.textContent = String(failure.message || failure);
      submit.disabled = false;
      submit.textContent = "Add bot";
    }
  };
  root.classList.add("open");
  root.querySelector("#newBotName").focus();
}

function showRenameBot(slug) {
  const info = PLATFORMS.find(p => p.slug === slug);
  if (!info || !info.additional) return;
  const root = document.getElementById("modalRoot");
  root.innerHTML = `
    <div class="modal-box">
      <p class="modal-title">Rename bot</p>
      <p class="modal-body">This changes the name shown across the dashboard. Its platform type stays ${escapeHtml((BOT_TYPES.find(p => p.slug === info.platformType) || {}).label || info.platformType)}.</p>
      <form class="modal-form" id="renameBotForm">
        <div class="modal-field"><label for="renameBotName">Bot name</label><input id="renameBotName" maxlength="80" value="${escapeHtml(info.label)}" required /></div>
        <div class="modal-error" id="renameBotError"></div>
        <div class="modal-actions">
          <button type="button" class="modal-cancel">Cancel</button>
          <button type="submit" class="modal-confirm">Save name</button>
        </div>
      </form>
    </div>`;
  const close = () => { root.classList.remove("open"); root.innerHTML = ""; };
  root.querySelector(".modal-cancel").onclick = close;
  root.onclick = event => { if (event.target === root) close(); };
  root.querySelector("#renameBotForm").onsubmit = async event => {
    event.preventDefault();
    const submit = root.querySelector(".modal-confirm");
    const error = root.querySelector("#renameBotError");
    submit.disabled = true;
    submit.innerHTML = '<span class="spinner"></span>Saving';
    error.textContent = "";
    try {
      const res = await fetch(`/api/bot-accounts/${slug}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ label: root.querySelector("#renameBotName").value }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
      toast("Bot renamed", { type: "success", detail: data.bot.label });
      close();
      location.reload();
    } catch (failure) {
      error.textContent = String(failure.message || failure);
      submit.disabled = false;
      submit.textContent = "Save name";
    }
  };
  root.classList.add("open");
  const input = root.querySelector("#renameBotName");
  input.focus();
  input.select();
}

async function deleteBot(slug) {
  const info = PLATFORMS.find(p => p.slug === slug);
  if (!await showConfirm("Delete bot?", `Delete ${info?.label || slug}? Its saved login will be removed.`, { danger: true, confirmLabel: "Delete" })) return;
  try {
    const res = await fetch(`/api/bot-accounts/${slug}`, { method: "DELETE" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
    toast("Bot deleted", { type: "success" });
    location.reload();
  } catch (failure) {
    showError(slug, String(failure.message || failure));
  }
}

function render() {
  document.getElementById("botsGrid").innerHTML = PLATFORMS.map(p => renderCard(p.slug, p.label)).join("");
}

function renderBackgroundUpdate() {
  const active = document.activeElement;
  if (active && active.matches(".credential-field input")) return;
  render();
}

function showError(slug, msg) {
  state[slug].error = msg;
  const el = document.getElementById(`err-${slug}`);
  if (el) el.textContent = summarizeError(msg);
}

function toggleCredentialPassword(slug, button) {
  const input = document.getElementById(`password-${slug}`);
  input.type = input.type === "password" ? "text" : "password";
  button.textContent = input.type === "password" ? "Show" : "Hide";
}

async function loadCredentials(slug) {
  try {
    const res = await fetch(`/api/bots/${slug}/credentials`, { cache: "no-store" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
    state[slug].credentialUsername = data.username || "";
    state[slug].passwordConfigured = !!data.password_configured;
    state[slug].credentialsLoaded = true;
  } catch (error) {
    state[slug].credentialsLoaded = false;
    state[slug].credentialMessageType = "bad";
    state[slug].credentialMessage = `Could not load credentials: ${error}`;
  }
}

async function saveCredentials(slug) {
  const s = state[slug];
  s.credentialsSaving = true;
  s.credentialMessage = "Saving...";
  s.credentialMessageType = "";
  render();
  try {
    const res = await fetch(`/api/bots/${slug}/credentials`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: s.credentialUsername, password: s.credentialPassword }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
    s.credentialUsername = data.username || "";
    s.credentialPassword = "";
    s.passwordConfigured = !!data.password_configured;
    s.credentialMessageType = "ok";
    const storageName = PLATFORMS.find(p => p.slug === slug)?.additional
      ? "this bot account"
      : ".env";
    s.credentialMessage = data.running
      ? `Saved to ${storageName}. Stop and start this bot to use the new login.`
      : `Saved to ${storageName}. The new login will be used on the next start.`;
    toast(`${PLATFORMS.find(p => p.slug === slug)?.label || slug} credentials saved`, {
      type: "success",
      detail: data.running ? "Restart the bot when you are ready to apply them." : "They will apply on the next start.",
    });
  } catch (error) {
    s.credentialMessageType = "bad";
    s.credentialMessage = String(error);
  } finally {
    s.credentialsSaving = false;
    render();
  }
}

async function startBot(slug) {
  showError(slug, "");
  state[slug].starting = true;
  state[slug].startingAt = Date.now();
  state[slug].liveDetail = "Starting bot and preparing its browser session…";
  render();
  try {
    const res = await fetch(`/api/bots/${slug}/start`, { method: "POST" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      state[slug].starting = false;
      showError(slug, data.error || `HTTP ${res.status}`);
    }
  } catch (e) {
    state[slug].starting = false;
    showError(slug, "Request failed: " + e);
  }
  await refreshStatus();
}

async function stopBot(slug) {
  showError(slug, "");
  state[slug].stopping = true;
  render();
  try {
    const res = await fetch(`/api/bots/${slug}/stop`, { method: "POST" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      showError(slug, data.error || `HTTP ${res.status}`);
    } else {
      state[slug].running = false;
      state[slug].managedBy = null;
      state[slug].liveDetail = "stopped — Bot and browser stopped";
    }
  } catch (e) {
    showError(slug, "Request failed: " + e);
  } finally {
    state[slug].stopping = false;
  }
  await refreshStatus();
}

async function toggleApproval(slug) {
  showError(slug, "");
  const next = state[slug].approvalEffective === "auto" ? "manual" : "auto";
  try {
    const res = await fetch("/api/mode/override", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ platform: slug, mode: next }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) { showError(slug, data.error || `HTTP ${res.status}`); return; }
    state[slug].approvalEffective = data.effective;
    render();
  } catch (e) {
    showError(slug, "Request failed: " + e);
  }
}

async function refreshStatus() {
  try {
    const res = await fetch("/api/bots/status");
    const data = await res.json();
    for (const p of PLATFORMS) {
      const s = data[p.slug] || {};
      state[p.slug].running = !!s.running;
      state[p.slug].managedBy = s.managed_by || null;
      state[p.slug].loaded = true;
      if (s.running || Date.now() - state[p.slug].startingAt > 180_000) {
        state[p.slug].starting = false;
      }
    }
  } catch (e) { /* transient — next poll retries */ }

  try {
    const res = await fetch("/api/status");
    const data = await res.json();
    for (const p of PLATFORMS) {
      const entry = data[p.label] || data[p.label.toLowerCase()];
      state[p.slug].liveDetail = botLiveDetail(entry);
    }
  } catch (e) { /* transient */ }

  try {
    const res = await fetch("/api/bots/health");
    const data = await res.json();
    for (const p of PLATFORMS) state[p.slug].health = data[p.slug] || null;
  } catch (e) { /* transient */ }

  renderBackgroundUpdate();
}

let botsLiveSocket = null;
let botsLiveConnected = false;
let botsReconnectDelay = 1000;

function botLiveDetail(entry) {
  if (!entry) return "";
  const detail = ["error", "retrying", "recovering"].includes(entry.state) ? summarizeError(entry.detail) : entry.detail;
  return detail ? `${entry.state} — ${detail}` : entry.state;
}

function applyBotSnapshot(snapshot) {
  const bots = snapshot.bots || {};
  const statuses = snapshot.status || {};
  const health = snapshot.health || {};
  for (const p of PLATFORMS) {
    const bot = bots[p.slug] || {};
    state[p.slug].running = !!bot.running;
    state[p.slug].managedBy = bot.managed_by || null;
    state[p.slug].loaded = true;
    if (bot.running || Date.now() - state[p.slug].startingAt > 180_000) state[p.slug].starting = false;
    const entry = statuses[p.label] || statuses[p.label.toLowerCase()];
    if (entry) state[p.slug].liveDetail = botLiveDetail(entry);
    if (health[p.slug]) state[p.slug].health = health[p.slug];
  }
  renderBackgroundUpdate();
}

function connectBotsLive() {
  if (!("WebSocket" in window)) return;
  try {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    botsLiveSocket = new WebSocket(`${proto}//${location.host}/ws/live`);
  } catch (error) {
    setTimeout(connectBotsLive, botsReconnectDelay);
    botsReconnectDelay = Math.min(botsReconnectDelay * 1.6, 15000);
    return;
  }
  botsLiveSocket.onopen = () => { botsLiveConnected = true; botsReconnectDelay = 1000; };
  botsLiveSocket.onmessage = event => {
    try {
      const snapshot = JSON.parse(event.data);
      if (snapshot.type !== "heartbeat") applyBotSnapshot(snapshot);
    } catch (error) {}
  };
  botsLiveSocket.onclose = () => {
    botsLiveConnected = false;
    setTimeout(connectBotsLive, botsReconnectDelay);
    botsReconnectDelay = Math.min(botsReconnectDelay * 1.6, 15000);
  };
  botsLiveSocket.onerror = () => { try { botsLiveSocket.close(); } catch (error) {} };
}

async function loadInitial() {
  await Promise.allSettled(PLATFORMS.map(async p => {
    await Promise.allSettled([
      (async () => {
        const res = await fetch(`/api/mode/override?platform=${p.slug}`);
        const data = await res.json();
        if (data.effective) state[p.slug].approvalEffective = data.effective;
      })(),
      loadCredentials(p.slug),
    ]);
  }));
  await refreshStatus();
  connectBotsLive();
  setInterval(() => { if (!botsLiveConnected) refreshStatus(); }, 3000);
}

render();
loadInitial();
</script>
</body>
</html>
"""


@app.get("/")
def dashboard():
    return Response(_PAGE, mimetype="text/html")


@app.get("/service-worker.js")
def service_worker():
    response = app.send_static_file("service-worker.js")
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/bots")
def bots_page():
    colors = {item["slug"]: item["color"] for item in _platform_catalog()}
    platform_data = [
        {
            "slug": platform.slug,
            "label": platform.label,
            "color": colors[platform.slug],
            "selfManaged": platform.self_managed,
            "hasSettings": platform.slug in BOT_SETTINGS_PLATFORMS,
        }
        for platform in PLATFORMS
    ]
    for account in list_accounts():
        base = PLATFORM_BY_SLUG[account["platform_type"]]
        platform_data.append({
            "slug": account["id"],
            "label": account["label"],
            "color": colors[account["id"]],
            "selfManaged": base.self_managed,
            "platformType": account["platform_type"],
            "additional": True,
        })
    return Response(
        _BOTS_PAGE.replace("__PLATFORM_DATA__", json.dumps(platform_data)),
        mimetype="text/html",
    )


@app.get("/api-keys")
def api_keys_page():
    return render_template("api_keys.html")


@app.get("/settings")
def settings_page():
    return render_template("settings.html")


@app.get("/bots/<slug>/settings")
def bot_settings_page(slug):
    if slug not in BOT_SETTINGS_PLATFORMS:
        return "Unknown bot settings", 404
    return render_template("bot_settings.html", slug=slug, label=platform_label(slug))


@app.get("/judge-prompt")
def judge_prompt_page():
    return render_template("judge_prompt.html")


@app.get("/instruction-prompts")
def instruction_prompts_page():
    return render_template("instruction_prompts.html")


@app.post("/api/chat-html-to-json/translate")
def translate_chat_html_last_message():
    body = request.get_json(force=True, silent=True) or {}
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        return jsonify({"ok": False, "error": "A last message is required."}), 400
    text = text.strip()
    if len(text) > 8000:
        return jsonify({"ok": False, "error": "The last message is too long to translate."}), 400

    translation = _translate_de_en(text, "original-language")
    if not translation:
        return jsonify({
            "ok": False,
            "error": "English translation is unavailable. Check the Groq API key and provider status.",
        }), 503
    return jsonify({"ok": True, "translation": translation})


@app.get("/chat-html-to-json")
def chat_html_to_json_page():
    return render_template("chat_html_to_json.html")


def create_app():
    """Initialize durable state and return the configured Flask app."""
    _initialize_request_store()
    _start_health_alert_thread()
    return app


def main():
    create_app()
    apply_current_console_visibility()
    print(f"[ApprovalServer] Dashboard running at http://{HOST}:{PORT}")
    if not (AUTH_USER and AUTH_PASS):
        print("[ApprovalServer] WARNING: APPROVAL_USER/APPROVAL_PASS not set -- "
              "no login required. Fine on 127.0.0.1, unsafe on the public internet.")
    app.run(host=HOST, port=PORT, threaded=True)


if __name__ == "__main__":
    main()
