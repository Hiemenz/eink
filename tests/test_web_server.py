"""Access control and upload handling for server/app.py."""

import importlib.util
import io
import os
import zipfile

import pytest

# server/ is a folder of scripts, not an installed package: load by path.
_APP = os.path.join(os.path.dirname(__file__), "..", "server", "app.py")
_spec = importlib.util.spec_from_file_location("web_server", _APP)
web = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(web)


@pytest.fixture
def client(tmp_path, monkeypatch):
    config = tmp_path / "config.yml"
    config.write_text("active_module: weather\n")
    monkeypatch.setattr(web, "CONFIG_PATH", str(config))
    monkeypatch.setattr(web, "MOVIES_ROOT", str(tmp_path / "movies"))
    monkeypatch.delenv("WEB_PASSWORD", raising=False)
    return web.app.test_client()


def _zip(name):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("frame.png", b"x")
    buf.seek(0)
    return {"file": (buf, name)}


def test_without_password_only_local(client):
    assert web._bind_host() == "127.0.0.1"
    assert client.get("/config").status_code == 200


def test_password_is_required_when_set(client, monkeypatch):
    monkeypatch.setenv("WEB_PASSWORD", "s3cret")
    assert web._bind_host() == "0.0.0.0"
    assert client.get("/config").status_code == 401
    assert client.post("/config", json={"active_module": "text"}).status_code == 401
    assert client.get("/config", auth=("x", "wrong")).status_code == 401
    assert client.get("/config", auth=("x", "s3cret")).status_code == 200


def test_cross_origin_post_is_refused(client):
    resp = client.post("/config", json={"a": 1}, headers={"Origin": "http://evil.example"})
    assert resp.status_code == 403
    resp = client.post("/config", json={"a": 1}, headers={"Origin": "http://localhost"})
    assert resp.status_code == 200


def test_upload_cannot_leave_movies_folder(client, tmp_path):
    resp = client.post("/movies/upload", data=_zip("../../escape.zip"))
    assert resp.status_code == 200
    assert (tmp_path / "movies" / "escape" / "frame.png").exists()
    assert not (tmp_path.parent / "escape").exists()


def test_upload_rejects_empty_name(client):
    assert client.post("/movies/upload", data=_zip("___.zip")).status_code == 400
