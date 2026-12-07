"""tests/test_rail_tracker.py — Comprehensive Unit & Integration Tests for RailRadar.

Covers:
1. CRIS NTES wire encryption, decryption & MD5 signatures
2. Delay parsing, time math, and '**UA**' ETA resolution
3. Multi-tier fallback (CRIS -> ConfirmTkt -> Static Empirical)
4. Incoming rake turnaround propagation & dynamic step-out shifting
5. Morning Multi-Train Opportunity Scanner & recommendation engine
6. Evening commute milestone triggers (Train 16232 @ Bangalore Cant)
7. 2-Strike Watchdog fail-safe alerts
8. Empirical 14-day delay analytics & P10/P50/P90 quantiles
9. Telegram Bot 14-command execution suite
10. Daemon State Machine lifecycle & Zero-polling persistence
11. FastAPI REST endpoints & SPA rewrites (/api/rail/status, /api/rail/history, /api/rail/action)
"""

import json
import os
import sys
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

# Ensure root directory is on path
root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import rail_tracker
import rail_daemon
from api.index import app


@pytest.fixture
def client():
    return TestClient(app)


# =============================================================================
# 1. CRIS NTES WIRE PROTOCOL TESTS
# =============================================================================

def test_cris_wire_encryption_and_decryption():
    """Verify AES-128-CBC PKCS7 encryption and decryption round-trip."""
    payload = "service=TrainRunningMob&subService=ShowFullRunJson&trainNo=66596&startDate=13-Nov-2026"
    encrypted_hex = rail_tracker.encrypt_cris_payload(payload)
    assert isinstance(encrypted_hex, str)
    assert len(encrypted_hex) > 0

    decrypted = rail_tracker.decrypt_cris_payload(encrypted_hex)
    assert decrypted == payload

    # Test decrypt with MD5 prefix format: "HASH#ENCRYPTED"
    dummy_wire = f"MD5HASH12345#{encrypted_hex}"
    decrypted_with_hash = rail_tracker.decrypt_cris_payload(dummy_wire)
    assert decrypted_with_hash == payload


# =============================================================================
# 2. DELAY & TIME MATH PARSING (HANDLING '**UA**')
# =============================================================================

def test_parse_delay_minutes():
    """Verify parsing various delay string formats and corner cases."""
    assert rail_tracker.parse_delay_minutes("00:07") == 7
    assert rail_tracker.parse_delay_minutes("01:15") == 75
    assert rail_tracker.parse_delay_minutes("On Time") == 0
    assert rail_tracker.parse_delay_minutes("Right Time") == 0
    assert rail_tracker.parse_delay_minutes("RT") == 0
    assert rail_tracker.parse_delay_minutes("") == 0
    assert rail_tracker.parse_delay_minutes(None) == 0
    assert rail_tracker.parse_delay_minutes("-00:05") == -5
    assert rail_tracker.parse_delay_minutes("25 mins") == 25
    assert rail_tracker.parse_delay_minutes("1 hr 10 min") == 70
    assert rail_tracker.parse_delay_minutes(18) == 18


def test_time_math_and_difference():
    """Verify HH:MM addition, subtraction, and difference calculations."""
    assert rail_tracker.add_minutes_to_time("08:25", 10) == "08:35"
    assert rail_tracker.add_minutes_to_time("08:25", -10) == "08:15"
    assert rail_tracker.add_minutes_to_time("08:25 13-Nov", 15) == "08:40"
    assert rail_tracker.minutes_difference("08:15", "08:25") == 10
    assert rail_tracker.minutes_difference("08:40", "08:25") == -15


def test_resolve_eta_handling_ua():
    """Verify that **UA** (Unannounced) ETAs are properly resolved using STA + delay."""
    # When ETA is explicitly given
    assert rail_tracker.resolve_eta("08:57", "09:05", 8) == "09:05"

    # When ETA is **UA** and delay is 0 -> ETA equals STA
    assert rail_tracker.resolve_eta("08:57", "**UA**", 0) == "08:57"

    # When ETA is **UA** and train is delayed by 12 mins -> ETA is STA + 12m
    assert rail_tracker.resolve_eta("08:57", "**UA**", 12) == "09:09"

    # When ETA is empty
    assert rail_tracker.resolve_eta("09:03", "", 7) == "09:10"


# =============================================================================
# 3. RAKE TURNAROUND INSPECTOR & DYNAMIC STEP-OUT SHIFTING
# =============================================================================

def test_rake_turnaround_on_time():
    """When incoming rake 66595 is on time, scheduled 08:25 departure and 08:15 step-out are preserved."""
    with patch("rail_tracker.get_live_train_status") as mock_status:
        mock_status.side_effect = lambda t, d=None: {
            "66595": {
                "train_no": "66595",
                "current_station": "HSRA",
                "current_station_name": "HOSUR",
                "current_status": "Arrived on time",
                "delay_minutes": 0,
                "stations": [{"code": "HSRA", "sta": "08:00", "std": "Destination", "eta": "08:00", "etd": "08:00"}],
            },
            "66596": {
                "train_no": "66596",
                "current_station": "HSRA",
                "current_station_name": "HOSUR",
                "current_status": "Ready on platform",
                "delay_minutes": 0,
                "stations": [{"code": "HSRA", "sta": "Source", "std": "08:25", "eta": "Source", "etd": "08:25"}],
            },
        }[t]

        rake_info = rail_tracker.inspect_rake_turnaround("66596", "66595", reference_time="08:00")
        assert rake_info["is_delayed"] is False
        assert rake_info["scheduled_hsra_departure"] == "08:25"
        assert rake_info["projected_hsra_departure"] == "08:25"
        assert rake_info["revised_step_out_time"] == "08:15"


def test_rake_turnaround_delayed_rake_shifts_step_out():
    """
    CRITICAL USER REQUIREMENT TEST:
    If incoming rake 66595 is delayed arriving at Hosur (e.g. ETA 08:22 AM instead of 08:00 AM),
    Train 66596 cannot depart at 08:25.
    Turnaround requires 10 minutes (ETA 08:22 + 10m = 08:32 AM).
    The step-out alert must dynamically shift from 08:15 AM to 08:22 AM!
    """
    with patch("rail_tracker.get_live_train_status") as mock_status:
        mock_status.side_effect = lambda t, d=None: {
            "66595": {
                "train_no": "66595",
                "current_station": "AEK",
                "current_station_name": "ANEKAL ROAD",
                "current_status": "Running 22 mins late",
                "delay_minutes": 22,
                "stations": [{"code": "HSRA", "sta": "08:00", "std": "Destination", "eta": "08:22", "etd": "08:22"}],
            },
            "66596": {
                "train_no": "66596",
                "current_station": "HSRA",
                "current_station_name": "HOSUR",
                "current_status": "Awaiting rake",
                "delay_minutes": 0,
                "stations": [{"code": "HSRA", "sta": "Source", "std": "08:25", "eta": "Source", "etd": "08:25"}],
            },
        }[t]

        rake_info = rail_tracker.inspect_rake_turnaround("66596", "66595", reference_time="08:00")
        assert rake_info["is_delayed"] is True
        assert rake_info["projected_hsra_departure"] == "08:32"
        # 08:32 - 10m lead time = 08:22 step-out time
        assert rake_info["revised_step_out_time"] == "08:22"
        assert rake_info["effective_delay_mins"] == 7
        assert "Incoming rake (66595)" in rake_info["delay_summary"]
        assert "ANEKAL ROAD" in rake_info["delay_summary"]


# =============================================================================
# 4. MORNING MULTI-TRAIN OPPORTUNITY SCANNER
# =============================================================================

def test_morning_scanner_recommends_earlier_delayed_train():
    """
    USER REQUIREMENT TEST:
    If MEMU 66596 is delayed to 08:55 AM (incoming rake delayed), the user prefers taking the delayed MEMU
    (still reaching desk by 10:33 AM, well ahead of 11:00 AM) with dynamic step-out time shifted to 08:45 AM!
    """
    with patch("rail_tracker.inspect_rake_turnaround") as mock_rake, patch("rail_tracker.get_live_train_status") as mock_exp:
        mock_rake.return_value = {
            "morning_train": "66596",
            "incoming_rake_train": "66595",
            "scheduled_hsra_departure": "08:25",
            "projected_hsra_departure": "08:55",
            "effective_delay_mins": 30,
            "revised_step_out_time": "08:45",
            "is_delayed": True,
            "rake_current_station": "HLE",
            "rake_current_station_name": "HEELALIGE",
            "delay_summary": "Rake 66595 heavily delayed",
            "memu_status": {"stations": [{"code": "BLRR", "sta": "09:03", "eta": "09:33"}]},
        }

        mock_exp.side_effect = lambda t, d=None: {
            "66584": {
                "train_no": "66584",
                "train_name": "Dharmapuri - KSR Bengaluru MEMU",
                "current_station": "BLRR",
                "current_station_name": "BELANDUR ROAD",
                "delay_minutes": 0,
                "stations": [
                    {"code": "HSRA", "sta": "07:05", "std": "07:07", "eta": "07:05", "etd": "07:07", "has_departed": True},
                    {"code": "BLRR", "sta": "07:51", "std": "07:52", "eta": "07:51", "etd": "07:52"},
                ],
            },
            "16212": {
                "train_no": "16212",
                "train_name": "Salem - Yesvantpur Express",
                "current_station": "HSRA",
                "current_station_name": "HOSUR",
                "delay_minutes": 5,
                "stations": [
                    {"code": "HSRA", "sta": "08:18", "std": "08:20", "eta": "08:23", "etd": "08:25"},
                    {"code": "BLRR", "sta": "08:59", "std": "09:00", "eta": "09:04", "etd": "09:05"},
                ],
            },
        }.get(t, {})

        scan = rail_tracker.scan_morning_commute_options(reference_time="08:05")
        rec = scan["recommended_train"]
        assert rec["train_no"] == "66596"
        assert "66596" in scan["recommendation_reason"]
        assert rec["step_out_time"] == "08:45"


# =============================================================================
# 5. EVENING COMMUTE & MILESTONE TRIGGERS
# =============================================================================

def test_evening_commute_scanner():
    """Verify scanning evening return corridor trains from BLRR / CRLM."""
    options = rail_tracker.scan_evening_commute_options(reference_time="16:00")
    assert len(options) > 0
    # Train 66585 boards at BLRR with 20m lead time
    t66585 = next((o for o in options if o["train_no"] == "66585"), None)
    assert t66585 is not None
    assert t66585["boarding_station"] == "BLRR"
    assert t66585["lead_time_mins"] == 20

    # Train 16232 boards at CRLM with 25m lead time
    t16232 = next((o for o in options if o["train_no"] == "16232"), None)
    assert t16232 is not None
    assert t16232["boarding_station"] == "CRLM"
    assert t16232["lead_time_mins"] == 25


def test_evening_milestone_trigger_16232():
    """Train 16232 departure from Bangalore Cant (BNC) triggers 'LEAVE DESK NOW' alert."""
    status_departed = {
        "train_no": "16232",
        "stations": [
            {"code": "SBC", "has_departed": True, "effective_delay": 0},
            {"code": "BNC", "has_departed": True, "etd": "19:12", "effective_delay": 2},
            {"code": "CRLM", "has_departed": False, "eta": "19:37", "effective_delay": 2},
        ],
    }
    trigger = rail_tracker.check_evening_milestone_trigger("16232", status_departed)
    assert trigger is not None
    assert trigger["triggered"] is True
    assert trigger["action"] == "LEAVE_DESK_NOW"
    assert "LEAVE DESK NOW" in trigger["message"]
    assert "19:37" in trigger["message"]

    status_not_departed = {
        "train_no": "16232",
        "stations": [
            {"code": "BNC", "has_departed": False, "effective_delay": 0},
        ],
    }
    assert rail_tracker.check_evening_milestone_trigger("16232", status_not_departed) is None


# =============================================================================
# 6. WATCHDOG 2-STRIKE FAIL-SAFE ALERTS
# =============================================================================

def test_watchdog_two_strike_fail_safe():
    """Verify watchdog requires 2 consecutive failures before firing alert and resets on success."""
    wd = rail_tracker.RailWatchdog(failure_threshold=2)

    # 1st failure -> no alert
    res1 = wd.record_failure("66596", "Connection timeout")
    assert res1 is None
    assert wd.consecutive_failures == 1
    assert wd.alert_triggered is False

    # 2nd failure -> triggers fail-safe alert with direct links
    res2 = wd.record_failure("66596", "SSL Handshake failure")
    assert res2 is not None
    assert res2["triggered"] is True
    assert "Watchdog Fail-Safe Triggered" in res2["message"]
    assert len(res2["links"]) >= 2
    assert wd.alert_triggered is True

    # 3rd failure -> already triggered, no duplicate alert spam
    res3 = wd.record_failure("66596", "Still down")
    assert res3 is None

    # Success resets counter
    wd.record_success()
    assert wd.consecutive_failures == 0
    assert wd.alert_triggered is False


# =============================================================================
# 7. 14-DAY DELAY QUANTILE ANALYTICS
# =============================================================================

def test_empirical_quantiles_analytics():
    """Verify P10, P50, P90, Mean, Std, and On-Time percentages are present."""
    stats = rail_tracker.load_delay_statistics()
    assert "66596" in stats
    blrr_stats = rail_tracker.get_train_delay_stats("66596", "BLRR")
    assert "P50" in blrr_stats
    assert "P90" in blrr_stats
    assert "OnTimePct" in blrr_stats
    assert blrr_stats["P50"] >= 0
    assert blrr_stats["P90"] >= blrr_stats["P50"]


# =============================================================================
# 8. TELEGRAM DAEMON 14 COMMANDS SUITE
# =============================================================================

def test_daemon_14_commands_suite():
    """Verify all 14 Telegram commands parse and execute without exceptions."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()

    with patch("rail_tracker.get_live_train_status") as mock_live, \
         patch("rail_tracker.inspect_rake_turnaround") as mock_rake, \
         patch("rail_tracker.scan_morning_commute_options") as mock_morning, \
         patch("rail_tracker.scan_evening_commute_options") as mock_evening:

        mock_live.return_value = {
            "train_no": "66596",
            "train_name": "Hosur - Yesvantpur MEMU",
            "current_station": "HSRA",
            "current_station_name": "HOSUR",
            "current_status": "On time",
            "delay_minutes": 0,
            "source": "CRIS NTES",
            "last_updated": "08:20 AM",
            "stations": [
                {"code": "HSRA", "name": "HOSUR", "station_name": "HOSUR", "sta": "08:25", "std": "08:25", "eta": "08:25", "etd": "08:25", "effective_delay": 0, "has_arrived": False, "has_departed": False},
                {"code": "BLRR", "name": "BELLANDUR ROAD", "station_name": "BELLANDUR ROAD", "sta": "09:03", "std": "09:05", "eta": "09:03", "etd": "09:05", "effective_delay": 0, "has_arrived": False, "has_departed": False},
            ],
        }
        mock_rake.return_value = {
            "morning_train": "66596",
            "incoming_rake_train": "66595",
            "scheduled_hsra_departure": "08:25",
            "projected_hsra_departure": "08:25",
            "effective_delay_mins": 0,
            "revised_step_out_time": "08:15",
            "is_delayed": False,
            "rake_cancelled": False,
            "rake_current_station": "HSRA",
            "rake_current_station_name": "HOSUR",
            "rake_delay_mins": 0,
            "rake_eta_hsra": "08:10",
            "delay_summary": "Incoming rake on time",
        }
        mock_morning.return_value = {
            "recommended_train": {
                "train_no": "66596",
                "train_name": "Hosur - Yesvantpur MEMU",
                "projected_departure": "08:25",
                "step_out_time": "08:15",
                "dest_station": "BLRR",
                "dest_eta": "09:03",
                "desk_eta": "09:33",
                "delay_mins": 0,
            },
            "recommendation_reason": "Train 66596 is the LATEST morning MEMU.",
            "options": [],
            "rake_turnaround": {
                "rake_current_station_name": "HOSUR",
                "rake_delay_mins": 0,
            },
        }
        mock_evening.return_value = [
            {
                "train_no": "66585",
                "train_name": "Bengaluru - Marikuppam MEMU",
                "boarding_station": "BLRR",
                "scheduled_departure": "15:43",
                "estimated_departure": "15:43",
                "delay_mins": 0,
                "leave_desk_time": "15:23",
                "lead_time_mins": 20,
                "hosur_eta": "16:45",
            }
        ]

        commands = [
            "/help",
            "/status",
            "/morning",
            "/evening",
            "/train 66596",
            "/track 66596",
            "/rake",
            "/delays",
            "/wfh",
            "/bike",
            "/station HSRA",
            "/eta 66596",
            "/milestones",
            "/reset",
        ]

        for cmd in commands:
            daemon.execute_command(cmd, chat_id="12345")
            assert daemon.bot.send_message.called, f"Command {cmd} failed to respond."
            daemon.bot.send_message.reset_mock()


# =============================================================================
# 9. DAEMON STATE MACHINE & ZERO-POLLING PERSISTENCE
# =============================================================================

def test_daemon_state_machine_and_zero_polling(tmp_path):
    """Verify state transitions and that database writes happen only on real transitions."""
    test_state_file = os.path.join(tmp_path, "test_commute_state.json")
    store = rail_daemon.CommuteStateStore(file_path=test_state_file)
    assert store.state_data["state"] == rail_daemon.STATE_NIGHT_SLEEP

    # Transition to MORNING_PROMPT
    store.transition_state(rail_daemon.STATE_MORNING_PROMPT, "Morning wake up")
    assert store.state_data["state"] == rail_daemon.STATE_MORNING_PROMPT

    # WFH override
    store.transition_state(rail_daemon.STATE_WFH, "User selected WFH")
    assert store.state_data["state"] == rail_daemon.STATE_WFH

    # Reset
    store.reset_today()
    assert store.state_data["state"] == rail_daemon.STATE_NIGHT_SLEEP


def test_daemon_cmd_reached_transitions_and_quiets(tmp_path):
    """Test /reached and 'reached' text command pausing tracking into standby/hibernation."""
    test_state_file = os.path.join(tmp_path, "test_commute_state.json")
    store = rail_daemon.CommuteStateStore(file_path=test_state_file)

    class MockBot:
        def __init__(self):
            self.messages = []
        def send_message(self, text, **kwargs):
            self.messages.append(text)
            return {"ok": True}
        def get_updates(self, **kwargs):
            return []

    mock_bot = MockBot()
    daemon = rail_daemon.RailDaemon(store=store, bot=mock_bot)

    # 1. Morning commute reached -> MIDDAY_STANDBY
    store.transition_state(rail_daemon.STATE_MORNING_TRACKING, "Tracking morning train")
    daemon.cmd_reached("12345")
    assert store.state_data["state"] == rail_daemon.STATE_MIDDAY_STANDBY
    assert "Morning commute completed" in mock_bot.messages[-1]

    # 2. Evening commute reached -> HIBERNATION
    store.transition_state(rail_daemon.STATE_EVENING_TRACKING, "Tracking evening train")
    daemon.execute_command("reached", chat_id="12345")
    assert store.state_data["state"] == rail_daemon.STATE_HIBERNATION
    assert "Welcome Home to Hosur" in mock_bot.messages[-1]


def test_daemon_morning_recommendation_flip_notifies_user(tmp_path, monkeypatch):
    """Verify that when Salem Express arrives early/on-time and Hosur MEMU is delayed, a flip alert is sent."""
    test_state_file = os.path.join(tmp_path, "test_flip_state.json")
    store = rail_daemon.CommuteStateStore(file_path=test_state_file)

    class MockBot:
        def __init__(self):
            self.messages = []
            self.reply_markups = []
        def send_message(self, text, reply_markup=None, **kwargs):
            self.messages.append(text)
            self.reply_markups.append(reply_markup)
            return {"ok": True}
        def get_updates(self, **kwargs):
            return []

    mock_bot = MockBot()
    daemon = rail_daemon.RailDaemon(store=store, bot=mock_bot)

    # Initially tracking 16212 (Salem Express) as recommended
    store.state_data["state"] = rail_daemon.STATE_MORNING_TRACKING
    store.state_data["morning_train"] = "16212"
    store.state_data["last_recommended_train"] = "16212"

    # Now simulate condition: Salem Exp 16212 is ON TIME (dep 08:20) and Hosur MEMU 66596 is DELAYED (dep 08:50)
    mock_scan = {
        "reference_time": "07:45",
        "recommended_train": {
            "train_no": "66596",
            "train_name": "Hosur - Yesvantpur MEMU",
            "scheduled_departure": "08:25",
            "projected_departure": "08:50",
            "step_out_time": "08:40",
            "dest_eta": "09:32",
            "desk_eta": "10:02",
            "delay_mins": 25,
            "status": "VIABLE",
        },
        "recommendation_reason": "Train 66596 departs latest at ~08:50 AM, giving extra sleep!",
        "options": [
            {
                "train_no": "66596",
                "train_name": "Hosur - Yesvantpur MEMU",
                "projected_departure": "08:50",
                "step_out_time": "08:40",
                "dest_eta": "09:32",
                "desk_eta": "10:02",
                "delay_mins": 25,
                "status": "VIABLE",
            },
            {
                "train_no": "16212",
                "train_name": "Salem - Yesvantpur Express",
                "projected_departure": "08:20",
                "step_out_time": "08:10",
                "dest_eta": "09:20",
                "desk_eta": "09:50",
                "delay_mins": 0,
                "status": "VIABLE",
            },
        ],
        "rake_turnaround": {"incoming_rake_train": "66595", "rake_delay_mins": 25},
    }

    monkeypatch.setattr(rail_tracker, "scan_morning_commute_options", lambda reference_time=None: mock_scan)

    # Run morning tracking cycle
    daemon.handle_morning_tracking("07:45")

    # Verify flip alert sent!
    assert any("Train Order Flipped" in m for m in mock_bot.messages)
    flip_msg = next(m for m in mock_bot.messages if "Train Order Flipped" in m)
    assert "66596" in flip_msg
    assert "16212" in flip_msg
    assert "08:50 AM" in flip_msg

    # Verify state updated to new optimal train 66596
    assert store.state_data["morning_train"] == "66596"
    assert store.state_data["last_recommended_train"] == "66596"
    assert store.state_data["morning_step_out_time"] == "08:40"


# =============================================================================
# 10. FASTAPI REST ENDPOINTS & SPA REWRITES
# =============================================================================

def test_api_rail_status_endpoint(client):
    """GET /api/rail/status returns comprehensive live commute telemetry."""
    resp = client.get("/api/rail/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert "morning_scan" in data
    assert "rake_turnaround" in data
    assert "step_out_time" in data
    assert "lead_times" in data
    assert data["lead_times"]["home_to_pf1"] == 10


def test_api_rail_history_endpoint(client):
    """GET /api/rail/history?days=14 returns 14-day delay percentiles."""
    resp = client.get("/api/rail/history?days=14")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert "stats" in data
    assert "corridor_trains" in data
    assert "66596" in data["corridor_trains"]


def test_api_rail_action_endpoint(client):
    """POST /api/rail/action executes WFH, Bike, Select Train, and Reset actions."""
    # Action WFH
    resp_wfh = client.post("/api/rail/action", json={"action": "wfh"})
    assert resp_wfh.status_code == 200
    assert "Work From Home" in resp_wfh.json()["message"]

    # Action Select Train
    resp_track = client.post("/api/rail/action", json={"action": "select_train", "train_no": "16212"})
    assert resp_track.status_code == 200
    assert "16212" in resp_track.json()["message"]

    # Action Reached
    resp_reached = client.post("/api/rail/action", json={"action": "reached"})
    assert resp_reached.status_code == 200

    # Action Reset
    resp_reset = client.post("/api/rail/action", json={"action": "reset"})
    assert resp_reset.status_code == 200


def test_spa_rail_radar_routes(client):
    """Verify that browser routes /rail-radar, /rail, /commute serve Dashboard HTML."""
    for path in ["/rail-radar", "/rail", "/commute"]:
        resp = client.get(path, headers={"Accept": "text/html"})
        assert resp.status_code == 200
        assert "<!DOCTYPE html>" in resp.text
        assert "Rail Radar" in resp.text


# =============================================================================
# 11. EDGE CASES & ADAPTIVE POLLING TESTS
# =============================================================================

def test_adaptive_polling_tiers():
    """Verify 4-tier adaptive polling calculates correct intervals based on state and lead time."""
    daemon = rail_daemon.RailDaemon()

    # 1. Critical window: 10 mins until step-out -> Tier 1 (30s)
    daemon.store.state_data["state"] = rail_daemon.STATE_MORNING_TRACKING
    daemon.store.state_data["morning_step_out_time"] = "08:15"
    assert daemon.determine_poll_interval("08:05") == rail_daemon.POLL_TIER_CRITICAL

    # 2. Approach window: 45 mins until step-out -> Tier 2 (60s)
    assert daemon.determine_poll_interval("07:30") == rail_daemon.POLL_TIER_APPROACH

    # 3. Standby / Midday -> Tier 3 (900s / 15m)
    daemon.store.state_data["state"] = rail_daemon.STATE_MIDDAY_STANDBY
    assert daemon.determine_poll_interval("11:00") == rail_daemon.POLL_TIER_STANDBY

    # 4. WFH / Bike override -> Standby (900s)
    daemon.store.state_data["state"] = rail_daemon.STATE_WFH
    assert daemon.determine_poll_interval("08:10") == rail_daemon.POLL_TIER_STANDBY

    # 5. Night sleep -> Hibernate (10s low-frequency loop)
    daemon.store.state_data["state"] = rail_daemon.STATE_NIGHT_SLEEP
    assert daemon.determine_poll_interval("23:15") == rail_daemon.POLL_TIER_HIBERNATE


def test_proactive_delay_notification_dispatch():
    """Verify daemon dispatches proactive push notification when delay increases by >= 3 mins."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.store.state_data["state"] = rail_daemon.STATE_MORNING_TRACKING
    daemon.store.state_data["last_delay_reported"] = 0
    daemon.store.state_data["last_step_out_reported"] = "08:15"

    with patch("rail_tracker.scan_morning_commute_options") as mock_scan:
        mock_scan.return_value = {
            "options": [
                {
                    "train_no": "66596",
                    "train_name": "Hosur MEMU",
                    "projected_departure": "08:35",
                    "step_out_time": "08:25",
                    "dest_eta": "09:13",
                    "desk_eta": "09:43",
                    "delay_mins": 10,
                    "status": "VIABLE",
                }
            ],
            "recommended_train": {
                "train_no": "66596",
                "train_name": "Hosur MEMU",
                "projected_departure": "08:35",
                "step_out_time": "08:25",
                "dest_eta": "09:13",
                "desk_eta": "09:43",
                "delay_mins": 10,
                "status": "VIABLE",
            },
            "rake_turnaround": {
                "incoming_rake_train": "66595",
                "rake_current_station": "AEK",
                "rake_current_station_name": "ANEKAL ROAD",
                "rake_delay_mins": 10,
            },
        }

        # 1. 10m delay shift (diff >= 3m) -> dispatches Telegram message
        daemon.handle_morning_tracking("08:00")
        assert daemon.bot.send_message.called
        call_msg = daemon.bot.send_message.call_args[0][0]
        assert "Commute Delay Alert" in call_msg
        assert "10 mins" in call_msg
        assert "08:25 AM" in call_msg
        assert daemon.store.state_data["last_delay_reported"] == 10
        assert daemon.store.state_data["morning_step_out_time"] == "08:25"

        # 2. Small 1m shift (from 10m to 11m) -> no spam notification sent!
        daemon.bot.send_message.reset_mock()
        mock_scan.return_value["options"][0]["delay_mins"] = 11
        daemon.handle_morning_tracking("08:01")
        assert not daemon.bot.send_message.called


def test_step_out_trigger_alert_fires_at_window():
    """Verify step-out push alert fires precisely at step_out_time."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.store.state_data["state"] = rail_daemon.STATE_MORNING_TRACKING
    daemon.store.state_data["morning_step_out_time"] = "08:20"
    daemon.store.state_data["last_delay_reported"] = 5
    daemon.store.state_data["morning_stepped_out"] = False

    with patch("rail_tracker.scan_morning_commute_options") as mock_scan:
        mock_scan.return_value = {
            "options": [
                {
                    "train_no": "66596",
                    "train_name": "Hosur MEMU",
                    "projected_departure": "08:30",
                    "step_out_time": "08:20",
                    "dest_eta": "09:08",
                    "desk_eta": "09:38",
                    "delay_mins": 5,
                    "status": "VIABLE",
                }
            ],
            "recommended_train": {
                "train_no": "66596",
                "status": "VIABLE",
            },
            "rake_turnaround": {"incoming_rake_train": "66595", "rake_current_station": "AEK", "rake_current_station_name": "AEK", "rake_delay_mins": 5},
        }

        # Current time is 08:20 (matches step_out_time 08:20)
        daemon.handle_morning_tracking("08:20")
        assert daemon.bot.send_message.called
        call_msg = daemon.bot.send_message.call_args[0][0]
        assert "STEP OUT NOW" in call_msg
        assert daemon.store.state_data["morning_stepped_out"] is True


# =============================================================================
# 11. ENHANCED EDGE CASE & USER REQUIREMENT VERIFICATION
# =============================================================================

def test_morning_scanner_recommends_delayed_other_memu_66584():
    """
    Verify that when comparing morning MEMUs (e.g. Express has departed or is unavailable),
    the scanner recommends whichever MEMU departs latest.

    Case 1: When Train 66584 is delayed and departs Hosur at 08:35 AM while 66596 is on time at 08:25 AM,
    66584 is the latest viable train, so the scanner recommends 66584.

    Case 2: When Train 66596 is delayed to 08:45 AM while 66584 departs earlier at 08:15 AM,
    66596 is the latest viable train, so the scanner recommends 66596.
    """
    with patch("rail_tracker.inspect_rake_turnaround") as mock_rake, patch("rail_tracker.get_live_train_status") as mock_status:
        # Case 1: 66596 on-time at 08:25 AM; 66584 delayed to 08:35 AM; 16212 departed
        mock_rake.return_value = {
            "morning_train": "66596",
            "incoming_rake_train": "66595",
            "scheduled_hsra_departure": "08:25",
            "projected_hsra_departure": "08:25",
            "effective_delay_mins": 0,
            "revised_step_out_time": "08:15",
            "is_delayed": False,
            "rake_cancelled": False,
            "rake_current_station": "HSRA",
            "rake_current_station_name": "HOSUR",
            "delay_summary": "Incoming rake on time",
            "memu_status": {"stations": [{"code": "BLRR", "sta": "09:03", "eta": "09:03"}]},
        }

        mock_status.side_effect = lambda t, d=None: {
            "66584": {
                "train_no": "66584",
                "train_name": "Dharmapuri - KSR Bengaluru MEMU",
                "current_station": "KMLM",
                "current_station_name": "KELAMANGALAM",
                "delay_minutes": 88,
                "stations": [
                    {"code": "HSRA", "sta": "07:05", "std": "07:07", "eta": "08:33", "etd": "08:35", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "07:51", "std": "07:52", "eta": "09:19", "etd": "09:20", "has_arrived": False, "has_departed": False},
                ],
            },
            "16212": {
                "train_no": "16212",
                "train_name": "Salem Express",
                "current_station": "SBC",
                "current_station_name": "BENGALURU",
                "delay_minutes": 0,
                "stations": [
                    {"code": "HSRA", "sta": "08:18", "std": "08:20", "eta": "08:20", "etd": "08:20", "has_arrived": True, "has_departed": True},
                ],
            },
        }[t]

        scan = rail_tracker.scan_morning_commute_options(reference_time="08:00")
        assert len(scan["options"]) == 3
        opt_66584 = next((o for o in scan["options"] if o["train_no"] == "66584"), None)
        assert opt_66584 is not None
        assert opt_66584["type"] == "MEMU"
        assert opt_66584["is_delayed"] is True
        assert opt_66584["status"] in ("VIABLE", "BOARDING")
        assert opt_66584["projected_departure"] == "08:35"
        assert opt_66584["step_out_time"] == "08:25"

        # 66584 departs at 08:35 (later than 66596's 08:25), so 66584 is recommended!
        rec = scan["recommended_train"]
        assert rec["train_no"] == "66584"
        assert "08:35" in scan["recommendation_reason"]

        # Case 2: 66596 delayed to 08:45 AM; 06278 at 08:15 AM; 16212 departed
        mock_rake.return_value["projected_hsra_departure"] = "08:45"
        mock_rake.return_value["effective_delay_mins"] = 20
        mock_rake.return_value["is_delayed"] = True

        mock_status.side_effect = lambda t, d=None: {
            "66584": {
                "train_no": "66584",
                "train_name": "Dharmapuri - KSR Bengaluru MEMU",
                "current_station": "KMLM",
                "current_station_name": "KELAMANGALAM",
                "delay_minutes": 68,
                "stations": [
                    {"code": "HSRA", "sta": "07:05", "std": "07:07", "eta": "08:13", "etd": "08:15", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "07:51", "std": "07:52", "eta": "08:59", "etd": "09:00", "has_arrived": False, "has_departed": False},
                ],
            },
            "16212": {
                "train_no": "16212",
                "train_name": "Salem Express",
                "current_station": "SBC",
                "delay_minutes": 0,
                "stations": [{"code": "HSRA", "std": "08:20", "etd": "08:20", "has_departed": True}],
            },
        }[t]

        scan2 = rail_tracker.scan_morning_commute_options(reference_time="08:00")
        # 66596 departs at 08:45 (later than 06278's 08:15), so 66596 is recommended!
        rec2 = scan2["recommended_train"]
        assert rec2["train_no"] == "66596"
        assert "08:45" in scan2["recommendation_reason"]


def test_morning_scanner_recommends_salem_express_16212_for_12pm_shift():
    """
    USER REQUIREMENT TEST:
    'wHY IS sALEM yESVANTPUR NOT RECOMMENDED? i WANT TO LEAVE AS LATE AS POSSIBLE IN MORNING,
    AS MY SHIFT STARTS ONLY AT 12pm'

    When Train 16212 (Salem - Yesvantpur Express) departs Hosur at 08:54 AM (delay 24m)
    and reaches BLRR at 09:54 AM (ETV desk by 10:24 AM, 96 mins ahead of 12 PM shift),
    the scanner MUST recommend Train 16212 over 66596 (08:26 AM) and 06278 (07:07 AM)
    because it departs latest, maximizing sleep and home comfort!
    """
    with patch("rail_tracker.inspect_rake_turnaround") as mock_rake, patch("rail_tracker.get_live_train_status") as mock_status:
        mock_rake.return_value = {
            "morning_train": "66596",
            "incoming_rake_train": "66595",
            "scheduled_hsra_departure": "08:25",
            "projected_hsra_departure": "08:26",
            "effective_delay_mins": 1,
            "revised_step_out_time": "08:16",
            "is_delayed": True,
            "rake_cancelled": False,
            "rake_current_station": "HSRA",
            "rake_current_station_name": "HOSUR",
            "delay_summary": "1m late",
            "memu_status": {"stations": [{"code": "BLRR", "sta": "09:03", "eta": "09:08"}]},
        }

        mock_status.side_effect = lambda t, d=None: {
            "66584": {
                "train_no": "66584",
                "train_name": "Dharmapuri - KSR Bengaluru MEMU",
                "current_station": "HSRA",
                "current_station_name": "HOSUR",
                "delay_minutes": 0,
                "stations": [
                    {"code": "HSRA", "sta": "07:05", "std": "07:07", "eta": "07:07", "etd": "07:07", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "07:51", "std": "07:52", "eta": "07:51", "etd": "07:52", "has_arrived": False, "has_departed": False},
                ],
            },
            "16212": {
                "train_no": "16212",
                "train_name": "Salem - Yesvantpur Express",
                "current_station": "KMLM",
                "current_station_name": "KELAMANGALAM",
                "delay_minutes": 24,
                "stations": [
                    {"code": "HSRA", "sta": "08:18", "std": "08:20", "eta": "08:52", "etd": "08:54", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "08:59", "std": "09:00", "eta": "09:54", "etd": "09:55", "has_arrived": False, "has_departed": False},
                ],
            },
        }[t]

        scan = rail_tracker.scan_morning_commute_options(reference_time="08:00")
        assert len(scan["options"]) == 3

        # Train 16212 departs at 08:54 AM (later than 66596's 08:26 AM and 06278's 07:07 AM)
        rec = scan["recommended_train"]
        assert rec["train_no"] == "16212"
        assert rec["projected_departure"] == "08:54"
        assert rec["step_out_time"] == "08:44"
        assert rec["desk_eta"] == "10:24"
        assert "16212" in scan["recommendation_reason"]
        assert "sleep" in scan["recommendation_reason"].lower()
        assert "12:00 PM" in scan["recommendation_reason"]


def test_morning_scanner_filters_salem_express_if_delayed_past_cutoff():
    """
    If Train 16212 is severely delayed past the safety cutoff (Desk ETA > 11:30 AM),
    the scanner must filter it out and safely fall back to Train 66596!
    """
    with patch("rail_tracker.inspect_rake_turnaround") as mock_rake, patch("rail_tracker.get_live_train_status") as mock_status:
        mock_rake.return_value = {
            "morning_train": "66596",
            "incoming_rake_train": "66595",
            "scheduled_hsra_departure": "08:25",
            "projected_hsra_departure": "08:30",
            "effective_delay_mins": 5,
            "revised_step_out_time": "08:20",
            "is_delayed": True,
            "rake_cancelled": False,
            "rake_current_station": "HSRA",
            "rake_current_station_name": "HOSUR",
            "delay_summary": "5m late",
            "memu_status": {"stations": [{"code": "BLRR", "sta": "09:03", "eta": "09:15"}]},
        }

        mock_status.side_effect = lambda t, d=None: {
            "66584": {
                "train_no": "66584",
                "current_station": "SBC",
                "stations": [{"code": "HSRA", "std": "07:07", "etd": "07:07", "has_departed": True}],
            },
            "16212": {
                "train_no": "16212",
                "train_name": "Salem Express",
                "current_station": "SA",
                "delay_minutes": 180,
                # Projected to reach BLRR at 11:45 AM -> Desk ETA is 12:15 PM (past 11:30 cutoff!)
                "stations": [
                    {"code": "HSRA", "sta": "08:18", "std": "08:20", "eta": "10:45", "etd": "10:50", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "08:59", "std": "09:00", "eta": "11:45", "etd": "11:46", "has_arrived": False, "has_departed": False},
                ],
            },
        }[t]

        scan = rail_tracker.scan_morning_commute_options(reference_time="08:00")
        rec = scan["recommended_train"]
        # Must fall back to 66596 because 16212 arrives after 11:30 AM!
        assert rec["train_no"] == "66596"
        assert rec["projected_departure"] == "08:30"


def test_rake_turnaround_location_physical_delay():
    """
    USER REQUIREMENT TEST:
    'send a message saying hey there is a delay, the train is stil at here, so possible delay.'
    
    If incoming rake 66595 is still physically at Banaswadi (BAND) at 07:50 AM,
    minimum run time from BAND to HSRA is 55 mins.
    Even if reported delay is only 5m, the physical arrival at Hosur cannot be before 08:45 AM!
    """
    with patch("rail_tracker.get_live_train_status") as mock_status:
        mock_status.side_effect = lambda t, d=None: {
            "66595": {
                "train_no": "66595",
                "current_station": "BAND",
                "current_station_name": "BANASWADI",
                "current_status": "Running 5 mins late",
                "delay_minutes": 5,
                "stations": [{"code": "HSRA", "sta": "08:00", "std": "Destination", "eta": "08:05", "has_arrived": False}],
            },
            "66596": {
                "train_no": "66596",
                "current_station": "HSRA",
                "current_station_name": "HOSUR",
                "delay_minutes": 0,
                "stations": [{"code": "HSRA", "sta": "Source", "std": "08:25"}],
            },
        }[t]

        rake_info = rail_tracker.inspect_rake_turnaround("66596", "66595", reference_time="07:50")
        assert rake_info["is_delayed"] is True
        # 07:50 + 55m min transit = 08:45 ETA at Hosur.
        # + 10m platform turnaround = 08:55 projected departure!
        assert rake_info["rake_eta_hsra"] == "08:45"
        assert rake_info["projected_hsra_departure"] == "08:55"
        assert rake_info["revised_step_out_time"] == "08:45"
        assert "still at BANASWADI (BAND)" in rake_info["delay_summary"]
        assert "Hey Sriram, there is a delay" in rake_info["delay_summary"]


def test_rake_cancelled_triggers_alternative_recommendation():
    """If incoming rake 66595 is cancelled or terminates short, scanner recommends alternative."""
    with patch("rail_tracker.get_live_train_status") as mock_status:
        mock_status.side_effect = lambda t, d=None: {
            "66595": {
                "train_no": "66595",
                "current_station": "AEK",
                "current_station_name": "ANEKAL ROAD",
                "current_status": "Terminated short at AEK due to track maintenance",
                "delay_minutes": 999,
                "stations": [{"code": "HSRA", "sta": "08:00", "std": "Destination", "eta": "CANCELLED"}],
            },
            "66596": {
                "train_no": "66596",
                "current_station": "HSRA",
                "current_station_name": "HOSUR",
                "delay_minutes": 0,
                "stations": [{"code": "HSRA", "sta": "Source", "std": "08:25"}],
            },
            "66584": {
                "train_no": "66584",
                "train_name": "Dharmapuri - KSR Bengaluru MEMU",
                "current_station": "KMLM",
                "current_station_name": "KELAMANGALAM",
                "delay_minutes": 65,
                "stations": [
                    {"code": "HSRA", "sta": "07:05", "std": "07:07", "eta": "08:12", "etd": "08:14", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "07:51", "std": "07:52", "eta": "08:56", "etd": "08:57", "has_arrived": False, "has_departed": False},
                ],
            },
            "16212": {
                "train_no": "16212",
                "train_name": "Salem Express",
                "current_station": "HSRA",
                "current_station_name": "HOSUR",
                "delay_minutes": 0,
                "stations": [{"code": "HSRA", "sta": "08:18", "std": "08:20", "eta": "08:18", "etd": "08:20", "has_arrived": False, "has_departed": False}],
            },
        }[t]

        rake_info = rail_tracker.inspect_rake_turnaround("66596", "66595", reference_time="08:00")
        assert rake_info["rake_cancelled"] is True
        assert rake_info["projected_hsra_departure"] == "CANCELLED"

        scan = rail_tracker.scan_morning_commute_options(reference_time="08:00")
        rec = scan["recommended_train"]
        # Train 66596 is cancelled, so recommended train must be 66584 or 16212!
        assert rec["train_no"] in ("66584", "16212")
        assert "cancelled" in scan["recommendation_reason"].lower()


def test_watchdog_dispatch_via_daemon():
    """Verify that when watchdog fires, rail_daemon.step() detects and sends the Telegram alert."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.store.state_data["state"] = rail_daemon.STATE_MORNING_TRACKING

    # Trigger watchdog manually
    rail_tracker.watchdog.record_failure("66596", "Connection refused")
    alert = rail_tracker.watchdog.record_failure("66596", "Connection refused")
    assert alert is not None
    assert alert["triggered"] is True

    # Execute daemon step
    daemon.last_track_poll_time = 0.0  # Force tracking poll
    with patch("rail_tracker.scan_morning_commute_options") as mock_scan:
        mock_scan.return_value = {
            "options": [{"train_no": "66596", "train_name": "MEMU", "projected_departure": "08:25", "step_out_time": "08:15", "delay_mins": 0, "status": "VIABLE"}],
            "recommended_train": {"train_no": "66596", "train_name": "MEMU", "projected_departure": "08:25", "step_out_time": "08:15", "delay_mins": 0, "status": "VIABLE"},
            "rake_turnaround": {"incoming_rake_train": "66595", "rake_current_station": "HSRA", "rake_current_station_name": "HOSUR", "rake_delay_mins": 0},
        }
        weekday_morning = datetime(2026, 11, 16, 8, 0, 0, tzinfo=rail_daemon.IST_TZ)
        daemon.step(now=weekday_morning)

        # Bot must have dispatched the watchdog alert message!
        calls = [c[0][0] for c in daemon.bot.send_message.call_args_list]
        watchdog_msgs = [m for m in calls if "Watchdog Fail-Safe Triggered" in m]
        assert len(watchdog_msgs) >= 1
        assert "CRIS NTES" in watchdog_msgs[0]

    # Reset watchdog
    rail_tracker.watchdog.record_success()


def test_adaptive_polling_critical_window_persists_during_walk():
    """
    CRITICAL WINDOW FIX TEST:
    At 08:16 AM (after step-out 08:15 and before departure 08:25),
    determine_poll_interval must stay in POLL_TIER_CRITICAL (30s) so the user is actively tracked!
    """
    daemon = rail_daemon.RailDaemon()
    daemon.store.state_data["state"] = rail_daemon.STATE_MORNING_TRACKING
    daemon.store.state_data["morning_step_out_time"] = "08:15"
    daemon.store.state_data["morning_projected_dep"] = "08:25"

    # 1. 08:16 AM -> 1 minute after step-out, 9 minutes before departure -> CRITICAL
    assert daemon.determine_poll_interval("08:16") == rail_daemon.POLL_TIER_CRITICAL

    # 2. 08:24 AM -> 1 minute before departure -> CRITICAL
    assert daemon.determine_poll_interval("08:24") == rail_daemon.POLL_TIER_CRITICAL

    # 3. 08:28 AM -> 3 minutes after departure -> still in CRITICAL buffer
    assert daemon.determine_poll_interval("08:28") == rail_daemon.POLL_TIER_CRITICAL


def test_delay_decrease_train_made_up_time_alert():
    """Verify that when delay decreases, alert copy warns that departure moved earlier."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.store.state_data["state"] = rail_daemon.STATE_MORNING_TRACKING
    daemon.store.state_data["last_delay_reported"] = 20
    daemon.store.state_data["last_step_out_reported"] = "08:35"

    with patch("rail_tracker.scan_morning_commute_options") as mock_scan:
        mock_scan.return_value = {
            "options": [
                {
                    "train_no": "66596",
                    "train_name": "Hosur MEMU",
                    "projected_departure": "08:35",
                    "step_out_time": "08:25",
                    "dest_eta": "09:13",
                    "desk_eta": "09:43",
                    "delay_mins": 10,
                    "status": "VIABLE",
                }
            ],
            "recommended_train": {
                "train_no": "66596",
                "train_name": "Hosur MEMU",
                "projected_departure": "08:35",
                "step_out_time": "08:25",
                "dest_eta": "09:13",
                "desk_eta": "09:43",
                "delay_mins": 10,
                "status": "VIABLE",
            },
            "rake_turnaround": {
                "incoming_rake_train": "66595",
                "rake_current_station": "AEK",
                "rake_current_station_name": "ANEKAL ROAD",
                "rake_delay_mins": 10,
            },
        }

        # Delay dropped from 20 to 10 (made up 10 mins!)
        daemon.handle_morning_tracking("08:10")
        assert daemon.bot.send_message.called
        call_msg = daemon.bot.send_message.call_args[0][0]
        assert "made up *10 mins*" in call_msg
        assert "Prepare to leave sooner" in call_msg
        assert "extra" not in call_msg.lower()


def test_afternoon_tracking_switches_to_evening_tracking():
    """Tracking an evening train in the afternoon switches to EVENING_TRACKING, not MORNING_TRACKING."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.store.state_data["state"] = rail_daemon.STATE_MIDDAY_STANDBY

    # Track evening train 66585
    daemon.cmd_track("66585")
    assert daemon.store.state_data["evening_train"] == "66585"
    assert daemon.store.state_data["state"] == rail_daemon.STATE_EVENING_TRACKING
    assert daemon.store.state_data["morning_train"] == rail_tracker.MORNING_TRAIN_MEMU


def test_boarding_status_window():
    """At 08:22 AM (3 mins before 08:25 AM departure), status is BOARDING, not DEPARTED."""
    with patch("rail_tracker.inspect_rake_turnaround") as mock_rake, patch("rail_tracker.get_live_train_status") as mock_status:
        mock_rake.return_value = {
            "morning_train": "66596",
            "incoming_rake_train": "66595",
            "scheduled_hsra_departure": "08:25",
            "projected_hsra_departure": "08:25",
            "effective_delay_mins": 0,
            "revised_step_out_time": "08:15",
            "is_delayed": False,
            "rake_cancelled": False,
            "rake_current_station": "HSRA",
            "rake_current_station_name": "HOSUR",
            "delay_summary": "On time",
            "memu_status": {"stations": [{"code": "BLRR", "sta": "09:03", "eta": "09:03"}]},
        }

        mock_status.return_value = {
            "train_no": "16212",
            "current_station": "HSRA",
            "delay_minutes": 0,
            "stations": [{"code": "HSRA", "std": "08:20", "etd": "08:20", "has_departed": True}],
        }

        scan = rail_tracker.scan_morning_commute_options(reference_time="08:22")
        opt_66596 = next(o for o in scan["options"] if o["train_no"] == "66596")
        assert opt_66596["status"] == "BOARDING"
        assert scan["recommended_train"]["train_no"] == "66596"


def test_morning_prompt_strict_guard_at_midday():
    """CRITICAL TEST: Ensure handle_morning_prompt strictly refuses to fire at 12:29 PM (midday) or any non-morning time on weekdays."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.store.state_data["morning_prompt_sent"] = False

    weekday_dt = datetime(2026, 11, 16, 12, 29, 0, tzinfo=rail_daemon.IST_TZ)

    # 1. At 12:29 PM (the user's reported bug time), prompt must be strictly rejected
    daemon.handle_morning_prompt("12:29", now=weekday_dt)
    assert daemon.bot.send_message.call_count == 0, "Morning prompt must NEVER fire at 12:29 PM"
    assert daemon.store.state_data["state"] == rail_daemon.STATE_MIDDAY_STANDBY, "Must self-heal to MIDDAY_STANDBY"

    # 2. At 14:15 PM (afternoon), rejected and heals to EVENING_PROMPT
    daemon.handle_morning_prompt("14:15", now=datetime(2026, 11, 16, 14, 15, 0, tzinfo=rail_daemon.IST_TZ))
    assert daemon.bot.send_message.call_count == 0
    assert daemon.store.state_data["state"] == rail_daemon.STATE_EVENING_PROMPT

    # 3. At 18:00 PM (evening), rejected and heals to EVENING_TRACKING
    daemon.handle_morning_prompt("18:00", now=datetime(2026, 11, 16, 18, 0, 0, tzinfo=rail_daemon.IST_TZ))
    assert daemon.bot.send_message.call_count == 0
    assert daemon.store.state_data["state"] == rail_daemon.STATE_EVENING_TRACKING

    # 4. At 23:00 PM (late evening), rejected and heals to EVENING_TRACKING
    daemon.handle_morning_prompt("23:00", now=datetime(2026, 11, 16, 23, 0, 0, tzinfo=rail_daemon.IST_TZ))
    assert daemon.bot.send_message.call_count == 0
    assert daemon.store.state_data["state"] == rail_daemon.STATE_EVENING_TRACKING

    # 4b. At 23:45 PM (night past 23:30 cutoff), rejected and heals to NIGHT_SLEEP
    daemon.handle_morning_prompt("23:45", now=datetime(2026, 11, 16, 23, 45, 0, tzinfo=rail_daemon.IST_TZ))
    assert daemon.bot.send_message.call_count == 0
    assert daemon.store.state_data["state"] == rail_daemon.STATE_NIGHT_SLEEP

    # 5. At 07:00 AM (valid morning window on weekday), allowed to fire
    daemon.store.state_data["morning_prompt_sent"] = False
    with patch("rail_tracker.scan_morning_commute_options") as mock_scan:
        mock_scan.return_value = {
            "options": [{"train_no": "66596", "train_name": "MEMU", "scheduled_departure": "08:25", "projected_departure": "08:25", "dest_eta": "09:03", "delay_mins": 0, "is_delayed": False}],
            "recommended_train": {"train_no": "66596", "train_name": "Hosur MEMU"},
            "rake_turnaround": {"rake_current_station_name": "Yesvantpur Jn", "rake_delay_mins": 0},
            "recommendation_reason": "On time",
        }
        daemon.handle_morning_prompt("07:00", now=datetime(2026, 11, 16, 7, 0, 0, tzinfo=rail_daemon.IST_TZ))
        assert daemon.bot.send_message.call_count == 1
        assert daemon.store.state_data["morning_prompt_sent"] is True


def test_daemon_step_simulated_midday_heals_state():
    """Verify daemon.step() at 12:29 PM IST on a weekday transitions erroneous states to MIDDAY_STANDBY without firing morning prompt."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.bot.get_updates = MagicMock(return_value=[])
    daemon.store.state_data["state"] = rail_daemon.STATE_MORNING_PROMPT

    # Simulate 12:29 PM IST on a weekday (Monday Nov 16, 2026)
    simulated_midday = datetime(2026, 11, 16, 12, 29, 0, tzinfo=rail_daemon.IST_TZ)
    daemon.last_track_poll_time = 0.0

    daemon.step(now=simulated_midday)

    # State machine must auto-heal to MIDDAY_STANDBY and send zero messages
    assert daemon.store.state_data["state"] == rail_daemon.STATE_MIDDAY_STANDBY
    assert daemon.bot.send_message.call_count == 0


def test_cmd_track_at_midday_avoids_morning_tracking():
    """Verify tracking a morning train at 12:29 PM sets the train but preserves MIDDAY_STANDBY."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.store.state_data["state"] = rail_daemon.STATE_MIDDAY_STANDBY

    with patch("rail_daemon.get_ist_now") as mock_now:
        mock_now.return_value = datetime(2026, 11, 16, 12, 29, 0, tzinfo=rail_daemon.IST_TZ)
        daemon.cmd_track("66596")
        assert daemon.store.state_data["morning_train"] == "66596"
        assert daemon.store.state_data["state"] == rail_daemon.STATE_MIDDAY_STANDBY


def test_ist_timezone_conversion_from_utc():
    """Verify UTC 06:59 AM corresponds to IST 12:29 PM and prevents false morning trigger on UTC servers."""
    utc_dt = datetime(2026, 11, 15, 6, 59, 0, tzinfo=rail_daemon.timezone.utc)
    ist_dt = utc_dt.astimezone(rail_daemon.IST_TZ)
    assert ist_dt.strftime("%H:%M") == "12:29", "06:59 UTC must be 12:29 IST"


def test_morning_prompt_at_0935_heals_to_morning_tracking():
    """Verify handle_morning_prompt at 09:35 AM IST on weekday self-heals to MORNING_TRACKING without sending alert."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.store.state_data["morning_prompt_sent"] = False

    weekday_dt = datetime(2026, 11, 16, 9, 35, 0, tzinfo=rail_daemon.IST_TZ)
    daemon.handle_morning_prompt("09:35", now=weekday_dt)
    assert daemon.bot.send_message.call_count == 0
    assert daemon.store.state_data["state"] == rail_daemon.STATE_MORNING_TRACKING


def test_evening_prompt_and_tracking_guarded_at_midday():
    """Verify handle_evening_prompt and handle_evening_tracking reject execution at midday (12:29 PM)."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    weekday_dt = datetime(2026, 11, 16, 12, 29, 0, tzinfo=rail_daemon.IST_TZ)

    daemon.handle_evening_prompt("12:29", now=weekday_dt)
    assert daemon.bot.send_message.call_count == 0

    daemon.handle_evening_tracking("12:29", now=weekday_dt)
    assert daemon.bot.send_message.call_count == 0


def test_api_rail_status_ist_time():
    """Verify /api/rail/status returns current IST time regardless of local system timezone."""
    from fastapi.testclient import TestClient
    from api.index import app
    client = TestClient(app)

    with patch("api.index.get_ist_now") as mock_ist:
        mock_ist.return_value = datetime(2026, 11, 15, 12, 29, 0, tzinfo=rail_daemon.IST_TZ)
        res = client.get("/api/rail/status")
        assert res.status_code == 200
        data = res.json()
        assert data["current_time"] == "12:29"


# =============================================================================
# 12. WEEKEND REST & SECRET HYGIENE TESTS
# =============================================================================

def test_weekend_rest_state_transition():
    """Verify daemon.step() on Sunday/Saturday enters STATE_WEEKEND_REST and stays silent."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.bot.get_updates = MagicMock(return_value=[])
    daemon.store.state_data["state"] = rail_daemon.STATE_MORNING_PROMPT

    # Sunday, Nov 15, 2026 at 12:29 PM IST
    sunday_dt = datetime(2026, 11, 15, 12, 29, 0, tzinfo=rail_daemon.IST_TZ)
    daemon.last_track_poll_time = 0.0

    poll_interval = daemon.step(now=sunday_dt)

    assert daemon.store.state_data["state"] == rail_daemon.STATE_WEEKEND_REST
    assert daemon.bot.send_message.call_count == 0, "No notifications allowed on Sunday!"
    assert poll_interval == rail_daemon.POLL_TIER_STANDBY


def test_weekend_rest_suppresses_all_prompts_and_tracking():
    """Verify morning/evening prompts and tracking calls are strictly suppressed on weekends."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    sunday_dt = datetime(2026, 11, 15, 8, 0, 0, tzinfo=rail_daemon.IST_TZ)

    # 1. Morning prompt
    daemon.handle_morning_prompt("08:00", now=sunday_dt)
    assert daemon.bot.send_message.call_count == 0
    assert daemon.store.state_data["state"] == rail_daemon.STATE_WEEKEND_REST

    # 2. Morning tracking
    daemon.handle_morning_tracking("08:15", now=sunday_dt)
    assert daemon.bot.send_message.call_count == 0
    assert daemon.store.state_data["state"] == rail_daemon.STATE_WEEKEND_REST

    # 3. Evening prompt
    daemon.handle_evening_prompt("14:00", now=sunday_dt)
    assert daemon.bot.send_message.call_count == 0
    assert daemon.store.state_data["state"] == rail_daemon.STATE_WEEKEND_REST

    # 4. Evening tracking
    daemon.handle_evening_tracking("16:00", now=sunday_dt)
    assert daemon.bot.send_message.call_count == 0
    assert daemon.store.state_data["state"] == rail_daemon.STATE_WEEKEND_REST


def test_cmd_status_during_weekend_rest():
    """Verify /status during weekend rest clearly reports WEEKEND_REST with resume time."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.store.state_data["state"] = rail_daemon.STATE_WEEKEND_REST

    daemon.cmd_status()
    assert daemon.bot.send_message.call_count == 1
    call_text = daemon.bot.send_message.call_args[0][0]
    assert "Weekend Rest" in call_text
    assert "WEEKEND_REST" in call_text
    assert "Monday morning" in call_text


def test_cmd_reset_on_weekend():
    """Verify /reset on weekend initializes to STATE_WEEKEND_REST."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()

    with patch("rail_daemon.get_ist_now") as mock_now:
        mock_now.return_value = datetime(2026, 11, 15, 13, 0, 0, tzinfo=rail_daemon.IST_TZ)
        daemon.cmd_reset()
        assert daemon.store.state_data["state"] == rail_daemon.STATE_WEEKEND_REST
        assert "WEEKEND_REST" in daemon.bot.send_message.call_args[0][0]


def test_midday_morning_tracking_killswitch():
    """Ensure handle_morning_tracking at >= 09:40 strictly marks completed and transitions to MIDDAY_STANDBY."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.store.state_data["state"] = rail_daemon.STATE_MORNING_TRACKING
    weekday_midday = datetime(2026, 11, 16, 13, 0, 0, tzinfo=rail_daemon.IST_TZ)

    daemon.handle_morning_tracking("13:00", now=weekday_midday)
    assert daemon.store.state_data["morning_completed"] is True
    assert daemon.store.state_data["state"] == rail_daemon.STATE_MIDDAY_STANDBY
    assert daemon.bot.send_message.call_count == 0


def test_secrets_hygiene_no_hardcoded_tokens_in_code():
    """CRITICAL SECURITY TEST: Ensure no Telegram bot tokens are hardcoded in source code."""
    assert rail_daemon.DEFAULT_BOT_TOKEN == "", "DEFAULT_BOT_TOKEN must be empty string in version control"

    repo_files = [
        os.path.join(root_dir, "rail_daemon.py"),
        os.path.join(root_dir, "rail_tracker.py"),
        os.path.join(root_dir, "MEMORY.md"),
        os.path.join(root_dir, "RAIL_COMMUTE_README.md"),
    ]

    import re
    # Match any exposed bot token: 9-11 digits followed by colon and 35 alphanumeric/hyphen chars
    token_pattern = re.compile(r"\b\d{9,11}:[A-Za-z0-9_-]{35}\b")

    for file_path in repo_files:
        if os.path.exists(file_path):
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()
                matches = token_pattern.findall(content)
                assert len(matches) == 0, f"Exposed token found in {file_path}: {matches}"


def test_monday_morning_boundary_transition_0644_to_0645():
    """Verify clean Monday morning transition from NIGHT_SLEEP directly into MORNING_PROMPT at 06:45 AM."""
    import time
    rail_tracker.watchdog.reset()
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.bot.get_updates = MagicMock(return_value=[])

    # 1. Monday at 06:44 AM (window not yet opened)
    monday_0644 = datetime(2026, 11, 16, 6, 44, 0, tzinfo=rail_daemon.IST_TZ)
    daemon.store.state_data["date"] = "2026-11-16"
    daemon.store.state_data["state"] = rail_daemon.STATE_NIGHT_SLEEP
    daemon.store.state_data["morning_prompt_sent"] = False
    daemon.last_track_poll_time = time.time() - 30

    interval_0644 = daemon.step(now=monday_0644)
    assert daemon.store.state_data["state"] == rail_daemon.STATE_NIGHT_SLEEP
    assert daemon.store.state_data["morning_prompt_sent"] is False
    assert daemon.bot.send_message.call_count == 0

    # 2. Monday at 06:45 AM (window opens!)
    monday_0645 = datetime(2026, 11, 16, 6, 45, 0, tzinfo=rail_daemon.IST_TZ)
    interval_0645 = daemon.step(now=monday_0645)

    assert daemon.store.state_data["state"] == rail_daemon.STATE_MORNING_PROMPT
    assert daemon.store.state_data["morning_prompt_sent"] is True, "Morning prompt must fire immediately at 06:45"
    assert daemon.bot.send_message.call_count == 1
    call_text = daemon.bot.send_message.call_args[0][0]
    assert "Good Morning Sriram" in call_text


def test_weekend_guards_when_now_is_none():
    """Verify weekend suppression works in daemon.step() when now argument is omitted (now=None)."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.bot.get_updates = MagicMock(return_value=[])
    sunday_dt = datetime(2026, 11, 15, 8, 30, 0, tzinfo=rail_daemon.IST_TZ)

    with patch("rail_daemon.get_ist_now", return_value=sunday_dt):
        poll = daemon.step() # No now argument provided!
        assert daemon.bot.send_message.call_count == 0
        assert daemon.store.state_data["state"] == rail_daemon.STATE_WEEKEND_REST
        assert poll == rail_daemon.POLL_TIER_STANDBY


def test_api_rail_status_enforces_weekend_rest():
    """Verify /api/rail/status strictly returns WEEKEND_REST on Saturday/Sunday even if cached state was weekday."""
    import asyncio
    from api.index import api_rail_status

    sunday_dt = datetime(2026, 11, 15, 12, 0, 0, tzinfo=rail_daemon.IST_TZ)
    with patch("api.index.get_ist_now", return_value=sunday_dt):
        with patch("api.index._fetch_supabase_commute_state", return_value={"date": "2026-11-15", "state": "MIDDAY_STANDBY"}):
            resp = asyncio.run(api_rail_status())
            import json
            data = json.loads(resp.body.decode("utf-8"))
            assert data["state"] == "WEEKEND_REST"


def test_minutes_difference_midnight_wraparound():
    """Verify minutes_difference handles day wraparounds across midnight cleanly and preserves wide daytime intervals."""
    # Crossing midnight forward (e.g. late night train arriving after midnight)
    assert rail_tracker.minutes_difference("23:50", "00:20") == 30
    assert rail_tracker.minutes_difference("23:30", "00:15") == 45
    assert rail_tracker.minutes_difference("22:50", "00:10") == 80

    # Crossing midnight backward
    assert rail_tracker.minutes_difference("00:20", "23:50") == -30
    assert rail_tracker.minutes_difference("00:15", "23:30") == -45

    # Same day normal differences
    assert rail_tracker.minutes_difference("08:15", "08:25") == 10
    assert rail_tracker.minutes_difference("08:25", "08:15") == -10

    # Wide daytime spans (>12 hours) must NOT be inverted to negative
    assert rail_tracker.minutes_difference("08:00", "21:15") == 795
    assert rail_tracker.minutes_difference("06:45", "22:00") == 915
    assert rail_tracker.minutes_difference("07:00", "20:00") == 780


def test_station_code_alias_resolution():
    """Verify STATION_CODE_ALIASES resolves long or colloquial station names to official IR codes."""
    raw_entry = {"SC": "", "SN": "Belandur Road", "STA": "08:59", "STD": "09:00"}
    norm = rail_tracker.normalize_station_entry(raw_entry)
    assert norm["code"] == "BLRR"

    raw_entry_crlm = {"SC": "CARMELARAM", "SN": "Carmelaram", "STA": "08:52", "STD": "08:53"}
    norm_crlm = rail_tracker.normalize_station_entry(raw_entry_crlm)
    assert norm_crlm["code"] == "CRLM"

    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.cmd_station("bellandur")
    assert daemon.bot.send_message.called
    msg = daemon.bot.send_message.call_args[0][0]
    assert "Station Timetable: BLRR" in msg


def test_extreme_delay_past_cutoff_triggers_bike_or_wfh_warning():
    """When all morning trains are delayed past 11:30 AM desk cutoff, generate urgent warning."""
    with patch("rail_tracker.inspect_rake_turnaround") as mock_rake, patch("rail_tracker.get_live_train_status") as mock_status:
        mock_rake.return_value = {
            "morning_train": "66596",
            "incoming_rake_train": "66595",
            "scheduled_hsra_departure": "08:25",
            "projected_hsra_departure": "11:15",
            "effective_delay_mins": 170,
            "revised_step_out_time": "11:05",
            "is_delayed": True,
            "rake_cancelled": False,
            "rake_current_station": "BAND",
            "rake_current_station_name": "BANASWADI",
            "delay_summary": "170m delay",
            "memu_status": {"stations": [{"code": "BLRR", "sta": "09:03", "eta": "11:53"}]},
        }
        mock_status.side_effect = lambda t, d=None: {
            "66584": {
                "train_no": "66584",
                "train_name": "Dharmapuri MEMU",
                "current_station": "DPJ",
                "delay_minutes": 250,
                "stations": [
                    {"code": "HSRA", "sta": "07:05", "std": "07:07", "eta": "11:35", "etd": "11:37", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "07:51", "std": "07:52", "eta": "12:15", "etd": "12:16", "has_arrived": False, "has_departed": False},
                ],
            },
            "16212": {
                "train_no": "16212",
                "train_name": "Salem Express",
                "current_station": "SA",
                "delay_minutes": 200,
                "stations": [
                    {"code": "HSRA", "sta": "08:18", "std": "08:20", "eta": "11:40", "etd": "11:42", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "08:59", "std": "09:00", "eta": "12:20", "etd": "12:21", "has_arrived": False, "has_departed": False},
                ],
            },
        }[t]

        scan = rail_tracker.scan_morning_commute_options(reference_time="08:00")
        assert "WARNING: Severe delays" in scan["recommendation_reason"]
        assert "Bike / Cab" in scan["recommendation_reason"]
        assert "WFH" in scan["recommendation_reason"]


def test_telegram_client_markdown_resilience_retry():
    """Verify TelegramClient automatically retries sending as plain text when Markdown parsing fails."""
    import io
    import urllib.error

    client = rail_daemon.TelegramClient("test_token", "123456")

    error_resp = urllib.error.HTTPError(
        url="https://api.telegram.org/bottest_token/sendMessage",
        code=400,
        msg="Bad Request: can't parse entities in message text",
        hdrs={},
        fp=io.BytesIO(b'{"ok": false, "description": "Bad Request: can\'t parse entities"}'),
    )

    success_resp = MagicMock()
    success_resp.read.return_value = json.dumps({"ok": True, "result": {"message_id": 999}}).encode("utf-8")
    success_resp.__enter__.return_value = success_resp

    with patch.object(rail_daemon.TelegramClient, "send_message", rail_daemon.TelegramClient._real_send_message):
        with patch("urllib.request.urlopen", side_effect=[error_resp, success_resp]) as mock_urlopen:
            res = client.send_message("Unclosed *markdown test [with error", parse_mode="Markdown", is_direct_reply=True)
            assert res is not None
            assert res.get("message_id") == 999
            assert mock_urlopen.call_count == 2
            first_payload = json.loads(mock_urlopen.call_args_list[0][0][0].data.decode("utf-8"))
            second_payload = json.loads(mock_urlopen.call_args_list[1][0][0].data.decode("utf-8"))
            assert first_payload.get("parse_mode") == "Markdown"
            assert "parse_mode" not in second_payload


def test_api_rail_action_smart_direction_and_reset():
    """Verify /api/rail/action correctly tracks evening trains during midday and initializes reset state."""
    import asyncio
    from api.index import api_rail_action
    from starlette.requests import Request

    async def _run():
        scope = {"type": "http", "method": "POST", "headers": []}

        # 1. Select evening train 16232 at 16:00
        req_16232 = Request(scope)
        req_16232._json = {"action": "select_train", "train_no": "16232"}
        with patch("api.index.get_ist_now", return_value=datetime(2026, 11, 16, 16, 0, 0, tzinfo=rail_daemon.IST_TZ)):
            resp = await api_rail_action(req_16232)
            data = json.loads(resp.body.decode("utf-8"))
            assert data["state"]["state"] == rail_daemon.STATE_EVENING_TRACKING
            assert data["state"]["evening_train"] == "16232"

        # 2. Reset at 08:30 AM should initialize to MORNING_TRACKING, not NIGHT_SLEEP
        req_reset = Request(scope)
        req_reset._json = {"action": "reset"}
        with patch("api.index.get_ist_now", return_value=datetime(2026, 11, 16, 8, 30, 0, tzinfo=rail_daemon.IST_TZ)):
            resp = await api_rail_action(req_reset)
            data = json.loads(resp.body.decode("utf-8"))
            assert data["state"]["state"] == rail_daemon.STATE_MORNING_TRACKING

    asyncio.run(_run())


def test_scan_morning_commute_effective_delay_flag():
    """Verify Train 16212 sets is_delayed=True and correct delay note when physical transit lag applies."""
    with patch("rail_tracker.inspect_rake_turnaround") as mock_rake, patch("rail_tracker.get_live_train_status") as mock_status:
        mock_rake.return_value = {
            "morning_train": "66596",
            "incoming_rake_train": "66595",
            "scheduled_hsra_departure": "08:25",
            "projected_hsra_departure": "08:25",
            "effective_delay_mins": 0,
            "revised_step_out_time": "08:15",
            "is_delayed": False,
            "rake_cancelled": False,
            "rake_current_station": "HSRA",
            "rake_current_station_name": "HOSUR",
            "delay_summary": "On time",
            "memu_status": {"stations": [{"code": "BLRR", "sta": "09:03", "eta": "09:03"}]},
        }
        mock_status.side_effect = lambda t, d=None: {
            "66584": {
                "train_no": "66584",
                "train_name": "Dharmapuri MEMU",
                "current_station": "HSRA",
                "delay_minutes": 0,
                "stations": [
                    {"code": "HSRA", "sta": "07:05", "std": "07:07", "eta": "07:05", "etd": "07:07", "has_arrived": True, "has_departed": True},
                    {"code": "BLRR", "sta": "07:51", "std": "07:52", "eta": "07:51", "etd": "07:52", "has_arrived": True, "has_departed": True},
                ],
            },
            "16212": {
                "train_no": "16212",
                "train_name": "Salem Express",
                # Train reported 0 delay by NTES, but is physically still at DPJ (50m from Hosur) at 08:00 AM
                "current_station": "DPJ",
                "current_station_name": "DHARMAPURI",
                "delay_minutes": 0,
                "stations": [
                    {"code": "HSRA", "sta": "08:18", "std": "08:20", "eta": "08:18", "etd": "08:20", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "08:59", "std": "09:00", "eta": "08:59", "etd": "09:00", "has_arrived": False, "has_departed": False},
                ],
            },
        }[t]

        scan = rail_tracker.scan_morning_commute_options(reference_time="08:00")
        exp_opt = next(o for o in scan["options"] if o["train_no"] == "16212")
        # Physical transit: 08:00 + 50m + 2m buffer = 08:52 departure -> +32m delay vs 08:20 schedule
        assert exp_opt["is_delayed"] is True
        assert exp_opt["effective_delay_mins"] == 32
        assert "Delay: 32m" in exp_opt["details"]


def test_rail_daemon_evening_tracking_extended_to_2330():
    """Verify evening tracking remains active past 22:30 up to 23:30 to cover late trains (e.g. 16236)."""
    import tempfile
    import uuid
    daemon = rail_daemon.RailDaemon(store=rail_daemon.CommuteStateStore(file_path=os.path.join(tempfile.gettempdir(), f"test_ev_{uuid.uuid4().hex}.json")))
    daemon.bot.send_message = MagicMock()

    # 1. At 22:45 IST on a weekday (Monday), state should remain EVENING_TRACKING, not NIGHT_SLEEP
    now_2245 = datetime(2026, 11, 16, 22, 45, 0, tzinfo=rail_daemon.IST_TZ)
    daemon.store.state_data["state"] = rail_daemon.STATE_EVENING_TRACKING
    daemon.store.state_data["date"] = "2026-11-16"
    daemon.store.state_data["evening_train"] = "16236"
    with patch("rail_tracker.get_live_train_status") as mock_status:
        mock_status.return_value = {
            "train_no": "16236",
            "current_station": "CRLM",
            "delay_minutes": 10,
            "stations": [
                {"code": "CRLM", "sta": "21:50", "eta": "22:00", "has_departed": False},
                {"code": "HSRA", "sta": "22:50", "eta": "23:00", "has_departed": False},
            ],
        }
        interval = daemon.step(now=now_2245)
        assert daemon.store.state_data["state"] == rail_daemon.STATE_EVENING_TRACKING

    # 2. At 23:35 IST, state cleanly transitions to STATE_NIGHT_SLEEP
    now_2335 = datetime(2026, 11, 16, 23, 35, 0, tzinfo=rail_daemon.IST_TZ)
    interval_night = daemon.step(now=now_2335)
    assert daemon.store.state_data["state"] == rail_daemon.STATE_NIGHT_SLEEP
    assert interval_night == rail_daemon.POLL_TIER_HIBERNATE


# =============================================================================
# BACKTEST VERIFICATION SUITE: 8 COMPREHENSIVE DEFECT AUDIT PATCHES
# =============================================================================

def test_patch3_minutes_difference_overnight_and_wide_spans():
    """Verify minutes_difference overnight wrap and wide daytime intervals."""
    # 1. Midnight forward
    assert rail_tracker.minutes_difference("23:50", "00:20") == 30
    # 2. Midnight reverse
    assert rail_tracker.minutes_difference("00:20", "23:50") == -30
    # 3. Wide daytime span: 04:00 to 20:00 must be +960 mins, NOT -480 mins
    assert rail_tracker.minutes_difference("04:00", "20:00") == 960
    assert rail_tracker.minutes_difference("03:00", "22:00") == 1140
    # 4. Wide overnight span: 00:15 to 23:45 is -30 mins (yesterday's train)
    assert rail_tracker.minutes_difference("00:15", "23:45") == -30


def test_patch1_scan_morning_commute_two_stage_tiering():
    """Verify 2-Stage Tiering: Tier 1 (<= 11:30), Tier 2 (<= 12:00), and Fallback to earliest arrival."""
    # Scenario A: Tier 1 (all trains reach desk before 11:30 AM cutoff)
    with patch("rail_tracker.inspect_rake_turnaround") as mock_rake, patch("rail_tracker.get_live_train_status") as mock_status:
        mock_rake.return_value = {
            "morning_train": "66596",
            "incoming_rake_train": "66595",
            "scheduled_hsra_departure": "08:25",
            "projected_hsra_departure": "08:25",
            "effective_delay_mins": 0,
            "revised_step_out_time": "08:15",
            "is_delayed": False,
            "rake_cancelled": False,
            "rake_current_station": "HSRA",
            "rake_current_station_name": "HOSUR",
            "delay_summary": "On time",
            "memu_has_departed": False,
            "memu_status": {"stations": [{"code": "BLRR", "sta": "09:03", "eta": "09:03"}]},
        }
        mock_status.side_effect = lambda t, d=None: {
            "66584": {
                "train_no": "66584",
                "train_name": "Dharmapuri MEMU",
                "current_station": "HSRA",
                "delay_minutes": 0,
                "stations": [
                    {"code": "HSRA", "sta": "07:05", "std": "07:07", "eta": "07:05", "etd": "07:07", "has_arrived": True, "has_departed": True},
                    {"code": "BLRR", "sta": "07:51", "std": "07:52", "eta": "07:51", "etd": "07:52", "has_arrived": True, "has_departed": True},
                ],
            },
            "16212": {
                "train_no": "16212",
                "train_name": "Salem Express",
                "current_station": "HSRA",
                "delay_minutes": 0,
                "stations": [
                    {"code": "HSRA", "sta": "08:18", "std": "08:20", "eta": "08:18", "etd": "08:20", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "08:59", "std": "09:00", "eta": "08:59", "etd": "09:00", "has_arrived": False, "has_departed": False},
                ],
            },
        }[t]

        scan = rail_tracker.scan_morning_commute_options(reference_time="08:00")
        # 66596 departs 08:25 (desk 09:33), 16212 departs 08:20 (desk 09:29) -> 66596 is latest departure in Tier 1
        assert scan["recommended_train"]["train_no"] == "66596"
        assert "comfortably ahead of your 12:00 PM shift cutoff" in scan["recommendation_reason"]

    # Scenario B: Tier 2 (delays breach 11:30 buffer, but trains arrive before 12:00 PM hard start)
    with patch("rail_tracker.inspect_rake_turnaround") as mock_rake, patch("rail_tracker.get_live_train_status") as mock_status:
        mock_rake.return_value = {
            "morning_train": "66596",
            "incoming_rake_train": "66595",
            "scheduled_hsra_departure": "08:25",
            "projected_hsra_departure": "10:30",
            "effective_delay_mins": 125,
            "revised_step_out_time": "10:20",
            "is_delayed": True,
            "rake_cancelled": False,
            "rake_current_station": "CRLM",
            "rake_current_station_name": "CARMELARAM",
            "delay_summary": "Delayed",
            "memu_has_departed": False,
            # Desk ETA = 11:08 + 30 = 11:38 AM (Tier 2: > 11:30, <= 12:00)
            "memu_status": {"stations": [{"code": "BLRR", "sta": "09:03", "eta": "11:08"}]},
        }
        mock_status.side_effect = lambda t, d=None: {
            "66584": {
                "train_no": "66584",
                "train_name": "Dharmapuri MEMU",
                "current_station": "HSRA",
                "delay_minutes": 200,
                # Desk ETA = 11:15 + 30 = 11:45 AM (Tier 2: > 11:30, <= 12:00)
                "stations": [
                    {"code": "HSRA", "sta": "07:05", "std": "07:07", "eta": "10:25", "etd": "10:27", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "07:51", "std": "07:52", "eta": "11:15", "etd": "11:16", "has_arrived": False, "has_departed": False},
                ],
            },
            "16212": {
                "train_no": "16212",
                "train_name": "Salem Express",
                "current_station": "DPJ",
                "delay_minutes": 180,
                # Desk ETA = 11:20 + 30 = 11:50 AM (Tier 2: > 11:30, <= 12:00)
                "stations": [
                    {"code": "HSRA", "sta": "08:18", "std": "08:20", "eta": "10:35", "etd": "10:37", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "08:59", "std": "09:00", "eta": "11:20", "etd": "11:21", "has_arrived": False, "has_departed": False},
                ],
            },
        }[t]

        scan = rail_tracker.scan_morning_commute_options(reference_time="08:00")
        # All 3 trains in Tier 2; latest departure is 16212 at 10:37 AM
        assert scan["recommended_train"]["train_no"] == "16212"
        assert "CAUTION: Corridor delays have breached the 11:30 AM buffer" in scan["recommendation_reason"]
        assert "reaching before your 12:00 PM shift start" in scan["recommendation_reason"]

    # Scenario C: Severe delays past 12:00 PM -> selects earliest arrival
    with patch("rail_tracker.inspect_rake_turnaround") as mock_rake, patch("rail_tracker.get_live_train_status") as mock_status:
        mock_rake.return_value = {
            "morning_train": "66596",
            "incoming_rake_train": "66595",
            "scheduled_hsra_departure": "08:25",
            "projected_hsra_departure": "11:45",
            "effective_delay_mins": 200,
            "revised_step_out_time": "11:35",
            "is_delayed": True,
            "rake_cancelled": False,
            "rake_current_station": "CRLM",
            "rake_current_station_name": "CARMELARAM",
            "delay_summary": "Severe delay",
            "memu_has_departed": False,
            # Desk ETA = 12:23 PM (past 12:00 PM)
            "memu_status": {"stations": [{"code": "BLRR", "sta": "09:03", "eta": "11:53"}]},
        }
        mock_status.side_effect = lambda t, d=None: {
            "66584": {
                "train_no": "66584",
                "train_name": "Dharmapuri MEMU",
                "current_station": "DPJ",
                "delay_minutes": 250,
                # Desk ETA = 12:45 PM
                "stations": [
                    {"code": "HSRA", "sta": "07:05", "std": "07:07", "eta": "11:35", "etd": "11:37", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "07:51", "std": "07:52", "eta": "12:15", "etd": "12:16", "has_arrived": False, "has_departed": False},
                ],
            },
            "16212": {
                "train_no": "16212",
                "train_name": "Salem Express",
                "current_station": "SA",
                "delay_minutes": 200,
                # Desk ETA = 12:50 PM
                "stations": [
                    {"code": "HSRA", "sta": "08:18", "std": "08:20", "eta": "11:40", "etd": "11:42", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "08:59", "std": "09:00", "eta": "12:20", "etd": "12:21", "has_arrived": False, "has_departed": False},
                ],
            },
        }[t]

        scan = rail_tracker.scan_morning_commute_options(reference_time="08:00")
        # Must pick 16212 (earliest arriving among severe delay options)
        assert scan["recommended_train"]["train_no"] == "16212"
        assert "WARNING: Severe delays across all corridor trains" in scan["recommendation_reason"]
        assert "Bike / Cab" in scan["recommendation_reason"]


def test_patch2_train_16212_no_time_machine_destination_eta():
    """Verify Train 16212 computes dest_eta using exp_effective_delay, preventing time machine arrivals."""
    with patch("rail_tracker.inspect_rake_turnaround") as mock_rake, patch("rail_tracker.get_live_train_status") as mock_status:
        mock_rake.return_value = {
            "morning_train": "66596",
            "incoming_rake_train": "66595",
            "scheduled_hsra_departure": "08:25",
            "projected_hsra_departure": "08:25",
            "effective_delay_mins": 0,
            "revised_step_out_time": "08:15",
            "is_delayed": False,
            "rake_cancelled": False,
            "rake_current_station": "HSRA",
            "rake_current_station_name": "HOSUR",
            "delay_summary": "On time",
            "memu_has_departed": False,
            "memu_status": {"stations": [{"code": "BLRR", "sta": "09:03", "eta": "09:03"}]},
        }
        mock_status.side_effect = lambda t, d=None: {
            "66584": {
                "train_no": "66584",
                "train_name": "Dharmapuri MEMU",
                "current_station": "HSRA",
                "delay_minutes": 0,
                "stations": [
                    {"code": "HSRA", "sta": "07:05", "std": "07:07", "eta": "07:05", "etd": "07:07", "has_arrived": True, "has_departed": True},
                    {"code": "BLRR", "sta": "07:51", "std": "07:52", "eta": "07:51", "etd": "07:52", "has_arrived": True, "has_departed": True},
                ],
            },
            "16212": {
                "train_no": "16212",
                "train_name": "Salem Express",
                # Upstream delay reported as 0, but train is physically at DPJ at 08:00 AM
                # Transit: 50m + 2m = 52m -> Projected Hosur Dep: 08:52 AM -> Effective Delay: +32m
                "current_station": "DPJ",
                "current_station_name": "DHARMAPURI",
                "delay_minutes": 0,
                "stations": [
                    {"code": "HSRA", "sta": "08:18", "std": "08:20", "eta": "08:18", "etd": "08:20", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "08:59", "std": "09:00", "eta": "08:59", "etd": "09:00", "has_arrived": False, "has_departed": False},
                ],
            },
        }[t]

        scan = rail_tracker.scan_morning_commute_options(reference_time="08:00")
        exp_opt = next(o for o in scan["options"] if o["train_no"] == "16212")

        # Projected departure: 08:52 AM
        assert exp_opt["projected_departure"] == "08:52"
        # Destination ETA at BLRR must be 08:59 + 32m = 09:31 AM (NOT 08:59 AM!)
        assert exp_opt["dest_eta"] == "09:31"
        assert exp_opt["dest_eta"] > exp_opt["projected_departure"], "Arrival must occur AFTER departure!"
        # Desk ETA = 09:31 + 30m = 10:01 AM
        assert exp_opt["desk_eta"] == "10:01"


def test_patch4_safe_etd_resolution_none_and_whitespace():
    """Verify safe etd resolution handles None, whitespace, and 'Destination' without crashing."""
    with patch("rail_tracker.inspect_rake_turnaround") as mock_rake, patch("rail_tracker.get_live_train_status") as mock_status:
        mock_rake.return_value = {
            "morning_train": "66596",
            "incoming_rake_train": "66595",
            "scheduled_hsra_departure": "08:25",
            "projected_hsra_departure": "08:35",
            "effective_delay_mins": 10,
            "revised_step_out_time": "08:25",
            "is_delayed": True,
            "rake_cancelled": False,
            "rake_current_station": "HSRA",
            "rake_current_station_name": "HOSUR",
            "delay_summary": "Turnaround delay",
            "memu_has_departed": False,
            "memu_status": {"stations": [{"code": "BLRR", "sta": "09:03", "eta": "09:13"}]},
        }
        mock_status.side_effect = lambda t, d=None: {
            "66584": {
                "train_no": "66584",
                "train_name": "Dharmapuri MEMU",
                "current_station": "HSRA",
                "delay_minutes": 15,
                "stations": [
                    # etd is explicitly None
                    {"code": "HSRA", "sta": "07:05", "std": "07:07", "eta": "07:20", "etd": None, "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "07:51", "std": "07:52", "eta": "08:06", "etd": None, "has_arrived": False, "has_departed": False},
                ],
            },
            "16212": {
                "train_no": "16212",
                "train_name": "Salem Express",
                "current_station": "HSRA",
                "delay_minutes": 20,
                "stations": [
                    # etd is whitespace
                    {"code": "HSRA", "sta": "08:18", "std": "08:20", "eta": "08:38", "etd": "   ", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "08:59", "std": "09:00", "eta": "09:19", "etd": "Destination", "has_arrived": False, "has_departed": False},
                ],
            },
        }[t]

        scan = rail_tracker.scan_morning_commute_options(reference_time="07:00")
        memu2 = next(o for o in scan["options"] if o["train_no"] == "66584")
        exp = next(o for o in scan["options"] if o["train_no"] == "16212")

        # 07:07 + 15m = 07:22
        assert memu2["projected_departure"] == "07:22"
        # 08:20 + 20m = 08:40
        assert exp["projected_departure"] == "08:40"


def test_patch5_train_66596_has_departed_flag():
    """Verify Train 66596 marks has_departed and sets DEPARTED status when it leaves Hosur."""
    with patch("rail_tracker.inspect_rake_turnaround") as mock_rake, patch("rail_tracker.get_live_train_status") as mock_status:
        mock_rake.return_value = {
            "morning_train": "66596",
            "incoming_rake_train": "66595",
            "scheduled_hsra_departure": "08:25",
            "projected_hsra_departure": "08:25",
            "effective_delay_mins": 0,
            "revised_step_out_time": "08:15",
            "is_delayed": False,
            "rake_cancelled": False,
            "rake_current_station": "AEK",
            "rake_current_station_name": "ANEKAL ROAD",
            "delay_summary": "Departed Hosur",
            "memu_has_departed": True,
            "memu_status": {"stations": [{"code": "BLRR", "sta": "09:03", "eta": "09:03"}]},
        }
        mock_status.side_effect = lambda t, d=None: {
            "66584": {
                "train_no": "66584",
                "train_name": "Dharmapuri MEMU",
                "current_station": "BLRR",
                "delay_minutes": 0,
                "stations": [
                    {"code": "HSRA", "sta": "07:05", "std": "07:07", "eta": "07:05", "etd": "07:07", "has_arrived": True, "has_departed": True},
                ],
            },
            "16212": {
                "train_no": "16212",
                "train_name": "Salem Express",
                "current_station": "HSRA",
                "delay_minutes": 0,
                "stations": [
                    {"code": "HSRA", "sta": "08:18", "std": "08:20", "eta": "08:30", "etd": "08:32", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "08:59", "std": "09:00", "eta": "09:11", "etd": "09:12", "has_arrived": False, "has_departed": False},
                ],
            },
        }[t]

        scan = rail_tracker.scan_morning_commute_options(reference_time="08:28")
        memu_opt = next(o for o in scan["options"] if o["train_no"] == "66596")
        assert memu_opt["status"] == "DEPARTED"
        # Since 66596 departed, recommended train must be 16212
        assert scan["recommended_train"]["train_no"] == "16212"


def test_patch6_api_overnight_default_and_reached_action():
    """Verify API overnight status defaults to NIGHT_SLEEP and evening reached transitions to HIBERNATION."""
    import asyncio
    from api.index import _build_offline_rail_status, api_rail_action

    # 1. Overnight offline status defaults to NIGHT_SLEEP
    st_0200 = _build_offline_rail_status("02:00", {})
    assert st_0200["state"] == "NIGHT_SLEEP"

    st_2345 = _build_offline_rail_status("23:45", {})
    assert st_2345["state"] == "NIGHT_SLEEP"

    # 2. Daytime offline status defaults to STANDBY
    st_1200 = _build_offline_rail_status("12:00", {})
    assert st_1200["state"] == "STANDBY"

    # 3. Action reached in the evening transitions to HIBERNATION
    async def _test_actions():
        from unittest.mock import AsyncMock
        # Mock request for evening reached
        mock_req_evening = MagicMock()
        mock_req_evening.json = AsyncMock(return_value={"action": "reached"})
        with patch("api.index.get_ist_now") as mock_now, patch("api.index._fetch_supabase_commute_state", return_value={"state": "EVENING_TRACKING"}):
            mock_now.return_value = datetime(2026, 11, 16, 20, 0, 0, tzinfo=rail_daemon.IST_TZ)
            resp = await api_rail_action(mock_req_evening)
            body = json.loads(resp.body.decode("utf-8"))
            assert body["state"]["state"] == rail_daemon.STATE_HIBERNATION
            assert body["state"]["evening_completed"] is True
            assert "Evening commute completed" in body["message"]

        # Mock request for morning reached
        mock_req_morning = MagicMock()
        mock_req_morning.json = AsyncMock(return_value={"action": "reached"})
        with patch("api.index.get_ist_now") as mock_now, patch("api.index._fetch_supabase_commute_state", return_value={"state": "MORNING_TRACKING"}):
            mock_now.return_value = datetime(2026, 11, 16, 9, 15, 0, tzinfo=rail_daemon.IST_TZ)
            resp = await api_rail_action(mock_req_morning)
            body = json.loads(resp.body.decode("utf-8"))
            assert body["state"]["state"] == rail_daemon.STATE_MIDDAY_STANDBY
            assert body["state"]["morning_completed"] is True

    asyncio.run(_test_actions())


def test_patch7_telegram_action_stay_handler_and_milestones():
    """Verify action:stay transitions daemon to STATE_HIBERNATION and milestone_station is set."""
    # 1. Timetable milestones
    assert rail_tracker.CORRIDOR_SCHEDULES["66585"]["milestone_station"] == "BAND"
    assert rail_tracker.CORRIDOR_SCHEDULES["66583"]["milestone_station"] == "BNC"

    # 2. Daemon telegram action:stay
    import tempfile
    import uuid
    daemon = rail_daemon.RailDaemon(store=rail_daemon.CommuteStateStore(file_path=os.path.join(tempfile.gettempdir(), f"test_stay_{uuid.uuid4().hex}.json")))
    daemon.bot.send_message = MagicMock()
    daemon.bot.answer_callback = MagicMock()

    stay_update = {
        "update_id": 9999,
        "callback_query": {
            "id": "cb_stay_1",
            "data": "action:stay",
            "message": {"chat": {"id": 123456}},
        },
    }
    with patch.object(daemon.bot, "get_updates", return_value=[stay_update]):
        daemon.process_telegram_updates()
        assert daemon.store.state_data["state"] == rail_daemon.STATE_HIBERNATION
        assert daemon.bot.send_message.call_count == 1
        msg = daemon.bot.send_message.call_args[0][0]
        assert "Staying late confirmed" in msg


def test_patch8_supabase_sync_safe_dict_access_with_empty_state(guard_supabase_sync, monkeypatch):
    """Verify _sync_to_supabase does not raise KeyError when state_data has missing or empty keys."""
    import tempfile
    import uuid

    store = rail_daemon.CommuteStateStore(file_path=os.path.join(tempfile.gettempdir(), f"test_sb_{uuid.uuid4().hex}.json"))
    store.state_data = {}  # Empty state dict

    mock_url = MagicMock()
    monkeypatch.setattr(rail_daemon, "SUPABASE_URL", "https://mock.supabase.co")
    monkeypatch.setattr(rail_daemon, "SUPABASE_KEY", "mock_key")
    monkeypatch.setattr(rail_daemon.urllib.request, "urlopen", mock_url)

    # Invoke the actual _sync_to_supabase implementation saved on the guard fixture
    guard_supabase_sync._original(store)
    assert mock_url.call_count == 1
    req = mock_url.call_args[0][0]
    payload = json.loads(req.data.decode("utf-8"))
    assert payload["morning_train"] == "66596"
    assert payload["state"] == rail_daemon.STATE_MIDDAY_STANDBY
    assert payload["morning_status"] == "ACTIVE"


# =============================================================================
# EXTENDED AUDIT BACKTESTS: TIME NORMALIZATION, TIE-BREAKING, AND SAFE RESOLUTION
# =============================================================================

def test_clean_time_str_unpadded_and_single_digits():
    """Verify clean_time_str parses single-digit hours/minutes and normalizes to HH:MM."""
    assert rail_tracker.clean_time_str("7:5") == "07:05"
    assert rail_tracker.clean_time_str("7:5 13-Nov") == "07:05"
    assert rail_tracker.clean_time_str("7:05") == "07:05"
    assert rail_tracker.clean_time_str("07:5") == "07:05"
    assert rail_tracker.clean_time_str("08:25:00") == "08:25"
    assert rail_tracker.clean_time_str("Source") == "Source"
    assert rail_tracker.clean_time_str(None) == ""
    assert rail_tracker.clean_time_str("") == ""
    # add_minutes_to_time works seamlessly on unpadded inputs with date suffixes
    assert rail_tracker.add_minutes_to_time("7:5 13-Nov", 15) == "07:20"


def test_format_ampm_distinction():
    """Verify format_ampm handles morning, midday, afternoon, and midnight correctly."""
    assert rail_tracker.format_ampm("08:25") == "08:25 AM"
    assert rail_tracker.format_ampm("11:30") == "11:30 AM"
    assert rail_tracker.format_ampm("12:00") == "12:00 PM"
    assert rail_tracker.format_ampm("12:15") == "12:15 PM"
    assert rail_tracker.format_ampm("15:30") == "15:30 PM"
    assert rail_tracker.format_ampm("00:15") == "00:15 AM"
    assert rail_tracker.format_ampm("") == ""


def test_tier_tie_breaking_picks_earlier_desk_arrival():
    """Verify that when two trains have identical departure times, the one with earlier desk ETA is selected."""
    with patch("rail_tracker.inspect_rake_turnaround") as mock_rake, patch("rail_tracker.get_live_train_status") as mock_status:
        mock_rake.return_value = {
            "morning_train": "66596",
            "incoming_rake_train": "66595",
            "scheduled_hsra_departure": "08:25",
            "projected_hsra_departure": "08:25",
            "effective_delay_mins": 0,
            "revised_step_out_time": "08:15",
            "is_delayed": False,
            "rake_cancelled": False,
            "rake_current_station": "HSRA",
            "rake_current_station_name": "HOSUR",
            "delay_summary": "On time",
            "memu_has_departed": False,
            "memu_status": {"stations": [{"code": "BLRR", "sta": "09:10", "eta": "09:10"}]},  # desk eta 09:40
        }
        mock_status.side_effect = lambda t, d=None: {
            "66584": {
                "train_no": "66584",
                "train_name": "Dharmapuri MEMU",
                "current_station": "HSRA",
                "delay_minutes": 0,
                "stations": [
                    {"code": "HSRA", "sta": "07:05", "std": "07:07", "eta": "07:05", "etd": "07:07", "has_arrived": True, "has_departed": True},
                    {"code": "BLRR", "sta": "07:51", "std": "07:52", "eta": "07:51", "etd": "07:52", "has_arrived": True, "has_departed": True},
                ],
            },
            "16212": {
                "train_no": "16212",
                "train_name": "Salem Express",
                "current_station": "HSRA",
                "delay_minutes": 5,
                "stations": [
                    # Train 16212 departs at 08:25 (delayed from 08:20) and reaches BLRR at 08:59 -> desk eta 09:29
                    {"code": "HSRA", "sta": "08:18", "std": "08:20", "eta": "08:23", "etd": "08:25", "has_arrived": False, "has_departed": False},
                    {"code": "BLRR", "sta": "08:59", "std": "09:00", "eta": "08:59", "etd": "09:00", "has_arrived": False, "has_departed": False},
                ],
            },
        }.get(t, {})

        scan = rail_tracker.scan_morning_commute_options(reference_time="07:45")
        # Both 66596 and 16212 depart at 08:25.
        # 16212 desk ETA is 09:34, 66596 desk ETA is 09:40.
        # Tie-breaker should pick 16212 because it arrives at desk earlier!
        assert scan["recommended_train"]["train_no"] == "16212"
        assert scan["recommended_train"]["desk_eta"] == "09:34"


def test_scan_evening_commute_options_safe_dict_access():
    """Verify scan_evening_commute_options does not crash on missing etd/sta/has_departed keys."""
    mock_status = {
        "train_no": "66585",
        "current_station": "BNC",
        "delay_minutes": 15,
        "stations": [
            # Station dictionary with missing etd key and no has_departed key
            {"code": "BLRR", "name": "BELLANDUR", "std": "15:48"},
            {"code": "HSRA", "name": "HOSUR"},
        ],
    }
    with patch("rail_tracker.get_live_train_status", return_value=mock_status):
        opts = rail_tracker.scan_evening_commute_options(reference_time="15:00")
        assert len(opts) > 0
        opt_66585 = next(o for o in opts if o["train_no"] == "66585")
        # Fallback uses sch_dep 15:48 + delay 15m = 16:03
        assert opt_66585["estimated_departure"] == "16:03"
        # Desk leave time is 16:03 - 20m lead time to BLRR = 15:43
        assert opt_66585["leave_desk_time"] == "15:43"


def test_check_evening_milestone_trigger_safe_dict_access():
    """Verify check_evening_milestone_trigger handles missing station keys gracefully without KeyError."""
    # Stations missing has_departed, effective_delay, eta
    status_sparse = {
        "train_no": "16232",
        "stations": [
            {"code": "BNC", "name": "BANGALORE CANT", "std": "19:10"},
            {"code": "CRLM", "name": "CARMELARAM"},
        ],
    }
    # Should not raise KeyError
    trig = rail_tracker.check_evening_milestone_trigger("16232", status_sparse)
    assert trig is None

    # When has_departed is True but eta is missing (computed dynamically from sta 19:35 + 0 delay)
    status_departed = {
        "train_no": "16232",
        "stations": [
            {"code": "BNC", "name": "BANGALORE CANT", "has_departed": True, "std": "19:10"},
            {"code": "CRLM", "name": "CARMELARAM"},
        ],
    }
    trig2 = rail_tracker.check_evening_milestone_trigger("16232", status_departed)
    assert trig2 is not None
    assert trig2["triggered"] is True
    assert trig2["crlm_eta"] == "19:34"
    assert trig2["boarding_station"] == "CRLM"
    assert trig2["lead_time_mins"] == 25


def test_api_rail_action_stay():
    """Verify api_rail_action supports action:stay to transition to HIBERNATION."""
    import asyncio
    from unittest.mock import AsyncMock
    from api.index import api_rail_action

    async def _test():
        mock_req = MagicMock()
        mock_req.json = AsyncMock(return_value={"action": "stay"})
        resp = await api_rail_action(mock_req)
        assert resp.status_code == 200
        body = json.loads(resp.body.decode("utf-8"))
        assert body["status"] == "ok"
        assert body["state"]["state"] == rail_daemon.STATE_HIBERNATION
        assert body["state"]["evening_completed"] is True
        assert "Staying late confirmed" in body["message"]

    asyncio.run(_test())


def test_transit_window_guard_midday_and_overnight():
    """Verify inspect_rake_turnaround and 66584 do not calculate afternoon physical transit at 14:00."""
    with patch("rail_tracker.get_live_train_status") as mock_status:
        mock_status.side_effect = lambda t, d=None: {
            "66595": {
                "train_no": "66595",
                "current_station": "BNC",  # Transit 60 mins
                "delay_minutes": 0,
                "stations": [{"code": "HSRA", "sta": "08:00", "has_arrived": False}],
            },
            "66596": {
                "train_no": "66596",
                "current_station": "HSRA",
                "delay_minutes": 0,
                "stations": [{"code": "HSRA", "sta": "08:20", "std": "08:25", "has_arrived": False, "has_departed": False}],
            },
            "66584": {
                "train_no": "66584",
                "current_station": "DPJ",  # Transit 86 mins
                "delay_minutes": 0,
                "stations": [{"code": "HSRA", "sta": "07:05", "std": "07:07", "has_arrived": False, "has_departed": False}],
            },
            "16212": {
                "train_no": "16212",
                "current_station": "SA",
                "delay_minutes": 0,
                "stations": [{"code": "HSRA", "sta": "08:18", "std": "08:20", "has_arrived": False, "has_departed": False}],
            },
        }.get(t, {})

        # At 14:00 (midday/afternoon):
        # 66595 should NOT project 14:00 + 60m = 15:00 arrival (which would make 66596 depart at 15:10).
        rake = rail_tracker.inspect_rake_turnaround("66596", "66595", reference_time="14:00")
        assert rake["projected_hsra_departure"] == "08:25"

        # 66584 should NOT project 14:00 + 88m = 15:28 departure.
        scan = rail_tracker.scan_morning_commute_options(reference_time="14:00")
        opt_66584 = next(o for o in scan["options"] if o["train_no"] == "66584")
        assert opt_66584["projected_departure"] == "07:07"


def test_daemon_cmd_eta_safe_station_access():
    """Verify daemon.cmd_eta does not raise KeyError when stations have missing keys."""
    import tempfile
    import uuid
    daemon = rail_daemon.RailDaemon(store=rail_daemon.CommuteStateStore(file_path=os.path.join(tempfile.gettempdir(), f"test_cmd_eta_{uuid.uuid4().hex}.json")))
    daemon.bot.send_message = MagicMock()

    mock_sparse_status = {
        "train_no": "16232",
        "stations": [
            # Minimal station dict with missing sta, eta, effective_delay, has_departed, has_arrived
            {"code": "SBC", "name": "KSR BENGALURU"},
            {"code": "BNC", "name": "BANGALORE CANT", "has_arrived": True},
        ],
    }
    with patch("rail_tracker.get_live_train_status", return_value=mock_sparse_status):
        daemon.cmd_eta("16232", chat_id="12345")
        assert daemon.bot.send_message.call_count == 1
        msg = daemon.bot.send_message.call_args[0][0]
        assert "Station ETAs for Train 16232" in msg
        assert "BNC" in msg


# =============================================================================
# 12. ALERTS MASTER KILL SWITCH / ON-OFF TOGGLE TESTS
# =============================================================================

def test_alerts_enabled_default_and_persistence(tmp_path):
    """Verify alerts_enabled defaults to True, persists False to disk, and resets cleanly."""
    state_file = str(tmp_path / "commute_test_alerts.json")
    store = rail_daemon.CommuteStateStore(file_path=state_file)
    assert store.state_data.get("alerts_enabled") is True

    # Mutate to False and save
    store.state_data["alerts_enabled"] = False
    store.save()

    # Reload from disk
    store2 = rail_daemon.CommuteStateStore(file_path=state_file)
    assert store2.state_data.get("alerts_enabled") is False

    # Reset today restores True
    store2.reset_today()
    assert store2.state_data.get("alerts_enabled") is True


def test_alerts_muted_suppresses_proactive_pushes_while_preserving_state(tmp_path):
    """Verify switching alerts OFF suppresses proactive Telegram pushes while preserving internal state transitions."""
    state_file = str(tmp_path / "commute_test_muted.json")
    store = rail_daemon.CommuteStateStore(file_path=state_file)
    store.state_data["alerts_enabled"] = False
    store.state_data["morning_train"] = "66596"
    store.state_data["morning_prompt_sent"] = False
    store.save()

    daemon = rail_daemon.RailDaemon(store=store)
    daemon.bot.send_message = MagicMock()

    # 1. handle_morning_prompt: Should suppress Telegram message dispatch but record state
    daemon.handle_morning_prompt(current_time="07:15")
    assert daemon.bot.send_message.call_count == 0
    assert daemon.store.state_data["morning_prompt_sent"] is True
    assert daemon.store.state_data["morning_train"] is not None

    # 2. handle_morning_tracking: Telegram push suppressed, but delay and step-out state MUST be recorded
    fake_scan = {
        "options": [
            {
                "train_no": "66596",
                "train_name": "Hosur MEMU",
                "scheduled_departure": "08:25",
                "projected_departure": "08:45",
                "step_out_time": "08:35",
                "dest_eta": "09:23",
                "desk_eta": "09:53",
                "delay_mins": 20,
                "is_delayed": True,
                "status": "VIABLE",
            }
        ],
        "recommended_train": {
            "train_no": "66596",
            "train_name": "Hosur MEMU",
            "scheduled_departure": "08:25",
            "projected_departure": "08:45",
            "step_out_time": "08:35",
            "dest_eta": "09:23",
            "desk_eta": "09:53",
            "delay_mins": 20,
            "is_delayed": True,
            "status": "VIABLE",
        },
        "rake_turnaround": {
            "rake_current_station_name": "HEELALIGE",
            "rake_current_station": "HLE",
            "rake_delay_mins": 20,
        },
        "recommendation_reason": "Optimal MEMU rake",
    }
    with patch("rail_tracker.scan_morning_commute_options", return_value=fake_scan):
        daemon.handle_morning_tracking(current_time="08:35")
        # Assert ZERO messages sent to Telegram
        assert daemon.bot.send_message.call_count == 0
        # Assert internal state updated properly despite muted alerts
        assert daemon.store.state_data["morning_delay_mins"] == 20
        assert daemon.store.state_data["morning_step_out_time"] == "08:35"
        assert daemon.store.state_data["morning_stepped_out"] is True

    # 3. handle_evening_prompt: Should suppress message but record prompt sent and transition
    daemon.store.state_data["evening_prompt_sent"] = False
    daemon.handle_evening_prompt(current_time="14:15")
    assert daemon.bot.send_message.call_count == 0
    assert daemon.store.state_data["evening_prompt_sent"] is True
    assert daemon.store.state_data["state"] == rail_daemon.STATE_EVENING_PROMPT

    # 4. handle_evening_tracking: Milestone trigger should NOT push message, but record fired
    fake_status = {
        "train_name": "Mailaduturai Express",
        "current_status": "Departed BNC",
        "stations": [{"code": "CRLM", "has_departed": False}],
    }
    fake_milestone = {"triggered": True, "message": "LEAVE DESK NOW"}
    with patch("rail_tracker.get_live_train_status", return_value=fake_status), \
         patch("rail_tracker.check_evening_milestone_trigger", return_value=fake_milestone):
        daemon.handle_evening_tracking(current_time="19:15")
        assert daemon.bot.send_message.call_count == 0
        assert daemon.store.state_data["evening_milestone_fired"] is True


def test_switching_alerts_on_resumes_alerts(tmp_path):
    """Verify switching alerts back ON restores proactive Telegram alert dispatches."""
    state_file = str(tmp_path / "commute_test_resume.json")
    store = rail_daemon.CommuteStateStore(file_path=state_file)
    store.state_data["alerts_enabled"] = True
    store.state_data["morning_prompt_sent"] = False
    store.save()

    daemon = rail_daemon.RailDaemon(store=store)
    daemon.bot.send_message = MagicMock()

    daemon.handle_morning_prompt(current_time="07:15")
    assert daemon.bot.send_message.call_count == 1
    msg = daemon.bot.send_message.call_args[0][0]
    assert "Good Morning Sriram" in msg


def test_direct_commands_still_answer_when_alerts_muted(tmp_path):
    """Verify user-initiated direct commands (/status, /morning, /delays, /eta, /rake, /help) answer with muted indicator."""
    state_file = str(tmp_path / "commute_test_cmds.json")
    store = rail_daemon.CommuteStateStore(file_path=state_file)
    store.state_data["alerts_enabled"] = False
    store.save()

    daemon = rail_daemon.RailDaemon(store=store)
    daemon.bot.send_message = MagicMock()

    # /status command
    daemon.cmd_status(chat_id="test_chat")
    assert daemon.bot.send_message.call_count == 1
    status_msg = daemon.bot.send_message.call_args[0][0]
    assert "🔕 MUTED" in status_msg

    # /morning command
    daemon.bot.send_message.reset_mock()
    daemon.cmd_morning(chat_id="test_chat")
    assert daemon.bot.send_message.call_count == 1

    # /help command
    daemon.bot.send_message.reset_mock()
    daemon.cmd_help(chat_id="test_chat")
    assert daemon.bot.send_message.call_count == 1
    help_msg = daemon.bot.send_message.call_args[0][0]
    assert "/mute" in help_msg
    assert "/unmute" in help_msg

    # /mute and /unmute commands
    daemon.bot.send_message.reset_mock()
    daemon.execute_command("/mute", chat_id="test_chat")
    assert daemon.store.state_data["alerts_enabled"] is False
    assert "Muted" in daemon.bot.send_message.call_args[0][0]

    daemon.bot.send_message.reset_mock()
    daemon.execute_command("/unmute", chat_id="test_chat")
    assert daemon.store.state_data["alerts_enabled"] is True
    assert "Resumed" in daemon.bot.send_message.call_args[0][0]


def test_api_rail_status_and_action_toggle_alerts(client):
    """Verify GET /api/rail/status returns alerts_enabled and POST /api/rail/action toggles alerts cleanly."""
    # 1. Verify GET /api/rail/status returns alerts_enabled
    res = client.get("/api/rail/status")
    assert res.status_code == 200
    data = res.json()
    assert "alerts_enabled" in data
    assert isinstance(data["alerts_enabled"], bool)

    # 2. Toggle alerts via POST /api/rail/action
    toggle_res = client.post("/api/rail/action", json={"action": "toggle_alerts"})
    assert toggle_res.status_code == 200
    toggle_data = toggle_res.json()
    assert toggle_data["status"] == "ok"
    assert "alerts_enabled" in toggle_data

    # 3. Explicitly set alerts to False
    set_false_res = client.post("/api/rail/action", json={"action": "set_alerts", "enabled": False})
    assert set_false_res.status_code == 200
    assert set_false_res.json()["alerts_enabled"] is False

    # 4. GET /api/rail/status should reflect False
    status_false = client.get("/api/rail/status").json()
    assert status_false["alerts_enabled"] is False

    # 5. Restore alerts to True
    set_true_res = client.post("/api/rail/action", json={"action": "unmute_alerts"})
    assert set_true_res.status_code == 200
    assert set_true_res.json()["alerts_enabled"] is True


def test_watchdog_alert_consumed_and_suppressed_when_muted(tmp_path):
    """Verify watchdog fail-safe alert is consumed and not sent when alerts are muted."""
    state_file = str(tmp_path / "commute_test_wd.json")
    store = rail_daemon.CommuteStateStore(file_path=state_file)
    now_dt = datetime(2026, 11, 16, 11, 0)
    store.state_data["date"] = now_dt.strftime("%Y-%m-%d")
    store.state_data["alerts_enabled"] = False
    store.state_data["state"] = rail_daemon.STATE_MIDDAY_STANDBY
    store.save()

    daemon = rail_daemon.RailDaemon(store=store)
    daemon.bot.send_message = MagicMock()

    rail_tracker.watchdog._pending_alert = {"triggered": True, "message": "CRIS scraping failed"}
    daemon.step(now=now_dt)
    # Assert message was suppressed
    assert daemon.bot.send_message.call_count == 0
    # Assert watchdog pending alert was consumed so it doesn't leak later
    assert rail_tracker.watchdog.get_pending_alert() is None


# =============================================================================
# TESTS: GENERALIZED MILESTONES, PARALLEL SCRAPING & RESILIENT SUPABASE SYNC
# =============================================================================

def test_dynamic_evening_milestone_blrr():
    """Verify check_evening_milestone_trigger dynamically selects BLRR with 20m lead time for trains stopping at BLRR."""
    status_66585 = {
        "train_no": "66585",
        "delay_minutes": 7,
        "stations": [
            {"code": "BAND", "name": "BANASWADI", "has_departed": True, "etd": "15:34", "std": "15:27"},
            {"code": "BLRR", "name": "BELANDUR ROAD", "sta": "15:58", "std": "15:59"},  # eta missing, sta=15:58 + 7m delay = 16:05
        ],
    }
    trigger = rail_tracker.check_evening_milestone_trigger("66585", status_66585)
    assert trigger is not None
    assert trigger["triggered"] is True
    assert trigger["boarding_station"] == "BLRR"
    assert trigger["lead_time_mins"] == 20
    assert trigger["boarding_eta"] == "16:05"
    assert trigger["crlm_eta"] == "16:05"
    assert "Bellandur Road (BLRR)" in trigger["message"]
    assert "20 mins lead time" in trigger["message"]


def test_dynamic_evening_milestone_crlm_with_delay():
    """Verify check_evening_milestone_trigger computes CRLM dynamic ETA from scheduled sta + delay when eta is missing."""
    status_16232 = {
        "train_no": "16232",
        "delay_minutes": 5,
        "stations": [
            {"code": "BNC", "name": "BANGALORE CANT", "has_departed": True, "etd": "19:15", "std": "19:10"},
            {"code": "CRLM", "name": "CARMELARAM", "sta": "19:35", "std": "19:36"},
        ],
    }
    trigger = rail_tracker.check_evening_milestone_trigger("16232", status_16232)
    assert trigger is not None
    assert trigger["triggered"] is True
    assert trigger["boarding_station"] == "CRLM"
    assert trigger["lead_time_mins"] == 25
    assert trigger["boarding_eta"] == "19:40"
    assert trigger["crlm_eta"] == "19:40"
    assert "Carmelaram (CRLM)" in trigger["message"]
    assert "25 mins lead time" in trigger["message"]


def test_resilient_supabase_sync_pgrst204_fallback_daemon(tmp_path, guard_supabase_sync, monkeypatch):
    """Verify rail_daemon._sync_to_supabase catches HTTP 400 PGRST204 and retries without alerts_enabled."""
    import urllib.error
    import io

    state_file = str(tmp_path / "commute_test_pgrst.json")
    store = rail_daemon.CommuteStateStore(file_path=state_file)
    store.state_data["state"] = rail_daemon.STATE_MORNING_TRACKING
    store.state_data["alerts_enabled"] = True

    calls = []

    def mock_urlopen(req, timeout=5):
        data = json.loads(req.data.decode("utf-8"))
        calls.append(data)
        if len(calls) == 1:
            # First attempt: Supabase returns 400 with PGRST204
            err_body = json.dumps({
                "code": "PGRST204",
                "message": "Could not find the 'alerts_enabled' column of 'commute_daily_state' in the schema cache"
            }).encode("utf-8")
            fp = io.BytesIO(err_body)
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", hdrs={}, fp=fp)
        # Second attempt succeeds
        return io.BytesIO(b"{}")

    monkeypatch.setattr(rail_daemon, "SUPABASE_URL", "https://mock.supabase.co")
    monkeypatch.setattr(rail_daemon, "SUPABASE_KEY", "mock-key")
    with patch("urllib.request.urlopen", side_effect=mock_urlopen):
        guard_supabase_sync._original(store)

    assert len(calls) == 2
    assert "alerts_enabled" in calls[0]
    assert "alerts_enabled" not in calls[1]
    assert calls[1]["state"] == rail_daemon.STATE_MORNING_TRACKING


def test_resilient_supabase_sync_pgrst204_fallback_api(guard_supabase_sync):
    """Verify api.index._sync_to_supabase retries without alerts_enabled on HTTP 400 PGRST204."""
    import httpx
    _sync_to_supabase = guard_supabase_sync._original_api

    state_payload = {
        "date": "2026-11-16",
        "state": "EVENING_TRACKING",
        "morning_train": "66596",
        "evening_train": "16232",
        "alerts_enabled": True,
    }

    call_payloads = []

    async def mock_post(self, url, headers=None, json=None):
        call_payloads.append(json)
        if len(call_payloads) == 1:
            req = httpx.Request("POST", url)
            return httpx.Response(
                400,
                text='{"code": "PGRST204", "message": "Could not find \'alerts_enabled\' in schema cache"}',
                request=req
            )
        req = httpx.Request("POST", url)
        return httpx.Response(201, text='{"status": "created"}', request=req)

    async def _test():
        with patch.dict(os.environ, {"SUPABASE_URL": "https://mock.supabase.co", "SUPABASE_KEY": "mock-key"}), \
             patch.object(httpx.AsyncClient, "post", mock_post):
            success = await _sync_to_supabase(state_payload)
            assert success is True

    import asyncio
    asyncio.run(_test())

    assert len(call_payloads) == 2
    assert "alerts_enabled" in call_payloads[0]
    assert "alerts_enabled" not in call_payloads[1]
    assert call_payloads[1]["state"] == "EVENING_TRACKING"


def test_telegram_client_master_gatekeeper_blocks_proactive_alerts(tmp_path):
    """Verify TelegramClient master gatekeeper strictly drops unsolicited alerts when muted, on weekends, or off-hours."""
    state_file = str(tmp_path / "test_gatekeeper.json")
    store = rail_daemon.CommuteStateStore(file_path=state_file)
    client = rail_daemon.TelegramClient("test_token", "123456", store=store)

    with patch.object(rail_daemon.TelegramClient, "send_message", rail_daemon.TelegramClient._real_send_message):
        # 1. Blocked when store alerts_enabled is False
        store.state_data["alerts_enabled"] = False
        res_muted = client.send_message("🚨 Test Alert: Muted State", is_direct_reply=False)
        assert res_muted is None

        # 2. Blocked on Sunday even if alerts_enabled is True
        store.state_data["alerts_enabled"] = True
        sunday_dt = datetime(2026, 11, 15, 8, 30, 0, tzinfo=rail_daemon.IST_TZ)
        with patch("rail_daemon.get_ist_now", return_value=sunday_dt):
            res_sunday = client.send_message("🚨 Test Alert: Sunday Alert", is_direct_reply=False)
            assert res_sunday is None

        # 3. Blocked at Midnight (00:15 AM) on Weekday
        monday_midnight = datetime(2026, 11, 16, 0, 15, 0, tzinfo=rail_daemon.IST_TZ)
        with patch("rail_daemon.get_ist_now", return_value=monday_midnight):
            res_midnight = client.send_message("🚨 Test Alert: Midnight Spurt", is_direct_reply=False)
            assert res_midnight is None

        # 4. Allowed during Authorized Commute Window (Monday 07:15 AM)
        monday_morning = datetime(2026, 11, 16, 7, 15, 0, tzinfo=rail_daemon.IST_TZ)
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"ok": True, "result": {"message_id": 100}}).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp

        with patch("rail_daemon.get_ist_now", return_value=monday_morning), \
             patch("urllib.request.urlopen", return_value=mock_resp):
            res_ok = client.send_message("☀️ Authorized Morning Alert", is_direct_reply=False)
            assert res_ok is not None
            assert res_ok["message_id"] == 100

        # 5. Direct replies ALWAYS permitted regardless of time/mute status
        with patch("rail_daemon.get_ist_now", return_value=monday_midnight), \
             patch("urllib.request.urlopen", return_value=mock_resp):
            store.state_data["alerts_enabled"] = False
            res_direct = client.send_message("📊 Status Response", is_direct_reply=True)
            assert res_direct is not None
            assert res_direct["message_id"] == 100


def test_evening_milestone_trigger_suppressed_if_target_already_departed():
    """Verify check_evening_milestone_trigger returns None if the target station has already departed."""
    # 1. CRLM target train (16232)
    status_16232 = {
        "train_no": "16232",
        "delay_minutes": 5,
        "stations": [
            {"code": "BNC", "name": "BANGALORE CANT", "has_departed": True, "etd": "19:15"},
            {"code": "CRLM", "name": "CARMELARAM", "has_departed": True, "sta": "19:35", "etd": "19:40"},
        ],
    }
    trigger = rail_tracker.check_evening_milestone_trigger("16232", status_16232)
    assert trigger is None

    # 2. BLRR target train (66585)
    status_66585 = {
        "train_no": "66585",
        "delay_minutes": 2,
        "stations": [
            {"code": "BAND", "name": "BANASWADI", "has_departed": True, "etd": "15:30"},
            {"code": "BLRR", "name": "BELANDUR ROAD", "has_departed": True, "sta": "15:58", "etd": "16:00"},
        ],
    }
    trigger_blrr = rail_tracker.check_evening_milestone_trigger("66585", status_66585)
    assert trigger_blrr is None


def test_add_minutes_to_time_string_tolerance():
    """Verify add_minutes_to_time safely handles string integers without crashing."""
    assert rail_tracker.add_minutes_to_time("19:35", "5") == "19:40"
    assert rail_tracker.add_minutes_to_time("08:15", "-10") == "08:05"


def test_fetch_supabase_commute_state_parses_completion_and_milestones():
    """Verify _fetch_supabase_commute_state parses morning_status, evening_status, and evening_milestone_fired."""
    import httpx
    from api.index import _fetch_supabase_commute_state

    mock_row = {
        "date": "2026-11-16",
        "state": "MIDDAY_STANDBY",
        "morning_train": "66596",
        "morning_step_out_time": "08:15",
        "morning_revised_dep": "08:25",
        "morning_delay_mins": 0,
        "morning_status": "COMPLETED",
        "evening_train": "16232",
        "evening_status": "COMPLETED",
        "evening_milestone_fired": True,
        "alerts_enabled": False,
        "notes": "Arrived on time",
    }

    async def mock_get(self, url, headers=None):
        req = httpx.Request("GET", url)
        return httpx.Response(200, json=[mock_row], request=req)

    async def _test():
        with patch.dict(os.environ, {"SUPABASE_URL": "https://mock.supabase.co", "SUPABASE_KEY": "mock-key"}), \
             patch.object(httpx.AsyncClient, "get", mock_get):
            parsed = await _fetch_supabase_commute_state("2026-11-16")
            assert parsed is not None
            assert parsed["morning_status"] == "COMPLETED"
            assert parsed["morning_completed"] is True
            assert parsed["evening_status"] == "COMPLETED"
            assert parsed["evening_completed"] is True
            assert parsed["evening_milestone_fired"] is True
            assert parsed["alerts_enabled"] is False

    import asyncio
    asyncio.run(_test())


def test_check_morning_milestone_trigger_kelamangalam():
    """Verify physical milestone trigger for 16212 / 06278 at Kelamangalam (KMLM)."""
    # 1. 16212 reaching KMLM triggers STEP OUT NOW
    status_kmlm = {
        "current_station": "KMLM",
        "delay_minutes": 44,
        "stations": [
            {"code": "PRNT", "has_departed": True},
            {"code": "KMLM", "has_arrived": True, "has_departed": False},
            {"code": "HSRA", "has_arrived": False, "has_departed": False},
        ],
    }
    res = rail_tracker.check_morning_milestone_trigger("16212", status_kmlm)
    assert res is not None
    assert res["triggered"] is True
    assert res["action"] == "STEP_OUT_NOW"
    assert res["milestone_station"] == "KMLM"
    assert "KELAMANGALAM" in res["message"]

    # 2. 06278 at KMLM triggers STEP OUT NOW
    res_memu = rail_tracker.check_morning_milestone_trigger("06278", status_kmlm)
    assert res_memu is not None
    assert res_memu["triggered"] is True
    assert res_memu["milestone_station"] == "KMLM"

    # 3. If train already departed Hosur, milestone must return None
    status_departed = {
        "current_station": "AEK",
        "delay_minutes": 10,
        "stations": [
            {"code": "KMLM", "has_departed": True},
            {"code": "HSRA", "has_arrived": True, "has_departed": True},
        ],
    }
    assert rail_tracker.check_morning_milestone_trigger("16212", status_departed) is None


def test_station_monotonicity_filter_rejects_backward_jump():
    """Verify scraper jitter (e.g. backward jump from PRNT index 11 to Salem index 0) is rejected."""
    rail_tracker._MAX_STATION_PROGRESS.clear()

    # Step 1: Train 16212 reaches PRNT (index 11)
    status_prnt = {
        "current_station": "PRNT",
        "delay_minutes": 45,
        "status": "In Transit",
        "stations": [{"code": "SA"}, {"code": "PRNT"}, {"code": "HSRA"}],
    }
    filtered_prnt = rail_tracker._enforce_station_monotonicity("16212", status_prnt)
    assert filtered_prnt["current_station"] == "PRNT"
    assert filtered_prnt["delay_minutes"] == 45

    # Step 2: Transient scraper glitch reports origin station SA with 0 delay
    status_glitch_sa = {
        "current_station": "SA",
        "delay_minutes": 0,
        "status": "Not Started",
        "stations": [{"code": "SA"}, {"code": "PRNT"}, {"code": "HSRA"}],
    }
    filtered_glitch = rail_tracker._enforce_station_monotonicity("16212", status_glitch_sa)
    # Must preserve PRNT and delay 45, rejecting the backward jump
    assert filtered_glitch["current_station"] == "PRNT"
    assert filtered_glitch["delay_minutes"] == 45


def test_morning_recommendation_flip_locked_after_stepped_out():
    """Verify recommendation does not flip after commuter stepped out or within 15m of departure."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.store.state_data["state"] = rail_daemon.STATE_MORNING_TRACKING
    daemon.store.state_data["morning_train"] = "66596"
    daemon.store.state_data["last_recommended_train"] = "66596"
    daemon.store.state_data["morning_stepped_out"] = True  # Already stepped out!

    with patch("rail_tracker.scan_morning_commute_options") as mock_scan:
        # Scan suggests switching to 16212
        mock_scan.return_value = {
            "options": [
                {
                    "train_no": "66596",
                    "train_name": "Hosur MEMU",
                    "projected_departure": "08:25",
                    "step_out_time": "08:15",
                    "dest_eta": "09:03",
                    "desk_eta": "09:33",
                    "delay_mins": 0,
                    "status": "VIABLE",
                },
                {
                    "train_no": "16212",
                    "train_name": "Salem Express",
                    "projected_departure": "08:33",
                    "step_out_time": "08:23",
                    "dest_eta": "09:01",
                    "desk_eta": "09:31",
                    "delay_mins": 41,
                    "status": "VIABLE",
                },
            ],
            "recommended_train": {
                "train_no": "16212",
                "train_name": "Salem Express",
                "projected_departure": "08:33",
                "step_out_time": "08:23",
                "dest_eta": "09:01",
                "desk_eta": "09:31",
                "delay_mins": 41,
                "status": "VIABLE",
            },
            "rake_turnaround": {},
            "statuses": {},
        }

        # At 08:19 (stepped out already)
        daemon.handle_morning_tracking("08:19")
        # Flip alert must be suppressed because user already stepped out!
        for call in daemon.bot.send_message.call_args_list:
            msg = call[0][0]
            assert "Train Order Flipped" not in msg, "Must NOT flip recommendation after step-out"
        assert daemon.store.state_data["morning_train"] == "66596"


def test_past_time_step_out_sanitization():
    """Verify past step-out times are sanitized so user is never told to relax or step out in the past."""
    daemon = rail_daemon.RailDaemon()
    daemon.bot.send_message = MagicMock()
    daemon.store.state_data["state"] = rail_daemon.STATE_MORNING_TRACKING
    daemon.store.state_data["morning_train"] = "16212"
    daemon.store.state_data["last_recommended_train"] = "16212"
    daemon.store.state_data["last_delay_reported"] = 44
    daemon.store.state_data["last_step_out_reported"] = "09:03"
    daemon.store.state_data["morning_projected_dep"] = "09:30"

    with patch("rail_tracker.scan_morning_commute_options") as mock_scan:
        mock_scan.return_value = {
            "options": [
                {
                    "train_no": "16212",
                    "train_name": "Salem Express",
                    "projected_departure": "09:30",
                    "step_out_time": "09:10",  # In the past relative to current_time 09:29!
                    "dest_eta": "10:10",
                    "desk_eta": "10:40",
                    "delay_mins": 60,
                    "status": "VIABLE",
                    "current_location": "HOSUR (HSRA)",
                }
            ],
            "recommended_train": {
                "train_no": "16212",
                "train_name": "Salem Express",
                "projected_departure": "09:30",
                "step_out_time": "09:10",
                "dest_eta": "10:10",
                "desk_eta": "10:40",
                "delay_mins": 60,
                "status": "VIABLE",
            },
            "rake_turnaround": {},
            "statuses": {},
        }

        # Current time 09:29, delay increased to 60 (+16m shift)
        daemon.handle_morning_tracking("09:29")
        assert daemon.bot.send_message.called
        msg = daemon.bot.send_message.call_args[0][0]
        # Must NOT show "New Step-Out Time: ~09:10 AM (was 09:03)" or tell them to relax
        assert "New Step-Out Time: ~09:10 AM" not in msg
        assert "extra" not in msg and "Relax" not in msg
        assert "approaching Hosur (step out immediately!)" in msg


def test_morning_rake_early_arrival_guard():
    """Verify incoming rake 66595 arrival at Hosur before 08:10 does NOT trigger premature step out."""
    status_66596 = {
        "train_no": "66596",
        "stations": [
            {"code": "HSRA", "name": "HOSUR", "has_arrived": True, "has_departed": False}
        ],
        "current_station": "HSRA",
    }
    # At 07:35 AM, early rake arrival must NOT trigger step out
    early_trigger = rail_tracker.check_morning_milestone_trigger("66596", status_66596, reference_time="07:35")
    assert early_trigger is None

    # At 08:15 AM, rake arrival triggers step out
    ontime_trigger = rail_tracker.check_morning_milestone_trigger("66596", status_66596, reference_time="08:15")
    assert ontime_trigger is not None
    assert ontime_trigger["triggered"] is True
    assert ontime_trigger["action"] == "STEP_OUT_NOW"


def test_evening_milestone_16211_and_16527():
    """Verify 16211 and 16527 have milestone BAND and trigger boarding alerts for BLRR and CRLM."""
    # Train 16211 departing Banaswadi (BAND) -> boarding BLRR
    status_16211 = {
        "train_no": "16211",
        "delay_minutes": 13,
        "stations": [
            {"code": "BAND", "name": "BANASWADI", "has_departed": True, "etd": "16:35", "std": "16:22"},
            {"code": "BLRR", "name": "BELANDUR ROAD", "sta": "16:35", "std": "16:36"},
        ],
    }
    trig_16211 = rail_tracker.check_evening_milestone_trigger("16211", status_16211)
    assert trig_16211 is not None
    assert trig_16211["triggered"] is True
    assert trig_16211["milestone_station"] == "BAND"
    assert trig_16211["boarding_station"] == "BLRR"
    assert trig_16211["lead_time_mins"] == 20
    assert trig_16211["action"] == "LEAVE_DESK_NOW"

    # Train 16527 departing Banaswadi (BAND) -> boarding CRLM
    status_16527 = {
        "train_no": "16527",
        "delay_minutes": 10,
        "stations": [
            {"code": "BAND", "name": "BANASWADI", "has_departed": True, "etd": "20:31", "std": "20:21"},
            {"code": "CRLM", "name": "CARMELARAM", "sta": "20:45", "std": "20:46"},
        ],
    }
    trig_16527 = rail_tracker.check_evening_milestone_trigger("16527", status_16527)
    assert trig_16527 is not None
    assert trig_16527["triggered"] is True
    assert trig_16527["milestone_station"] == "BAND"
    assert trig_16527["boarding_station"] == "CRLM"
    assert trig_16527["lead_time_mins"] == 25

    # Urgent trigger when train arrives at boarding station
    status_16211_urgent = {
        "train_no": "16211",
        "delay_minutes": 13,
        "stations": [
            {"code": "BLRR", "name": "BELANDUR ROAD", "has_arrived": True, "has_departed": False, "sta": "16:35"},
        ],
        "current_station": "BLRR",
    }
    trig_urgent = rail_tracker.check_evening_milestone_trigger("16211", status_16211_urgent)
    assert trig_urgent is not None
    assert trig_urgent["triggered"] is True
    assert "URGENT" in trig_urgent["message"]


def test_telegram_client_timeout_no_retry_duplicate():
    """Verify TelegramClient does not retry on socket / read timeout to prevent dual duplicate messages."""
    import socket
    bot = rail_daemon.TelegramClient(token="mock:token", default_chat_id="12345")
    bot.is_proactive_alert_allowed = lambda: True

    call_count = 0
    def mock_urlopen(req, timeout=12):
        nonlocal call_count
        call_count += 1
        raise socket.timeout("The read operation timed out")

    with patch.object(rail_daemon.TelegramClient, "send_message", rail_daemon.TelegramClient._real_send_message):
        with patch("urllib.request.urlopen", side_effect=mock_urlopen):
            res = bot.send_message("Hello test message", parse_mode="Markdown")
            assert res is None
            # MUST only call urlopen once (no plain-text retry on socket timeout!)
            assert call_count == 1


def test_telegram_client_deduplication():
    """Verify TelegramClient deduplicates identical proactive alerts sent within 45s."""
    bot = rail_daemon.TelegramClient(token="mock:token", default_chat_id="12345")
    bot.is_proactive_alert_allowed = lambda: True

    with patch.object(rail_daemon.TelegramClient, "send_message", rail_daemon.TelegramClient._real_send_message):
        with patch("urllib.request.urlopen") as mock_url:
            mock_resp = MagicMock()
            mock_resp.read.return_value = json.dumps({"result": {"message_id": 999}}).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_url.return_value = mock_resp

            # First dispatch succeeds
            res1 = bot.send_message("Identical commute alert", is_direct_reply=False)
            assert res1 is not None

            # Immediate identical dispatch is suppressed by deduplication cache
            res2 = bot.send_message("Identical commute alert", is_direct_reply=False)
            assert res2 is None


def test_supabase_hydration_train_selection(tmp_path, monkeypatch):
    """Verify sync_from_supabase hydrates evening_train, morning_train, and tracking states."""
    state_file = str(tmp_path / "commute_test_hydration.json")
    store = rail_daemon.CommuteStateStore(file_path=state_file)
    store.state_data["evening_train"] = "16232"
    store.state_data["state"] = rail_daemon.STATE_MIDDAY_STANDBY

    mock_row = [{
        "date": store.state_data["date"],
        "alerts_enabled": True,
        "state": rail_daemon.STATE_WFH,
        "evening_train": "16211",
        "morning_train": "16212",
    }]

    def mock_urlopen(req, timeout=5):
        import io
        return io.BytesIO(json.dumps(mock_row).encode("utf-8"))

    monkeypatch.setattr(rail_daemon, "SUPABASE_URL", "https://mock.supabase.co")
    monkeypatch.setattr(rail_daemon, "SUPABASE_KEY", "mock-key")
    with patch("urllib.request.urlopen", side_effect=mock_urlopen):
        hydrated = store.sync_from_supabase()
        assert hydrated is True
        assert store.state_data["evening_train"] == "16211"
        assert store.state_data["morning_train"] == "16212"
        assert store.state_data["state"] == rail_daemon.STATE_WFH
        assert store.state_data["user_manually_selected_train"] is True


def test_all_six_evening_trains_milestone_and_boarding():
    """Comprehensive test validating physical milestone, boarding station, and lead time for all 6 evening trains."""
    # 1. 66585 (Yesvantpur - Hosur MEMU): Milestone BAND, Boards BLRR, Lead 20m
    st_66585 = {
        "train_no": "66585",
        "delay_minutes": 0,
        "stations": [
            {"code": "BAND", "name": "BANASWADI", "has_departed": True, "etd": "15:27", "std": "15:27"},
            {"code": "BLRR", "name": "BELANDUR ROAD", "sta": "15:42", "std": "15:43"},
        ],
    }
    trig_66585 = rail_tracker.check_evening_milestone_trigger("66585", st_66585)
    assert trig_66585 is not None
    assert trig_66585["triggered"] is True
    assert trig_66585["milestone_station"] == "BAND"
    assert trig_66585["boarding_station"] == "BLRR"
    assert trig_66585["lead_time_mins"] == 20
    assert trig_66585["boarding_eta"] == "15:42"

    # 2. 16211 (Yesvantpur - Salem Express): Milestone BAND, Boards BLRR, Lead 20m
    st_16211 = {
        "train_no": "16211",
        "delay_minutes": 10,
        "stations": [
            {"code": "BAND", "name": "BANASWADI", "has_departed": True, "etd": "16:32", "std": "16:22"},
            {"code": "BLRR", "name": "BELANDUR ROAD", "sta": "16:35", "std": "16:36"},
        ],
    }
    trig_16211 = rail_tracker.check_evening_milestone_trigger("16211", st_16211)
    assert trig_16211 is not None
    assert trig_16211["triggered"] is True
    assert trig_16211["milestone_station"] == "BAND"
    assert trig_16211["boarding_station"] == "BLRR"
    assert trig_16211["lead_time_mins"] == 20
    assert trig_16211["boarding_eta"] == "16:45"  # 16:35 + 10m delay

    # 3. 66583 (KSR Bengaluru - Dharmapuri MEMU): Milestone BNC, Boards BLRR, Lead 20m
    st_66583 = {
        "train_no": "66583",
        "delay_minutes": 5,
        "stations": [
            {"code": "BNC", "name": "BANGALORE CANT", "has_departed": True, "etd": "18:40", "std": "18:35"},
            {"code": "BYPL", "name": "BAIYAPPANAHALLI", "sta": "18:49", "std": "18:50"},
            {"code": "BLRR", "name": "BELANDUR ROAD", "sta": "18:54", "std": "18:55"},
        ],
    }
    trig_66583 = rail_tracker.check_evening_milestone_trigger("66583", st_66583)
    assert trig_66583 is not None
    assert trig_66583["triggered"] is True
    assert trig_66583["milestone_station"] == "BNC"
    assert trig_66583["boarding_station"] == "BLRR"
    assert trig_66583["lead_time_mins"] == 20
    assert trig_66583["boarding_eta"] == "18:59"  # 18:54 + 5m delay

    # 4. 16232 (Mailaduturai Express): Milestone BNC, Boards CRLM, Lead 25m
    st_16232 = {
        "train_no": "16232",
        "delay_minutes": 4,
        "stations": [
            {"code": "BNC", "name": "BANGALORE CANT", "has_departed": True, "etd": "19:14", "std": "19:10"},
            {"code": "CRLM", "name": "CARMELARAM", "sta": "19:34", "std": "19:35"},
        ],
    }
    trig_16232 = rail_tracker.check_evening_milestone_trigger("16232", st_16232)
    assert trig_16232 is not None
    assert trig_16232["triggered"] is True
    assert trig_16232["milestone_station"] == "BNC"
    assert trig_16232["boarding_station"] == "CRLM"
    assert trig_16232["lead_time_mins"] == 25
    assert trig_16232["boarding_eta"] == "19:38"  # 19:34 + 4m delay

    # 5. 16527 (Yesvantpur - Kannur Express): Milestone BAND, Boards CRLM, Lead 25m
    st_16527 = {
        "train_no": "16527",
        "delay_minutes": 2,
        "stations": [
            {"code": "BAND", "name": "BANASWADI", "has_departed": True, "etd": "20:23", "std": "20:21"},
            {"code": "CRLM", "name": "CARMELARAM", "sta": "20:45", "std": "20:46"},
        ],
    }
    trig_16527 = rail_tracker.check_evening_milestone_trigger("16527", st_16527)
    assert trig_16527 is not None
    assert trig_16527["triggered"] is True
    assert trig_16527["milestone_station"] == "BAND"
    assert trig_16527["boarding_station"] == "CRLM"
    assert trig_16527["lead_time_mins"] == 25
    assert trig_16527["boarding_eta"] == "20:47"  # 20:45 + 2m delay

    # 6. 16236 (Tuticorin Express): Milestone BNC, Boards CRLM, Lead 25m
    st_16236 = {
        "train_no": "16236",
        "delay_minutes": 6,
        "stations": [
            {"code": "BNC", "name": "BANGALORE CANT", "has_departed": True, "etd": "21:34", "std": "21:28"},
            {"code": "CRLM", "name": "CARMELARAM", "sta": "21:50", "std": "21:51"},
        ],
    }
    trig_16236 = rail_tracker.check_evening_milestone_trigger("16236", st_16236)
    assert trig_16236 is not None
    assert trig_16236["triggered"] is True
    assert trig_16236["milestone_station"] == "BNC"
    assert trig_16236["boarding_station"] == "CRLM"
    assert trig_16236["lead_time_mins"] == 25
    assert trig_16236["boarding_eta"] == "21:56"  # 21:50 + 6m delay


def test_evening_train_switch_resets_milestone_fired_flags(tmp_path):
    """Verify switching evening_train in cmd_track or sync_from_supabase resets evening_milestone_fired and completed."""
    state_file = str(tmp_path / "commute_test_switch.json")
    store = rail_daemon.CommuteStateStore(file_path=state_file)
    bot = rail_daemon.TelegramClient("test_token", "12345", store=store)
    daemon = rail_daemon.RailDaemon(store=store, bot=bot)

    # Initial state: 16211 milestone already fired and completed
    store.state_data["evening_train"] = "16211"
    store.state_data["evening_milestone_fired"] = True
    store.state_data["evening_stepped_out"] = True
    store.state_data["evening_completed"] = True
    store.state_data["last_evening_delay_reported"] = 15

    # Switch to 16232 via cmd_track
    with patch.object(bot, "send_message"):
        daemon.cmd_track("16232")

    assert store.state_data["evening_train"] == "16232"
    assert store.state_data["evening_milestone_fired"] is False
    assert store.state_data["evening_stepped_out"] is False
    assert store.state_data["evening_completed"] is False
    assert store.state_data["last_evening_delay_reported"] == 0


def test_evening_delay_shift_sanitizes_stepped_out_and_past_times(tmp_path):
    """Verify evening delay shifts do not say 'extra time at desk' or show past leave-desk times when stepped out."""
    state_file = str(tmp_path / "commute_test_delay.json")
    store = rail_daemon.CommuteStateStore(file_path=state_file)
    bot = rail_daemon.TelegramClient("test_token", "12345", store=store)
    daemon = rail_daemon.RailDaemon(store=store, bot=bot)

    store.state_data["evening_train"] = "16211"
    store.state_data["evening_stepped_out"] = True
    store.state_data["last_evening_delay_reported"] = 6

    captured_messages = []
    bot.send_message = lambda msg, **kwargs: captured_messages.append(msg)

    fake_scan = [
        {
            "train_no": "16211",
            "train_name": "Yesvantpur - Salem Express",
            "boarding_station": "BLRR",
            "scheduled_departure": "16:35",
            "estimated_departure": "16:46",
            "leave_desk_time": "16:21",
            "lead_time_mins": 20,
            "delay_mins": 11,
            "current_location": "BPHI",
        }
    ]

    fake_status = {
        "train_no": "16211",
        "delay_minutes": 11,
        "current_station": "BPHI",
        "current_station_name": "Baiyyappanahalli Cabin",
        "stations": [
            {"code": "BLRR", "name": "BELANDUR ROAD", "has_departed": False},
        ],
    }

    with patch("rail_tracker.scan_evening_commute_options", return_value=fake_scan), \
         patch("rail_tracker.get_live_train_status", return_value=fake_status):
        daemon.handle_evening_tracking(current_time="16:39", now=datetime(2026, 11, 20, 16, 39))

    assert len(captured_messages) == 1
    sent = captured_messages[0]
    # Must NOT say 'You have extra time at desk!'
    assert "You have extra time at desk" not in sent
    # Must NOT show 'New Leave-Desk Time: ~16:21'
    assert "New Leave-Desk Time" not in sent
    # Must display platform delay update and platform arrival
    assert "Platform Delay Update" in sent
    assert "Revised BLRR Arrival" in sent
    assert "16:46" in sent


# =============================================================================
# 16. POST-WEEK LOG AUDIT REGRESSION TESTS (66584, RAILYATRI, RACES, POLLING)
# =============================================================================


def test_query_cris_transient_retry():
    """Verify query_cris retries once on empty body / ConnectionResetError and succeeds."""
    enc_payload = rail_tracker.encrypt_cris_payload(json.dumps({"TNM": "TEST", "STNS": [{"SC": "HSRA"}]}))
    empty_resp = MagicMock()
    empty_resp.read.return_value = b""
    empty_resp.__enter__.return_value = empty_resp

    ok_resp = MagicMock()
    ok_resp.read.return_value = json.dumps({"jsonIn": enc_payload}).encode("utf-8")
    ok_resp.__enter__.return_value = ok_resp

    with patch("urllib.request.urlopen", side_effect=[empty_resp, ok_resp]) as mock_open, \
         patch("time.sleep"):
        out = rail_tracker.query_cris("service=TrainRunningMob&trainNo=66584")
        assert out["TNM"] == "TEST"
        assert mock_open.call_count == 2


def test_cris_healthy_unavailable_does_not_trip_watchdog():
    """Valid CRIS JSON with 0 stations means CRIS is healthy; must not trip global Watchdog breaker."""
    rail_tracker.watchdog.reset()
    with patch.object(rail_tracker, "ALLOW_NETWORK", True), \
         patch("rail_tracker.fetch_cris_status", side_effect=rail_tracker.CrisTrainUnavailableError("0 stations")), \
         patch("rail_tracker.fetch_confirmtkt_status", side_effect=ValueError("unavailable")):
        st1 = rail_tracker.get_live_train_status("66584")
        st2 = rail_tracker.get_live_train_status("66584")
        assert st1["source"] == "STATIC_FALLBACK"
        assert st2["source"] == "STATIC_FALLBACK"
        assert rail_tracker.watchdog.consecutive_failures == 0
        assert rail_tracker.watchdog.is_circuit_open() is False


def test_fetch_confirmtkt_falls_back_to_railyatri_next_data():
    """When ConfirmTkt Astro page has no inline var data, Tier 2 parses RailYatri __NEXT_DATA__."""
    astro_html = "<html><body><astro-island component-url='/x.js'></astro-island></body></html>"
    next_payload = {
        "props": {
            "pageProps": {
                "ltsData": {
                    "success": True,
                    "train_number": "16212",
                    "train_name": "Salem - Yesvantpur Express",
                    "delay": 12,
                    "current_station_code": "KMLM",
                    "current_station_name": "KELAMANGALAM~",
                    "ahead_distance_text": "At station",
                    "previous_stations": [
                        {"station_code": "DPJ", "station_name": "DHARMAPURI", "sta": "06:41", "std": "06:42", "eta": "06:51", "etd": "06:52", "arrival_delay": 10, "platform_number": 1},
                        {"station_code": "KMLM", "station_name": "KELAMANGALAM", "sta": "08:04", "std": "08:05", "eta": "08:16", "etd": "08:17", "arrival_delay": 12, "platform_number": 1},
                    ],
                    "upcoming_stations": [
                        {"station_code": "HSRA", "station_name": "HOSUR", "sta": "08:19", "std": "08:20", "eta": "08:31", "etd": "08:32", "arrival_delay": 12, "platform_number": 1},
                    ],
                }
            }
        }
    }
    ry_html = f'<html><head><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_payload)}</script></head></html>'

    ct_resp = MagicMock()
    ct_resp.read.return_value = astro_html.encode("utf-8")
    ct_resp.__enter__.return_value = ct_resp

    ry_resp = MagicMock()
    ry_resp.read.return_value = ry_html.encode("utf-8")
    ry_resp.__enter__.return_value = ry_resp

    with patch("urllib.request.urlopen", side_effect=[ct_resp, ry_resp]):
        status = rail_tracker.fetch_confirmtkt_status("16212")
        assert status["source"] == "RailYatri"
        assert status["current_station"] == "KMLM"
        assert status["current_station_name"] == "KELAMANGALAM"
        assert status["delay_minutes"] == 12
        assert len(status["stations"]) == 3
        kmlm = next(s for s in status["stations"] if s["code"] == "KMLM")
        assert kmlm["has_arrived"] is True


def test_enforce_station_monotonicity_retains_name_and_arrival():
    """Backward jump rejection preserves station name and arrival flag on high-water station."""
    rail_tracker._MAX_STATION_PROGRESS.pop("66584", None)
    st_kmlm = {
        "train_no": "66584",
        "current_station": "KMLM",
        "current_station_name": "KELAMANGALAM",
        "delay_minutes": 18,
        "stations": [
            {"code": "DPJ", "name": "DHARMAPURI", "has_arrived": True, "has_departed": True},
            {"code": "KMLM", "name": "KELAMANGALAM", "has_arrived": True, "has_departed": False},
            {"code": "HSRA", "name": "HOSUR", "has_arrived": False, "has_departed": False},
        ],
    }
    rail_tracker._enforce_station_monotonicity("66584", st_kmlm)

    st_glitch = {
        "train_no": "66584",
        "current_station": "RYC",
        "current_station_name": "RAYAKKOTTAI",
        "delay_minutes": 10,
        "stations": [
            {"code": "DPJ", "name": "DHARMAPURI", "has_arrived": True, "has_departed": True},
            {"code": "KMLM", "name": "KELAMANGALAM", "has_arrived": False, "has_departed": False},
            {"code": "HSRA", "name": "HOSUR", "has_arrived": False, "has_departed": False},
        ],
    }
    fixed = rail_tracker._enforce_station_monotonicity("66584", st_glitch)
    assert fixed["current_station"] == "KMLM"
    assert fixed["current_station_name"] == "KELAMANGALAM"
    assert fixed["delay_minutes"] == 18
    assert next(s for s in fixed["stations"] if s["code"] == "KMLM")["has_arrived"] is True


def test_morning_prompt_no_overwrite_race_and_retry_on_reset(tmp_path):
    """Verify ConnectionResetError keeps morning_prompt_sent=False and stale Supabase doesn't clobber auto pick."""
    state_file = str(tmp_path / "race_state.json")
    store = rail_daemon.CommuteStateStore(file_path=state_file)
    store.state_data["date"] = "2026-11-23"
    store.state_data["alerts_enabled"] = True

    daemon = rail_daemon.RailDaemon(bot_token="tok", chat_id="1234", store=store)
    daemon.store._sync_to_supabase = MagicMock()

    weekday_morning = datetime(2026, 11, 23, 6, 45, 0, tzinfo=rail_daemon.IST_TZ)
    scan_mock = {
        "options": [
            {"train_no": "16212", "train_name": "Salem Express", "scheduled_departure": "08:20", "projected_departure": "08:50", "dest_eta": "09:38", "delay_mins": 30, "is_delayed": True}
        ],
        "recommended_train": {"train_no": "16212", "train_name": "Salem Express"},
        "rake_turnaround": {"rake_current_station_name": "YESVANTPUR", "rake_delay_mins": 0},
        "recommendation_reason": "Latest arrival before 11:30 AM",
    }

    # 1. Transport ConnectionResetError -> must NOT set morning_prompt_sent=True
    with patch.object(rail_daemon.TelegramClient, "send_message", rail_daemon.TelegramClient._real_send_message), \
         patch("rail_daemon.get_ist_now", return_value=weekday_morning), \
         patch("rail_tracker.scan_morning_commute_options", return_value=scan_mock), \
         patch("urllib.request.urlopen", side_effect=ConnectionResetError(104, "Connection reset by peer")):
        daemon.handle_morning_prompt("06:45", now=weekday_morning)
        assert daemon.store.state_data["morning_prompt_sent"] is False
        assert daemon.store.state_data["morning_train"] == "16212"
        assert daemon.bot.last_send_ambiguous is False

    # 2. Simulate stale Supabase row returning old morning_train=66596 with older last_updated
    daemon.store.state_data["last_updated"] = "2026-11-23T06:45:10+05:30"
    stale_sb = [{"date": "2026-11-23", "morning_train": "66596", "notes": "Morning window opened", "last_updated": "2026-11-23T06:44:00+05:30"}]
    stale_resp = MagicMock()
    stale_resp.read.return_value = json.dumps(stale_sb).encode("utf-8")
    stale_resp.__enter__.return_value = stale_resp
    with patch.object(rail_daemon, "SUPABASE_URL", "https://sb.test"), \
         patch.object(rail_daemon, "SUPABASE_KEY", "key"), \
         patch("urllib.request.urlopen", return_value=stale_resp):
        daemon.store.sync_from_supabase()
        assert daemon.store.state_data["morning_train"] == "16212"
        assert daemon.store.state_data.get("user_manually_selected_train") is not True

    # 3. Genuine newer manual dashboard pick SHOULD update and lock user_manually_selected_train
    fresh_manual = [{"date": "2026-11-23", "morning_train": "66596", "notes": "Tracking morning train 66596", "last_updated": "2026-11-23T06:46:00+05:30"}]
    fresh_resp = MagicMock()
    fresh_resp.read.return_value = json.dumps(fresh_manual).encode("utf-8")
    fresh_resp.__enter__.return_value = fresh_resp
    with patch.object(rail_daemon, "SUPABASE_URL", "https://sb.test"), \
         patch.object(rail_daemon, "SUPABASE_KEY", "key"), \
         patch("urllib.request.urlopen", return_value=fresh_resp):
        daemon.store.sync_from_supabase()
        assert daemon.store.state_data["morning_train"] == "66596"
        assert daemon.store.state_data.get("user_manually_selected_train") is True


def test_evening_prompt_retries_on_connection_reset(tmp_path):
    """Verify ConnectionResetError during handle_evening_prompt leaves evening_prompt_sent=False so next tick retries."""
    state_file = str(tmp_path / "ev_prompt.json")
    store = rail_daemon.CommuteStateStore(file_path=state_file)
    store.state_data["date"] = "2026-11-27"
    store.state_data["alerts_enabled"] = True

    daemon = rail_daemon.RailDaemon(bot_token="tok", chat_id="1234", store=store)
    daemon.store._sync_to_supabase = MagicMock()

    weekday_ev = datetime(2026, 11, 27, 14, 0, 10, tzinfo=rail_daemon.IST_TZ)
    opts = [{"train_no": "66585", "boarding_station": "BLRR", "scheduled_departure": "15:43", "leave_desk_time": "15:23"}]

    with patch.object(rail_daemon.TelegramClient, "send_message", rail_daemon.TelegramClient._real_send_message), \
         patch("rail_daemon.get_ist_now", return_value=weekday_ev), \
         patch("rail_tracker.scan_evening_commute_options", return_value=opts), \
         patch("urllib.request.urlopen", side_effect=ConnectionResetError(104, "Connection reset by peer")):
        daemon.handle_evening_prompt("14:00", now=weekday_ev)
        assert daemon.store.state_data["evening_prompt_sent"] is False

    # Clear retry cooldown and verify delivery marks sent
    daemon._last_evening_prompt_attempt = 0.0
    ok_resp = MagicMock()
    ok_resp.read.return_value = json.dumps({"ok": True, "result": {"message_id": 501}}).encode("utf-8")
    ok_resp.__enter__.return_value = ok_resp
    with patch.object(rail_daemon.TelegramClient, "send_message", rail_daemon.TelegramClient._real_send_message), \
         patch("rail_daemon.get_ist_now", return_value=weekday_ev), \
         patch("rail_tracker.scan_evening_commute_options", return_value=opts), \
         patch("urllib.request.urlopen", return_value=ok_resp):
        daemon.handle_evening_prompt("14:01", now=weekday_ev)
        assert daemon.store.state_data["evening_prompt_sent"] is True


def test_determine_poll_interval_no_morning_15m_blind_gaps_and_evening_critical():
    """Ensure late-running morning trains stay <= 60s and early evening trains hit 30s critical polling."""
    daemon = rail_daemon.RailDaemon()
    daemon.store.state_data["state"] = rail_daemon.STATE_MORNING_TRACKING
    daemon.store.state_data["morning_step_out_time"] = "08:53"
    daemon.store.state_data["morning_projected_dep"] = "09:03"

    # Delayed 16212 (>60m before step-out): must poll every 60s, NEVER 900s!
    assert daemon.determine_poll_interval("07:30") == rail_daemon.POLL_TIER_APPROACH

    # Late running after projected departure (-11m): must stay at 30s CRITICAL
    daemon.store.state_data["morning_step_out_time"] = "08:15"
    daemon.store.state_data["morning_projected_dep"] = "08:25"
    assert daemon.determine_poll_interval("08:39") == rail_daemon.POLL_TIER_CRITICAL

    # Evening train 16211 (leave_desk ~16:16) must hit 30s CRITICAL polling at 16:15
    daemon.store.state_data["state"] = rail_daemon.STATE_EVENING_TRACKING
    daemon.store.state_data["evening_train"] = "16211"
    daemon.store.state_data.pop("evening_leave_desk_time", None)
    assert daemon.determine_poll_interval("16:15") == rail_daemon.POLL_TIER_CRITICAL


def test_morning_stepped_out_sends_platform_delay_update(tmp_path):
    """When user already stepped out (morning_stepped_out=True), delay alerts show platform wait message."""
    state_file = str(tmp_path / "morning_plat.json")
    store = rail_daemon.CommuteStateStore(file_path=state_file)
    store.state_data["date"] = "2026-11-23"
    store.state_data["state"] = rail_daemon.STATE_MORNING_TRACKING
    store.state_data["morning_train"] = "66596"
    store.state_data["morning_stepped_out"] = True
    store.state_data["last_delay_reported"] = 0
    store.state_data["last_step_out_reported"] = "08:15"

    daemon = rail_daemon.RailDaemon(store=store)
    daemon.bot.send_message = MagicMock()
    daemon.store._sync_to_supabase = MagicMock()

    weekday_morning = datetime(2026, 11, 23, 8, 22, 0, tzinfo=rail_daemon.IST_TZ)
    scan_mock = {
        "options": [
            {
                "train_no": "66596",
                "train_name": "Hosur - Yesvantpur MEMU",
                "projected_departure": "08:35",
                "step_out_time": "08:25",
                "dest_eta": "09:13",
                "desk_eta": "09:43",
                "delay_mins": 10,
                "status": "BOARDING",
                "current_location": "Rake: HOSUR (HSRA)",
            }
        ],
        "recommended_train": {
            "train_no": "66596",
            "train_name": "Hosur - Yesvantpur MEMU",
            "projected_departure": "08:35",
            "step_out_time": "08:25",
            "dest_eta": "09:13",
            "desk_eta": "09:43",
            "delay_mins": 10,
            "status": "BOARDING",
        },
        "rake_turnaround": {
            "incoming_rake_train": "66595",
            "rake_current_station": "AEK",
            "rake_current_station_name": "ANEKAL ROAD",
            "rake_delay_mins": 10,
        },
        "statuses": {"66596": {"train_no": "66596", "stations": []}},
    }

    with patch("rail_tracker.scan_morning_commute_options", return_value=scan_mock):
        daemon.handle_morning_tracking("08:22", now=weekday_morning)
        assert daemon.bot.send_message.called
        sent = daemon.bot.send_message.call_args[0][0]
        assert "Platform Delay Update" in sent
        assert "Hosur PF1" in sent
        assert "at home" not in sent.lower()
        assert "New Step-Out Time" not in sent


def test_morning_tracking_allowed_after_0645_prompt(tmp_path):
    """Selecting a train right after the 06:45 AM prompt (e.g. 06:49 IST) must keep MORNING_TRACKING active."""
    store = rail_daemon.CommuteStateStore(file_path=str(tmp_path / "morning_0649.json"))
    store.state_data["date"] = "2026-11-30"
    store.state_data["state"] = rail_daemon.STATE_MORNING_TRACKING
    store.state_data["morning_train"] = "16212"
    store.state_data["morning_completed"] = False

    daemon = rail_daemon.RailDaemon(store=store)
    daemon.bot.send_message = MagicMock()
    daemon.store._sync_to_supabase = MagicMock()

    early_dt = datetime(2026, 11, 30, 6, 49, 0, tzinfo=rail_daemon.IST_TZ)
    scan_mock = {
        "options": [
            {
                "train_no": "16212",
                "train_name": "Salem - Yesvantpur Express",
                "projected_departure": "08:49",
                "step_out_time": "08:39",
                "dest_eta": "09:36",
                "desk_eta": "10:06",
                "delay_mins": 29,
                "status": "VIABLE",
                "current_location": "MARANDAHALLI (MZU)",
            }
        ],
        "recommended_train": {"train_no": "16212", "train_name": "Salem - Yesvantpur Express", "status": "VIABLE"},
        "rake_turnaround": {"incoming_rake_train": "66595", "rake_current_station": "BNC", "rake_current_station_name": "BENGALURU CANT", "rake_delay_mins": 0},
        "statuses": {"16212": {"train_no": "16212", "stations": []}},
    }

    with patch("rail_tracker.scan_morning_commute_options", return_value=scan_mock):
        daemon.handle_morning_tracking("06:49", now=early_dt)
        assert daemon.store.state_data["state"] == rail_daemon.STATE_MORNING_TRACKING
        assert daemon.store.state_data["morning_completed"] is False
        assert daemon.store.state_data["morning_projected_dep"] == "08:49"
        assert daemon.store.state_data["morning_step_out_time"] == "08:39"


def test_morning_milestone_syncs_delay_and_throttles_gradual_creep(tmp_path):
    """Milestone trigger syncs last_delay_reported (no 2s duplicate alert) and <5m / cooldown creep is suppressed."""
    store = rail_daemon.CommuteStateStore(file_path=str(tmp_path / "morning_throttle.json"))
    store.state_data["date"] = "2026-11-30"
    store.state_data["state"] = rail_daemon.STATE_MORNING_TRACKING
    store.state_data["morning_train"] = "16212"
    store.state_data["last_delay_reported"] = 40
    store.state_data["last_morning_delay_alert_time"] = "08:47"

    daemon = rail_daemon.RailDaemon(store=store)
    daemon.bot.send_message = MagicMock()
    daemon.store._sync_to_supabase = MagicMock()

    weekday_morning = datetime(2026, 11, 30, 8, 50, 0, tzinfo=rail_daemon.IST_TZ)
    scan_mock = {
        "options": [
            {
                "train_no": "16212",
                "train_name": "Salem - Yesvantpur Express",
                "projected_departure": "09:04",
                "step_out_time": "08:54",
                "dest_eta": "09:51",
                "desk_eta": "10:21",
                "delay_mins": 44,
                "status": "VIABLE",
                "current_location": "KELAMANGALAM (KMLM)",
            }
        ],
        "recommended_train": {"train_no": "16212", "train_name": "Salem - Yesvantpur Express", "status": "VIABLE"},
        "rake_turnaround": {"incoming_rake_train": "66595", "rake_current_station": "BNC", "rake_current_station_name": "BENGALURU CANT", "rake_delay_mins": 0},
        "statuses": {
            "16212": {
                "train_no": "16212",
                "current_station": "KMLM",
                "delay_minutes": 44,
                "stations": [{"code": "KMLM", "has_arrived": True, "has_departed": False}],
            }
        },
    }

    with patch("rail_tracker.scan_morning_commute_options", return_value=scan_mock):
        daemon.handle_morning_tracking("08:50", now=weekday_morning)
        # Only 1 message sent (milestone), NOT a second Platform Delay Update in the same step
        assert daemon.bot.send_message.call_count == 1
        assert store.state_data["morning_milestone_fired"] is True
        assert store.state_data["last_delay_reported"] == 44

        # Next poll 2 mins later with +5m shift (44 -> 49) still inside 5m cooldown -> suppressed
        daemon.bot.send_message.reset_mock()
        scan_mock["options"][0]["delay_mins"] = 49
        daemon.handle_morning_tracking("08:52", now=datetime(2026, 11, 30, 8, 52, 0, tzinfo=rail_daemon.IST_TZ))
        assert not daemon.bot.send_message.called

        # After 5+ mins elapsed AND >=5m shift -> Platform Delay Update fires cleanly
        scan_mock["options"][0]["delay_mins"] = 50
        daemon.handle_morning_tracking("08:56", now=datetime(2026, 11, 30, 8, 56, 0, tzinfo=rail_daemon.IST_TZ))
        assert daemon.bot.send_message.call_count == 1
        assert "Platform Delay Update" in daemon.bot.send_message.call_args[0][0]


def test_propagate_downstream_etas_prevents_backward_times():
    """Downstream unreached stations stay monotonically ordered and reflect upstream delay."""
    stations = [
        {
            "code": "HEB",
            "sta": "10:10",
            "std": "10:11",
            "eta": "10:51",
            "etd": "10:52",
            "has_arrived": True,
            "has_departed": True,
            "delay_arr": 41,
            "delay_dep": 41,
            "effective_delay": 41,
        },
        {
            "code": "LOGH",
            "sta": "10:15",
            "std": "10:16",
            "eta": "10:25",
            "etd": "10:26",
            "has_arrived": False,
            "has_departed": False,
            "delay_arr": 10,
            "delay_dep": 10,
            "effective_delay": 10,
        },
    ]
    out = rail_tracker._propagate_downstream_etas(stations, default_delay=41)
    assert out[0]["etd"] == "10:52"
    assert rail_tracker.minutes_difference("10:52", out[1]["eta"]) > 0
    assert out[1]["effective_delay"] >= 40
    assert rail_tracker.minutes_difference(out[1]["eta"], out[1]["etd"]) >= 1


def test_watchdog_per_train_circuit_isolation():
    """Failing one train trips only that train's circuit breaker without blocking sibling trains."""
    wd = rail_tracker.RailWatchdog(failure_threshold=2, circuit_cooldown_seconds=60.0)
    wd.record_failure("66596", "HTTP 503 #1")
    wd.record_failure("66596", "HTTP 503 #2")

    assert wd.is_circuit_open("66596") is True
    assert wd.is_circuit_open("16212") is False
    assert wd.is_train_alerted("66596") is True
    assert wd.is_train_alerted("16212") is False

    wd.record_success("66596")
    assert wd.is_circuit_open("66596") is False


def test_record_commute_history_uses_scheduled_dep_and_reconcile_mode(tmp_path):
    """record_commute_history populates scheduled_dep/actual_arr/duration and WFH/Bike reconciles mode."""
    store = rail_daemon.CommuteStateStore(file_path=str(tmp_path / "hist_store.json"))
    store.state_data["date"] = "2026-12-07"
    store.state_data["morning_step_out_time"] = "08:25"
    store.state_data["morning_projected_dep"] = "08:35"

    captured_requests = []

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b"[]"

    def _fake_urlopen(req, timeout=5):
        captured_requests.append((req.get_method(), req.full_url, json.loads(req.data.decode("utf-8"))))
        return _FakeResp()

    with patch.object(rail_daemon, "SUPABASE_URL", "https://example.supabase.co"), \
         patch.object(rail_daemon, "SUPABASE_KEY", "test-key"), \
         patch.object(rail_daemon.urllib.request, "urlopen", side_effect=_fake_urlopen):
        store.record_commute_history("MORNING", "16212", delay_mins=15)
        store.reconcile_commute_history_mode("MORNING", "WFH")

    assert len(captured_requests) == 2
    post_method, post_url, post_body = captured_requests[0]
    assert post_method == "POST"
    assert "/rest/v1/commute_history" in post_url
    assert post_body["scheduled_dep"] == "08:20"
    assert post_body["scheduled_arr"] == "09:07"
    assert post_body["actual_arr"] == "09:22"
    assert post_body["door_to_door_duration_mins"] == 87

    patch_method, patch_url, patch_body = captured_requests[1]
    assert patch_method == "PATCH"
    assert "direction=eq.MORNING" in patch_url
    assert patch_body == {"mode": "WFH"}


def test_handle_telegram_update_and_live_snapshot(tmp_path):
    """Unified handle_telegram_update processes commands/callbacks with audit logs; _capture_live_snapshot compacts raw blobs."""
    store = rail_daemon.CommuteStateStore(file_path=str(tmp_path / "tg_snap.json"))
    daemon = rail_daemon.RailDaemon(store=store)
    daemon.bot.send_message = MagicMock()
    daemon.bot.answer_callback = MagicMock()

    daemon._capture_live_snapshot(
        "MORNING",
        "16212",
        {
            "train_no": "16212",
            "train_name": "Salem Express",
            "current_station": "KMLM",
            "delay_minutes": 15,
            "is_delayed": True,
            "stations": [{"code": "HSRA", "sta": "08:18", "std": "08:20", "delay_mins": 15}],
            "raw": {"large": "ignored"},
        },
        [{"train_no": "16212", "delay_mins": 15, "projected_departure": "08:35"}],
    )
    snap = store.state_data["live_snapshot"]
    assert snap["train_no"] == "16212"
    assert snap["delay_minutes"] == 15
    assert "raw" not in snap
    assert snap["stations"][0]["code"] == "HSRA"

    with patch.object(store, "log_telegram_event") as mock_log:
        handled_cmd = daemon.handle_telegram_update({
            "update_id": 501,
            "message": {"message_id": 11, "text": "/status", "chat": {"id": "999"}},
        })
        assert handled_cmd is True
        mock_log.assert_called_once()
        assert mock_log.call_args[0][:2] == ("IN", "command")
        assert mock_log.call_args[1]["command"] == "/status"

        mock_log.reset_mock()
        handled_cb = daemon.handle_telegram_update({
            "update_id": 502,
            "callback_query": {"id": "cb1", "data": "track:16232", "message": {"message_id": 12, "chat": {"id": "999"}}},
        })
        assert handled_cb is True
        assert store.state_data["evening_train"] == "16232"
        assert mock_log.call_args[0][:2] == ("IN", "callback_query")


def test_evening_poll_interval_completed_and_leave_desk_proximity(tmp_path):
    """Completed evening runs enter standby and late evening trains don't spin at 30s hours early."""
    store = rail_daemon.CommuteStateStore(file_path=str(tmp_path / "ev_poll.json"))
    daemon = rail_daemon.RailDaemon(store=store)
    store.state_data["state"] = rail_daemon.STATE_EVENING_TRACKING
    store.state_data["evening_train"] = "16236"
    store.state_data.pop("evening_leave_desk_time", None)
    store.state_data["evening_completed"] = False

    # 18:35 for 21:25 departure is nearly 3 hours out -> approach (60s), not critical (30s)
    assert daemon.determine_poll_interval("18:35") == rail_daemon.POLL_TIER_APPROACH
    # 21:10 is within -35..30 mins of 21:25 -> critical (30s)
    assert daemon.determine_poll_interval("21:10") == rail_daemon.POLL_TIER_CRITICAL
    # Once completed -> standby (900s)
    store.state_data["evening_completed"] = True
    assert daemon.determine_poll_interval("21:10") == rail_daemon.POLL_TIER_STANDBY













