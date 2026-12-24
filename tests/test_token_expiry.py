"""토큰 만료(30일), HTTP 404 거절, 설정 실패 시 재시도 제한."""
from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.kdone_energy import _next_update_time
from custom_components.kdone_energy.api import redact, token_expiry
from custom_components.kdone_energy.const import DOMAIN

from .conftest import DAY, jwt

LOGIN, USED = "/users/login2", "/used/list"
FULL_RUN = 12  # 6항목 x (Month + Day)


async def setup(hass, entry):
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def states(hass):
    return [s.state for s in hass.states.async_all("sensor")]


async def refresh(hass, entry):
    await hass.data[DOMAIN][entry.entry_id].async_refresh()
    await hass.async_block_till_done()


async def test_valid_token_does_not_login(hass, kd, make_entry):
    token = jwt(20 * DAY)
    kd.valid.add(token)
    entry = make_entry(token)
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert (kd.count(LOGIN), kd.count(USED)) == (0, FULL_RUN)
    assert len(states(hass)) == 24 and "unavailable" not in states(hass)


@pytest.mark.parametrize("reject", ["404", "404_plain", "8801"])
async def test_server_rejects_token_while_running(hass, kd, make_entry, reject):
    """12-22 장애 재현: 운영 중 토큰이 거절되면 한 번 재로그인하고 회복한다."""
    token = jwt(20 * DAY)
    kd.valid.add(token)
    entry = make_entry(token)
    await setup(hass, entry)
    kd.valid.clear()
    kd.reject = reject
    kd.calls.clear()
    await refresh(hass, entry)
    assert "unavailable" not in states(hass)
    assert (kd.count(LOGIN), kd.count(USED)) == (1, FULL_RUN - 6 + 1)  # Month 캐시 + 거절 1회
    assert entry.data["access_token"] == kd.new_token


@pytest.mark.parametrize("ttl", [-DAY, 9.5 * 3600])
async def test_expired_or_expiring_token_renewed_first(hass, kd, make_entry, ttl):
    token = jwt(ttl)
    if ttl > 0:
        kd.valid.add(token)
    entry = make_entry(token)
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert kd.calls[0] == LOGIN and (kd.count(LOGIN), kd.count(USED)) == (1, FULL_RUN)
    assert entry.data["access_token"] == kd.new_token
    assert entry.data["app_certify"] == "1234"


async def test_unreadable_token_falls_back_to_404(hass, kd, make_entry):
    entry = make_entry("opaque")
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert (kd.count(LOGIN), kd.count(USED)) == (1, FULL_RUN + 1)


async def test_early_renewal_failure_uses_remaining_token(hass, kd, make_entry):
    token = jwt(9.5 * 3600)
    kd.valid.add(token)
    kd.login_mode = "error"
    entry = make_entry(token)
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert kd.count(LOGIN) == 1


async def test_endpoint_gone_stops_after_one_login_and_no_retry_loop(hass, kd, make_entry, freezer):
    """새 토큰도 404면 토큰 문제가 아니다: 3회 호출로 끝내고 다음 06:17에만 재시도."""
    freezer.move_to(datetime(2026, 12, 24, 1, 0, tzinfo=UTC))
    await hass.config.async_set_time_zone("Asia/Seoul")  # 10:00 KST
    kd.used_down = 404
    entry = make_entry(jwt(20 * DAY))
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert kd.calls == [USED, LOGIN, USED]
    assert entry.data["access_token"] == kd.new_token  # 새 토큰은 보존

    async def advance(to):
        freezer.move_to(to)
        async_fire_time_changed(hass, to)
        await hass.async_block_till_done(wait_background_tasks=True)

    start = dt_util.utcnow()
    for minutes in (1, 15, 60, 600, 1200):
        await advance(start + timedelta(minutes=minutes))
    assert len(kd.calls) == 3

    kd.used_down = 0
    await advance(datetime(2026, 12, 24, 21, 17, 1, tzinfo=UTC))  # 12-25 06:17 KST
    assert entry.state is ConfigEntryState.LOADED
    assert kd.count(LOGIN) == 1


async def test_remove_after_failure_cancels_retry(hass, kd, make_entry):
    kd.used_down = 500
    entry = make_entry(jwt(20 * DAY))
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR and kd.calls == [USED]  # 500은 재로그인 안 함
    await hass.config_entries.async_remove(entry.entry_id)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(days=2))
    await hass.async_block_till_done()
    assert kd.calls == [USED]


async def test_unreachable_server_keeps_ha_retry(hass, kd, make_entry):
    await kd.stop()
    entry = make_entry(jwt(20 * DAY))
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    await hass.config_entries.async_unload(entry.entry_id)


async def test_certification_rejected_starts_reauth(hass, kd, make_entry):
    kd.login_mode = "404"
    entry = make_entry(jwt(-DAY))
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert kd.count(LOGIN) == 1 and kd.count(USED) == 0
    assert [f["context"]["source"] for f in hass.config_entries.flow.async_progress()] == ["reauth"]


async def test_login_error_aborts_whole_run(hass, kd, make_entry):
    """로그인이 일반 오류면 항목마다 반복하지 않고 한 번에 중단한다."""
    kd.login_mode = "error"
    entry = make_entry(jwt(20 * DAY))
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert kd.calls == [USED, LOGIN]
    await hass.config_entries.async_remove(entry.entry_id)


async def test_log_has_code_but_no_secrets(hass, kd, make_entry, caplog):
    token = jwt(20 * DAY)
    entry = make_entry(token)
    await setup(hass, entry)
    assert "/used/list HTTP 404: Error_Cd=8801" in caplog.text
    for secret in (token, kd.new_token, "someuser"):
        assert secret not in caplog.text


def test_helpers():
    assert token_expiry(None) is token_expiry("a.b.c") is token_expiry("opaque") is None
    assert abs(token_expiry(jwt(DAY)) - datetime.now(UTC) - timedelta(days=1)) < timedelta(seconds=5)
    assert redact("Cannot POST /used/list") == "Cannot POST /used/list"
    now = datetime(2026, 12, 24, 6, 17, tzinfo=UTC)
    assert _next_update_time(now) == now + timedelta(days=1)
    assert _next_update_time(now - timedelta(minutes=1)) == now
