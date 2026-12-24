"""KD 서버를 흉내 내는 로컬 서버. 실제 서버는 절대 호출하지 않는다(127.0.0.1 외 연결 차단)."""
import base64
import json
import time
from functools import partial

import pytest
import pytest_socket
from aiohttp import web
from aiohttp.test_utils import TestServer
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.kdone_energy as integration
from custom_components.kdone_energy.api import KDOneClient, decrypt, encrypt
from custom_components.kdone_energy.const import DOMAIN

DAY = 86400


def jwt(ttl: float, tag: str = "t") -> str:
    def seg(o):
        return base64.urlsafe_b64encode(json.dumps(o).encode()).decode().rstrip("=")

    now = time.time()
    return f"{seg({'alg': 'HS256', 'typ': 'JWT'})}.{seg({'iat': now, 'exp': now + ttl, 'jti': tag})}.c2lnbmF0dXJl"


class FakeKD:
    """valid 에 든 토큰만 받아 준다. 만료 토큰은 reject 방식으로 거절."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.valid: set[str] = set()
        self.reject = "404"  # "404" | "404_plain" | "8801"
        self.login_mode = "ok"  # "ok" | "404" | "error"
        self.used_down = 0  # 0이 아니면 토큰과 무관하게 이 상태 코드로 응답
        self.new_token = jwt(30 * DAY, "new")
        self.number = "1234"  # 계정에 유효한 번호는 하나. 새로 요청하면 이전 번호는 무효
        self.pending = None

    def count(self, path: str) -> int:
        return self.calls.count(path)

    async def handle(self, request: web.Request) -> web.Response:
        self.calls.append(request.path)
        key = request.headers.get("x-message-id")  # complex-list 는 암호화하지 않는다
        body = json.loads(decrypt(key, await request.text())) if key else {}

        def reply(data, status=200):
            return web.Response(status=status, text=encrypt(key, json.dumps(data)), headers={"x-message-id": key})

        if request.path == "/users/login2":
            if self.login_mode == "404":
                return web.Response(status=404)
            if self.login_mode == "ok" and body["App_Certify"] != self.number:
                return reply({"Error_Cd": "5007", "Error_Nm": "[PhoneCertify] 미인증"}, 404)
            if self.login_mode == "error":
                return reply({"Error_Cd": "9999", "Error_Nm": "busy"})
            self.valid.add(self.new_token)
            oauth = {"Access_Token": self.new_token, "Refresh_Token": "r2"}
            return reply({"Error_Cd": "0000", "Error_Nm": "성공", "Resources": [{"Oauth": oauth}]})
        if request.path == "/used/list":
            if self.used_down:
                return web.Response(status=self.used_down, text="Cannot POST /used/list")
            if body["Access_Token"] not in self.valid:
                err = {"Error_Cd": "8801", "Error_Nm": f"expired {body['Access_Token']}"}
                if self.reject == "404_plain":
                    return web.Response(status=404, text="Not Found")
                return reply(err, 404 if self.reject == "404" else 200)
            rows = [{"Start_Time": body["End_Time"][:10], "Amount": "5", "Unit": "KWh"}]
            return reply({"Error_Cd": "0000", "Error_Nm": "성공", "Resources": rows})
        if request.path == "/info/complex-list":
            return web.Response(text=json.dumps({"Resources": [{"Complex": 1, "Complex_Name": "test"}]}))
        if request.path == "/users/certification":
            if body["Certify_Number"] != self.pending:
                return reply({"Error_Cd": "5001", "Error_Nm": "wrong"})
            self.number = self.pending
            return reply({"Error_Cd": "0000", "Error_Nm": "성공"})
        if request.path == "/users/certification-code":
            self.number, self.pending = None, "9999"
            return reply({"Error_Cd": "0000", "Error_Nm": "성공"})
        return web.Response(status=500)


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations):
    return


@pytest.fixture
async def kd(socket_enabled, monkeypatch):
    pytest_socket.socket_allow_hosts(["127.0.0.1"])
    fake = FakeKD()
    app = web.Application()
    app.router.add_post("/{tail:.*}", fake.handle)
    server = TestServer(app)
    await server.start_server()
    fake.url = str(server.make_url("")).rstrip("/")
    fake.stop = server.close
    client = partial(KDOneClient, base_url=fake.url)
    monkeypatch.setattr(integration, "KDOneClient", client)
    monkeypatch.setattr("custom_components.kdone_energy.config_flow.KDOneClient", client)
    yield fake
    await server.close()


@pytest.fixture
def make_entry(hass):
    def _make(token: str) -> MockConfigEntry:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="test",
            unique_id="1_someuser",
            data={
                "username": "someuser", "password": "pw", "complex": "1", "app_certify": "1234",
                "access_token": token, "refresh_token": "r1", "start_month": None,
            },
        )
        entry.add_to_hass(hass)
        return entry

    return _make
