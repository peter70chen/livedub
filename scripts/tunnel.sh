#!/bin/bash
# Makes the local gateway reachable from other devices. Nothing is exposed until you run this. See docs/REMOTE.md
#   tunnel.sh cloudflare <hostname>   public, your own domain on Cloudflare (named tunnel)
#   tunnel.sh tailnet                 private: only devices in your tailnet. Enough for your own iPhone
#   tunnel.sh funnel                  public, https://<this-mac>.<tailnet>.ts.net
#   tunnel.sh off
# Only one of them at a time: each first closes whatever this script opened before.
set -euo pipefail
ROOT=${ROOT:?run this as: ytt tunnel ...}; CONF="$ROOT/run/service.json"; NAME=livedub
AGENT="$HOME/Library/LaunchAgents/org.livedub.tunnel.plist"
conf() { # get <key> | set <key> <value> | del <key>...
  /usr/bin/python3 - "$CONF" "$@" <<'PY'
import json, os, sys
path, action, *rest = sys.argv[1:]
c = json.load(open(path))
if action == "get":
    print(c.get(rest[0], ""))
else:
    if action == "set": c[rest[0]] = rest[1]
    else: [c.pop(k, None) for k in rest]
    with os.fdopen(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f: json.dump(c, f, indent=1)
    os.replace(path + ".tmp", path)
PY
}
port=$(conf get gateway_port)
[ -n "$port" ] || [ "${1:-}" = off ] || { echo "請先執行：ytt gateway on"; exit 1; }
need() { command -v "$1" || { [ -x "/opt/homebrew/bin/$1" ] && echo "/opt/homebrew/bin/$1"; } || { echo "找不到 ${1}。$2" >&2; exit 1; }; }
TS=$(command -v tailscale || echo /Applications/Tailscale.app/Contents/MacOS/Tailscale)
tailscale() { [ -x "$TS" ] || { echo "找不到 Tailscale" >&2; exit 1; }; "$TS" "$@"; }
# Other programs on this Mac may publish through Tailscale as well. A port is ours only if it leads to our gateway,
# now or when it was opened. Prints: ours | free | other
owner_of() {
  tailscale serve status --json | /usr/bin/python3 -c '
import json, sys
port, ours = sys.argv[1], [a for a in sys.argv[2:] if a]
d = json.loads(sys.stdin.read() or "{}")
sites = [v for k, v in (d.get("Web") or {}).items() if k.endswith(":" + port)]
proxies = [h.get("Proxy") for v in sites for h in (v.get("Handlers") or {}).values()]
print("free" if port not in (d.get("TCP") or {}) and not sites else "ours" if proxies and all(p in ours for p in proxies) else "other")
' "$1" "${port:+http://127.0.0.1:$port}" "$(conf get tunnel_target)"; }
close_all() { # everything this script may have opened: the Cloudflare agent, Funnel and Serve
  launchctl bootout "gui/$(id -u)/org.livedub.tunnel" 2>/dev/null || true
  rm -f "$AGENT"
  local p who
  for p in 8443 10000; do
    who=$(owner_of $p 2>/dev/null) || who=unknown
    if [ "$who" = ours ]; then
      tailscale funnel --https=$p off >/dev/null 2>&1 || true
      tailscale serve --https=$p off >/dev/null 2>&1 || true
      who=$(owner_of $p 2>/dev/null) || who=unknown
    fi
    # Tailscale remembers what it publishes, so not being able to ask matters if we have opened something there.
    case "$who:$(conf get tunnel_target)$(conf get public_url)" in
      ours:*|unknown:*127.0.0.1*|unknown:*.ts.net*)
        echo "無法確認 Tailscale 的 $p 埠已關閉，對外連線可能仍然開啟。請啟動 Tailscale 後再試一次" >&2; exit 1 ;;
    esac
  done
  conf del public_url tunnel_target; }
publish() { # serve | funnel. Funnel can only use 443, 8443 and 10000
  local p who https=""
  close_all
  for p in 8443 10000; do who=$(owner_of $p); [ "$who" != free ] || { https=$p; break; }; done
  [ -n "$https" ] || { echo "8443 和 10000 埠都已被其他服務使用，沒有變更它們" >&2; exit 1; }
  conf set tunnel_target "http://127.0.0.1:$port"
  tailscale "$1" --bg --https=$https "http://127.0.0.1:$port"
  public "https://$(node):$https"; }
public() { conf set public_url "$1"; "$ROOT/ytt" restart
  echo "完成：$1/theater"; echo "下一步：ytt invite new --name 朋友，或 ytt invite new --owner（自己的 iPhone）"; }
agree() { [ "${YES:-}" = 1 ] && return; printf '%s\n繼續？[y/N] ' "$1"; read -r a; [ "$a" = y ] || [ "$a" = Y ] || exit 1; }
node() { tailscale status --json | /usr/bin/python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))'; }
case "${1:-help}" in
  cloudflare)
    host=${2:?用法：ytt tunnel cloudflare <主機名稱，例如 dub.example.com>}
    [[ $host =~ ^[A-Za-z0-9.-]+\.[A-Za-z]{2,}$ ]] || { echo "主機名稱不正確"; exit 1; }
    cf=$(need cloudflared "請執行：brew install cloudflared"); dir="$HOME/.cloudflared"; yml="$dir/$NAME.yml"
    agree "這會把 LiveDub 的對外服務（只有 127.0.0.1:${port}）公開到 https://${host}。只有持有邀請碼的人能使用。"
    [ -f "$dir/cert.pem" ] || "$cf" tunnel login
    find_id() { "$cf" tunnel list --output json --name "$NAME" | /usr/bin/python3 -c 'import json,sys; t=json.load(sys.stdin) or []; print(t[0]["id"] if t else "")'; }
    [ -n "$(find_id)" ] || "$cf" tunnel create "$NAME"
    tunnel=$(find_id); [ -f "$dir/$tunnel.json" ] || { echo "這台 Mac 沒有通道 $NAME 的憑證，請先在 Cloudflare 刪除同名通道"; exit 1; }
    "$cf" tunnel route dns "$NAME" "$host"
    umask 077   # no warp-routing and one service only: the rest of the network cannot be reached
    printf 'tunnel: %s\ncredentials-file: %s\ningress:\n  - hostname: %s\n    service: http://127.0.0.1:%s\n  - service: http_status:404\n' \
      "$tunnel" "$dir/$tunnel.json" "$host" "$port" > "$yml"
    "$cf" tunnel --config "$yml" ingress validate
    close_all; mkdir -p "$(dirname "$AGENT")"
    /usr/bin/python3 - "$AGENT" "$cf" "$yml" "$ROOT/logs/tunnel.log" <<'PY'
import plistlib, sys
path, cf, yml, log = sys.argv[1:]
plistlib.dump({"Label": "org.livedub.tunnel", "ProgramArguments": [cf, "tunnel", "--no-autoupdate", "--config", yml, "run"],
               "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 10, "StandardErrorPath": log}, open(path, "wb"))
PY
    launchctl bootstrap "gui/$(id -u)" "$AGENT"
    public "https://$host" ;;
  tailnet) publish serve ;;
  funnel)
    agree "這會用 Tailscale Funnel 把 LiveDub 的對外服務（只有 127.0.0.1:${port}）公開到網際網路。只有持有邀請碼的人能使用。"
    publish funnel ;;
  off) close_all; "$ROOT/ytt" restart; echo "已關閉對外連線" ;;
  *) sed -n '2,8p' "$0"; exit 1 ;;
esac
