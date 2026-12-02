#!/bin/bash
# 阶段 1 真机验收（要在「终端」里跑，权限算在终端头上）。参数原样传给 accept_p1.py（比如 --long 10）
cd "$(dirname "$0")/../.." || exit 1
.venv/bin/python tools/realtime/accept_p1.py "$@" 2>&1 | grep -v "objc\["
echo "（结果也在 /tmp/vn_accept_p1.txt）"
