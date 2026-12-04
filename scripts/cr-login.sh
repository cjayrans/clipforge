#!/bin/sh
# One-time Content Rewards login inside the clipforge image (make cr-login). A virtual display (Xvfb), a VNC server
# reachable only inside the container (x11vnc -localhost), and noVNC on port 6080 (published to 127.0.0.1 only by
# docker-compose). The operator signs in by hand; `cf cr login` only opens the page, saves the session once signed in, and exits.
set -eu
export DISPLAY=:99
Xvfb :99 -screen 0 1280x900x24 -nolisten tcp >/tmp/xvfb.log 2>&1 &
sleep 1
x11vnc -display :99 -localhost -nopw -forever -shared -quiet >/tmp/x11vnc.log 2>&1 &
websockify --web /usr/share/novnc 6080 localhost:5900 >/tmp/novnc.log 2>&1 &
echo "Open http://localhost:6080/vnc.html and sign in to Content Rewards with the emailed 6-digit code (not Google)."
echo "Nothing to close: it saves the session and exits by itself once you are signed in."
exec cf cr login
