#!/usr/bin/env bash
# 研判台发布契约的本地校验：后端测试 + 前端构建 +（可选）浏览器 E2E。
# 用法：
#   scripts/verify.sh            # 跑 pytest 与 npm build
#   scripts/verify.sh --e2e      # 额外运行 verify/e2e_desk_contract.py（要求 :8000/:5173 已启动）
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

echo "==> [1/3] 后端 pytest"
cd "$ROOT/backend"
if [ -x .venv/bin/python ]; then
  .venv/bin/python -m pytest tests/ -q
else
  python3 -m pytest tests/ -q
fi

echo "==> [2/3] 前端类型检查与构建"
cd "$ROOT/frontend"
npm run build

if [ "${1:-}" = "--e2e" ]; then
  echo "==> [3/3] 浏览器全场景 E2E"
  PY="/opt/fe29-browser/bin/python"
  [ -x "$PY" ] || PY="python3"
  "$PY" "$ROOT/verify/e2e_desk_contract.py"
else
  echo "==> [3/3] 跳过 E2E（加 --e2e 运行；需先启动 scripts/run_backend.sh 与 scripts/run_frontend.sh）"
fi
echo "全部校验完成。"
