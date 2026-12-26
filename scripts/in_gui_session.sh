#!/bin/bash
# Runs a command as a one-shot job in the logged-in user's GUI session, where the login
# keychain is unlocked (codesign over SSH cannot reach it). usage: in_gui_session.sh <timeout s> <cmd...>
set -u
limit=$1; shift
label="org.livedub.oneshot.$$"; dir=$(mktemp -d /tmp/ytt-oneshot.XXXXXX); domain="gui/$(id -u)"
printf '%q ' "$@" > "$dir/cmd"
/usr/bin/python3 - "$label" "$dir" "$limit" "$PWD" "${SIGN_IDENTITY:-}" <<'P'
import plistlib, sys
label, d, limit, cwd, sign = sys.argv[1:]
script = f'/usr/bin/perl -e "alarm {int(limit)}; exec @ARGV" /bin/bash {d}/cmd > {d}/log 2>&1; echo $? > {d}/rc'
plistlib.dump({"Label": label, "ProgramArguments": ["/bin/bash", "-c", script], "RunAtLoad": True,
               "WorkingDirectory": cwd, "EnvironmentVariables": {"SIGN_IDENTITY": sign}}, open(f"{d}/job.plist", "wb"))
P
launchctl bootstrap "$domain" "$dir/job.plist"
for _ in $(seq $((limit * 5 + 10))); do [ -s "$dir/rc" ] && break; sleep 0.2; done
launchctl bootout "$domain/$label" 2>/dev/null
cat "$dir/log"; rc=$(cat "$dir/rc" 2>/dev/null || echo 124); rm -r "$dir"; exit "$rc"
