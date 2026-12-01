import os
import shutil
import sqlite3
import subprocess
import sys

import pytest

from app.catalog import build_plan
from app.s_ui import parse_access
from app.sui_port import change_steps


FACTS = {"OS_ID": "ubuntu", "ARCH": "x86_64", "UID": "0", "FREE_KB": "5000000",
         "SYSTEMD": "yes", "SS_AVAILABLE": "yes", "SUI_PRESENT": "no"}


def test_custom_install_port_reaches_tls_firewall_and_access_links():
    options = {"panel_port": 31443, "access_mode": "https", "tls_identity": "panel.example.com"}
    plan = build_plan("s-ui", FACTS, options)
    assert plan["executable"]
    scripts = "\n".join(step["script"] for step in plan["steps"])
    assert "sui setting -port 31443" in scripts
    assert "ufw allow 31443/tcp" in scripts
    assert "ufw allow 2096/tcp" not in scripts
    assert "https://panel.example.com:31443/" in scripts
    npm = build_plan("s-ui", FACTS, {"panel_port": 31443, "access_mode": "npm"})
    assert npm["npm_proxy"]["port"] == 31443
    host = {"hostname": "8.8.8.8", "port": 22, "username": "root"}
    record = ("SUI_PANEL_PORT=31443\nSUI_USERNAME=nd_123456789abc\n"
              f"SUI_PASSWORD={'a' * 48}\nSUI_WEB_BASE_PATH={'f' * 24}\n")
    assert "31443:127.0.0.1:31443" in parse_access(record, host)["ssh_tunnel"]
    https = parse_access(record + "SUI_ACCESS_MODE=https\nSUI_TLS_IDENTITY=panel.example.com\n", host)
    assert https["direct_url"].startswith("https://panel.example.com:31443/")


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"),
                    reason="Exercises Bash and SQLite on an isolated Linux fixture")
@pytest.mark.parametrize(("mode", "scenario", "final"), [
    ("local", "success", 31443),
    ("https", "success", 31443),
    ("https", "new-http-fails", 2095),
    ("local", "occupied", 2095),
])
def test_change_port_with_real_sqlite_and_controlled_service(tmp_path, mode, scenario, final):
    root = tmp_path / "s-ui"
    base = tmp_path / "record"
    live = tmp_path / "letsencrypt/live/panel.example.com"
    fake = tmp_path / "fakebin"
    for folder in (root / "db", base, live, fake):
        folder.mkdir(parents=True)
    record = base / "install-result.env"
    original = f"SUI_PANEL_PORT=2095\nSUI_WEB_BASE_PATH={'f' * 24}\n"
    if mode == "https":
        original += "SUI_TLS_MODE=domain\nSUI_TLS_IDENTITY=panel.example.com\n"
    record.write_text(original, encoding="utf-8")
    record.chmod(0o600)
    binary = root / "sui"
    binary.touch(mode=0o700)
    unit = tmp_path / "s-ui.service"
    unit.write_text(f"ExecStart={binary}\n", encoding="utf-8")
    for name in ("fullchain.pem", "privkey.pem"):
        (live / name).write_text("fixture", encoding="utf-8")
    db_path = root / "db/s-ui.db"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE settings (key TEXT UNIQUE, value TEXT)")
        db.executemany("INSERT INTO settings VALUES (?,?)", [("webPort", "2095"), ("other", "unchanged")])
    commands = tmp_path / "commands"

    def fake_command(name, body):
        path = fake / name
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        path.chmod(0o700)

    fake_command("id", "echo 0")
    fake_command("stat", 'if [ "$*" = "-c %u $FIXTURE_RECORD" ]; then echo 0; else /usr/bin/stat "$@"; fi')
    fake_command("readlink", 'printf "%s\\n" "$FIXTURE_ROOT/sui"')
    fake_command("sleep", "exit 0")
    fake_command("openssl", "echo 'does match'")
    fake_command("systemctl", r'''
case "$*" in
  "is-active --quiet s-ui") test ! -f "$FIXTURE_STOPPED";;
  "is-active certbot.timer") echo active;;
  "show -p FragmentPath --value s-ui") echo "$FIXTURE_UNIT";;
  "show -p MainPID --value s-ui") if test -f "$FIXTURE_STOPPED"; then echo 0; else echo 1; fi;;
  "show -p DropInPaths --value s-ui"|"show -p EnvironmentFiles --value s-ui"|"show -p Environment --value s-ui"|"show -p PassEnvironment --value s-ui") exit 0;;
  "stop s-ui") echo stop >> "$FIXTURE_COMMANDS"; touch "$FIXTURE_STOPPED";;
  "start s-ui") echo start >> "$FIXTURE_COMMANDS"; rm -f "$FIXTURE_STOPPED";;
  *) exit 90;;
esac
''')
    fake_command("ss", r'''
current="$(sed -n 's/^SUI_PANEL_PORT=//p' "$FIXTURE_RECORD")"
case "$2" in
  "sport = :2096") printf 'LISTEN 0 128 127.0.0.1:2096 0.0.0.0:*\n';;
  "sport = :$current")
    if [ "$FIXTURE_MODE" = https ]; then bind=0.0.0.0; else bind=127.0.0.1; fi
    printf 'LISTEN 0 128 %s:%s 0.0.0.0:*\n' "$bind" "$current";;
  "sport = :31443")
    if [ "$FIXTURE_SCENARIO" = occupied ]; then
      printf 'LISTEN 0 128 127.0.0.1:31443 0.0.0.0:*\n'
    fi;;
  *) exit 90;;
esac
''')
    fake_command("curl", r'''
case "$FIXTURE_SCENARIO $*" in
  new-http-fails*":31443/"*) printf 503;;
  *) printf 200;;
esac
''')
    script = change_steps(2095, 31443, mode)[0]["script"]
    for actual, fixture in (("/usr/local/s-ui", root), ("/var/lib/netdeploy/s-ui", base),
                            ("/etc/systemd/system/s-ui.service", unit),
                            ("/etc/letsencrypt", live.parents[1])):
        script = script.replace(actual, str(fixture))
    env = {**os.environ, "PATH": str(fake) + os.pathsep + os.environ["PATH"],
           "FIXTURE_ROOT": str(root), "FIXTURE_UNIT": str(unit), "FIXTURE_RECORD": str(record),
           "FIXTURE_STOPPED": str(tmp_path / "stopped"), "FIXTURE_COMMANDS": str(commands),
           "FIXTURE_MODE": mode, "FIXTURE_SCENARIO": scenario}
    result = subprocess.run(["bash", "-s"], input=script, text=True, env=env,
                            capture_output=True, timeout=25)
    assert (result.returncode == 0) == (scenario == "success"), result.stderr
    with sqlite3.connect(db_path) as db:
        assert dict(db.execute("SELECT key,value FROM settings")) == {"webPort": str(final), "other": "unchanged"}
    assert record.read_text(encoding="utf-8") == original.replace("PORT=2095", f"PORT={final}")
    if scenario == "occupied":
        assert "SUI_PORT_IN_USE" in result.stderr and not commands.exists()
    else:
        backup = next(base.glob(".netdeploy-port.*"))
        assert (backup / "s-ui.db").is_file()
        assert (backup / "install-result.env").read_text(encoding="utf-8") == original
    if scenario == "new-http-fails":
        assert "SUI_PORT_ROLLED_BACK" in result.stderr
