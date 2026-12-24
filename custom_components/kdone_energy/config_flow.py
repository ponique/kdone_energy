"""Config flow: 아이디/비번 -> 단지 선택 -> (필요 시) 인증번호.

월패드 새 번호를 요청하면 이전 번호가 무효가 되어 휴대폰 앱 인증이 풀리는 것으로 보인다(2026-12-24).
그래서 새 번호는 사용자가 메뉴에서 직접 고를 때만 요청하고, 기본은 앱에서 쓰는 번호로 로그인만 한다.
"""
from __future__ import annotations

import logging
import re
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .api import KDOneClient, KDOneError, KDOneNeedCertification
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_APP_CERTIFY,
    CONF_CERT_NUMBER,
    CONF_COMPLEX,
    CONF_REFRESH_TOKEN,
    CONF_START_MONTH,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


class KDOneConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._client: KDOneClient | None = None
        self._complexes: list[dict[str, Any]] = []
        self._entry: ConfigEntry | None = None  # 재인증/재구성 대상
        self._start_month: str | None = None

    # 1) 계정 ------------------------------------------------------------
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            start = (user_input.get(CONF_START_MONTH) or "").strip()
            if start and not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", start):
                errors[CONF_START_MONTH] = "invalid_month"
            self._start_month = start or None
        if user_input is not None and not errors:
            self._client = KDOneClient(
                async_get_clientsession(self.hass),
                user_input[CONF_USERNAME],
                user_input[CONF_PASSWORD],
                # 이미 월패드 인증을 마친 번호(휴대폰 앱 등)가 있으면 그 번호로 로그인만 한다.
                app_certify=(user_input.get(CONF_APP_CERTIFY) or "").strip() or None,
            )
            try:
                self._complexes = await self._client.get_complexes()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("단지 목록 조회 실패")
                errors["base"] = "cannot_connect"
            else:
                return await self.async_step_complex()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME): str,
                    vol.Required(CONF_PASSWORD): str,
                    vol.Optional(CONF_APP_CERTIFY): str,
                    vol.Optional(CONF_START_MONTH): str,
                }
            ),
            errors=errors,
        )

    # 2) 단지 ------------------------------------------------------------
    async def async_step_complex(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        assert self._client
        if user_input is not None:
            self._client.complex_id = user_input[CONF_COMPLEX]
            await self.async_set_unique_id(f"{self._client.complex_id}_{self._client.username}")
            self._abort_if_unique_id_configured()
            if not self._client.app_certify:
                return await self.async_step_choose()
            if error := await self._try_login():
                if error != "number_rejected":
                    errors["base"] = error
                else:
                    return await self.async_step_choose()
            else:
                return self._finish()
        options = [
            SelectOptionDict(
                value=str(c.get("Complex")),
                label=f"{c.get('Complex_Name', '')} ({c.get('Complex_Addr', '')})",
            )
            for c in self._complexes
        ]
        return self.async_show_form(
            step_id="complex",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_COMPLEX): SelectSelector(
                        SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN)
                    )
                }
            ),
            errors=errors,
        )

    async def _try_login(self) -> str | None:
        """현재 번호로 로그인만 한다(새 번호를 요청하지 않는다). 실패하면 오류 키."""
        assert self._client
        try:
            await self._client.login()
        except KDOneNeedCertification:
            return "number_rejected"
        except KDOneError as err:
            _LOGGER.warning("로그인 실패: %s", err)
            return "invalid_auth"
        except (aiohttp.ClientError, TimeoutError):
            _LOGGER.exception("로그인 요청 실패")
            return "cannot_connect"
        return None

    # 3) 인증번호: 앱에서 쓰는 번호 입력 또는 새 번호 요청 ---------------------------
    async def async_step_choose(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="choose", menu_options=["existing_number", "new_number"])

    async def async_step_existing_number(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        assert self._client
        if user_input is not None:
            self._client.app_certify = user_input[CONF_CERT_NUMBER].strip()
            if error := await self._try_login():
                errors["base"] = error
            else:
                return self._finish()
        return self.async_show_form(
            step_id="existing_number",
            data_schema=vol.Schema({vol.Required(CONF_CERT_NUMBER): str}),
            errors=errors,
        )

    async def async_step_new_number(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """월패드로 새 번호 요청. 휴대폰 앱 인증이 풀릴 수 있어 사용자가 고를 때만 온다."""
        assert self._client
        try:
            await self._client.request_certification_code()
        except KDOneError as err:
            _LOGGER.warning("인증번호 요청 실패: %s", err)
            return self.async_abort(reason="invalid_auth")
        except (aiohttp.ClientError, TimeoutError):
            _LOGGER.exception("인증번호 요청 실패")
            return self.async_abort(reason="cannot_connect")
        return await self.async_step_certify()

    async def async_step_certify(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        assert self._client
        if user_input is not None:
            try:
                await self._client.certify(user_input[CONF_CERT_NUMBER].strip())
                return self._finish()
            except (KDOneError, KDOneNeedCertification) as err:
                _LOGGER.warning("인증 실패: %s", err)
                errors["base"] = "invalid_code"
            except (aiohttp.ClientError, TimeoutError):
                _LOGGER.exception("인증 요청 실패")
                errors["base"] = "cannot_connect"
        return self.async_show_form(
            step_id="certify",
            data_schema=vol.Schema({vol.Required(CONF_CERT_NUMBER): str}),
            errors=errors,
        )

    # 재인증(번호 거절 시)과 재구성(번호만 바꿀 때) ------------------------------
    def _client_for(self, entry: ConfigEntry) -> KDOneClient:
        self._entry = entry
        return KDOneClient(
            async_get_clientsession(self.hass),
            entry.data[CONF_USERNAME],
            entry.data[CONF_PASSWORD],
            complex_id=entry.data[CONF_COMPLEX],
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        self._client = self._client_for(self._get_reauth_entry())
        return await self.async_step_choose()

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self._client = self._client_for(self._get_reconfigure_entry())
        return await self.async_step_choose()

    def _finish(self) -> ConfigFlowResult:
        c = self._client
        assert c
        data = {
            CONF_USERNAME: c.username,
            CONF_PASSWORD: c.password,
            CONF_COMPLEX: c.complex_id,
            CONF_APP_CERTIFY: c.app_certify,
            CONF_ACCESS_TOKEN: c.access_token,
            CONF_REFRESH_TOKEN: c.refresh_token,
        }
        if self._entry:
            data[CONF_START_MONTH] = self._entry.data.get(CONF_START_MONTH)
            return self.async_update_reload_and_abort(self._entry, data=data)
        data[CONF_START_MONTH] = self._start_month
        name = next(
            (x.get("Complex_Name") for x in self._complexes if str(x.get("Complex")) == c.complex_id),
            c.complex_id,
        )
        return self.async_create_entry(title=f"{name} ({c.username})", data=data)
