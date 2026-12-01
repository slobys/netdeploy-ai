"""Noninteractive installer for a reviewed S-UI release on verified Linux VPS.

Do NOT run upstream's interactive install.sh: it downloads "latest", may
replace sing-box and defaults to a publicly bound plaintext web panel.
NetDeploy uses an immutable GitHub release asset with upstream SHA-256,
creates random credentials and loopback-only listeners *before* starting.
"""
from __future__ import annotations

import re
import json
import urllib.request

from .https_upgrade import identify, url_authority
from .certbot_runtime import IP_CONFIG_DIR, IP_RENEW_TIMER, cert_root
from .listening import PUBLIC_SOCKET_CHECK

LEGACY_VERSION = "v1.6.6"
PORT = 2095
SUB_PORT = 2096
LEGACY_ARTIFACTS = {
    "x86_64": ("amd64", "6abe5756cdc1c95dfbcc2042d6f3239b230f91946f11ab0e23eaa78b42ab37e5"),
    "aarch64": ("arm64", "d5b644dc138ee59ea7825c6e323e3757ea400147e930757df208a4f126a78aea"),
    "arm64": ("arm64", "d5b644dc138ee59ea7825c6e323e3757ea400147e930757df208a4f126a78aea"),
}
LATEST_RELEASE_URL = "https://api.github.com/repos/alireza0/s-ui/releases/latest"
DOWNLOAD_ROOT = "https://github.com/alireza0/s-ui/releases/download"
INSTALL_ROOT = "/usr/local/s-ui"
RESULT_FILE = "/var/lib/netdeploy/s-ui/install-result.env"

SERVICE_UNIT = """[Unit]
Description=NetDeploy s-ui Service (pinned __VERSION_NUMBER__)
After=network.target
Wants=network.target

[Service]
Type=simple
WorkingDirectory=/usr/local/s-ui
ExecStart=/usr/local/s-ui/sui
Restart=on-failure
RestartSec=10s
LimitNOFILE=1048576
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=read-only

[Install]
WantedBy=multi-user.target
"""

LOCAL_LISTENER_GUARD = r"""sui_panel_port() {
    local record=/var/lib/netdeploy/s-ui/install-result.env value
    test -f "$record" && test ! -L "$record" && test -O "$record" &&
        test "$(stat -c %a "$record")" = 600 || return 1
    value="$(sed -n 's/^SUI_PANEL_PORT=//p' "$record")"
    printf '%s\n' "$value" | grep -Eq '^[1-9][0-9]{3,4}$' &&
        [ "$value" -ge 1024 ] && [ "$value" -le 65535 ] &&
        [ "$value" -ne 2096 ] || return 1
    printf '%s\n' "$value"
}
# Accept exactly one TCP listener on each expected IPv4 loopback address.
# A second wildcard, public, IPv6, or unexpected listener must fail closed.
sui_local_listeners_only() {
    local panel_port="${1:-}" port addresses
    if [ -z "$panel_port" ]; then panel_port="$(sui_panel_port)" || return 1; fi
    for port in "$panel_port" 2096; do
        addresses="$(ss -Hltn "sport = :$port" | awk '{print $4}')"
        test "$addresses" = "127.0.0.1:$port" || return 1
    done
}"""

PRECHECK = r"""set -eu
test "$(id -u)" = 0
. /etc/os-release
case "$ID" in ubuntu|debian) ;; *) echo 'SUI_UNSUPPORTED_OS: Debian/Ubuntu required' >&2; exit 11;; esac
case "$(uname -m)" in __ARCH__) ;; *) echo 'SUI_UNSUPPORTED_ARCH' >&2; exit 12;; esac
command -v systemctl >/dev/null
test -d /run/systemd/system
command -v ss >/dev/null
test ! -e /usr/local/s-ui
test ! -e /etc/s-ui
test ! -e /etc/systemd/system/s-ui.service
test ! -e /usr/bin/s-ui
test ! -e /var/lib/netdeploy/s-ui/install-result.env
for target in /usr/local/s-ui /etc/s-ui /usr/bin/s-ui /etc/systemd/system/s-ui.service /var/lib/netdeploy/s-ui/install-result.env; do
    if test -L "$target"; then echo 'SUI_SYMLINK_CONFLICT: refuse to overwrite links' >&2; exit 13; fi
done
if systemctl list-unit-files --no-legend s-ui.service 2>/dev/null | grep -q '^s-ui[.]service'; then
    echo 'SUI_ALREADY_INSTALLED: refusing to overwrite an existing service' >&2; exit 13
fi
for port in __PANEL_PORT__ 2096; do
    addresses="$(ss -Hltn "sport = :$port")"
    if [ -n "$addresses" ]; then
        echo "SUI_PORT_IN_USE: TCP $port is occupied; refusing to overwrite" >&2
        exit 14
    fi
done
test "$(df -Pk / | awk 'NR==2 {print $4}')" -ge 600000
echo 'SUI_PREFLIGHT_READY: no existing installation and localhost ports available'
"""

DEPS = r"""set -eu
test "$(id -u)" = 0
if command -v curl >/dev/null && command -v python3 >/dev/null &&
   command -v openssl >/dev/null && command -v sha256sum >/dev/null &&
   command -v tar >/dev/null && test -s /etc/ssl/certs/ca-certificates.crt; then
    python3 -c 'import sqlite3,tarfile,hashlib' >/dev/null
    echo 'SUI_DEPENDENCIES_READY: no package changes needed'
else
    export DEBIAN_FRONTEND=noninteractive
    apt-get -o DPkg::Lock::Timeout=240 update -q
    apt-get -o DPkg::Lock::Timeout=240 install -y -q curl python3 openssl tar ca-certificates
    python3 -c 'import sqlite3,tarfile,hashlib' >/dev/null
    echo 'SUI_DEPENDENCIES_READY'
fi
"""

DOWNLOAD = r"""set -eu
umask 077
install -d -m 700 /var/lib/netdeploy/s-ui
file='/var/lib/netdeploy/s-ui/__ASSET__'
temp="$(mktemp '/var/lib/netdeploy/s-ui/.download.XXXXXXXX')"
trap 'rm -f "$temp"' EXIT
curl --proto '=https' --tlsv1.2 --fail --location --silent --show-error \
    --retry 3 --connect-timeout 15 --max-time 240 \
    'https://github.com/alireza0/s-ui/releases/download/__VERSION__/__ASSET__' -o "$temp"
printf '%s  %s\n' '__DIGEST__' "$temp" | sha256sum -c - >/dev/null
test "$(stat -c %s "$temp")" -ge 1000000
# Confirm expected archive root and reject unsafe tar members (links and
# traversal included) before placing ANY files in /usr/local.
python3 - "$temp" <<'PY'
import pathlib, sys, tarfile
p = pathlib.Path(sys.argv[1])
with tarfile.open(p, "r:gz") as tf:
    entries = tf.getmembers()
    if not entries or len(entries) > 4096:
        raise SystemExit("SUI_ARCHIVE_INVALID: member count")
    names = set()
    total = 0
    for item in entries:
        parts = pathlib.PurePosixPath(item.name).parts
        if not parts or parts[0] != "s-ui" or any(
            x in {"", ".", ".."} for x in parts
        ) or item.name.startswith("/") or not (item.isdir() or item.isfile()):
            raise SystemExit("SUI_ARCHIVE_UNSAFE: unexpected paths or links")
        if item.name in names:
            raise SystemExit("SUI_ARCHIVE_DUPLICATE: refusing overwritten entries")
        names.add(item.name)
        total += item.size
    if "s-ui/sui" not in names or total > 400_000_000:
        raise SystemExit("SUI_ARCHIVE_INVALID: expected binary or size")
PY
install -m 600 "$temp" "$file"
echo 'SUI_ASSET_VERIFIED: official pinned release and SHA-256 checked'
"""

CONFIGURE = r"""set -eu
umask 077
test "$(id -u)" = 0
test ! -e /usr/local/s-ui
test ! -e /etc/systemd/system/s-ui.service
archive='/var/lib/netdeploy/s-ui/__ASSET__'
test -s "$archive"
printf '%s  %s\n' '__DIGEST__' "$archive" | sha256sum -c - >/dev/null
stage="$(mktemp -d '/var/lib/netdeploy/s-ui/.unpack.XXXXXXXX')"
trap 'rm -rf "$stage"' EXIT
# Extract regular files only; do not follow archive symlinks or paths.
python3 - "$archive" "$stage" <<'PY'
import os, pathlib, sys, tarfile
archive, root = sys.argv[1:]
base = pathlib.Path(root)
with tarfile.open(archive, "r:gz") as tf:
    members = tf.getmembers()
    if not members or len(members) > 4096:
        raise SystemExit("SUI_ARCHIVE_INVALID")
    seen = set()
    total = 0
    for member in members:
        parts = pathlib.PurePosixPath(member.name).parts
        if not parts or parts[0] != "s-ui" or member.name.startswith("/") or any(
            x in {"", ".", ".."} for x in parts
        ) or not (member.isdir() or member.isfile()) or member.name in seen:
            raise SystemExit("SUI_ARCHIVE_UNSAFE")
        seen.add(member.name)
        total += member.size
    if "s-ui/sui" not in seen or total > 400_000_000:
        raise SystemExit("SUI_ARCHIVE_INVALID")
    for member in members:
        dest = base.joinpath(*pathlib.PurePosixPath(member.name).parts)
        if member.isdir():
            dest.mkdir(parents=True, exist_ok=True, mode=0o700)
        else:
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            src = tf.extractfile(member)
            if src is None:
                raise SystemExit("SUI_ARCHIVE_UNREADABLE")
            with src, open(dest, "xb") as output:
                while chunk := src.read(1024*1024):
                    output.write(chunk)
            # Preserve only the upstream executable bit, never setuid/gid.
            dest.chmod(0o700 if member.mode & 0o111 else 0o600)
PY
test -s "$stage/s-ui/sui"
install -m 700 "$stage/s-ui/sui" "$stage/sui-verified"
"$stage/sui-verified" -v >/dev/null
mv "$stage/s-ui" /usr/local/s-ui
chmod 700 /usr/local/s-ui/sui
# Default admin/admin must never be exposed, even for a moment:
# the account initialization must happen before enabling the service.
# On a fresh S-UI installation, "sui migrate" deliberately does nothing
# when the database is absent. Instead "sui admin -username" initializes
# the schema and changes the default admin before the service ever starts.
# CLI flags may not propagate failures to exit codes; DB is read back below.
test ! -e /usr/local/s-ui/db/s-ui.db
username="nd_$(openssl rand -hex 6)"
password="$(openssl rand -hex 24)"
base_path="$(openssl rand -hex 12)"
sub_path="$(openssl rand -hex 12)"
test -n "$username" && test -n "$password" && test -n "$base_path" && test -n "$sub_path"
/usr/local/s-ui/sui admin -username "$username" -password "$password" >/dev/null 2>&1
test -f /usr/local/s-ui/db/s-ui.db
/usr/local/s-ui/sui setting -port __PANEL_PORT__ -path "/$base_path/" -subPort 2096 \
  -subPath "/$sub_path/" >/dev/null 2>&1
SUI_INIT_USERNAME="$username" SUI_INIT_WEBPATH="/$base_path/" \
SUI_INIT_SUBPATH="/$sub_path/" python3 - <<'PY'
import os, sqlite3
name = os.environ["SUI_INIT_USERNAME"]
path = os.environ["SUI_INIT_WEBPATH"]
sub = os.environ["SUI_INIT_SUBPATH"]
db = sqlite3.connect("/usr/local/s-ui/db/s-ui.db", timeout=10)
try:
    db.execute("BEGIN IMMEDIATE")
    for k, val in (("webListen", "127.0.0.1"), ("subListen", "127.0.0.1")):
        rows = db.execute("SELECT id FROM settings WHERE key=?", (k,)).fetchall()
        if len(rows) > 1:
            raise RuntimeError("SUI_DB_DUPLICATE_SETTING")
        if rows:
            db.execute("UPDATE settings SET value=? WHERE id=?", (val, rows[0][0]))
        else:
            db.execute("INSERT INTO settings(key,value) VALUES(?,?)", (k,val))
    db.commit()
    expected = {
        "webListen": "127.0.0.1", "subListen": "127.0.0.1",
        "webPort": "__PANEL_PORT__", "subPort": "2096",
        "webPath": path, "subPath": sub,
    }
    current = dict(db.execute("SELECT key,value FROM settings"))
    for k, val in expected.items():
        if current.get(k) != val:
            raise RuntimeError("SUI_SETTING_MISSING: " + k)
    user = db.execute("SELECT username,password FROM users ORDER BY id LIMIT 1").fetchone()
    if not user or user[0] != name or not user[1] or user[1] == "admin":
        raise RuntimeError("SUI_ADMIN_NOT_SET: refusing default credentials")
finally:
    db.close()
PY
install -d -m 700 /var/lib/netdeploy/s-ui
record='/var/lib/netdeploy/s-ui/install-result.env'
test ! -e "$record"
{
 printf 'SUI_PANEL_PORT=__PANEL_PORT__\n'
 printf 'SUI_WEB_BASE_PATH=%s\n' "$base_path"
 printf 'SUI_SUB_PORT=2096\n'
 printf 'SUI_USERNAME=%s\n' "$username"
 printf 'SUI_PASSWORD=%s\n' "$password"
} > "$record"
chmod 600 "$record"
cat > /etc/systemd/system/s-ui.service <<'NETDEPLOY_SUI_SERVICE'
__SERVICE_UNIT__
NETDEPLOY_SUI_SERVICE
chmod 644 /etc/systemd/system/s-ui.service
systemctl daemon-reload
echo 'SUI_CONFIGURED: random admin, private web path and localhost-only listeners; secrets kept on VPS'
"""

VALIDATE = r"""set -eu
__LOCAL_GUARD__
test "$(id -u)" = 0
record='/var/lib/netdeploy/s-ui/install-result.env'
test -f "$record" && test "$(stat -c %a "$record")" = 600
test "$(sui_panel_port)" = __PANEL_PORT__
systemctl enable s-ui >/dev/null
systemctl start s-ui >/dev/null
ready=no
for n in $(seq 1 18); do
    if systemctl is-active --quiet s-ui && sui_local_listeners_only; then
        ready=yes
        break
    fi
    sleep 1
done
if [ "$ready" != yes ]; then
    systemctl disable --now s-ui >/dev/null 2>&1 || true
    echo 'SUI_LOCAL_LISTENER_MISSING: public exposure refused; inspect systemd and webListen' >&2
    exit 46
fi
path="$(sed -n 's/^SUI_WEB_BASE_PATH=//p' "$record")"
printf '%s' "$path" | grep -Eq '^[a-f0-9]{24}$'
code="$(curl --proto '=http' --noproxy '*' --silent --output /dev/null \
  --write-out '%{http_code}' --max-time 10 "http://127.0.0.1:__PANEL_PORT__/$path/")" || {
    systemctl disable --now s-ui >/dev/null 2>&1 || true
    echo 'SUI_LOCAL_HTTP_FAILED: service stopped' >&2
    exit 47
}
case "$code" in 200|301|302|303|307|308|401) ;;
*) systemctl disable --now s-ui >/dev/null 2>&1 || true
   echo 'SUI_HTTP_STATUS_INVALID: service stopped' >&2; exit 48 ;;
esac
echo 'SUI_LOCAL_READY: S-UI pinned version active on 127.0.0.1:__PANEL_PORT__; SSH tunnel required'
"""

HTTPS_STATUS_GUARD = r'''# HTTPS is valid only when the certificate, renewal timer, TCP listeners and
# real IPv4 TLS handshake all agree. No credentials are returned by this check.
__PUBLIC_SOCKET_CHECK__
sui_https_verified() {
    local panel_port
    panel_port="$(sui_panel_port)" || return 1
    record='/var/lib/netdeploy/s-ui/install-result.env'
    test -f "$record" && test ! -L "$record" &&
        test "$(stat -c %u "$record")" = 0 &&
        test "$(stat -c %a "$record")" = 600 || return 1
    mode="$(sed -n 's/^SUI_TLS_MODE=//p' "$record")"
    identity="$(sed -n 's/^SUI_TLS_IDENTITY=//p' "$record")"
    test "$(grep -c '^SUI_TLS_MODE=' "$record")" = 1 || return 1
    test "$(grep -c '^SUI_TLS_IDENTITY=' "$record")" = 1 || return 1
    family="$(sed -n 's/^SUI_TLS_FAMILY=//p' "$record")"
    case "$family" in
        '') family=4 ;;
        6) test "$(grep -c '^SUI_TLS_FAMILY=' "$record")" = 1 || return 1 ;;
        *) return 1 ;;
    esac
    case "$identity" in ''|*[!a-z0-9.:-]*) return 1 ;; esac
    case "$mode" in
        ip) if [ "$family" = 6 ]; then
                printf '%s' "$identity" | grep -Eq '^[0-9a-f:]+$' || return 1
            else
                printf '%s' "$identity" | grep -Eq '^[0-9.]+$' || return 1
            fi
            check=checkip
            cert_root='__IP_CERT_ROOT__'
            timer='__IP_CERT_TIMER__' ;;
        domain) printf '%s' "$identity" | grep -Eq '^[a-z0-9.-]+[.]([a-z]{2,})$' || return 1
                check=checkhost
                cert_root='/etc/letsencrypt'
                timer='certbot.timer' ;;
        *) return 1 ;;
    esac
    systemctl is-active --quiet s-ui || return 1
    test "$(systemctl is-active "$timer")" = active || return 1
    test "$(ss -Hltn 'sport = :2096' | awk '{print $4}')" = "127.0.0.1:2096" || return 1
    netdeploy_public_socket "$panel_port" || return 1
    cert="$cert_root/live/$identity/fullchain.pem"
    key="$cert_root/live/$identity/privkey.pem"
    test -s "$cert" && test -s "$key" || return 1
    openssl x509 -in "$cert" -noout -checkend 86400 >/dev/null 2>&1 || return 1
    openssl x509 -in "$cert" -noout "-$check" "$identity" 2>/dev/null |
        grep -Fq 'does match' || return 1
    path="$(sed -n 's/^SUI_WEB_BASE_PATH=//p' "$record")"
    printf '%s' "$path" | grep -Eq '^[a-f0-9]{24}$' || return 1
    if [ "$family" = 6 ]; then
        tls_host="$identity"
        [ "$mode" != ip ] || tls_host="[$identity]"
        tls_connect="::[::1]:$panel_port"
        tls_flags='-6 -g'
    else
        tls_host="$identity"
        tls_connect="$identity:$panel_port:127.0.0.1:$panel_port"
        tls_flags=-4
    fi
    code="$(curl $tls_flags --noproxy '*' --proto '=https' --tlsv1.2 --silent \
        --output /dev/null --write-out '%{http_code}' --connect-timeout 3 --max-time 8 \
        --connect-to "$tls_connect" \
        "https://$tls_host:$panel_port/$path/" 2>/dev/null)" || return 1
    case "$code" in 200|301|302|303|307|308|401|403) ;; *) return 1 ;; esac
    return 0
}
'''.replace("__PUBLIC_SOCKET_CHECK__", PUBLIC_SOCKET_CHECK).replace(
    "__IP_CERT_ROOT__", IP_CONFIG_DIR
).replace("__IP_CERT_TIMER__", IP_RENEW_TIMER)

STATUS = r"""set -eu
__LOCAL_GUARD__
__HTTPS_GUARD__
test "$(id -u)" = 0
if test ! -x /usr/local/s-ui/sui; then
    echo 'SUI_INSTALLED=no'
    exit 0
fi
echo 'SUI_INSTALLED=yes'
if systemctl is-active --quiet s-ui; then echo 'SUI_SERVICE=active'; else echo 'SUI_SERVICE=inactive'; fi
if panel_port="$(sui_panel_port)"; then
    echo 'SUI_MANAGED=yes'
    printf 'SUI_PANEL_PORT=%s\n' "$panel_port"
else
    echo 'SUI_MANAGED=no'
fi
if sui_local_listeners_only; then
    echo 'SUI_ACCESS=local'
elif sui_https_verified; then
    echo 'SUI_ACCESS=https'
    printf 'SUI_IDENTITY=%s\n' "$identity"
else
    echo 'SUI_ACCESS=unverified'
fi
"""

ACCESS = r"""set -eu
__LOCAL_GUARD__
__HTTPS_GUARD__
test "$(id -u)" = 0
test -x /usr/local/s-ui/sui
panel_port="$(sui_panel_port)"
systemctl is-active --quiet s-ui
if sui_local_listeners_only; then
    access_mode=local
elif sui_https_verified; then
    access_mode=https
else
    echo 'SUI_ACCESS_UNVERIFIED: neither safe localhost nor verified HTTPS' >&2
    exit 49
fi
record='/var/lib/netdeploy/s-ui/install-result.env'
# Only audited, generated alphanumeric entries are accepted.
username="$(sed -n 's/^SUI_USERNAME=//p' "$record")"
password="$(sed -n 's/^SUI_PASSWORD=//p' "$record")"
path="$(sed -n 's/^SUI_WEB_BASE_PATH=//p' "$record")"
test "$(grep -c '^SUI_USERNAME=' "$record")" = 1
test "$(grep -c '^SUI_PASSWORD=' "$record")" = 1
test "$(grep -c '^SUI_WEB_BASE_PATH=' "$record")" = 1
printf '%s' "$username" | grep -Eq '^nd_[a-f0-9]{12}$'
printf '%s' "$password" | grep -Eq '^[a-f0-9]{48}$'
printf '%s' "$path" | grep -Eq '^[a-f0-9]{24}$'
if [ "$access_mode" = local ]; then
code="$(curl --proto '=http' --noproxy '*' --silent --output /dev/null \
 --write-out '%{http_code}' --max-time 10 "http://127.0.0.1:$panel_port/$path/")"
case "$code" in 200|301|302|303|307|308|401) ;; *) exit 49;; esac
fi
printf 'SUI_PANEL_PORT=%s\nSUI_USERNAME=%s\nSUI_PASSWORD=%s\nSUI_WEB_BASE_PATH=%s\nSUI_ACCESS_MODE=%s\n' \
 "$panel_port" "$username" "$password" "$path" "$access_mode"
if [ "$access_mode" = https ]; then
    printf 'SUI_TLS_IDENTITY=%s\n' "$identity"
else
    # Optional certificate already present on this VPS, even for a local HTTP panel.
    : # __LOCAL_CERTIFICATE_PROBE__
fi
"""


STATUS = STATUS.replace("__LOCAL_GUARD__", LOCAL_LISTENER_GUARD).replace("__HTTPS_GUARD__", HTTPS_STATUS_GUARD)
ACCESS = ACCESS.replace("__LOCAL_GUARD__", LOCAL_LISTENER_GUARD).replace("__HTTPS_GUARD__", HTTPS_STATUS_GUARD)


def _host_certificate_identity(host: dict) -> tuple[str, str] | None:
    try:
        return identify(host.get("tls_domain") or host["hostname"])
    except ValueError:
        return None


def _certificate_paths(mode: str, identity: str) -> dict:
    folder = f"{cert_root(mode)}/live/{identity}"
    return {"certificate": f"{folder}/fullchain.pem", "private_key": f"{folder}/privkey.pem"}


def access_script(host: dict) -> str:
    identity = _host_certificate_identity(host)
    if identity is None:
        return ACCESS
    mode, name = identity
    paths = _certificate_paths(mode, name)
    check = "checkip" if mode == "ip" else "checkhost"
    probe = f"""cert='{paths["certificate"]}'
    key='{paths["private_key"]}'
    if test -s "$cert" && test -s "$key" &&
       openssl x509 -in "$cert" -noout -checkend 0 >/dev/null 2>&1 &&
       openssl x509 -in "$cert" -noout -{check} '{name}' 2>/dev/null | grep -Fq 'does match'; then
        printf 'SUI_CERT_IDENTITY=%s\\n' '{name}'
    fi"""
    return ACCESS.replace(": # __LOCAL_CERTIFICATE_PROBE__", probe)


def asset_name(arch: str) -> str:
    if arch not in LEGACY_ARTIFACTS:
        raise ValueError("S-UI 目前仅支持已验证的 x86_64/aarch64 目标")
    return f"s-ui-linux-{LEGACY_ARTIFACTS[arch][0]}.tar.gz"


def validate_release(release: dict) -> dict[str, str]:
    if not isinstance(release, dict) or set(release) != {"version", "sha256"}:
        raise ValueError("S-UI 发行信息不完整，请重新生成部署方案")
    version, digest = release["version"], release["sha256"]
    if not isinstance(version, str) or not re.fullmatch(r"v[0-9]{1,6}(?:\.[0-9]{1,6}){2}", version):
        raise ValueError("S-UI 正式版标签格式不受支持")
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("S-UI 发行包缺少可用的 SHA-256")
    return {"version": version, "sha256": digest}


def latest_release(arch: str) -> dict[str, str]:
    """Resolve the official stable asset once, when preparing a new plan."""
    name = asset_name(arch)
    request = urllib.request.Request(LATEST_RELEASE_URL, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "NetDeploy-AI",
    })
    with urllib.request.urlopen(request, timeout=8) as response:
        raw = response.read(1_048_577)
    if len(raw) > 1_048_576:
        raise ValueError("S-UI 发布信息超出大小限制")
    info = json.loads(raw)
    if not isinstance(info, dict) or info.get("draft") is not False or info.get("prerelease") is not False:
        raise ValueError("GitHub 未返回 S-UI 的正式发行版")
    version, assets = info.get("tag_name"), info.get("assets")
    if not isinstance(assets, list):
        raise ValueError("S-UI 缺少可用的发行包列表")
    matches = [asset for asset in assets if isinstance(asset, dict) and asset.get("name") == name]
    if len(matches) != 1:
        raise ValueError("S-UI 最新版缺少唯一的对应架构发行包")
    asset = matches[0]
    if asset.get("state") != "uploaded" or asset.get("browser_download_url") != f"{DOWNLOAD_ROOT}/{version}/{name}":
        raise ValueError("S-UI 发行包地址或上传状态不符合预期")
    digest = asset.get("digest")
    if not isinstance(digest, str) or not digest.startswith("sha256:"):
        raise ValueError("S-UI 发行包缺少可用的 SHA-256")
    return validate_release({"version": version, "sha256": digest.removeprefix("sha256:")})


def validate_panel_port(port: object) -> int:
    if type(port) is not int or not 1024 <= port <= 65535 or port == SUB_PORT:
        raise ValueError("S-UI 管理端口须为 1024–65535 的整数，2096 留给订阅")
    return port


def parse_panel_port(value: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{3,4}", value):
        raise ValueError("S-UI 管理端口记录无效")
    return validate_panel_port(int(value))


def steps(arch: str, release: dict | None = None, panel_port: int = PORT) -> list[dict]:
    port = validate_panel_port(panel_port)
    name = asset_name(arch)
    # Old history is rebuilt offline with its original version and commands.
    if release is None:
        release = {"version": LEGACY_VERSION, "sha256": LEGACY_ARTIFACTS[arch][1]}
    release = validate_release(release)
    version = release["version"]
    common = {"__ARCH__": arch, "__VERSION__": version, "__ASSET__": name,
              "__DIGEST__": release["sha256"], "__PANEL_PORT__": str(port)}
    def render(script: str) -> str:
        for old, new in common.items():
            script = script.replace(old, new)
        return script
    return [
        {"label": "检查 root / systemd / 已安装 S-UI 与面板端口", "script": render(PRECHECK), "timeout": 35},
        {"label": "检查/安装下载、校验和 SQLite 配置依赖", "script": DEPS, "timeout": 540},
        {"label": f"下载并校验官方 {version} 发行包 SHA-256", "script": render(DOWNLOAD), "timeout": 300},
        {"label": "安全解包、随机初始化管理员并强制本机监听（敏感输出隐藏）",
         "script": render(CONFIGURE).replace("__SERVICE_UNIT__", SERVICE_UNIT.rstrip().replace("__VERSION_NUMBER__", version[1:])), "timeout": 180},
        {"label": f"启动并验证 127.0.0.1:{port}，本机 SSH 隧道访问",
         "script": render(VALIDATE).replace("__LOCAL_GUARD__", LOCAL_LISTENER_GUARD), "timeout": 80},
    ]


def _sui_identity(raw: str) -> str:
    """Strictly verify a public certificate identity from a remote root-owned record."""
    _, identity = identify(raw)
    if raw != identity:
        raise ValueError("S-UI HTTPS 证书标识格式不正确")
    return identity


def parse_status(raw: str) -> dict:
    values = dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)
    if values.get("SUI_INSTALLED") == "no":
        return {"installed": False, "service": "absent", "managed": False, "access_mode": "unavailable"}
    if values.get("SUI_INSTALLED") != "yes":
        raise ValueError("无法确认 S-UI 是否安装")
    result = {
        "installed": True, "service": values.get("SUI_SERVICE", "unknown"),
        "managed": values.get("SUI_MANAGED") == "yes",
        "access_mode": "https" if values.get("SUI_ACCESS") == "https" else (
            "local" if values.get("SUI_ACCESS") == "local" else "unverified"),
        "port": parse_panel_port(values.get("SUI_PANEL_PORT", str(PORT))),
    }
    if result["access_mode"] == "https":
        result["identity"] = _sui_identity(values.get("SUI_IDENTITY", ""))
    return result


def parse_access(raw: str, host: dict) -> dict:
    values = {}
    for line in raw.splitlines():
        if "=" not in line:
            raise ValueError("S-UI 访问记录格式不正确")
        key, val = line.split("=", 1)
        if key in values:
            raise ValueError("重复的 S-UI 凭据字段")
        values[key] = val
    port = parse_panel_port(values.get("SUI_PANEL_PORT", ""))
    username = values.get("SUI_USERNAME", "")
    password = values.get("SUI_PASSWORD", "")
    path = values.get("SUI_WEB_BASE_PATH", "")
    if not (re.fullmatch(r"nd_[a-f0-9]{12}", username)
            and re.fullmatch(r"[a-f0-9]{48}", password)
            and re.fullmatch(r"[a-f0-9]{24}", path)):
        raise ValueError("无法安全读取 S-UI 登录信息")
    sshport = int(host["port"])
    user, hostname = host["username"], host["hostname"]
    access_mode = values.get("SUI_ACCESS_MODE", "local")
    if access_mode not in {"local", "https"}:
        raise ValueError("不支持的 S-UI 访问模式")
    result = {
        "username": username, "password": password,
        "port": port, "access_mode": access_mode,
        "initial_credentials_only": True,
    }
    if access_mode == "https":
        identity = _sui_identity(values.get("SUI_TLS_IDENTITY", ""))
        result["direct_url"] = f"https://{url_authority(identity)}:{port}/{path}/"
        result["certificate_identity"] = identity
        mode, _ = identify(identity)
        result["certificate_paths"] = _certificate_paths(mode, identity)
    else:
        result["local_url"] = f"http://127.0.0.1:{port}/{path}/"
        result["ssh_tunnel"] = f"ssh -N -p {sshport} -L {port}:127.0.0.1:{port} {user}@{hostname}"
        candidate = _host_certificate_identity(host)
        if candidate and values.get("SUI_CERT_IDENTITY") == candidate[1]:
            result["certificate_paths"] = _certificate_paths(*candidate)
    return result
