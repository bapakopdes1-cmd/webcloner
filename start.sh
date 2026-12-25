#!/usr/bin/env bash
set -e

PORT=8000
AUTHKEY="tskey-auth-ki2gMhzd8h11CNTRL-smtV7YpF5WjqQHFyUb8eVjxK6Kaext2u"
HOSTNAME="webcloner"

# 1. tailscaled (kalau belum jalan)
if ! pgrep -x tailscaled >/dev/null 2>&1; then
  echo "[*] start tailscaled (userspace)..."
  nohup tailscaled --tun=userspace-networking --socks5-server=localhost:1055 > ~/tailscaled.log 2>&1 &
  sleep 4
fi

# 2. login tailscale (kalau belum)
if ! tailscale status >/dev/null 2>&1; then
  echo "[*] tailscale up..."
  tailscale up --authkey="$AUTHKEY" --hostname="$HOSTNAME" || true
fi

# 3. server uvicorn di background
pkill -f "uvicorn app:app" 2>/dev/null || true
sleep 1
echo "[*] start uvicorn di port $PORT..."
cd ~/webcloner
nohup uvicorn app:app --host 0.0.0.0 --port $PORT > ~/webcloner/server.log 2>&1 &
sleep 3

# 4. funnel foreground
echo "[*] start funnel..."
tailscale funnel $PORT