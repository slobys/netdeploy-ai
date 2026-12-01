"""Reviewed changes to the management port of a running NetDeploy S-UI."""
from __future__ import annotations

from .s_ui import validate_panel_port
from .sui_update import GUARDS


APPLY = "set -euo pipefail\n" + GUARDS + r"""
umask 077
test "$(id -u)" = 0
sui_managed_running
base=/var/lib/netdeploy/s-ui
test -d "$base" && test -O "$base" && test ! -L "$base"
exec 9>"$base/update.lock"
flock -n 9 || { echo 'SUI_CHANGE_BUSY'; exit 55; }
test "$(sui_panel_port)" = __OLD__
test "$(sui_update_access)" = '__MODE__'
listeners="$(ss -Hltn 'sport = :__NEW__')"
if [ -n "$listeners" ]; then
    echo 'SUI_PORT_IN_USE: target TCP __NEW__ already in use' >&2
    exit 56
fi
db="$root/db/s-ui.db"
test -d "$root/db" && test ! -L "$root/db" && test -O "$root/db"
test -f "$db" && test ! -L "$db" && test -O "$db"
backup="$(mktemp -d "$base/.netdeploy-port.XXXXXXXX")"
cp -p "$record" "$backup/install-result.env"
sed 's/^SUI_PANEL_PORT=__OLD__$/SUI_PANEL_PORT=__NEW__/' "$record" > "$backup/next.env"
test "$(grep -c '^SUI_PANEL_PORT=__NEW__$' "$backup/next.env")" = 1

set_port() {
    python3 - "$db" "$backup/s-ui.db" "$@" <<'PY'
import sqlite3, sys

path, backup, before, after, action = sys.argv[1:]
with sqlite3.connect(path, timeout=10) as db:
    if action == "apply":
        with sqlite3.connect(backup) as copy:
            db.backup(copy)
    db.execute("BEGIN IMMEDIATE")
    rows = db.execute("SELECT value FROM settings WHERE key='webPort'").fetchall()
    if action == "restore" and rows == [(after,)]:
        sys.exit(0)
    if rows != [(before,)]:
        raise SystemExit("SUI_PORT_DB_SETTING_CHANGED")
    db.execute("UPDATE settings SET value=? WHERE key='webPort'", (after,))
PY
}
ready() {
    for attempt in 1 2 3 4 5; do
        if sui_managed_running && [ "$(sui_panel_port)" = "$1" ] &&
           [ "$(sui_update_access)" = '__MODE__' ]; then
            return 0
        fi
        sleep 2
    done
    return 1
}
restore() {
    rc=$?
    trap - EXIT HUP INT TERM
    set +e
    if [ "$rc" -ne 0 ]; then
        if systemctl stop s-ui >/dev/null 2>&1 &&
           [ "$(systemctl show -p MainPID --value s-ui)" = 0 ] &&
           set_port __NEW__ __OLD__ restore &&
           cp -p "$backup/install-result.env" "$backup/restore.env" &&
           mv -f "$backup/restore.env" "$record" &&
           systemctl start s-ui >/dev/null 2>&1 && ready __OLD__; then
            echo 'SUI_PORT_ROLLED_BACK: original port __OLD__ verified' >&2
        else
            echo "SUI_PORT_RECOVERY_REQUIRED: protected backup at $backup" >&2
        fi
    fi
    exit "$rc"
}
trap restore EXIT
trap 'exit 57' HUP INT TERM
systemctl stop s-ui >/dev/null
test "$(systemctl show -p MainPID --value s-ui)" = 0
set_port __OLD__ __NEW__ apply
mv -f "$backup/next.env" "$record"
systemctl start s-ui >/dev/null
ready __NEW__
trap - EXIT HUP INT TERM
printf 'SUI_PORT_CHANGED: __OLD__ -> __NEW__; protected backup: %s\n' "$backup"
"""


def change_steps(previous_port: int, panel_port: int, mode: str) -> list[dict]:
    previous = validate_panel_port(previous_port)
    target = validate_panel_port(panel_port)
    if previous == target or mode not in {"local", "https"}:
        raise ValueError("S-UI 需要不同的目标端口及已核验的访问方式")
    script = APPLY.replace("__OLD__", str(previous)).replace("__NEW__", str(target)).replace("__MODE__", mode)
    return [{"label": f"备份并切换 S-UI 管理端口 {previous} → {target}，验证失败时恢复",
             "script": script, "timeout": 360}]
