#!/usr/bin/env bash
pkill -f "uvicorn app:app" 2>/dev/null && echo "uvicorn stopped" || true
pkill -f "tailscale funnel" 2>/dev/null && echo "funnel stopped" || true