"""conftest.py — Global test configurations and isolation fixtures.

Guarantees 100% network isolation for tests:
1. No automated test can ever accidentally fire real Telegram API messages to any bot.
2. No automated test can ever mutate the live production Supabase commute_daily_state table.
3. Tests run against a temporary state file, preventing pollution of the workspace commute_daily_state.json.
"""

import os
import tempfile
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
import rail_daemon
import rail_tracker
import api.index as api_index


DEFAULT_TEST_WEEKDAY_IST = datetime(2026, 11, 16, 8, 0, 0, tzinfo=rail_daemon.IST_TZ)


@pytest.fixture(autouse=True)
def default_weekday_ist():
    """Autouse fixture ensuring tests run on a weekday (Monday) by default unless specifically overridden."""
    with patch("rail_daemon.get_ist_now", return_value=DEFAULT_TEST_WEEKDAY_IST), \
         patch.object(api_index, "get_ist_now", return_value=DEFAULT_TEST_WEEKDAY_IST):
        yield


@pytest.fixture(autouse=True)
def guard_telegram_network_calls():
    """Autouse fixture that patches TelegramClient.send_message across all test suites."""
    with patch.object(rail_daemon.TelegramClient, "send_message", return_value={"ok": True}) as mock_send:
        yield mock_send


@pytest.fixture(autouse=True)
def reset_watchdog():
    """Autouse fixture resetting rail watchdog before and after each test."""
    rail_tracker.watchdog.reset()
    yield
    rail_tracker.watchdog.reset()


_ORIGINAL_SYNC_TO_SUPABASE = rail_daemon.CommuteStateStore._sync_to_supabase
_ORIGINAL_SYNC_FROM_SUPABASE = rail_daemon.CommuteStateStore.sync_from_supabase
_ORIGINAL_RECORD_COMMUTE_HISTORY = rail_daemon.CommuteStateStore.record_commute_history
_ORIGINAL_RECONCILE_HISTORY = rail_daemon.CommuteStateStore.reconcile_commute_history_mode
_ORIGINAL_LOG_TELEGRAM_EVENT = rail_daemon.CommuteStateStore.log_telegram_event
_ORIGINAL_API_SYNC_TO_SUPABASE = api_index._sync_to_supabase
_ORIGINAL_API_FETCH_STATE = api_index._fetch_supabase_commute_state
_ORIGINAL_API_FETCH_HISTORY = api_index._fetch_supabase_commute_history
_ORIGINAL_API_FETCH_LOGS = api_index._fetch_supabase_rail_logs
_REAL_HTTPX_ASYNC_CLIENT = api_index.httpx.AsyncClient
_REAL_HTTPX_ASYNC_GET = api_index.httpx.AsyncClient.get
_REAL_URLLIB_OPEN = rail_daemon.urllib.request.urlopen


@pytest.fixture(autouse=True)
def guard_supabase_sync():
    """Autouse fixture that prevents tests from hitting or mutating live Supabase database."""
    async def _isolated_api_fetch(*args, **kwargs):
        if (
            api_index.httpx.AsyncClient is not _REAL_HTTPX_ASYNC_CLIENT
            or api_index.httpx.AsyncClient.get is not _REAL_HTTPX_ASYNC_GET
        ):
            return await _ORIGINAL_API_FETCH_STATE(*args, **kwargs)
        return None

    async def _isolated_api_fetch_history(*args, **kwargs):
        if (
            api_index.httpx.AsyncClient is not _REAL_HTTPX_ASYNC_CLIENT
            or api_index.httpx.AsyncClient.get is not _REAL_HTTPX_ASYNC_GET
        ):
            return await _ORIGINAL_API_FETCH_HISTORY(*args, **kwargs)
        return []

    async def _isolated_api_fetch_logs(*args, **kwargs):
        if (
            api_index.httpx.AsyncClient is not _REAL_HTTPX_ASYNC_CLIENT
            or api_index.httpx.AsyncClient.get is not _REAL_HTTPX_ASYNC_GET
        ):
            return await _ORIGINAL_API_FETCH_LOGS(*args, **kwargs)
        return []

    def _isolated_sync_from_supabase(self):
        if rail_daemon.urllib.request.urlopen is not _REAL_URLLIB_OPEN:
            return _ORIGINAL_SYNC_FROM_SUPABASE(self)
        return False

    def _isolated_record_commute_history(self, *args, **kwargs):
        if rail_daemon.urllib.request.urlopen is not _REAL_URLLIB_OPEN:
            return _ORIGINAL_RECORD_COMMUTE_HISTORY(self, *args, **kwargs)
        return None

    def _isolated_reconcile_history(self, *args, **kwargs):
        if rail_daemon.urllib.request.urlopen is not _REAL_URLLIB_OPEN:
            return _ORIGINAL_RECONCILE_HISTORY(self, *args, **kwargs)
        return None

    def _isolated_log_telegram_event(self, *args, **kwargs):
        if rail_daemon.urllib.request.urlopen is not _REAL_URLLIB_OPEN:
            return _ORIGINAL_LOG_TELEGRAM_EVENT(self, *args, **kwargs)
        return None

    with patch.object(rail_daemon.CommuteStateStore, "_sync_to_supabase", return_value=None) as mock_sync, \
         patch.object(rail_daemon.CommuteStateStore, "record_commute_history", _isolated_record_commute_history), \
         patch.object(rail_daemon.CommuteStateStore, "reconcile_commute_history_mode", _isolated_reconcile_history), \
         patch.object(rail_daemon.CommuteStateStore, "log_telegram_event", _isolated_log_telegram_event), \
         patch.object(rail_daemon.CommuteStateStore, "sync_from_supabase", _isolated_sync_from_supabase), \
         patch.object(api_index, "_sync_to_supabase", new=AsyncMock(return_value=True)), \
         patch.object(api_index, "_fetch_supabase_commute_state", new=_isolated_api_fetch), \
         patch.object(api_index, "_fetch_supabase_commute_history", new=_isolated_api_fetch_history), \
         patch.object(api_index, "_fetch_supabase_rail_logs", new=_isolated_api_fetch_logs):
        mock_sync._original = _ORIGINAL_SYNC_TO_SUPABASE
        mock_sync._original_sync_from = _ORIGINAL_SYNC_FROM_SUPABASE
        mock_sync._original_api = _ORIGINAL_API_SYNC_TO_SUPABASE
        mock_sync._original_fetch = _ORIGINAL_API_FETCH_STATE
        yield mock_sync


@pytest.fixture(autouse=True)
def isolate_local_state_file(tmp_path, monkeypatch):
    """Autouse fixture isolating local state file to temp directory for every test."""
    temp_state = str(tmp_path / "commute_daily_state.json")
    monkeypatch.setattr(rail_daemon, "LOCAL_STATE_FILE", temp_state)
    yield temp_state
