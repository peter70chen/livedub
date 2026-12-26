#!/bin/bash
# Makes the local gateway reachable from other devices. Nothing is exposed until you run this. See docs/REMOTE.md
#   tunnel.sh cloudflare <hostname>   public, your own domain on Cloudflare (named tunnel)
#   tunnel.sh tailnet                 private: only devices in your tailnet. Enough for your own iPhone
#   tunnel.sh funnel                  public, https://<this-mac>.<tailnet>.ts.net
#   tunnel.sh off
set -euo pipefail
ROOT=${ROOT:?run this as: ytt tunnel ...}; CONF="$ROOT/run/service.json"; NAME=livedub
port=$(/usr/bin/plutil -extract gateway_port raw -o - "$CONF" 2>/dev/null) || { echo "請先執行：ytt gateway on"; exit 1; }
need() { command -v "$1" || { [ -x "/opt/homebrew/bin/$1" ] && echo "/opt/homebrew/bin/$1"; } || { echo "找不到 $1。$2" >&2; exit 1; }; }
tailscale() { local t; t=$(command -v tailscale || echo /Applications/Tailscale.app/Contents/MacOS/Tailscale)
  [ -x "$t" ] || { echo "找不到 Tailscale" >&2; exit 1; }; "$t" "$@"; }
public() { /usr/bin/plutil -replace public_url -string "$1" "$CONF"; chmod 600 "$CONF"; "$ROOT/ytt" restart
  echo "完成：$1/theater"; echo "下一步：ytt invite new --name 朋友，或 ytt invite new --owner（自己的 iPhone）"; }
agree() { [ "${YES:-}" = 1 ] && return; printf '%s\n繼續？[y/N] ' "$1"; read -r a; [ "$a" = y ] || [ "$a" = Y ] || exit 1; }
node() { tailscale status --json | /usr/bin/python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))'; }
case "${1:-help}" in
  cloudflare)
    host=${2:?用法：ytt tunnel cloudflare <主機名稱，例如 dub.example.com>}
    [[ $host =~ ^[A-Za-z0-9.-]+\.[A-Za-z]{2,}$ ]] || { echo "主機名稱不正確"; exit 1; }
    cf=$(need cloudflared "請執行：brew install cloudflared"); dir="$HOME/.cloudflared"; yml="$dir/$NAME.yml"
    agree "這會把 LiveDub 的對外服務（只有 127.0.0.1:$port）公開到 https://$host。只有持有邀請碼的人能使用。"
    [ -f "$dir/cert.pem" ] || "$cf" tunnel login
    find_id() { "$cf" tunnel list --output json --name "$NAME" | /usr/bin/python3 -c 'import json,sys; t=json.load(sys.stdin) or []; print(t[0]["id"] if t else "")'; }
    [ -n "$(find_id)" ] || "$cf" tunnel create "$NAME"
    tunnel=$(find_id); [ -f "$dir/$tunnel.json" ] || { echo "這台 Mac 沒有通道 $NAME 的憑證，請先在 Cloudflare 刪除同名通道"; exit 1; }
    "$cf" tunnel route dns "$NAME" "$host"
    umask 077   # no warp-routing and one service only: the rest of the network cannot be reached
    printf 'tunnel: %s\ncredentials-file: %s\ningress:\n  - hostname: %s\n    service: http://127.0.0.1:%s\n  - service: http_status:404\n' \
      "$tunnel" "$dir/$tunnel.json" "$host" "$port" > "$yml"
    "$cf" tunnel --config "$yml" ingress validate
    agent="$HOME/Library/LaunchAgents/org.livedub.tunnel.plist"
    /usr/bin/python3 - "$agent" "$cf" "$yml" "$ROOT/logs/tunnel.log" <<'PY'
import plistlib, sys
path, cf, yml, log = sys.argv[1:]
plistlib.dump({"Label": "org.livedub.tunnel", "ProgramArguments": [cf, "tunnel", "--no-autoupdate", "--config", yml, "run"],
               "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 10, "StandardErrorPath": log}, open(path, "wb"))
PY
    launchctl bootout "gui/$(id -u)/org.livedub.tunnel" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$agent"
    public "https://$host" ;;
  tailnet) tailscale serve --bg --https=8443 "http://127.0.0.1:$port"; public "https://$(node):8443" ;;
  funnel)
    agree "這會用 Tailscale Funnel 把 LiveDub 的對外服務（只有 127.0.0.1:$port）公開到網際網路。只有持有邀請碼的人能使用。"
    tailscale funnel --bg --https=8443 "http://127.0.0.1:$port"; public "https://$(node):8443" ;;
  off)
    if [ -f "$HOME/Library/LaunchAgents/org.livedub.tunnel.plist" ]; then
      launchctl bootout "gui/$(id -u)/org.livedub.tunnel" 2>/dev/null || true
      rm -f "$HOME/Library/LaunchAgents/org.livedub.tunnel.plist"; fi
    case "$(/usr/bin/plutil -extract public_url raw -o - "$CONF" 2>/dev/null || true)" in
      *.ts.net:8443) tailscale serve --https=8443 off || true ;; esac
    /usr/bin/plutil -remove public_url "$CONF" 2>/dev/null || true; "$ROOT/ytt" restart; echo "已關閉對外連線" ;;
  *) sed -n '2,7p' "$0"; exit 1 ;;
esac
