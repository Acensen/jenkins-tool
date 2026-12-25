#!/bin/zsh
# 双击我停止服务 (Mac)
cd "$(dirname "$0")"
PORT=8765

if lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; then
  lsof -nP -iTCP:$PORT -sTCP:LISTEN -t | xargs -r kill
  echo "服务已停止。下次使用双击 start-mac.command 即可。"
else
  echo "服务本来就没在运行。"
fi

# 干完活自动关闭本终端窗口
( sleep 2; osascript -e 'tell application "Terminal" to close (every window whose name contains "stop-mac.command")' saving no ) >/dev/null 2>&1 &
