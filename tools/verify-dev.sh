#!/usr/bin/env bash
# 一键开发自检：Python/Shell/JS 语法检查 + 全量契约/静态卫生单测 + 清理临时缓存。
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
export PATH="/opt/homebrew/bin:$PATH"
cd "$ROOT"

python3 -m py_compile web/execution.py web/server.py web/config_model.py lib/*.py
if command -v node >/dev/null 2>&1; then
    node --check web/static/app.js
    node --check web/static/workbench-logic.js
    node tests/workbench-logic.test.js
fi

python3 -m unittest \
    tests.test_static_hygiene \
    tests.test_e2e_regressions \
    tests.test_state_machine \
    tests.test_docs_consistency \
    tests.test_offline_audit \
    tests.test_web_ui_contract \
    -v

rm -rf .test-tmp web/__pycache__ tests/__pycache__ lib/__pycache__
printf '[OK] verify-dev 全部通过，工作区缓存已清理。\n'
