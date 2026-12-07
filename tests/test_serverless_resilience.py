"""tests/test_serverless_resilience.py — Verification of Vercel Serverless Fault Isolation & Timeout Guards.

Tests:
1. Blast-radius isolation: api/index.py resilience when rail_tracker / rail_daemon are unavailable.
2. Serverless timeout guard: api_rail_status fallback when CRIS is slow / times out.
3. Fast fallback: Static schedule accuracy and Supabase cache integration.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import api.index as api_index
from api.index import app, api_rail_status, api_rail_history, api_rail_action, _build_offline_rail_status


@pytest.fixture
def client():
    return TestClient(app)


def test_blast_radius_rail_status_when_modules_unavailable(client):
    """When rail modules fail to load, /api/rail/status returns a safe degraded response instead of crashing."""
    with patch.object(api_index, "RAIL_MODULES_AVAILABLE", False), \
         patch.object(api_index, "rail_tracker", None):
        resp = client.get("/api/rail/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert "morning_scan" in data
        assert "rake_turnaround" in data
        assert "step_out_time" in data
        assert "lead_times" in data
        assert data["lead_times"]["home_to_pf1"] == 10
        assert data["morning_scan"]["recommended_train"]["train_no"] in ("66596", "66584", "06278", "16212")


def test_blast_radius_rail_history_when_modules_unavailable(client):
    """When rail modules fail to load, /api/rail/history returns a safe empty structure."""
    with patch.object(api_index, "RAIL_MODULES_AVAILABLE", False), \
         patch.object(api_index, "rail_tracker", None):
        resp = client.get("/api/rail/history?days=14")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["days"] == 14
        assert "66596" in data["corridor_trains"]


def test_blast_radius_rail_action_when_daemon_unavailable(client):
    """When rail daemon fails to load, /api/rail/action returns 503 instead of crashing."""
    with patch.object(api_index, "RAIL_MODULES_AVAILABLE", False), \
         patch.object(api_index, "rail_daemon", None):
        resp = client.post("/api/rail/action", json={"action": "wfh"})
        assert resp.status_code == 503
        data = resp.json()
        assert data["status"] == "error"


def test_serverless_timeout_guard_triggers_fast_fallback(client):
    """When live CRIS scan exceeds timeout or times out, api_rail_status falls back to static schedule."""
    # Force live scan in executor to raise TimeoutError
    with patch("api.index.asyncio.wait_for", side_effect=asyncio.TimeoutError("CRIS connection timed out")):
        resp = client.get("/api/rail/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert "morning_scan" in data
        assert "rake_turnaround" in data
        assert data["morning_scan"]["recommended_train"]["train_no"] in ("66596", "66584", "06278", "16212")
        assert data["lead_times"]["home_to_pf1"] == 10


def test_serverless_timeout_guard_with_supabase_cache(client):
    """When live CRIS times out, cached Supabase state is used to restore live morning delay."""
    from datetime import datetime
    cached_supabase = {
        "state": "MORNING_TRACKING",
        "morning_train": "66596",
        "morning_step_out_time": "08:35",
        "morning_projected_dep": "08:45",
        "morning_delay_mins": 20,
    }
    morning_dt = datetime(2026, 11, 23, 8, 15, 0, tzinfo=api_index.IST_TZ)
    with patch("api.index.get_ist_now", return_value=morning_dt), \
         patch("api.index.asyncio.wait_for", side_effect=asyncio.TimeoutError()), \
         patch("api.index._fetch_supabase_commute_state", new=AsyncMock(return_value=cached_supabase)):
        resp = client.get("/api/rail/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["step_out_time"] == "08:35"
        assert data["morning_scan"]["recommended_train"]["delay_mins"] == 20
        assert data["morning_scan"]["recommended_train"]["projected_departure"] == "08:45"


def test_vercel_rewrite_rail_history_dispatch(client):
    """Verify Vercel _vercel_path rewrite routes /api/rail/history to api_rail_history instead of root get_status()."""
    resp = client.get("/api/index.py?_vercel_path=api/rail/history&days=14")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["days"] == 14
    assert "corridor_trains" in data
    assert "stats" in data


def test_cryptography_missing_guard_in_rail_tracker():
    """Verify that if cryptography is not available, encrypt/decrypt raise clean RuntimeError."""
    import rail_tracker
    with patch.object(rail_tracker, "CRYPTOGRAPHY_AVAILABLE", False):
        with pytest.raises(RuntimeError, match="cryptography package is required"):
            rail_tracker.encrypt_cris_payload("test")

        with pytest.raises(RuntimeError, match="cryptography package is required"):
            rail_tracker.decrypt_cris_payload("test")


def test_rail_action_invalid_payloads_return_400(client):
    """Malformed or invalid payloads to /api/rail/action return 400 Bad Request, not 500."""
    # Empty body
    resp = client.post("/api/rail/action", content=b"")
    assert resp.status_code == 400
    assert resp.json()["status"] == "error"

    # Malformed JSON
    resp = client.post("/api/rail/action", content=b"{not_json")
    assert resp.status_code == 400
    assert resp.json()["status"] == "error"

    # Non-dict JSON (array)
    resp = client.post("/api/rail/action", json=["not", "a", "dict"])
    assert resp.status_code == 400
    assert resp.json()["status"] == "error"

    # Missing action field
    resp = client.post("/api/rail/action", json={"other": "value"})
    assert resp.status_code == 400
    assert resp.json()["status"] == "error"

    # Unknown action
    resp = client.post("/api/rail/action", json={"action": "unknown_action_xyz"})
    assert resp.status_code == 400
    assert resp.json()["status"] == "error"


def test_rail_action_valid_actions(client):
    """Valid commute actions transition state and return 200 OK without polluting evening_train with morning trains."""
    for action in ["wfh", "bike", "select_train", "reached", "reset"]:
        resp = client.post("/api/rail/action", json={"action": action, "train_no": "66596"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert "state" in data
        if action == "select_train":
            assert data["state"]["morning_train"] == "66596"
            assert data["state"].get("evening_train") != "66596"


def test_rail_history_invalid_query_param(client):
    """Invalid 'days' parameter falls back safely to default without throwing ValueError."""
    resp = client.get("/api/rail/history?days=invalid_string")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["days"] == 14


def test_watchdog_circuit_breaker():
    """Watchdog trips circuit breaker after reaching failure threshold, skipping network calls."""
    import rail_tracker
    from rail_tracker import RailWatchdog

    wd = RailWatchdog(failure_threshold=2, circuit_cooldown_seconds=10.0)
    assert not wd.is_circuit_open()

    wd.record_failure("66596", "Simulated CRIS connection timeout")
    assert not wd.is_circuit_open()

    wd.record_failure("66596", "Simulated ConfirmTkt 503")
    assert wd.is_circuit_open()

    # Success resets breaker
    wd.record_success()
    assert not wd.is_circuit_open()


def test_offline_rail_status_evening_step_out():
    """_build_offline_rail_status uses evening desk departure time when in EVENING_TRACKING state."""
    state_data = {
        "state": "EVENING_TRACKING",
        "evening_train": "16232",
    }
    status = _build_offline_rail_status("18:30", state_data)
    assert status["state"] == "EVENING_TRACKING"
    assert status["step_out_time"] == "19:15"
    assert status["step_out_countdown_mins"] == 45


def test_rail_status_hydrates_live_snapshot_on_skip_network_and_patches_16212(client):
    """skip_network avoids live get_live_train_status, hydrates live_snapshot, and recalculates 16212 BLRR/Desk ETAs."""
    import rail_tracker

    sb_payload = {
        "date": "2026-11-16",
        "state": "WFH",
        "morning_train": "16212",
        "morning_delay_mins": 15,
        "morning_projected_dep": "08:35",
        "morning_step_out_time": "08:25",
        "morning_completed": True,
        "morning_status": "COMPLETED",
        "user_manually_selected_train": True,
        "live_snapshot": {
            "direction": "MORNING",
            "train_no": "16212",
            "train_name": "Salem - Yesvantpur Express",
            "delay_minutes": 15,
            "is_delayed": True,
            "source": "CRIS_NTES",
            "stations": [{"code": "HSRA", "name": "HOSUR", "sch_arr": "08:18", "sch_dep": "08:20", "delay_mins": 15}],
        },
    }
    with patch.object(api_index, "_fetch_supabase_commute_state", AsyncMock(return_value=sb_payload)), \
         patch.object(rail_tracker, "get_live_train_status") as mock_live:
        resp = client.get("/api/rail/status")
        assert resp.status_code == 200
        mock_live.assert_not_called()

    data = resp.json()
    assert data["active_train"] == "16212"
    assert data["active_train_stations"][0]["code"] == "HSRA"
    rec = data["morning_scan"]["recommended_train"]
    assert rec["train_no"] == "16212"
    assert rec["delay_mins"] == 15
    assert rec["dest_eta"] == "09:22"
    assert rec["desk_eta"] == "09:52"
    assert rec["effective_delay_mins"] == 15


def test_rail_history_blends_live_supabase_rows(client):
    """/api/rail/history blends live Supabase commute_history runs into daily_series and recent_runs."""
    sample_rows = [
        {
            "date": "2026-11-15",
            "direction": "MORNING",
            "mode": "TRAIN",
            "train_no": "16212",
            "delay_mins": 15,
            "scheduled_dep": "08:20",
            "actual_dep": "08:35",
            "actual_arr": "09:22",
            "door_to_door_duration_mins": 87,
        },
        {
            "date": "2026-11-14",
            "direction": "MORNING",
            "mode": "WFH",
            "train_no": "66596",
            "delay_mins": 0,
        },
    ]
    with patch.object(api_index, "_fetch_supabase_commute_history", AsyncMock(return_value=sample_rows)):
        resp = client.get("/api/rail/history?days=14")
        assert resp.status_code == 200
        data = resp.json()

    assert len(data["daily_series"]) == 2
    assert data["daily_series"][0]["date"] == "2026-11-14"
    assert data["daily_series"][1]["train_no"] == "16212"
    assert data["daily_series"][1]["delay_mins"] == 15
    assert len(data["recent_runs"]) == 2


def test_rail_logs_and_telegram_webhook_security(client, monkeypatch):
    """GET /api/rail/logs returns audit entries and POST /api/rail/telegram enforces webhook secret."""
    sample_logs = [
        {"id": 10, "direction": "IN", "event_type": "command", "command": "/status", "text_preview": "/status"}
    ]
    with patch.object(api_index, "_fetch_supabase_rail_logs", AsyncMock(return_value=sample_logs)):
        logs_resp = client.get("/api/rail/logs?limit=10")
        assert logs_resp.status_code == 200
        assert logs_resp.json()["count"] == 1
        assert logs_resp.json()["logs"][0]["command"] == "/status"

    monkeypatch.setenv("RAIL_WEBHOOK_SECRET", "super-secret-rail")
    monkeypatch.delenv("TRAIN_CHAT_ID", raising=False)
    monkeypatch.delenv("RAIL_TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    unauth = client.post(
        "/api/rail/telegram",
        json={"update_id": 8101, "message": {"text": "/status", "chat": {"id": "123"}}},
    )
    assert unauth.status_code == 401

    ok = client.post(
        "/api/rail/telegram",
        headers={"X-Telegram-Bot-Api-Secret-Token": "super-secret-rail"},
        json={"update_id": 8102, "message": {"text": "/wfh", "chat": {"id": "123"}}},
    )
    assert ok.status_code == 200
    assert ok.json()["ok"] is True
    assert ok.json()["handled"] is True


def test_rail_action_stay_and_toggle_alerts_explicit_enabled(client):
    """stay action sets evening_status=COMPLETED and toggle_alerts honors explicit boolean enabled flag."""
    r_stay = client.post("/api/rail/action", json={"action": "stay"})
    assert r_stay.status_code == 200
    stay_state = r_stay.json()["state"]
    assert stay_state["evening_completed"] is True
    assert stay_state["evening_status"] == "COMPLETED"

    r_mute = client.post("/api/rail/action", json={"action": "toggle_alerts", "enabled": False})
    assert r_mute.status_code == 200
    assert r_mute.json()["alerts_enabled"] is False

    r_unmute = client.post("/api/rail/action", json={"action": "toggle_alerts", "enabled": True})
    assert r_unmute.status_code == 200
    assert r_unmute.json()["alerts_enabled"] is True
