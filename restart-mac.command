#!/bin/zsh
# 双击我重启服务 (Mac)
# 用途: 改了代码 / 页面行为异常 / 想重新加载时使用
# 注意: 重启不会丢历史记录(存在 .task_history.json), 正在跑的任务会自动接续跟踪
cd "$(dirname "$0")"
PORT=8765

# 1) 停掉旧服务
if lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; then
  echo "正在停止旧服务 …"
  lsof -nP -iTCP:$PORT -sTCP:LISTEN -t | xargs -r kill
  # 等待端口真正释放(最多 10 秒)
  for i in {1..20}; do
    lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1 || break
    sleep 0.5
  done
else
  echo "没有检测到正在运行的服务, 直接启动。"
fi

PYTHON="python3"
command -v python3 >/dev/null 2>&1 || PYTHON="/usr/bin/python3"

# 2) 启动新服务(后台常驻; 重启时不自动开浏览器标签, 免得越积越多)
nohup env JENKINS_TOOL_NO_BROWSER=1 "$PYTHON" -u ./jenkins-app.py > .server.log 2>&1 &
echo "服务已在新进程中启动(不重复开浏览器标签, 刷新原页面即可)。"
echo "页面地址: http://127.0.0.1:$PORT"
echo "运行日志: $(pwd)/.server.log"

# 3) 干完活自动关闭本终端窗口(双击运行时不再留一堆终端)
( sleep 2; osascript -e 'tell application "Terminal" to close (every window whose name contains "restart-mac.command")' saving no ) >/dev/null 2>&1 &
