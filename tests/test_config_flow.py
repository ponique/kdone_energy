"""새 월패드 번호는 사용자가 고를 때만 요청한다(요청하면 휴대폰 앱 인증이 풀린다)."""
import json
from pathlib import Path

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType

import custom_components.kdone_energy as integration
from custom_components.kdone_energy.const import DOMAIN

from .conftest import DAY, jwt

LOGIN, USED = "/users/login2", "/used/list"
REQUEST, CERTIFY = "/users/certification-code", "/users/certification"


async def configure(hass, result, data):
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    await hass.async_block_till_done()
    return result


async def rejected_entry(hass, kd, make_entry):
    """앱이 번호를 5678로 다시 인증해 HA의 1234가 거절된 상태."""
    kd.number = "5678"
    entry = make_entry(jwt(-DAY))
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_rejected_number_does_not_request_new_one(hass, kd, make_entry):
    entry = await rejected_entry(hass, kd, make_entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert kd.calls == [LOGIN]
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["step_id"] == "choose"
    assert kd.number == "5678"  # 앱 인증 유지


async def test_reauth_with_app_number(hass, kd, make_entry):
    entry = await rejected_entry(hass, kd, make_entry)
    (flow,) = hass.config_entries.flow.async_progress()
    result = await configure(hass, flow, {"next_step_id": "existing_number"})
    assert result["step_id"] == "existing_number"
    result = await configure(hass, result, {"certify_number": "0000"})
    assert result["errors"] == {"base": "number_rejected"}
    result = await configure(hass, result, {"certify_number": " 5678 "})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["app_certify"] == "5678" and entry.data["access_token"] == kd.new_token
    assert kd.count(REQUEST) == kd.count(CERTIFY) == 0 and kd.number == "5678"


async def test_reauth_with_new_number(hass, kd, make_entry):
    entry = await rejected_entry(hass, kd, make_entry)
    (flow,) = hass.config_entries.flow.async_progress()
    result = await configure(hass, flow, {"next_step_id": "new_number"})
    assert result["step_id"] == "certify" and kd.count(REQUEST) == 1
    result = await configure(hass, result, {"certify_number": "1"})
    assert result["errors"] == {"base": "invalid_code"}
    result = await configure(hass, result, {"certify_number": "9999"})
    assert result["reason"] == "reauth_successful"
    assert kd.count(REQUEST) == 1 and entry.state is ConfigEntryState.LOADED


async def test_reconfigure_switches_number_while_running(hass, kd, make_entry):
    token = jwt(20 * DAY)
    kd.valid.add(token)
    entry = make_entry(token)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    kd.number = "5678"
    kd.calls.clear()
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.MENU and kd.calls == []
    result = await configure(hass, result, {"next_step_id": "existing_number"})
    result = await configure(hass, result, {"certify_number": "0000"})
    assert entry.data["app_certify"] == "1234" and entry.data["access_token"] == token  # 실패하면 그대로
    result = await configure(hass, result, {"certify_number": "5678"})
    assert result["reason"] == "reconfigure_successful"
    assert entry.state is ConfigEntryState.LOADED and entry.data["app_certify"] == "5678"
    assert kd.count(REQUEST) == 0 and (kd.count(LOGIN), kd.count(USED)) == (2, 12)


@pytest.mark.parametrize("number", [None, "0000", "1234"])
async def test_new_setup_never_requests_by_itself(hass, kd, monkeypatch, number):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    data = {"username": "someuser", "password": "pw"} | ({"app_certify": number} if number else {})
    result = await configure(hass, result, data)
    result = await configure(hass, result, {"complex": "1"})
    assert kd.count(REQUEST) == 0
    if number == "1234":
        assert result["type"] is FlowResultType.CREATE_ENTRY
    else:
        assert result["type"] is FlowResultType.MENU and result["step_id"] == "choose"


def test_translations_have_same_keys():
    def keys(o, prefix=""):
        return {k2 for k, v in o.items() for k2 in keys(v, f"{prefix}/{k}")} if isinstance(o, dict) else {prefix}

    root = Path(integration.__file__).parent
    base, ko, en = (keys(json.loads((root / f).read_text())) for f in ("strings.json", "translations/ko.json", "translations/en.json"))
    assert base == ko == en
