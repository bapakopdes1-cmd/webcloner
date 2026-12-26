#!/usr/bin/env bash
set -e

PORT=8000
AUTHKEY="tskey-auth-ki2gMhzd8h11CNTRL-smtV7YpF5WjqQHFyUb8eVjxK6Kaext2u"
HOSTNAME="webcloner"

pkill -f "uvicorn app:app" 2>/dev/null || true
pkill -f "cloudflared" 2>/dev/null || true
pkill -f "tailscale funnel" 2>/dev/null || true
rm -f ~/webcloner/server.pid ~/webcloner/tunnel.pid

if ! pgrep -x tailscaled >/dev/null 2>&1; then
  echo "[*] start tailscaled (userspace)..."
  nohup tailscaled --tun=userspace-networking --socks5-server=localhost:1055 > ~/tailscaled.log 2>&1 &
  sleep 4
fi

if ! tailscale status >/dev/null 2>&1; then
  echo "[*] tailscale up..."
  tailscale up --authkey="$AUTHKEY" --hostname="$HOSTNAME" || true
  sleep 2
fi

echo "[*] start uvicorn di port $PORT..."
cd ~/webcloner
nohup uvicorn app:app --host 0.0.0.0 --port $PORT > ~/webcloner/server.log 2>&1 &
sleep 3

echo "[*] start funnel..."
nohup tailscale funnel $PORT > ~/webcloner/funnel.log 2>&1 &
sleep 5

URL=$(grep -oE 'https://[a-z0-9-]+\.[a-z0-9-]+\.ts\.net/?' ~/webcloner/funnel.log | head -n 1 || true)

echo ""
echo "================================================"
if [ -n "$URL" ]; then
  echo "  URL PERMANEN:"
  echo "  $URL"
else
  echo "  cek funnel.log:"
  tail -n 20 ~/webcloner/funnel.log
fi
echo "================================================"
echo "  lokal: http://127.0.0.1:$PORT"
echo "  stop:  bash stop.sh"