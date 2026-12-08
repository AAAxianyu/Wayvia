"""ADR 017: host memory, official sign-in and expiry causes, plus email delivery.

Synthetic private stores and a mock SMTP client only; nothing is sent anywhere.
"""

import json
import smtplib
import sqlite3
from types import SimpleNamespace

import pytest
from test_observability_alerts import NOW, build, row, write

from wayvia.observation_run import ObservationError
from wayvia.telemetry.alerts import AlertConfig, Channel, MailSettings, mail_message, mail_settings
from wayvia.telemetry.records import EvidenceError, stamp

# One second after the fixture's last sample, so this sample is unambiguously the
# latest one: records with an equal timestamp are ordered by their content hash.
LATER = NOW + 1
LOW = {"memory_available_bytes": 80 * 1024 * 1024, "memory_total_bytes": 1024 * 1024 * 1024}
ACCOUNT = {
    "host": "smtp.example.test",
    "port": 465,
    "sender": "wayvia@example.test",
    "username": "wayvia@example.test",
    "password": "app-specific-token",
}


@pytest.fixture
def setup(tmp_path):
    return build(tmp_path)


def watched(setup, **fields):
    """The fixture's watch with extra thresholds, and the evaluator for it."""
    config, stores, state, disk = setup
    watch = {**config.watches[0].model_dump(mode="json"), **fields}
    return AlertConfig.model_validate({"watches": [watch]}), stores, state, disk


def sample(store, **host):
    store.append(row(store, LATER, host=host), now=LATER)


def alert(result, category="observation_integrity"):
    return next(
        (a for a in result["alerts"] if a["category"] == category),
        {"causes": [], "uncertainty": []},
    )


def causes(result, category="observation_integrity"):
    return alert(result, category)["causes"]


def test_low_available_memory_on_a_fresh_sample_is_reported(setup):
    config, stores, state, disk = watched(setup, min_memory_available_bytes=128 * 1024 * 1024)
    sample(stores[0], **LOW)
    reported = causes(state.evaluate(config, now=LATER, disk_usage=disk))
    assert "ingress:host_memory_pressure" in reported
    assert "exit:host_memory_pressure" not in reported


def test_sustained_memory_pressure_is_reported_without_a_byte_threshold(setup):
    config, stores, state, disk = watched(setup, max_memory_pressure_avg60=20)
    sample(stores[1], pressure={"memory": {"some": {"avg60": 42.5}, "full": {}}})
    assert "exit:host_memory_pressure" in causes(state.evaluate(config, now=LATER, disk_usage=disk))


def test_pressure_at_the_threshold_is_not_yet_a_cause(setup):
    config, stores, state, disk = watched(setup, max_memory_pressure_avg60=20)
    sample(stores[1], pressure={"memory": {"some": {"avg60": 20}, "full": {}}})
    assert state.evaluate(config, now=LATER, disk_usage=disk)["alerts"] == []


def test_enough_memory_stays_quiet_and_a_stale_sample_stays_unknown(setup):
    config, stores, state, disk = watched(setup, min_memory_available_bytes=16 * 1024 * 1024)
    sample(stores[0], **LOW)
    assert state.evaluate(config, now=LATER, disk_usage=disk)["alerts"] == []
    # Far past the sample window: staleness is reported, memory is not guessed.
    later = causes(state.evaluate(config, now=LATER + 120, disk_usage=disk))
    assert "ingress:host_memory_pressure" not in later
    assert "ingress:collector_heartbeat_stale" in later


def test_an_absent_memory_field_is_unknown_rather_than_healthy(setup):
    config, stores, state, disk = watched(
        setup, min_memory_available_bytes=128 * 1024 * 1024, min_free_bytes=10**9
    )
    sample(stores[0], load1=0.5)
    reported = alert(state.evaluate(config, now=LATER, disk_usage=disk))
    assert "ingress:host_memory_pressure" not in reported["causes"]
    assert any("host_memory_unknown" in u for u in reported["uncertainty"])


def official(tmp_path, items, at=NOW, **fields):
    path = tmp_path / "official-status.json"
    write(
        path, {"schema_version": 1, "observed_at": stamp(at), "code": 0, "items": items, **fields}
    )
    return path


def test_a_route_waiting_for_sign_in_is_reported(setup, tmp_path):
    path = official(
        tmp_path, [{"id": "jp", "state": "ready"}, {"id": "sg", "state": "needs_signin"}]
    )
    config, _, state, disk = watched(setup, official_status_file=str(path))
    reported = causes(state.evaluate(config, now=NOW, disk_usage=disk))
    assert "official_signin_required" in reported
    assert "official_route_unavailable" not in reported


def test_a_broken_route_and_a_stale_file_are_separate_causes(setup, tmp_path):
    path = official(tmp_path, [{"id": "jp", "state": "broken"}], at=NOW - 4000)
    config, _, state, disk = watched(
        setup, official_status_file=str(path), official_status_max_age_seconds=900
    )
    reported = causes(state.evaluate(config, now=NOW, disk_usage=disk))
    assert {"official_route_unavailable", "official_status_stale"} <= set(reported)


def test_every_route_ready_stays_quiet(setup, tmp_path):
    path = official(tmp_path, [{"id": "jp", "state": "ready"}, {"id": "slot-1", "state": "ready"}])
    config, _, state, disk = watched(setup, official_status_file=str(path))
    assert state.evaluate(config, now=NOW, disk_usage=disk)["alerts"] == []


@pytest.mark.parametrize(
    "report",
    [
        {"schema_version": 2, "observed_at": stamp(NOW), "items": [{"state": "ready"}]},
        {"schema_version": 1, "observed_at": "not a time", "items": [{"state": "ready"}]},
        {"schema_version": 1, "observed_at": stamp(NOW), "items": []},
        {"schema_version": 1, "observed_at": stamp(NOW)},
    ],
)
def test_an_unusable_status_file_is_an_integrity_finding(setup, tmp_path, report):
    path = tmp_path / "official-status.json"
    write(path, report)
    config, _, state, disk = watched(setup, official_status_file=str(path))
    assert "official_status_unreadable" in causes(state.evaluate(config, now=NOW, disk_usage=disk))


def test_a_missing_status_file_is_an_integrity_finding(setup, tmp_path):
    config, _, state, disk = watched(setup, official_status_file=str(tmp_path / "absent.json"))
    assert "official_status_unreadable" in causes(state.evaluate(config, now=NOW, disk_usage=disk))


def control_database(directory, expires, revoked=None, usage_at=NOW):
    """A synthetic control database: subscription expiry plus a fresh usage reading."""
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / "control.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO settings VALUES('usage_state',?)",
        (json.dumps({"status": "ok", "observed_at": usage_at}),),
    )
    conn.execute(
        "CREATE TABLE subscriptions (id TEXT PRIMARY KEY, expires_at REAL NOT NULL,"
        " revoked_at REAL)"
    )
    for index, value in enumerate(expires):
        conn.execute(
            "INSERT INTO subscriptions VALUES(?,?,?)",
            (str(index), value, (revoked or {}).get(index)),
        )
    conn.commit()
    conn.close()
    path.chmod(0o600)
    return path


def expiring(setup, path, days=14):
    return watched(setup, usage_database=str(path), subscription_expiry_warning_days=days)


def test_a_subscription_close_to_expiry_is_reported(setup, tmp_path):
    path = control_database(tmp_path / "db", [NOW + 20 * 86400, NOW + 5 * 86400])
    config, _, state, disk = expiring(setup, path)
    assert "subscription_expiring" in causes(state.evaluate(config, now=NOW, disk_usage=disk))


def test_an_expired_subscription_is_its_own_cause(setup, tmp_path):
    path = control_database(tmp_path / "db", [NOW - 86400, NOW + 90 * 86400])
    config, _, state, disk = expiring(setup, path)
    assert "subscription_expired" in causes(state.evaluate(config, now=NOW, disk_usage=disk))


def test_a_revoked_subscription_is_not_an_expiry_finding(setup, tmp_path):
    path = control_database(tmp_path / "db", [NOW - 86400], revoked={0: NOW - 100})
    config, _, state, disk = expiring(setup, path)
    assert state.evaluate(config, now=NOW, disk_usage=disk)["alerts"] == []


def test_distant_expiry_stays_quiet(setup, tmp_path):
    path = control_database(tmp_path / "db", [NOW + 200 * 86400])
    config, _, state, disk = expiring(setup, path)
    assert state.evaluate(config, now=NOW, disk_usage=disk)["alerts"] == []


def test_an_unreadable_subscription_table_is_reported(setup, tmp_path):
    path = control_database(tmp_path / "db", [NOW + 86400])
    conn = sqlite3.connect(path)
    conn.executescript("DROP TABLE subscriptions;")
    conn.close()
    config, _, state, disk = expiring(setup, path)
    assert "subscription_state_unreadable" in causes(
        state.evaluate(config, now=NOW, disk_usage=disk)
    )


def test_expiry_thresholds_need_the_declared_database(setup):
    with pytest.raises(ValueError):
        watched(setup, subscription_expiry_warning_days=14, usage_database=None)


class FakeSMTP:
    """Stands in for smtplib; records what would have been sent."""

    def __init__(self, fail=False):
        self.fail, self.sent, self.account, self.context = fail, [], None, None

    def __call__(self, settings, context):
        self.settings, self.context = settings, context
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def login(self, username, password):
        self.account = (username, password)

    def send_message(self, message):
        if self.fail:
            raise smtplib.SMTPRecipientsRefused({})
        self.sent.append(message)


@pytest.fixture
def degraded(setup, tmp_path):
    """One pending alert event and an email channel with a private sending account."""
    config, stores, state, disk = setup
    stores[0].append(row(stores[0], NOW, "health_degraded", status="degraded"), now=NOW)
    state.evaluate(config, now=NOW, disk_usage=disk)
    secret = tmp_path / "mail.json"
    write(secret, ACCOUNT)
    return state, Channel(kind="smtp", destination="admin@example.test", authorization_file=secret)


def test_email_delivery_sends_one_message_per_event(degraded):
    state, channel = degraded
    client = FakeSMTP()
    result = state.deliver(channel, authorized=True, now=NOW, mail_factory=client)
    assert result["sent"] == 1 and result["failed"] == 0
    assert client.account == (ACCOUNT["username"], ACCOUNT["password"])
    assert client.context.check_hostname is True
    message = client.sent[0]
    assert message["To"] == "admin@example.test" and message["From"] == ACCOUNT["sender"]
    assert message["X-Wayvia-Event"] and message["Message-ID"]
    # Already delivered events are not sent again.
    again = FakeSMTP()
    assert state.deliver(channel, authorized=True, now=NOW + 1, mail_factory=again)["sent"] == 0
    assert again.sent == []


def test_a_refused_message_stays_pending_with_the_same_event_id(degraded):
    state, channel = degraded
    refused = FakeSMTP(fail=True)
    failed = state.deliver(channel, authorized=True, now=NOW, mail_factory=refused)
    assert failed["failed"] == 1 and failed["sent"] == 0 and refused.sent == []
    client = FakeSMTP()
    assert state.deliver(channel, authorized=True, now=NOW + 1, mail_factory=client)["sent"] == 1
    assert client.sent[0]["X-Wayvia-Event"]


def test_email_delivery_still_needs_explicit_authorization(degraded):
    state, channel = degraded
    client = FakeSMTP()
    with pytest.raises(EvidenceError):
        state.deliver(channel, authorized=False, now=NOW, mail_factory=client)
    assert client.sent == []


def test_the_message_carries_only_role_cause_time_and_evidence_age():
    data = {
        "software_version": "0.1.0",
        "watch_id": "pair",
        "path_id": "pair",
        "category": "path_health",
        "causes": ["fresh_degraded_or_recovery_failed"],
        "window": {"start": stamp(NOW - 300), "end": stamp(NOW)},
        "degraded_roles": ["ingress"],
        "last_health_evidence": {
            "ingress": {"observed_at": stamp(NOW - 30), "age_seconds": 30, "fresh": True}
        },
        "coverage": {"ingress": {"fraction": 0.97}, "exit": None},
        "next_action": "Review the incident timeline.",
    }
    settings = MailSettings.model_validate(ACCOUNT)
    message = mail_message("event-1", data, settings, "admin@example.test")
    body = message.get_content()
    assert "fresh_degraded_or_recovery_failed" in message["Subject"]
    assert "ingress health evidence" in body and "30s old" in body
    assert "ingress sample coverage: 0.97" in body and "exit sample coverage: unknown" in body
    assert "event id: event-1" in body
    for leaked in ("password", "app-specific", "smtp.example.test", "http://", "https://"):
        assert leaked not in body


@pytest.mark.parametrize(
    "channel",
    [
        {"kind": "smtp", "destination": "admin@example.test"},
        {"kind": "smtp", "destination": "not an address", "authorization_file": "/private/m.json"},
        {"kind": "smtp", "destination": "a@b, c@d", "authorization_file": "/private/m.json"},
    ],
)
def test_an_unusable_email_channel_is_rejected(channel):
    with pytest.raises(ValueError):
        Channel.model_validate(channel)


@pytest.mark.parametrize(
    "account",
    [
        {**ACCOUNT, "port": 25},
        {**ACCOUNT, "host": "smtp example"},
        {**ACCOUNT, "sender": "nobody"},
        {k: v for k, v in ACCOUNT.items() if k != "password"},
        {**ACCOUNT, "unexpected": "field"},
    ],
)
def test_an_unusable_sending_account_is_rejected(account, tmp_path):
    secret = tmp_path / "mail.json"
    write(secret, account)
    channel = Channel(kind="smtp", destination="admin@example.test", authorization_file=secret)
    with pytest.raises(EvidenceError):
        mail_settings(channel)


def test_a_world_readable_sending_account_is_refused(tmp_path):
    secret = tmp_path / "mail.json"
    secret.write_text(json.dumps(ACCOUNT))
    secret.chmod(0o644)
    channel = Channel(kind="smtp", destination="admin@example.test", authorization_file=secret)
    with pytest.raises(ObservationError):
        mail_settings(channel)


def test_the_fleet_status_file_matches_what_the_evaluator_reads(tmp_path, setup):
    from wayvia.provider.fleet import Fleet
    from wayvia.telemetry.alerts import official_causes
    from wayvia.telemetry.records import timestamp

    path = tmp_path / "official-status.json"
    report = Fleet.report_status(
        SimpleNamespace(), path, 3, {"slot-1": "needs_signin", "jp": "ready"}
    )
    assert report["items"] == [
        {"id": "jp", "state": "ready"},
        {"id": "slot-1", "state": "needs_signin"},
    ]
    assert path.stat().st_mode & 0o777 == 0o600
    # The evaluator reads that file as written, with no translation step between them.
    config, _, _, _ = watched(setup, official_status_file=str(path))
    written_at = timestamp(report["observed_at"])
    assert official_causes(config.watches[0], written_at) == ["official_signin_required"]
