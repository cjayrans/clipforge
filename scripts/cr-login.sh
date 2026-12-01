#!/bin/sh
# One-time Content Rewards login inside the clipforge image (make cr-login). A virtual display (Xvfb), a VNC server
# reachable only inside the container (x11vnc -localhost), and noVNC on port 6080 (published to 127.0.0.1 only by
# docker-compose). The operator logs in by hand; `cf cr login` only opens the page and waits for the window to close.
set -eu
export DISPLAY=:99
Xvfb :99 -screen 0 1280x900x24 -nolisten tcp >/tmp/xvfb.log 2>&1 &
sleep 1
x11vnc -display :99 -localhost -nopw -forever -shared -quiet >/tmp/x11vnc.log 2>&1 &
websockify --web /usr/share/novnc 6080 localhost:5900 >/tmp/novnc.log 2>&1 &
echo "Open http://localhost:6080/vnc.html, log in to Content Rewards, then close the browser window."
exec cf cr login
