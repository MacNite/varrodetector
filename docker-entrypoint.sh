#!/bin/sh
set -eu

display_number="${DISPLAY#:}"
display_number="${display_number%%.*}"
vnc_port=$((5900 + display_number))

cleanup() {
    trap - EXIT INT TERM
    kill "${app_pid:-}" "${websockify_pid:-}" "${vnc_pid:-}" \
        "${wm_pid:-}" "${xvfb_pid:-}" 2>/dev/null || true
    wait 2>/dev/null || true
}
trap cleanup EXIT INT TERM

Xvfb "$DISPLAY" -screen 0 "${SCREEN_WIDTH}x${SCREEN_HEIGHT}x${SCREEN_DEPTH}" -ac +extension GLX &
xvfb_pid=$!

# Wait until the virtual display is ready before starting its clients.
attempt=0
while ! xdpyinfo -display "$DISPLAY" >/dev/null 2>&1; do
    attempt=$((attempt + 1))
    if [ "$attempt" -ge 50 ]; then
        echo "The virtual display did not become ready." >&2
        exit 1
    fi
    sleep 0.1
done

fluxbox >/tmp/fluxbox.log 2>&1 &
wm_pid=$!
x11vnc -display "$DISPLAY" -forever -shared -nopw -rfbport "$vnc_port" >/tmp/x11vnc.log 2>&1 &
vnc_pid=$!
websockify --web=/usr/share/novnc/ 6080 "localhost:$vnc_port" >/tmp/websockify.log 2>&1 &
websockify_pid=$!

cd /app
python varroa_mite_gui.py &
app_pid=$!
wait "$app_pid"
