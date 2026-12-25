#!/usr/bin/env bash
[ -f server.pid ] && kill $(cat server.pid) 2>/dev/null && echo "server stopped"
[ -f tunnel.pid ] && kill $(cat tunnel.pid) 2>/dev/null && echo "tunnel stopped"
rm -f server.pid tunnel.pid
