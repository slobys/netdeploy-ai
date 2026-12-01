import shutil
import subprocess
import sys

from fastapi.testclient import TestClient
import pytest

from app import main, sui_update
from app.catalog import build_plan
from app.store import Store

AUTH = {"X-Admin-Token": "test-only-" + "a" * 32}
LATEST = {"version": "v1.6.9", "sha256": "b" * 64}
FACTS = {"OS_ID": "ubuntu", "ARCH": "x86_64", "UID": "0", "FREE_KB": "5000000",
         "SYSTEMD": "yes", "SS_AVAILABLE": "yes", "SUI_PRESENT": "yes"}


@pytest.fixture
def panel(monkeypatch, tmp_path):
    class Executor:
        version = "v1.6.6"
        port = 31443
        managed = True
        def credential_ready(self, host):
            return True
        def preflight(self, host):
            return FACTS.copy()
        def run(self, host, script, timeout):
            assert script == sui_update.CHECK
            if not self.managed:
                return "SUI_UPDATE_READY=no\n"
            return (f"SUI_UPDATE_READY=yes\nSUI_VERSION={self.version}\nSUI_MODE=https\n"
                    f"SUI_ARCH=x86_64\nSUI_PANEL_PORT={self.port}\n")
    store = Store(str(tmp_path / "store.db"))
    host = store.add_host({"name":"VPS","hostname":"203.0.113.1","port":22,"username":"root"})
    ssh = Executor()
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "executor", ssh)
    monkeypatch.setattr(main, "latest_sui_release", lambda arch: LATEST.copy())
    return TestClient(main.app), host["id"], ssh


def test_checks_versions_without_writing_remote_panel(panel):
    client, host, ssh = panel
    path = f"/api/hosts/{host}/s-ui/update"
    assert client.get(path).status_code == 401
    assert client.get(path, headers=AUTH).json() == {
        "status": "available", "installed_version": "v1.6.6", "latest_version": "v1.6.9"}
    ssh.version = "v1.6.10"
    assert client.get(path, headers=AUTH).json()["status"] == "current"
    ssh.managed = False
    assert client.get(path, headers=AUTH).json() == {"status": "unavailable"}


def test_update_plan_freezes_target_and_rechecks_installed_version(panel, monkeypatch):
    client, host, ssh = panel
    payload = {"host_id": host, "project": "s-ui-update"}
    created = client.post("/api/jobs", headers=AUTH, json=payload)
    assert created.status_code == 200, created.text
    job = created.json()
    options = job["plan"]["options"]
    assert job["status"] == "planned" and options == {
        "installed_version": "v1.6.6", "access_mode": "https", "panel_port": 31443, "sui_release": LATEST}
    assert "v1.6.9" in job["plan"]["steps"][0]["label"]
    assert LATEST["sha256"] in job["plan"]["steps"][0]["script"]
    assert 'test "$(sui_panel_port)" = 31443' in job["plan"]["steps"][1]["script"]
    rebuilt = build_plan("s-ui-update", job["plan"]["preflight_baseline"] | {"FREE_KB":"5000000"}, options)
    assert rebuilt["steps"] == job["plan"]["steps"]
    sent = []
    monkeypatch.setattr(main.runner, "enqueue", lambda saved, *_: sent.append(saved))
    monkeypatch.setattr(main, "latest_sui_release", lambda arch: {"version":"v1.6.11","sha256":"c"*64})
    approve = f"/api/jobs/{job['id']}/approve"
    ssh.version = "v1.6.7"
    assert client.post(approve, headers=AUTH, json={"confirmed_risk":True}).status_code == 409
    assert not sent
    ssh.version = "v1.6.6"
    ssh.port = 31444
    assert client.post(approve, headers=AUTH, json={"confirmed_risk":True}).status_code == 409
    assert not sent
    ssh.port = 31443
    assert client.post(approve, headers=AUTH, json={"confirmed_risk":True}).status_code == 200
    assert sent[0]["plan"]["options"]["sui_release"] == LATEST


def test_change_port_requires_new_port_and_review(panel, monkeypatch):
    client, host, ssh = panel
    payload = {"host_id": host, "project": "s-ui-port"}
    assert client.post("/api/jobs", json=payload | {"panel_port": 43443}).status_code == 401
    for port in (None, 22, 2096, 31443, "43443", True):
        assert client.post("/api/jobs", headers=AUTH, json=payload | {"panel_port": port}).status_code == 422
    calls = []
    monkeypatch.setattr(main.runner, "enqueue", lambda saved, *_: calls.append(saved))
    planned = client.post("/api/jobs", headers=AUTH, json=payload | {"panel_port": 43443})
    assert planned.status_code == 200, planned.text
    job = planned.json()
    assert job["status"] == "planned" and not calls
    assert job["plan"]["options"] == {"previous_port": 31443, "panel_port": 43443, "access_mode": "https"}
    approval = f"/api/jobs/{job['id']}/approve"
    assert client.post(approval, headers=AUTH, json={}).status_code != 200
    assert not calls
    ssh.port = 44443
    assert client.post(approval, headers=AUTH, json={"confirmed_risk":True}).status_code == 409
    assert not calls
    ssh.port = 31443
    assert client.post(approval, headers=AUTH, json={"confirmed_risk":True}).status_code == 200
    assert calls == [job]


def test_update_rejects_malformed_version_or_downgrade():
    for installed in ("v1.6.10", "v1.6.9", "v1.6.6; false"):
        with pytest.raises(ValueError):
            sui_update.update_steps("x86_64", installed, "local", LATEST)


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="Upgrade scripts run on Linux")
def test_update_scripts_parse_as_bash():
    steps = sui_update.update_steps("x86_64", "v1.6.6", "local", LATEST)
    for script in [sui_update.CHECK, *(step["script"] for step in steps)]:
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)
