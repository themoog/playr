#!/bin/sh
# entrypoint: keep restarting the orchestrator if it exits.
#
# With the tsduck engine, tsp exits when the SRT client disconnects (we don't
# use --multiple because it fails to serve subsequent clients in this build).
# This loop restarts the whole pipeline so the next client gets a fresh,
# keyframe-aligned stream. SRT clients (ffplay, VLC, OBS) retry automatically
# during the brief (~2-3s) restart window.
set -e
while true; do
    echo "[entrypoint] starting playr..."
    python3 -u /app/playr.py || rc=$?
    echo "[entrypoint] playr exited (code ${rc:-0}); restarting in 2s"
    sleep 2
done
