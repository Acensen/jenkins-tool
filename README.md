# jenkins-tool · 补丁一条龙工具

沙钢 8.0 升级用的本地工具：Jenkins 补丁打包 → 上传 MC 管理中心升级 → 容器平台服务重启，支持预约、生产时段窗口、数据中心归属校验、批量部署与日志记录。

> **本仓库为只读发布，仅供下载 / 克隆，不接受他人修改**：仓库未添加任何协作者，只有所有者可推送；已关闭 Issues、Projects、Wiki，并开启 main 分支保护（禁止强推 / 删分支）。请通过 `git pull` 获取新版，不要提交改动。
>
> **本仓库不含任何账号密码 / API Token**。所有凭据保存在各自电脑的本地文件中（已被 `.gitignore` 忽略），更新源码不会覆盖凭据。

## 快速开始

1. 需要 Python 3（无需额外 pip 包）；**MC 升级和读取数据中心还需要 Node.js 与 `playwright-core`**：
   - Windows 双击 `mc/install-deps.bat`，macOS 双击 `mc/install-deps.command`（自动执行 `npm install`）；
   - 或手动在 `mc/` 目录执行 `npm install`；
   - 无外网时，可向管理员索取 `node_modules` 压缩包，解压到 `mc/` 下，使路径为 `mc/node_modules/playwright-core/`。
2. 双击启动脚本：
   - macOS：`start-mac.command`（重启 `restart-mac.command`，停止 `stop-mac.command`）
   - Windows：`start-windows.bat`（重启 `restart-windows.bat`，停止 `stop-windows.bat`）
3. 浏览器打开 `http://127.0.0.1:8765`（Windows 脚本默认 8766）。

## 首次使用：配置凭据

| 凭据 | 配置方式 | 本地保存位置 |
| --- | --- | --- |
| Jenkins API Token | 在本目录新建 `.jenkins_token`，内容只写 token 字符串（或设置环境变量 `JENKINS_TOOL_TOKEN`） | `.jenkins_token` |
| MC 各环境账号密码 | 页面右上角「🔑 MC 账号密码」里维护 | `.mc_pwd.json` |
| 金蝶云原生平台账号密码 | 容器平台面板「🔑 平台密码」里维护 | `.kcs_config.json` |

也支持通过环境变量 `MC_ENVS_JSON` 覆盖 MC 环境配置。

**请勿把上述任何本地凭据文件提交到仓库或发给他人。**

### 仓库自带的 6 个空配置文件（pull 后逐个填写）

为方便首次配置，仓库中已强制入库以下空占位文件（JSON 类为 `{}`，Token 为 0 字节），`git pull` 后直接在同目录填写即可，不需要自己新建：

| 文件 | 初始内容 | 怎么填 |
| --- | --- | --- |
| `.jenkins_token` | 空文本 | 写入 Jenkins API Token 字符串（或改用环境变量 `JENKINS_TOOL_TOKEN`） |
| `.mc_pwd.json` | `{}` | 一般不用手改：在页面「🔑 MC 账号密码」填写后自动保存 |
| `.kcs_config.json` | `{}` | 一般不用手改：在容器平台面板「🔑 平台密码」填写后自动保存（保存后才写入测试/生产平台地址） |
| `.mc_dc_cache.json` | `{}` | 不用手填：在 MC 页面点「刷新数据中心」后自动生成；生产发布需要这份缓存做归属校验 |
| `.svc_map.json` | `{}` | 可选：在页面「服务映射」维护云→服务规则；空 `{}` 表示兜底重启该环境全部 `mservice` |
| `.mc_prefs.json` | `{}` | 不用手填：页面上的自动升级/自动重启等选项会自动保存进来 |

> ⚠️ 填入真实凭据后，这些文件会显示为 `modified`。**不要在填写过密码的目录执行 `git add .` / `git commit` / `git push`**，否则会把明文凭据推上 GitHub。本仓库为只读发布，只需要 `git pull`。

## 同事如何更新

```bash
git pull
```

然后双击对应平台的 `restart-mac.command` / `restart-windows.bat` 重启本地工具即可。
`git pull` 只覆盖源码与脚本，不会动你的凭据、偏好、日志、补丁包和预约数据。

## 目录说明

- `jenkins-app.py`：主程序（Web 界面 + 构建 / MC / 容器平台调度）
- `mc/mc-agent.mjs`：MC 页面自动化脚本（Playwright）
- `start-*.command` / `restart-*.command` / `stop-*.command`：macOS 启停脚本
- `start-*.bat` / `restart-*.bat` / `stop-*.bat`：Windows 启停脚本
- `使用说明.md`：完整功能与操作说明（生产窗口、预约、数据中心限制、服务映射等）

## 生产环境安全护栏

- 生产升级 / 部署 / 重启仅允许 `11:45-13:00`、`21:00-22:00`；构建与打包不受时段限制。
- 含生产的操作需要前端二次确认；生产目标数据中心按实际清单校验，防止串环境。
- 生产服务重启总开关 `PROD_SVC_RESTART` 置 `False` 可一键恢复「生产永不重启」。

## 常见问题

**Q：点「重读数据中心」报错 `ERR_MODULE_NOT_FOUND: Cannot find package 'playwright-core'`？**
A：这是 `mc/node_modules` 未安装（Git 仓库不包含依赖）。双击 `mc/install-deps.bat`（Windows）或 `mc/install-deps.command`（macOS）即可自动安装，装完点「↻ 重读」；如机器无外网，让管理员把 `node_modules` 压缩包解压到 `mc/` 下也可。工具 v2026.12.31.1 起会直接给出这条中文提示，不再显示冗长的 Node 堆栈。
