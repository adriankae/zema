from __future__ import annotations

import threading

import httpx
import pytest
from telegram.error import InvalidToken

from app import telegram_runtime
from app.core.database import SessionLocal
from app.models import Account, TelegramBotSettings
from app.telegram_runtime import TelegramBotManager
from czm_cli.errors import CzmError, EXIT_CONFLICT
from czm_cli.telegram.setup import TelegramTokenRejected


def _dns_failure() -> CzmError:
    """What validate_bot_token raises when the container cannot resolve api.telegram.org."""
    try:
        raise httpx.ConnectError("[Errno -3] Temporary failure in name resolution")
    except httpx.ConnectError as exc:
        error = CzmError("Telegram bot token validation failed", exit_code=EXIT_CONFLICT)
        error.__cause__ = exc
        return error


def _row(settings_id: int) -> TelegramBotSettings:
    db = SessionLocal()
    try:
        row = db.get(TelegramBotSettings, settings_id)
        assert row is not None
        return row
    finally:
        db.close()


def _account() -> Account:
    db = SessionLocal()
    try:
        return db.query(Account).filter(Account.username == "admin").one()
    finally:
        db.close()


def _settings(**overrides) -> int:
    db = SessionLocal()
    try:
        account = db.query(Account).filter(Account.username == "admin").one()
        values = {
            "account_id": account.id,
            "bot_token_encrypted": "encrypted-token",
            "bot_username": "zema_bot",
            "allowed_chat_ids": [123],
            "allowed_user_ids": [],
            "is_enabled": True,
            "runtime_status": "stopped",
        }
        values.update(overrides)
        row = TelegramBotSettings(**values)
        db.add(row)
        db.commit()
        return row.id
    finally:
        db.close()


def test_reconcile_marks_disabled_running_bot_as_stopping(monkeypatch):
    settings_id = _settings(is_enabled=False, runtime_status="active")
    account = _account()
    manager = TelegramBotManager()
    monkeypatch.setattr(manager, "is_running", lambda account_id: account_id == account.id)
    monkeypatch.setattr(manager, "_stop_worker", lambda account_id: None)

    manager.reconcile()

    db = SessionLocal()
    try:
        row = db.get(TelegramBotSettings, settings_id)
        assert row is not None
        assert row.is_enabled is False
        assert row.runtime_status == "stopping"
        assert row.runtime_last_seen_at is not None
    finally:
        db.close()


def test_reconcile_records_start_failure_as_needs_attention_and_keeps_bot_enabled(monkeypatch):
    settings_id = _settings(is_enabled=True, runtime_status="starting")
    manager = TelegramBotManager()

    def fail_start(_db, _account):
        raise RuntimeError("boom")

    monkeypatch.setattr(manager, "start_for_account", fail_start)

    manager.reconcile()

    row = _row(settings_id)
    assert row.is_enabled is True
    assert row.runtime_status == "needs_attention"
    assert row.last_error == "boom (retrying in 5 s)"
    assert row.runtime_last_seen_at is not None


def test_reconcile_retries_after_network_failure_with_backoff(monkeypatch):
    settings_id = _settings(is_enabled=True, runtime_status="starting")
    account = _account()
    manager = TelegramBotManager()
    attempts: list[int] = []

    def start(_db, acct):
        attempts.append(acct.id)
        if len(attempts) == 1:
            raise _dns_failure()

    monkeypatch.setattr(manager, "start_for_account", start)

    manager.reconcile()
    row = _row(settings_id)
    assert row.is_enabled is True
    assert row.runtime_status == "needs_attention"
    assert row.last_error == (
        "Telegram bot token validation failed: [Errno -3] Temporary failure in name resolution (retrying in 5 s)"
    )

    manager.reconcile()
    assert attempts == [account.id], "no new attempt before the backoff has passed"

    manager._retries[account.id].retry_at = 0
    manager.reconcile()
    assert attempts == [account.id, account.id]


@pytest.mark.parametrize(
    "error",
    [
        TelegramTokenRejected("Telegram bot token validation failed", exit_code=EXIT_CONFLICT),
        telegram_runtime.TelegramSetupIncomplete("at least one allowed chat id is required"),
    ],
)
def test_reconcile_disables_bot_when_retrying_cannot_help(monkeypatch, error):
    settings_id = _settings(is_enabled=True, runtime_status="starting")
    account = _account()
    manager = TelegramBotManager()

    def fail_start(_db, _account):
        raise error

    monkeypatch.setattr(manager, "start_for_account", fail_start)

    manager.reconcile()

    row = _row(settings_id)
    assert row.is_enabled is False
    assert row.runtime_status == "needs_attention"
    assert row.last_error == str(error)
    assert account.id not in manager._retries


def test_disabling_bot_clears_pending_retry(monkeypatch):
    settings_id = _settings(is_enabled=True, runtime_status="starting")
    account = _account()
    manager = TelegramBotManager()
    def fail_start(_db, _account):
        raise _dns_failure()

    monkeypatch.setattr(manager, "start_for_account", fail_start)
    manager.reconcile()
    assert account.id in manager._retries

    db = SessionLocal()
    try:
        row = db.get(TelegramBotSettings, settings_id)
        row.is_enabled = False
        db.commit()
    finally:
        db.close()
    manager.reconcile()

    assert account.id not in manager._retries


def test_retry_backoff_doubles_up_to_a_minute_and_resets_after_healthy_run():
    manager = TelegramBotManager()

    delays = [manager._schedule_retry(1) for _ in range(6)]
    assert delays == [5, 10, 20, 40, 60, 60]

    assert manager._schedule_retry(1, ran_for=600) == 5


@pytest.mark.parametrize(
    ("error", "enabled_after"),
    [(_dns_failure(), True), (InvalidToken("Not Found"), False)],
)
def test_worker_failure_keeps_bot_enabled_only_for_transient_errors(monkeypatch, error, enabled_after):
    settings_id = _settings(is_enabled=True, runtime_status="active")
    account = _account()
    manager = TelegramBotManager()

    def fail_validation(_token):
        raise error

    monkeypatch.setattr(telegram_runtime, "validate_bot_token", fail_validation)

    worker = threading.Thread(
        target=manager._run,
        args=(account.id, "123456:token", "api-key", [123], [], True, False),
    )
    worker.start()
    worker.join(timeout=10)
    assert not worker.is_alive()

    row = _row(settings_id)
    assert row.is_enabled is enabled_after
    assert row.runtime_status == "needs_attention"
    assert row.stopped_at is not None
    assert ("retrying in 5 s" in row.last_error) is enabled_after


def test_describe_failure_includes_cause_and_hides_bot_token():
    # Built at runtime so secret scanners don't flag a token-shaped literal in the source.
    fake_token = "123456789" + ":" + "x" * 35
    try:
        raise httpx.ConnectError(f"failed for https://api.telegram.org/bot{fake_token}/getMe")
    except httpx.ConnectError as exc:
        error = CzmError("Telegram bot token validation failed", exit_code=EXIT_CONFLICT)
        error.__cause__ = exc

    assert telegram_runtime.describe_failure(error) == (
        "Telegram bot token validation failed: failed for https://api.telegram.org/bot<token>/getMe"
    )


def test_main_loop_survives_a_failed_reconcile(monkeypatch):
    calls: list[str] = []

    class StopLoop(Exception):
        pass

    def failing_reconcile():
        calls.append("reconcile")
        raise RuntimeError("database unreachable")

    def stop_on_sleep(_seconds):
        raise StopLoop

    monkeypatch.setattr(telegram_runtime.telegram_bot_manager, "reconcile", failing_reconcile)
    monkeypatch.setattr(telegram_runtime.time, "sleep", stop_on_sleep)

    with pytest.raises(StopLoop):
        telegram_runtime.main()
    assert calls == ["reconcile"]


def test_reconcile_stops_worker_after_settings_reset(monkeypatch):
    stopped: list[int] = []
    manager = TelegramBotManager()
    monkeypatch.setattr(manager, "_running_account_ids", lambda: {999})
    monkeypatch.setattr(manager, "_stop_worker", stopped.append)

    manager.reconcile()

    assert stopped == [999]
