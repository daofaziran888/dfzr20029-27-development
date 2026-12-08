#!/usr/bin/env bash
# 启动独立研判台契约后端（FastAPI，含 /api/desk/* 与 /desk 静态资源送达）。
set -euo pipefail
cd "$(dirname "$0")/../backend"
if [ ! -d .venv ]; then
  python3 -m venv .venv
  .venv/bin/pip install -r requirements.txt
fi
exec .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port "${PORT:-8000}"
