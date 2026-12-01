"""Read-only detection and reviewed in-place updates for NetDeploy's S-UI."""
from __future__ import annotations

from .s_ui import (DOWNLOAD, HTTPS_STATUS_GUARD, LOCAL_LISTENER_GUARD, PORT,
                   asset_name, parse_panel_port, validate_panel_port, validate_release)


def version_key(version: str) -> tuple[int, ...]:
    version = validate_release({"version": version, "sha256": "0" * 64})["version"]
    return tuple(int(part) for part in version[1:].split("."))


GUARDS = LOCAL_LISTENER_GUARD + "\n" + HTTPS_STATUS_GUARD + r"""
sui_version() {
    timeout 8 "$1" -v 2>/dev/null | awk '
        $1=="S-UI" && $2=="Panel" && $3 ~ /^v?[0-9]+[.][0-9]+[.][0-9]+$/ {
            sub(/^v/, "", $3); print "v" $3
        }'
}
sui_managed_running() {
    root=/usr/local/s-ui
    record=/var/lib/netdeploy/s-ui/install-result.env
    systemctl is-active --quiet s-ui &&
    test "$(systemctl show -p FragmentPath --value s-ui)" = /etc/systemd/system/s-ui.service &&
    test -z "$(systemctl show -p DropInPaths --value s-ui)" &&
    test -z "$(systemctl show -p EnvironmentFiles --value s-ui)" &&
    test -z "$(systemctl show -p Environment --value s-ui)" &&
    test -z "$(systemctl show -p PassEnvironment --value s-ui)" &&
    grep -Fqx 'ExecStart=/usr/local/s-ui/sui' /etc/systemd/system/s-ui.service &&
    test -d "$root" && test ! -L "$root" && test -O "$root" &&
    test -x "$root/sui" && test ! -L "$root/sui" && test -O "$root/sui" &&
    test -f "$record" && test ! -L "$record" && test -O "$record" &&
    test "$(stat -c %a "$record")" = 600 &&
    test "$(readlink "/proc/$(systemctl show -p MainPID --value s-ui)/exe")" = "$root/sui"
}
sui_update_access() {
    local panel_port
    panel_port="$(sui_panel_port)" || return 1
    if sui_local_listeners_only "$panel_port"; then
        path="$(sed -n 's/^SUI_WEB_BASE_PATH=//p' "$record")"
        printf '%s' "$path" | grep -Eq '^[a-f0-9]{24}$' || return 1
        code="$(curl --proto '=http' --noproxy '*' --silent --output /dev/null \
            --write-out '%{http_code}' --max-time 5 "http://127.0.0.1:$panel_port/$path/")" || return 1
        case "$code" in 200|301|302|303|307|308|401) printf 'local\n';; *) return 1;; esac
    elif sui_https_verified; then
        printf 'https\n'
    else
        return 1
    fi
}
"""

CHECK = "set -euo pipefail\n" + GUARDS + r"""
test "$(id -u)" = 0
if ! sui_managed_running || ! port="$(sui_panel_port)" || ! mode="$(sui_update_access)" ||
   ! version="$(sui_version "$root/sui")" || [ -z "$version" ]; then
    echo 'SUI_UPDATE_READY=no'
    exit 0
fi
printf 'SUI_UPDATE_READY=yes\nSUI_VERSION=%s\nSUI_MODE=%s\nSUI_ARCH=%s\nSUI_PANEL_PORT=%s\n' "$version" "$mode" "$(uname -m)" "$port"
"""


def parse_check(output: str) -> dict | None:
    values = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    if values.get("SUI_UPDATE_READY") != "yes":
        return None
    version, mode, arch = (values.get(key, "") for key in ("SUI_VERSION", "SUI_MODE", "SUI_ARCH"))
    version_key(version)
    asset_name(arch)
    if mode not in {"local", "https"}:
        raise ValueError("无法确认 S-UI 管理入口的访问方式")
    return {"version": version, "mode": mode, "arch": arch,
            "port": parse_panel_port(values.get("SUI_PANEL_PORT", ""))}


APPLY = "set -euo pipefail\n" + GUARDS + r"""
umask 077
test "$(id -u)" = 0
sui_managed_running
test "$(uname -m)" = '__ARCH__'
base=/var/lib/netdeploy/s-ui
test -d "$base" && test -O "$base" && test ! -L "$base"
exec 9>"$base/update.lock"
flock -n 9 || { echo 'SUI_UPDATE_BUSY'; exit 55; }
test "$(sui_version "$root/sui")" = '__FROM__'
test "$(sui_panel_port)" = __PANEL_PORT__
test "$(sui_update_access)" = '__MODE__'
test -d "$root/db" && test -O "$root/db" && test ! -L "$root/db"
test -f "$root/db/s-ui.db" && test -O "$root/db/s-ui.db" && test ! -L "$root/db/s-ui.db"
test -z "$(find "$root/db" ! -type f ! -type d -print -quit)"
db_kb="$(du -sk "$root/db" | awk '{print $1}')"
free_kb="$(df -Pk "$root" | awk 'NR==2 {print $4}')"
if ! [[ "$db_kb" =~ ^[0-9]+$ && "$free_kb" =~ ^[0-9]+$ ]] ||
   [ "$free_kb" -lt "$((db_kb * 3 + 150000))" ]; then
    echo 'SUI_UPDATE_NEEDS_DISK_SPACE'
    exit 58
fi
archive="$base/__ASSET__"
printf '%s  %s\n' '__DIGEST__' "$archive" | sha256sum -c - >/dev/null
stage="$(mktemp -d "$root/.netdeploy-update.XXXXXXXX")"
backup=
restart=0
committed=0
finish() {
    rc=$?
    trap - EXIT HUP INT TERM
    set +e
    if [ "$rc" -ne 0 ] && [ "$restart" -eq 1 ] && [ "$committed" -eq 0 ]; then
        restored=1
        if [ -n "$backup" ] && { [ -e "$backup/db" ] || [ -e "$backup/sui" ]; }; then
            systemctl stop s-ui >/dev/null 2>&1 || restored=0
            if [ "$restored" -eq 1 ]; then
                if [ -e "$backup/db" ]; then
                    { [ ! -e "$root/db" ] || mv "$root/db" "$stage/failed-db"; } &&
                        mv "$backup/db" "$root/db" || restored=0
                fi
                if [ -e "$backup/sui" ]; then
                    mv -f "$backup/sui" "$root/sui" || restored=0
                fi
            fi
        fi
        if [ "$restored" -eq 1 ] && systemctl start s-ui >/dev/null 2>&1 && ready '__FROM__'; then
            echo 'SUI_UPDATE_ROLLED_BACK: original version and access restored' >&2
        else
            echo "SUI_UPDATE_RECOVERY_REQUIRED: inspect $backup and $stage" >&2
            exit "$rc"
        fi
    fi
    rm -rf -- "$stage"
    exit "$rc"
}
ready() {
    for attempt in 1 2 3 4 5; do
        if sui_managed_running && [ "$(sui_panel_port)" = __PANEL_PORT__ ] &&
           [ "$(sui_update_access)" = '__MODE__' ] &&
           [ "$(sui_version "$root/sui")" = "$1" ]; then
            return 0
        fi
        sleep 2
    done
    return 1
}
trap finish EXIT
trap 'exit 57' HUP INT TERM
tar -xOzf "$archive" s-ui/sui > "$stage/sui"
chmod 700 "$stage/sui"
test "$(sui_version "$stage/sui")" = '__VERSION__'
# Save the original database and binary by rename only after the staged
# database has been migrated and key settings checked.
backup="$(mktemp -d "$root/.netdeploy-backup.XXXXXXXX")"
restart=1
systemctl stop s-ui >/dev/null
test "$(systemctl show -p MainPID --value s-ui)" = 0
cp -a "$root/db" "$stage/db"
SUI_DB_FOLDER="$stage/db" timeout 60 "$stage/sui" migrate >/dev/null 2>&1 ||
    { echo 'SUI_UPDATE_MIGRATION_FAILED'; exit 56; }
python3 - "$root/db/s-ui.db" "$stage/db/s-ui.db" '__VERSION__' <<'PY'
import pathlib, sqlite3, sys

def snapshot(path):
    with sqlite3.connect(pathlib.Path(path).as_uri() + "?mode=ro", uri=True) as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise SystemExit("SUI_UPDATE_DB_INTEGRITY_FAILED")
        settings = dict(db.execute("SELECT key, value FROM settings"))
        accounts = db.execute("SELECT username, password FROM users ORDER BY id").fetchall()
    return settings, accounts

original, old_accounts = snapshot(sys.argv[1])
migrated, accounts = snapshot(sys.argv[2])
if not old_accounts or old_accounts != accounts:
    raise SystemExit("SUI_UPDATE_ACCOUNTS_CHANGED")
for key in ("webListen", "subListen", "webPort", "subPort", "webPath", "subPath",
            "webCertFile", "webKeyFile", "webDomain", "subCertFile", "subKeyFile", "subDomain"):
    if (original.get(key) or "") != (migrated.get(key) or ""):
        raise SystemExit("SUI_UPDATE_ACCESS_SETTINGS_CHANGED")
if (migrated.get("version") or "").removeprefix("v") != sys.argv[3].removeprefix("v"):
    raise SystemExit("SUI_UPDATE_MIGRATION_VERSION_UNVERIFIED")
PY
mv "$root/db" "$backup/db"
mv "$root/sui" "$backup/sui"
mv "$stage/db" "$root/db"
mv "$stage/sui" "$root/sui"
systemctl start s-ui >/dev/null
ready '__VERSION__'
committed=1
printf 'SUI_UPDATE_OK: %s; protected backup: %s\n' '__VERSION__' "$backup"
"""


def update_steps(arch: str, installed: str, mode: str, release: dict, panel_port: int = PORT) -> list[dict]:
    release = validate_release(release)
    if version_key(release["version"]) <= version_key(installed) or mode not in {"local", "https"}:
        raise ValueError("只允许更新到更高的 S-UI 正式版，且须确认当前访问方式")
    replacements = {"__ARCH__": arch, "__FROM__": installed, "__MODE__": mode,
                    "__VERSION__": release["version"], "__ASSET__": asset_name(arch),
                    "__DIGEST__": release["sha256"], "__PANEL_PORT__": str(validate_panel_port(panel_port))}

    def render(script):
        for token, value in replacements.items():
            script = script.replace(token, value)
        return script

    download = r"""set -eu
base=/var/lib/netdeploy/s-ui
test "$(id -u)" = 0
test -d "$base" && test -O "$base" && test ! -L "$base"
""" + DOWNLOAD
    return [
        {"label": f"下载并校验 S-UI {release['version']} 发行包", "script": render(download), "timeout": 300},
        {"label": "备份、迁移并验证原访问方式；失败时恢复", "script": render(APPLY), "timeout": 360},
    ]
