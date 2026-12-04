import json
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from dsc.streaming.config import CameraModes, GatewaySettings
from dsc.streaming.gateway import Gateway, MediaAuthorization, create_app
from dsc.streaming.install import Installation, media_config
from dsc.streaming.login import LOGIN_SECONDS, BrowserLogin


class Backend:
    def __init__(self):
        self.session_id = str(uuid4())
        self.active, self.fail = True, False
        self.authorized_paths = []

    def post(self, path, body):
        if self.fail:
            raise httpx.ConnectError("private source URL must not appear in logs")
        if path.endswith("authorize"):
            self.authorized_paths.append(body["path"])
            return {"sessionId": self.session_id}
        return {"activeSessionIds": [self.session_id] if self.active else []}

    def close(self):
        pass


@pytest.fixture
def gateway(tmp_path):
    backend = Backend()
    state = {"peers": [], "kicked": []}

    def media(request):
        if request.url.path.endswith("list"):
            return httpx.Response(200, json={"items": state["peers"], "pageCount": 1})
        state["kicked"].append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200)

    settings = GatewaySettings(
        api_url="https://api.test",
        token_url="https://auth.test/oauth2/token",
        client_id="field",
        secret_file=tmp_path / "secret",
        oauth_origin="https://auth.test",
        staff_client_id="staff",
        browser_origin="https://live.test",
        allowed_gateway_origins=["https://live.test"],
        state_dir=tmp_path / "state",
        camera_modes={"asset-1": {"default_path": "camera-1", "quality_path": "camera-1-hd"}},
    )
    service = Gateway(
        settings,
        backend,
        httpx.Client(base_url="http://127.0.0.1:9997", transport=httpx.MockTransport(media)),
    )
    yield service, backend, state
    service.close()


def body(identity=None):
    return {
        "action": "read",
        "protocol": "webrtc",
        "id": identity or str(uuid4()),
        "path": "camera-1",
        "token": str(uuid4()) + "." + "a" * 43,
    }


def test_callback_and_config_do_not_expose_secrets(gateway, operation_logs):
    service, backend, state = gateway
    value = body()
    with TestClient(create_app(service)) as client:
        assert client.post("/internal/authorize", json=value).status_code == 200
        assert client.get("/").status_code == 200
        config = client.get("/config.json").json()
        assert "secret" not in json.dumps(config)
        assert client.get("/not-a-file").status_code == 404
    assert value["token"] not in json.dumps(operation_logs)
    assert "peers.sqlite" not in json.dumps(operation_logs)


def test_camera_modes_inherit_list_permissions_and_stay_out_of_public_config(gateway, monkeypatch):
    service, _, _ = gateway

    def cameras(url, *, headers, timeout, follow_redirects, trust_env):
        assert url == "https://api.test/live/cameras"
        assert timeout == service.settings.request_timeout
        assert not follow_redirects and not trust_env
        if headers["Authorization"] == "Bearer denied":
            return httpx.Response(403, request=httpx.Request("GET", url))
        return httpx.Response(
            200, request=httpx.Request("GET", url), json={"items": [{"assetId": "asset-1"}]}
        )

    monkeypatch.setattr(httpx, "get", cameras)
    with TestClient(create_app(service)) as client:
        config = client.get("/config.json")
        assert config.json()["cameraModesEnabled"]
        assert "asset-1" not in config.text and "camera-1-hd" not in config.text
        assert client.get("/camera-modes").status_code == 401
        assert (
            client.get("/camera-modes", headers={"Authorization": "Bearer denied"}).status_code
            == 403
        )
        response = client.get("/camera-modes", headers={"Authorization": "Bearer viewer"})
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json()["items"] == [
            {
                "assetId": "asset-1",
                "modes": {"default_path": "camera-1", "quality_path": "camera-1-hd"},
            }
        ]


def test_camera_modes_bind_to_same_camera_and_share_the_peer_limit(gateway):
    service, backend, state = gateway
    modes = service.camera_modes_by_path["camera-1"]
    modes.max_readers = 2
    default = body()
    quality = {**body(), "path": modes.quality_path}
    service.authorize(MediaAuthorization.model_validate(default))
    service.authorize(MediaAuthorization.model_validate(quality))
    assert backend.authorized_paths == ["camera-1", "camera-1"]
    with pytest.raises(HTTPException, match="429"):
        service.authorize(MediaAuthorization.model_validate(body()))
    state["peers"] = [
        {"id": quality["id"], "path": quality["path"], "peerConnectionEstablished": True}
    ]
    service.reconcile()
    assert not state["kicked"]
    backend.active = False
    service.reconcile()
    assert state["kicked"] == [quality["id"]]


def test_camera_modes_require_paired_sources_on_the_same_physical_channel(gateway):
    service, _, _ = gateway
    settings = service.settings
    settings.camera_modes = {"asset-1": CameraModes(default_path="sub", quality_path="main")}
    paths = {
        "sub": {"source": "rtsp://camera.test/Streaming/Channels/102"},
        "main": {"source": "rtsp://camera.test/Streaming/Channels/101"},
    }
    settings.validate_media_modes({"paths": paths})
    paths["main"]["source"] = "rtsp://camera.test/Streaming/Channels/201"
    with pytest.raises(ValueError, match="paired"):
        settings.validate_media_modes({"paths": paths})


@pytest.mark.parametrize(
    "key,value",
    [("action", "publish"), ("protocol", "rtsp"), ("query", "token=private"), ("token", "short")],
)
def test_other_protocols_and_url_tokens_are_rejected(gateway, key, value):
    service, _, _ = gateway
    data = body()
    data[key] = value
    with pytest.raises(HTTPException):
        service.authorize(MediaAuthorization.model_validate(data))


@pytest.mark.parametrize("reason", ["revoked", "outage", "unknown", "wrong-path"])
def test_established_peers_are_kicked_and_state_survives_restart(gateway, reason):
    service, backend, state = gateway
    identity = str(uuid4())
    service.authorize(MediaAuthorization.model_validate(body(identity)))
    state["peers"] = [{"id": identity, "path": "camera-1", "peerConnectionEstablished": True}]
    service.reconcile()
    assert state["kicked"] == []
    # Reopen the persistent registry to represent a gateway process restart.
    restored = Gateway(service.settings, backend, service.media)
    if reason == "revoked":
        backend.active = False
    elif reason == "outage":
        backend.fail = True
    elif reason == "unknown":
        state["peers"][0]["id"] = str(uuid4())
    elif reason == "wrong-path":
        state["peers"][0]["path"] = "other"
    restored.reconcile()
    assert state["kicked"] == [state["peers"][0]["id"]]


def test_peer_limit_and_rebinding(gateway):
    service, backend, _ = gateway
    service.settings.max_peers = 1
    data = MediaAuthorization.model_validate(body())
    service.authorize(data)
    service.authorize(data)
    with pytest.raises(HTTPException):
        service.authorize(MediaAuthorization.model_validate(body()))
    backend.session_id = str(uuid4())
    with pytest.raises(HTTPException):
        service.authorize(data)


def test_media_config_keeps_credentials_local_and_disables_other_protocols(tmp_path):
    secret = tmp_path / "camera.json"
    secret.write_text('{"username":"read","password":"special@pass:/"}')
    secret.chmod(0o600)
    install = Installation(
        vpn_address="100.64.0.10",
        browser_origin="https://live.test",
        cameras=[
            {
                "path": "camera-1",
                "rtsp_url": "rtsp://192.168.1.64/Streaming/Channels/102",
                "credentials_file": secret,
            }
        ],
    )
    config = media_config(install)
    assert "special%40pass%3A%2F@" in config["paths"]["camera-1"]["source"]
    assert config["paths"]["camera-1"]["sourceOnDemand"]
    assert config["authHTTPExclude"] == [{"action": "api"}]
    assert all(config[key] is False for key in ["rtsp", "hls", "rtmp", "srt", "playback"])
    secret.chmod(0o644)
    with pytest.raises(PermissionError):
        media_config(install)


def test_browser_login_rotates_persists_and_expires_without_sliding(gateway, operation_logs):
    service, _, _ = gateway
    now = [1000]
    issued = []

    def oauth(request):
        fields = parse_qs(request.content.decode())
        assert fields["client_id"] == ["staff"]
        index = len(issued)
        if index == 0:
            assert fields["redirect_uri"] == ["https://live.test/"]
            assert fields["grant_type"] == ["authorization_code"]
        else:
            assert fields["grant_type"] == ["refresh_token"]
            assert fields["refresh_token"] == [issued[-1]]
        issued.append(f"private-test-refresh-{index}")
        return httpx.Response(
            200,
            json={
                "access_token": "browser-token",
                "refresh_token": issued[-1],
                "token_type": "Bearer",
                "expires_in": 900,
            },
        )

    service.login.close()
    transport = httpx.MockTransport(oauth)
    service.login = BrowserLogin(service.settings, transport, lambda: now[0])
    app = create_app(service)
    with TestClient(app, base_url="https://live.test") as client:
        data = {"code": "authorization-code", "verifier": "a" * 43}
        assert client.post("/auth/exchange", json=data).status_code == 403
        headers = {"Origin": "https://live.test"}
        first = client.post("/auth/exchange", headers=headers, json=data)
        assert first.status_code == 200
        assert first.json() == {
            "token_type": "Bearer",
            "access_token": "browser-token",
            "expires_in": 900,
            "renewable": True,
        }
        cookie = first.headers["set-cookie"]
        assert all(i in cookie for i in ("HttpOnly", "Secure", "SameSite=strict", "Max-Age=604800"))
        assert all(i.encode() not in service.login.path.read_bytes() for i in issued)
        assert (
            client.post("/auth/refresh", headers={"Origin": "https://other.test"}).status_code
            == 403
        )
        now[0] += 3600
        assert client.post("/auth/refresh", headers=headers).status_code == 200
        service.login.close()
        service.login = BrowserLogin(service.settings, transport, lambda: now[0])
        now[0] = 1000 + LOGIN_SECONDS - 20
        renewed = client.post("/auth/refresh", headers=headers)
        assert renewed.json()["expires_in"] == 20
        assert renewed.json()["renewable"] is False
        assert "set-cookie" not in renewed.headers
        now[0] += 20
        assert client.post("/auth/refresh", headers=headers).status_code == 401
        assert len(issued) == 3
    assert all(token not in json.dumps(operation_logs) for token in issued)


def test_browser_logout_revokes_refresh_and_rejects_old_cookie(gateway):
    service, _, _ = gateway
    calls = []

    def oauth(request):
        fields = parse_qs(request.content.decode())
        calls.append(request.url.path)
        if request.url.path.endswith("/revoke"):
            assert fields["token"] == ["refresh-value"]
            return httpx.Response(200)
        return httpx.Response(
            200,
            json={
                "access_token": "access",
                "refresh_token": "refresh-value",
                "token_type": "bearer",
                "expires_in": 900,
            },
        )

    service.login.close()
    service.login = BrowserLogin(service.settings, httpx.MockTransport(oauth))
    headers = {"Origin": "https://live.test"}
    with TestClient(create_app(service), base_url="https://live.test") as client:
        data = {"code": "authorization-code", "verifier": "a" * 43}
        assert client.post("/auth/exchange", headers=headers, json=data).status_code == 200
        old = client.cookies[service.login.cookie]
        assert client.post("/auth/logout", headers=headers).status_code == 204
        client.cookies.set(service.login.cookie, old)
        assert client.post("/auth/refresh", headers=headers).status_code == 401
    assert calls == ["/oauth2/token", "/oauth2/revoke"]
