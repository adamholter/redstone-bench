#!/bin/sh
# Headless vanilla server the verifier talks to (local only, RCON 25592). Runs in the foreground;
# launchd keeps it up (~/Library/LaunchAgents/com.adam.redstone-bench-server.plist). Log in server/console.log
cd "$(dirname "$0")/server" || exit 1
if [ -z "${JAVA:-}" ]; then
    for cand in /opt/homebrew/opt/openjdk/bin/java "$HOME/.local/share/mise/installs/java/25/bin/java"; do
        if [ -x "$cand" ]; then
            JAVA="$cand"
            break
        fi
    done
fi
JAVA="${JAVA:-java}"
exec "$JAVA" -Xmx1G -Drsb-server=1 -jar server.jar nogui
