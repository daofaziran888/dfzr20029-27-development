#!/usr/bin/env bash
# 启动前端 Vite dev server（public/desk 即独立研判台静态资源树，/api 代理到后端）。
set -euo pipefail
cd "$(dirname "$0")/../frontend"
exec npm run dev -- --host 127.0.0.1 --port "${FRONT_PORT:-5173}"
