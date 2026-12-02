#!/bin/bash
# 阶段 1 真机验收（要在「终端」里跑，权限算在终端头上）。
# 直接在终端里运行时参数照常传（比如 --long 10）；用 open -a Terminal 打开时 macOS 不会传参数，
# 这时把参数写到 /tmp/vn_accept_args.txt（一行，带空格的值用引号），启动器读一次就删掉。
cd "$(dirname "$0")/../.." || exit 1
if [ $# -eq 0 ] && [ -f /tmp/vn_accept_args.txt ]; then
  eval "set -- $(cat /tmp/vn_accept_args.txt)"      # eval 才能处理引号；这个文件是我们自己写的，不是外部输入
  rm -f /tmp/vn_accept_args.txt
fi
.venv/bin/python tools/realtime/accept_p1.py "$@" 2>&1 | grep -v "objc\["
echo "（结果也在 /tmp/vn_accept_p1.txt）"
