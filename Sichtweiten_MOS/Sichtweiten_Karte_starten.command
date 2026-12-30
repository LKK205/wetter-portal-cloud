#!/bin/bash
cd "$(dirname "$0")" || exit 1
# Alte Portal-/MOSMIX-Serverinstanzen sauber beenden, damit immer der aktuelle Code läuft
pkill -f "wetter_portal_server.py" 2>/dev/null || true
pkill -f "update_mosmix_visibility.py --serve" 2>/dev/null || true
sleep 0.4
if [ -x /opt/miniconda3/bin/python3 ]; then
  exec /opt/miniconda3/bin/python3 wetter_portal_server.py
else
  exec /usr/bin/python3 update_mosmix_visibility.py --serve
fi
