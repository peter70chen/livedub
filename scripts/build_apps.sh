#!/bin/bash
# Builds, bundles and signs both apps on the server Mac. usage: build_apps.sh <ROOT> [server|client|all]
# SIGN_IDENTITY: codesigning identity; "-" (ad-hoc) when unset.
set -euo pipefail
ROOT=$(cd "$1" && pwd); what=${2:-all}; here=$(cd "$(dirname "$0")/.." && pwd); id=${SIGN_IDENTITY:--}
id_of() { plutil -extract "$1" raw -o - "$ROOT/run/service.json" 2>/dev/null || echo "$2"; }   # kept across updates
server_id=$(id_of server_bundle_id org.livedub.server); client_id=$(id_of client_bundle_id org.livedub.LiveDub)
export DEVELOPER_DIR=${DEVELOPER_DIR:-/Applications/Xcode.app/Contents/Developer}
cd "$here/native"
swift build -c release 2>&1 | grep -E "error|Compiling|Build|warning: unre" | tail -20
bin=$(swift build -c release --show-bin-path); [ -x "$bin/Relay" ] && [ -x "$bin/LiveDub" ]
bundle() { # app path, binary, Info.plist, bundle id [entitlements]
  local app=$1 stage; stage=$(mktemp -d "$ROOT/run/bundle.XXXXXX")
  mkdir -p "$stage/a.app/Contents/MacOS" "$stage/a.app/Contents/Resources"
  cp "$bin/$2" "$stage/a.app/Contents/MacOS/$(plutil -extract CFBundleExecutable raw -o - "$3")"
  sed "s/__BUNDLE_ID__/$4/" "$3" > "$stage/a.app/Contents/Info.plist"
  [ -f "$here/deploy/AppIcon.icns" ] && cp "$here/deploy/AppIcon.icns" "$stage/a.app/Contents/Resources/"
  plutil -lint "$stage/a.app/Contents/Info.plist" >/dev/null
  xattr -cr "$stage/a.app"
  codesign --force --options runtime --timestamp=none ${5:+--entitlements "$5"} --sign "$id" "$stage/a.app"
  codesign --verify --deep --strict "$stage/a.app"
  mkdir -p "$(dirname "$app")"
  if [ -e "$app" ]; then rm -rf "$app.previous"; mv "$app" "$app.previous"; fi
  mv "$stage/a.app" "$app"; rmdir "$stage"
  codesign -dvv "$app" 2>&1 | grep -E "Identifier|Authority|Signature|TeamIdentifier" ; echo "built $app"
}
if [ "$what" != client ]; then
  mkdir -p "$ROOT/bin"
  cp "$bin/TaiwanVoice" "$ROOT/bin/TaiwanVoice.new"
  codesign --force --options runtime --timestamp=none --sign "$id" "$ROOT/bin/TaiwanVoice.new"
  codesign --verify --strict "$ROOT/bin/TaiwanVoice.new"
  mv -f "$ROOT/bin/TaiwanVoice.new" "$ROOT/bin/TaiwanVoice"
  bundle "$ROOT/app/YTTranslateServer.app" Relay "$here/deploy/Server-Info.plist" "$server_id"
fi
if [ "$what" != server ]; then
  c="$ROOT/run/client.json"; tmp=$(mktemp "$ROOT/run/info.XXXXXX")
  sed -e "s/__KEY_HASH__/$(plutil -extract key_hash raw -o - "$c")/" -e "s/__WS_PORT__/$(plutil -extract ws_port raw -o - "$c")/" \
      -e "s/__TS_HOST__/$(plutil -extract tailscale_host raw -o - "$c")/" -e "s|__PUBLIC_URL__|$(id_of public_url '')|" "$here/deploy/Client-Info.plist" > "$tmp"
  bundle "$ROOT/artifacts/LiveDub.app" LiveDub "$tmp" "$client_id" "$here/deploy/Client.entitlements"; rm "$tmp"
  mkdir -p "$ROOT/bin"; cp "$bin/yttprobe" "$ROOT/bin/yttprobe.new"
  codesign --force --sign "$id" "$ROOT/bin/yttprobe.new" 2>/dev/null
  mv -f "$ROOT/bin/yttprobe.new" "$ROOT/bin/yttprobe"
fi
