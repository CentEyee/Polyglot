import time

import pytest
from fastapi.testclient import TestClient

import polyglot.api.main as api
from polyglot.config import Settings
from tests.fakes import OkSandbox
from tests.test_regressions import scripted

AUTH = {"Authorization": "Bearer s3cret"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    s = Settings(_env_file=None, workdir=str(tmp_path), nebius_api_key="x", tavily_api_key="", github_token="",
                 api_token="s3cret", allow_unauthenticated=False, allow_local_repos=False)
    monkeypatch.setattr(api, "get_settings", lambda: s)
    monkeypatch.setattr(api, "RUNS", {})
    monkeypatch.setattr(api, "TokenFactoryLLM", lambda _: scripted([]))
    monkeypatch.setattr("polyglot.orchestrator.make_sandbox", lambda _: OkSandbox())
    with TestClient(api.app) as c:
        c.settings = s
        yield c


def test_every_route_but_health_needs_the_token(client):
    assert client.get("/health").status_code == 200
    for route in ("/runs", "/demo", "/runs/00000000", *(f"/runs/00000000/{x}" for x in ("events", "diff", "pairs", "report"))):
        assert client.get(route).status_code == 401, route
        assert client.get(route, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.post("/runs", json={"repo_url": "https://github.com/o/n"}).status_code == 401
    client.settings.api_token = ""
    assert client.get("/runs", headers=AUTH).status_code == 503


@pytest.mark.parametrize("url", ["/etc", "file:///etc", "ext::sh -c id", "--upload-pack=x", "https://u:p@github.com/o/n"])
def test_unsafe_repo_urls_are_refused(client, url):
    assert client.post("/runs", json={"repo_url": url}, headers=AUTH).status_code == 422


def test_example_run_survives_restart_and_checkout_is_deleted(client, tmp_path):
    demo = client.get("/demo", headers=AUTH).json()
    run_id = client.post("/runs", json=demo, headers=AUTH).json()["run_id"]
    for _ in range(100):
        if client.get(f"/runs/{run_id}", headers=AUTH).json()["finished"]:
            break
        time.sleep(0.05)
    pairs = client.get(f"/runs/{run_id}/pairs", headers=AUTH).json()["pairs"]
    assert any("sat_add" in p["source"] for p in pairs)
    assert not (tmp_path / run_id).exists()

    api.RUNS.clear()  # as after a restart
    assert "rust-port" in client.get(f"/runs/{run_id}/diff", headers=AUTH).json()["diff"]
    assert client.get(f"/runs/{run_id}/report", headers=AUTH).status_code == 200
    assert "run.finished" in client.get(f"/runs/{run_id}/events", headers=AUTH).text
