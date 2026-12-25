#!/usr/bin/env bash
set -e

PORT=8000

if [ -f server.pid ] && kill -0 $(cat server.pid) 2>/dev/null; then
  echo "[=] server sudah jalan (pid $(cat server.pid))"
else
  echo "[*] start uvicorn di port $PORT..."
  nohup python3 app.py > server.log 2>&1 &
  echo $! > server.pid
  sleep 3
fi

if ! command -v cloudflared >/dev/null 2>&1; then
  echo "[*] install cloudflared..."
  apt install -y wget
  wget -q https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64 -O /usr/local/bin/cloudflared
  chmod +x /usr/local/bin/cloudflared
fi

if [ -f tunnel.pid ] && kill -0 $(cat tunnel.pid) 2>/dev/null; then
  echo "[=] tunnel sudah jalan (pid $(cat tunnel.pid))"
else
  echo "[*] start tunnel..."
  rm -f tunnel.log
  nohup cloudflared tunnel --url http://localhost:$PORT --logfile tunnel.log > /dev/null 2>&1 &
  echo $! > tunnel.pid
fi

echo "[*] nunggu URL publik..."
URL=""
for i in $(seq 1 30); do
  sleep 1
  URL=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' tunnel.log 2>/dev/null | tail -n 1 || true)
  [ -n "$URL" ] && break
done

if [ -n "$URL" ]; then
  echo ""
  echo "================================================"
  echo "  URL PUBLIK:"
  echo "  $URL"
  echo "================================================"
  echo "  lokal: http://127.0.0.1:$PORT"
  echo "  stop:  bash stop.sh"
else
  echo "[!] URL belum muncul. cek tunnel.log:"
  tail -n 20 tunnel.log 2>/dev/null || true
fi