#!/bin/zsh
# 双击我启动 (Mac)
# 特征: 后台常驻 —— 关掉本终端窗口、按 Ctrl+C 都不会影响服务运行
cd "$(dirname "$0")"
PORT=8765

# 如果服务已经在运行, 不再重复启动, 直接打开页面
if lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; then
  echo "服务已在运行, 直接打开页面: http://127.0.0.1:$PORT"
  echo "(如果想重启服务, 请双击 restart-mac.command)"
  open "http://127.0.0.1:$PORT"
  exit 0
fi

PYTHON="python3"
command -v python3 >/dev/null 2>&1 || PYTHON="/usr/bin/python3"

# 后台启动, 就绪后会自动打开浏览器
nohup "$PYTHON" -u ./jenkins-app.py > .server.log 2>&1 &
echo "=============== 补丁一条龙工具 ==============="
echo "服务正在后台启动 … 就绪后会自动打开浏览器"
echo "页面地址: http://127.0.0.1:$PORT"
echo "运行日志: $(pwd)/.server.log"
echo ""
echo "可以直接关掉这个窗口, 服务不受影响。"
echo "重启服务: 双击 restart-mac.command"
echo "停止服务: 双击 stop-mac.command"

# 干完活自动关闭本终端窗口(服务在后台, 不受影响; 页面已自动打开)
( sleep 2; osascript -e 'tell application "Terminal" to close (every window whose name contains "start-mac.command")' saving no ) >/dev/null 2>&1 &
