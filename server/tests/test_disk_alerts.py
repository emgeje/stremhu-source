import asyncio

import pytest

from app.modules.notifications import service as notifications_service_module
from app.modules.notifications.disk import DiskUsage, classify_usage, worst_usage
from app.modules.notifications.service import NotificationsService
from app.modules.settings.enums import DiskAlertLevelEnum as Level
from app.modules.settings.schemas.internal import (
    DiskAlertSettings,
    DiskAlertState,
    EmailNotificationSettings,
    NotificationSettings,
    TelegramNotificationSettings,
)

GIB = 1024**3


def usage(percent: float, total: int = 1000 * GIB) -> DiskUsage:
    used = int(total * percent / 100)
    return DiskUsage(path="/data", total=total, used=used, free=total - used)


SETTINGS = DiskAlertSettings(warning_percent=85, critical_percent=95)


@pytest.mark.parametrize(
    ("percent", "previous", "expected"),
    [
        (50, Level.OK, Level.OK),
        (86, Level.OK, Level.WARNING),
        (96, Level.OK, Level.CRITICAL),
        (99.5, Level.OK, Level.FULL),
        # Holtsáv: a küszöb alá esés után is marad a szint, amíg 2%-nál többet nem javul
        (84, Level.WARNING, Level.WARNING),
        (82, Level.WARNING, Level.OK),
        (94, Level.CRITICAL, Level.CRITICAL),
        (90, Level.CRITICAL, Level.WARNING),
    ],
)
def test_classify_usage(percent, previous, expected):
    assert classify_usage(usage(percent), SETTINGS, previous) == expected


def test_classify_usage_full_when_less_than_1gib_free():
    assert classify_usage(usage(50, total=GIB), SETTINGS) == Level.FULL


def test_thresholds_must_be_ordered():
    with pytest.raises(ValueError):
        DiskAlertSettings(warning_percent=95, critical_percent=90)


class FakeSettingsService:
    def __init__(self):
        self.notifications = NotificationSettings(
            server_name="Teszt",
            telegram=TelegramNotificationSettings(
                enabled=True, bot_token="token", chat_id="1"
            ),
        )
        self.state = DiskAlertState()

    def get_notifications(self):
        return self.notifications

    def get_disk_alert_state(self):
        return self.state

    def save_disk_alert_state(self, state):
        self.state = state

    def get_app_url(self):
        return "https://stremhu.example.hu"


def test_check_disk_space_notification_flow(monkeypatch):
    sent = []
    current = {"percent": 50.0}

    async def fake_send_telegram(_settings, message):
        sent.append(message)

    monkeypatch.setattr(
        notifications_service_module, "send_telegram", fake_send_telegram
    )
    monkeypatch.setattr(
        notifications_service_module,
        "collect_disk_usages",
        lambda: [usage(current["percent"])],
    )

    settings_service = FakeSettingsService()
    service = NotificationsService(settings_service)  # type: ignore[arg-type]

    def run(percent: float):
        current["percent"] = percent
        asyncio.run(service.check_disk_space())
        return len(sent), settings_service.state.level

    assert run(50) == (0, Level.OK)
    assert run(87) == (1, Level.WARNING)
    assert run(88) == (1, Level.WARNING)  # ugyanaz a szint, nincs ismétlés
    assert run(96) == (2, Level.CRITICAL)
    assert run(99.6) == (3, Level.FULL)

    # Emlékeztető a beállított idő elteltével
    settings_service.state.notified_at -= 25 * 3600
    assert run(99.6) == (4, Level.FULL)
    assert "emlékeztető" in sent[-1].title

    # Javulás: csendes visszaminősítés, majd helyreállási üzenet
    assert run(90) == (4, Level.WARNING)
    assert run(60) == (5, Level.OK)
    assert "Rendben" in sent[-1].title
    assert sent[-1].link == "https://stremhu.example.hu/dashboard/system"


def test_check_disk_space_retries_when_sending_fails(monkeypatch):
    from app.modules.notifications.channels import NotificationChannelError

    async def failing_send(_settings, _message):
        raise NotificationChannelError("hiba")

    monkeypatch.setattr(notifications_service_module, "send_telegram", failing_send)
    monkeypatch.setattr(
        notifications_service_module, "collect_disk_usages", lambda: [usage(97)]
    )

    settings_service = FakeSettingsService()
    service = NotificationsService(settings_service)  # type: ignore[arg-type]
    asyncio.run(service.check_disk_space())

    # Sikertelen küldés után az állapot nem változik, így a következő futás újrapróbálja.
    assert settings_service.state.level == Level.OK


class FakeStorageService:
    def __init__(self, status):
        self.status = status

    def get_status(self):
        return self.status


def test_seed_mode_counts_evictable_torrents_as_free(monkeypatch):
    from types import SimpleNamespace

    from app.config import config
    from app.modules.settings.schemas.internal import SystemSettings

    monkeypatch.setattr(
        notifications_service_module, "collect_disk_usages", lambda: [usage(97)]
    )

    settings_service = FakeSettingsService()
    settings_service.find_system = lambda: SystemSettings(  # type: ignore[attr-defined]
        seed_until_space_needed=True
    )
    storage_service = FakeStorageService(
        SimpleNamespace(
            capacity_bytes=1000 * GIB,
            available_bytes=30 * GIB,
            evictable_bytes=400 * GIB,
        )
    )
    service = NotificationsService(
        settings_service,  # type: ignore[arg-type]
        storage_service,  # type: ignore[arg-type]
    )

    usages = service._collect_usages()
    assert usages[0].path == str(config.downloads_dir)
    assert usages[0].free == 430 * GIB
    assert usages[0].reclaimable == 400 * GIB
    assert classify_usage(usages[0], SETTINGS) == Level.OK

    # Seed mód nélkül a sima lemezhasználat számít
    settings_service.find_system = lambda: SystemSettings()  # type: ignore[attr-defined]
    assert classify_usage(service._collect_usages()[0], SETTINGS) == Level.CRITICAL


def test_exceeded_manual_limit_reduces_reclaimable_space(monkeypatch):
    from app.modules.settings.schemas.internal import SystemSettings
    from app.modules.storage.schemas.internal import StorageModeEnum, StorageStatus

    monkeypatch.setattr(notifications_service_module, "collect_disk_usages", lambda: [])
    settings_service = FakeSettingsService()
    settings_service.find_system = lambda: SystemSettings(  # type: ignore[attr-defined]
        seed_until_space_needed=True, storage_limit_bytes=1000 * GIB
    )
    status = StorageStatus(
        mode=StorageModeEnum.MANUAL,
        capacity_bytes=1000 * GIB,
        used_bytes=1200 * GIB,
        free_bytes=0,
        pending_bytes=0,
        reserve_bytes=5 * GIB,
        disk_total_bytes=4000 * GIB,
        disk_free_bytes=2000 * GIB,
        evictable_count=30,
        evictable_bytes=300 * GIB,
    )
    service = NotificationsService(
        settings_service,  # type: ignore[arg-type]
        FakeStorageService(status),  # type: ignore[arg-type]
    )

    # A 300 GiB törlése után 900 GiB marad az 1000-ből
    assert service._collect_usages()[0].percent == 90.0


def test_nearly_full_small_disk_is_not_hidden_by_larger_one():
    large = usage(85)
    small = DiskUsage(
        path="/system", total=5 * GIB, used=int(4.2 * GIB), free=int(0.8 * GIB)
    )
    settings = DiskAlertSettings(warning_percent=90, critical_percent=95)

    assert small.percent < large.percent
    assert worst_usage([large, small], settings) is small


@pytest.mark.parametrize("bot_token", ["1:a\nb", "1:ab"])
def test_unexpected_channel_error_does_not_resend_email(monkeypatch, bot_token):
    sent = []

    async def fake_send_email(_settings, message):
        sent.append(message)

    async def broken_send_telegram(_settings, _message):
        raise RuntimeError("váratlan")

    monkeypatch.setattr(notifications_service_module, "send_email", fake_send_email)
    if "\n" not in bot_token:
        monkeypatch.setattr(
            notifications_service_module, "send_telegram", broken_send_telegram
        )
    monkeypatch.setattr(
        notifications_service_module, "collect_disk_usages", lambda: [usage(97)]
    )

    settings_service = FakeSettingsService()
    settings_service.notifications.email = EmailNotificationSettings(enabled=True)
    settings_service.notifications.telegram.bot_token = bot_token
    service = NotificationsService(settings_service)  # type: ignore[arg-type]

    for _ in range(3):
        asyncio.run(service.check_disk_space())

    assert len(sent) == 1
    assert settings_service.state.level == Level.CRITICAL


def test_email_encoding_error_is_reported(monkeypatch):
    from app.modules.notifications import channels
    from app.modules.notifications.messages import NotificationMessage

    def fail(*_):
        "jelszóő".encode("ascii")

    monkeypatch.setattr(channels, "_send_email_sync", fail)

    with pytest.raises(channels.NotificationChannelError, match="karaktert"):
        asyncio.run(
            channels.send_email(
                EmailNotificationSettings(), NotificationMessage(title="t", summary="s")
            )
        )
