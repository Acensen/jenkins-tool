#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
沙钢集团 Jenkins 补丁一条龙工具 (网页版)
双击 start-mac.command (Mac) / start-windows.bat (Windows) 即可使用。

特性:
  · 每个应用 = 一个独立构建任务, 各自出一个补丁包
  · 任务排队中 / 构建中 均可单独取消, 不影响其他应用
  · 构建成功后自动下载补丁
"""
import base64
import getpass
import hashlib
import io
import socket
import zipfile
import http.cookiejar
import json
import os
import re
import shutil
import subprocess
import sys
import time
import threading
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

# ================= 配置 =================
JENKINS_URL = "http://10.88.7.146:5432"
JENKINS_USER = "administrator"
# 凭据不随源码分发: 优先环境变量 JENKINS_TOOL_TOKEN, 其次同目录 .jenkins_token(已被 .gitignore 忽略)
JENKINS_TOKEN = os.environ.get("JENKINS_TOOL_TOKEN") or ""
if not JENKINS_TOKEN:
    try:
        _here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(_here, ".jenkins_token"), encoding="utf-8") as _f:
            JENKINS_TOKEN = _f.read().strip()
    except Exception:
        pass
FOLDER = ("沙钢集团", "沙钢8.0")
PORT = int(os.environ.get("JENKINS_TOOL_PORT") or 8765)
VERSION = "2026.12.31.2"     # 每次改动递增(日期.当日序号), 界面/日志/接口同时展示, 便于核对同事是否最新版
CACHE_TTL = 6 * 3600
# ========================================

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_FILE = os.path.join(HERE, ".jobs_cache.json")
HIST_FILE = os.path.join(HERE, ".task_history.json")   # 任务历史存档(重启不丢, 可重跑)
AUTH = {"Authorization": "Basic " + base64.b64encode(f"{JENKINS_USER}:{JENKINS_TOKEN}".encode()).decode()}
# Jenkins 在内网, 强制不走任何代理(系统/环境变量里的代理会让请求变成 502 Bad Gateway)
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# ================= 运行日志(可离线分析) =================
# 目标: 出问题时把 logs 目录打包发过来就能还原全过程。设计取舍:
#  - 一天一个 jsonl, 一行一条 JSON(带 ts/cat/msg + 任意字段), 机器可直接解析, grep 也好看
#  - 同时写一份 .log 纯文本(人肉看), 两种格式互不影响
#  - 自动保留 LOG_KEEP_DAYS 天, 过期自动删, 不会占满磁盘
#  - 密码/token 一律脱敏(mask_secret), 日志可以放心外发
LOG_DIR = os.path.join(HERE, "logs")
LOG_KEEP_DAYS = 14
LOG_LOCK = threading.RLock()
try:
    os.makedirs(LOG_DIR, exist_ok=True)
except Exception:
    pass

_SECRET_KEYS = ("pwd", "password", "token", "secret", "authorization")


def _local_identity():
    """当前机器的登录用户名 + 计算机名(跨平台, 带降级)。
    用于日志追责——一眼看出是哪台电脑、谁点发的构建/升级。"""
    try:
        user = getpass.getuser()
    except Exception:
        user = os.environ.get("USER") or os.environ.get("USERNAME") or "?"
    try:
        host = socket.gethostname()
    except Exception:
        host = os.environ.get("COMPUTERNAME") or "?"
    return str(user or "?"), str(host or "?")


LOCAL_USER, LOCAL_HOST = _local_identity()


def mask_secret(s):
    """把命令行/JSON 里出现的长密码、token 打码, 便于日志外发。"""
    s = str(s)
    for k in _SECRET_KEYS:
        s = re.sub(r"(--%s[ =])\S+" % k, r"\1******", s, flags=re.I)
    # JSON/表单里的 "password":"xxx" / password=xxx
    s = re.sub(r'(["\']?(?:pwd|password|token|secret)["\']?\s*[:=]\s*["\']?)[^"\',}\s]+',
               r"\1******", s, flags=re.I)
    s = re.sub(r"Basic [A-Za-z0-9+/=]{10,}", "Basic ******", s)
    # 工具里自己用的 Jenkins token 明文
    if JENKINS_TOKEN and len(JENKINS_TOKEN) >= 8:
        s = s.replace(JENKINS_TOKEN, "******")
    return s


def jlog(cat, msg, **kv):
    """写一条运行日志。cat 取值: start/sched/build/mc/agent/batch/http/error。
    kv 里的值会被 json 序列化, 长文本自动截断, 密码字段打码。"""
    rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "cat": cat,
           "user": LOCAL_USER, "host": LOCAL_HOST,
           "msg": mask_secret(str(msg))[:4000]}
    for k, v in kv.items():
        if any(sk in k.lower() for sk in _SECRET_KEYS):   # 字段名含 pwd/password/token/secret 一律打码
            rec[k] = "******"
        elif isinstance(v, (str, int, float, bool)) or v is None:
            rec[k] = mask_secret(v)[:4000] if isinstance(v, str) else v
        else:
            rec[k] = mask_secret(json.dumps(v, ensure_ascii=False))[:4000]
    line = json.dumps(rec, ensure_ascii=False)
    day = time.strftime("%Y-%m-%d")
    with LOG_LOCK:
        try:
            with open(os.path.join(LOG_DIR, day + ".jsonl"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
            with open(os.path.join(LOG_DIR, day + ".log"), "a", encoding="utf-8") as f:
                extra = ""
                if kv:
                    extra = " " + " ".join(f"{k}={rec[k]}" for k in kv if k in rec)
                who = f"({LOCAL_USER}@{LOCAL_HOST})"
                f.write(f"{rec['ts']} {who} [{cat}] {rec['msg']}{extra}\n")
        except Exception:
            pass
    print(f"[{rec['ts']}] ({LOCAL_USER}@{LOCAL_HOST}) [{cat}] {rec['msg']}", flush=True)


def log_rotate():
    """删除超过 LOG_KEEP_DAYS 的日志文件。"""
    try:
        cut = time.time() - LOG_KEEP_DAYS * 86400
        for fn in os.listdir(LOG_DIR):
            p = os.path.join(LOG_DIR, fn)
            try:
                if os.path.isfile(p) and os.path.getmtime(p) < cut:
                    os.remove(p)
            except Exception:
                pass
    except Exception:
        pass


# ---- aTrust 内网隧道休眠自动敲醒 (2026-12-29) ----
# 隧道闲置后会休眠, 直连内网被 RESET; 浏览器打开内网页面(或任意 HTTP 请求)即可唤醒。
# mc-agent.mjs 的 gotoWithWake 只覆盖 MC 自动化, 这里覆盖主程序自身(Jenkins/KCS/启动/心跳)。
VPN_STATE = {"ok": True, "msg": "", "ts": 0.0, "wakes": 0}
_WAKE_LOCK = threading.Lock()
_WAKE_TS = 0.0
_WAKE_TARGETS = (JENKINS_URL + "/", "http://10.99.1.187/console/login", "http://10.88.7.151:8090/mc/")


def _tunnel_probe(url=None, timeout=3):
    """只读 GET 敲一下内网入口。HTTP 4xx/5xx 说明隧道通了(只是权限问题), 算成功。"""
    try:
        req = urllib.request.Request(url or _WAKE_TARGETS[0],
                                     headers={"User-Agent": "Mozilla/5.0 (jenkins-tool)"})
        with OPENER.open(req, timeout=timeout) as resp:
            resp.read(256)
        return True
    except urllib.error.HTTPError:
        return True
    except Exception:
        return False


def wake_tunnel(reason="", force=False):
    """自动敲醒内网隧道: 最多 4 次、每次间隔 3 秒; 仍不通则标记 VPN_STATE 提示用户检查 VPN。"""
    global _WAKE_TS
    with _WAKE_LOCK:
        now = time.time()
        if not force and now - _WAKE_TS < 20:
            return VPN_STATE["ok"]
        _WAKE_TS = now
        if _tunnel_probe():
            if not VPN_STATE["ok"]:
                jlog("wake", "内网连接已恢复", reason=reason)
            VPN_STATE.update(ok=True, msg="", ts=now)
            return True
        jlog("wake", f"内网隧道疑似休眠({reason or '连接失败'}), 自动敲醒中…")
        for i in range(1, 4):
            time.sleep(3)
            if _tunnel_probe(_WAKE_TARGETS[i % len(_WAKE_TARGETS)]):
                VPN_STATE.update(ok=True, msg="", ts=time.time(),
                                 wakes=VPN_STATE["wakes"] + 1)
                jlog("wake", f"内网隧道已自动唤醒(第 {i} 次重试)", reason=reason)
                return True
        VPN_STATE.update(ok=False,
                         msg="内网连接异常：自动敲醒失败，请检查 VPN（aTrust）是否已连接，连上后点「重试」",
                         ts=time.time())
        jlog("error", "内网隧道自动唤醒失败, 请检查 VPN(aTrust) 连接", reason=reason)
        return False


def _tunnel_loop():
    """后台每 2 分钟探测内网; 掉线时自动敲醒, 已确认断开时只轻量探测避免刷屏。"""
    while True:
        time.sleep(120)
        try:
            if VPN_STATE["ok"]:
                if not _tunnel_probe():
                    wake_tunnel(reason="定时心跳")
            elif _tunnel_probe():
                VPN_STATE.update(ok=True, msg="", ts=time.time())
                jlog("wake", "内网连接已恢复(定时心跳)")
        except Exception:
            pass


def log_files():
    """日志文件清单(新的在前), 供页面/接口展示与打包。"""
    out = []
    try:
        for fn in os.listdir(LOG_DIR):
            p = os.path.join(LOG_DIR, fn)
            if os.path.isfile(p):
                st = os.stat(p)
                out.append({"name": fn, "size": st.st_size,
                            "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))})
    except Exception:
        pass
    out.sort(key=lambda x: x["name"], reverse=True)
    return out


def log_tail(n=120):
    """最近 n 条日志(按时间正序返回), 页面「日志」面板直接看。"""
    files = [x["name"] for x in log_files() if x["name"].endswith(".jsonl")]
    files.sort()
    lines = []
    for fn in files[-2:]:   # 跨天时补上昨天的尾巴
        try:
            with open(os.path.join(LOG_DIR, fn), encoding="utf-8") as f:
                lines.extend([l.rstrip("\n") for l in f if l.strip()])
        except Exception:
            pass
    return lines[-n:]



def _retry_call(fn, url, timeout, retries=2, backoff=3):
    """Jenkins 请求自动重试: 瞬时网络抖动(如 Connection reset by peer)不再直接判失败。
    仅对连接类异常重试; HTTP 4xx/5xx(业务性失败)不重试。"""
    last = None
    for attempt in range(retries + 1):
        try:
            return fn(url, timeout)
        except (ConnectionResetError, ConnectionAbortedError, urllib.error.URLError,
                TimeoutError, OSError) as e:
            # URLError 里包着 ConnectionResetError 时同样命中; 403/404 等是 HTTPError(URLError 子类), 不应盲目重试
            if isinstance(e, urllib.error.HTTPError):
                raise
            last = e
            wake_tunnel(reason="Jenkins请求失败: " + type(e).__name__)
            if attempt < retries:
                time.sleep(backoff)
    raise last


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers=AUTH)
    def _do(u, t):
        with OPENER.open(req, timeout=t) as resp:
            return resp.read().decode("utf-8", "replace")   # 显式 utf-8: Windows 默认 GBK 会解码失败
    return _retry_call(_do, url, timeout)


def http_get_json(url, timeout=20):
    return json.loads(http_get(url, timeout))


def http_post(url, data=None, timeout=20):
    body = urllib.parse.urlencode(data).encode() if data else b""
    req = urllib.request.Request(url, data=body, headers=AUTH, method="POST")
    def _do(u, t):
        with OPENER.open(req, timeout=t) as resp:
            return resp.status, resp.headers
    return _retry_call(_do, url, timeout)


def folder_api(path=""):
    a, b = (urllib.parse.quote(x, safe="") for x in FOLDER)
    return f"{JENKINS_URL}/job/{a}/job/{b}{path}"


def fetch_all_jobs(force=False):
    # 先读已有缓存(哪怕过期): Jenkins 暂时不可达时用它兜底, 不能让启动阶段直接崩掉
    # (2026-12-29 同事电脑: 打包带过去的 .jobs_cache.json 超过 6 小时 TTL,
    #  启动去连 Jenkins 失败 → 顶层无捕获 → 进程退出, HTTP 端口根本没监听)
    cache = None
    if os.path.exists(CACHE_FILE):
        try:
            cached = json.load(open(CACHE_FILE, encoding="utf-8"))
            if isinstance(cached, list) and cached:
                cache = cached
        except Exception:
            pass   # 旧缓存可能是 GBK 写的, 读不动就重新拉取并覆盖
    if not force and cache is not None and time.time() - os.path.getmtime(CACHE_FILE) < CACHE_TTL:
        return cache
    try:
        jobs = http_get_json(folder_api("/api/json?tree=jobs%5Bname%5D"), timeout=8)["jobs"]
    except Exception as e:
        if cache is not None:
            jlog("error", f"拉取Jenkins应用列表失败, 已用本地缓存兜底({len(cache)}个云): {str(e)[:200]}")
            return cache
        jlog("error", f"拉取Jenkins应用列表失败(且无本地缓存): {str(e)[:200]}")
        raise
    result = []
    for j in jobs:
        raw = j["name"]
        m = re.match(r"(.+?)_流水线", raw)
        cloud = m.group(1) if m else raw
        apps, cnname = [], cloud
        try:
            xml = http_get(folder_api(f"/job/{urllib.parse.quote(raw, safe='')}/config.xml"), timeout=6)
            im = re.search(r"<name>APPNAMES</name>.*?<value>(.*?)</value>", xml, re.S)
            if im:
                apps = [a.strip() for a in im.group(1).split(",") if a.strip()]
            ic = re.search(r"<name>PRODUCT_CNNAME</name>\s*<defaultValue>(.*?)</defaultValue>", xml)
            if ic:
                cnname = ic.group(1).strip()
        except Exception:
            pass
        # 抚顺等二开流水线的 PRODUCT_CNNAME 与本部同名(如都叫"供应链云"), 界面上分不清。
        # Job 名带额外前缀(cnname 是 cloud 的子串)时, 用 Job 名里的完整名称显示, 如 "抚顺供应链云"。
        cnname_raw = cnname
        if cnname and cnname in cloud and len(cloud) > len(cnname):
            cnname = cloud
        result.append({"job": raw, "cloud": cloud, "cnname": cnname, "cnname_raw": cnname_raw, "apps": apps})
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False)
    return result


def pick_cloud(jobs, kw):
    kw = kw.lower()
    exact = [j for j in jobs if kw == j["cloud"].lower() or kw == j["cnname"].lower()]
    if exact:
        # 优先 Job 名精确匹配, 其次按名字最短
        exact.sort(key=lambda j: (0 if kw == j["cloud"].lower() else 1, len(j["cloud"])))
        return exact[0]
    c = [j for j in jobs if kw in j["cloud"].lower() or kw in j["cnname"].lower()]
    if c:
        c.sort(key=lambda j: len(j["cloud"]))
        if len(c) == 1 or len(c[0]["cloud"]) < len(c[1]["cloud"]):
            return c[0]
    return None


def job_api(job, path=""):
    return folder_api(f"/job/{urllib.parse.quote(job['job'], safe='')}{path}")


def trigger_build(job, apps, meta=False, java=True):
    """触发构建, 返回 Jenkins 队列项 ID(用于取消排队中的构建)。

    APPNAMES 是复选框参数(PT_CHECKBOX): 网页提交时勾选几个就重复几个同名表单字段,
    所以这里也用重复字段的方式传(逗号拼接会被插件视为无效值导致参数为空)。
    打包内容三态: meta+java=全部, 仅java=仅代码, 仅meta=仅元数据(HAVEJAVA=false)。
    """
    pairs = [("APPNAMES", a) for a in apps]
    if meta:
        pairs.append(("HAVEMETEDATA", "true"))
    if not java:
        pairs.append(("HAVEJAVA", "false"))
    status, headers = http_post(job_api(job, "/buildWithParameters"), pairs)
    if status not in (200, 201):
        raise RuntimeError(f"Jenkins 返回 {status}")
    loc = headers.get("Location") or ""
    m = re.search(r"/item/(\d+)", loc)
    return int(m.group(1)) if m else None


def build_state(job, num=None, after=None):
    """查询指定构建或(给出 after 时)最近一次构建; after 模式下排队中返回 queued。"""
    if num is None:
        lb = http_get_json(job_api(job, "/lastBuild/api/json?tree=number,building,result"))
        if after is not None and lb["number"] <= after:
            return {"queued": True}
        num = lb["number"]
        b = lb
    else:
        b = http_get_json(job_api(job, f"/{num}/api/json?tree=number,building,result"))
    return {"queued": False, "number": b["number"], "building": bool(b.get("building")), "result": b.get("result")}


def find_patch(job, num):
    base = f"{JENKINS_URL}/appstore/{urllib.parse.quote(FOLDER[0], safe='')}/{urllib.parse.quote(FOLDER[1], safe='')}/{urllib.parse.quote(job['job'], safe='')}/"
    html = http_get(base)
    hits = sorted(set(re.findall(r'href="([^"]+\.%d\.zip)"' % num, html, re.I)))
    if not hits:
        return None
    fname = hits[-1].rstrip("/").split("/")[-1]
    return base + fname, fname


# ================= 进度估算 =================
# 说明: Jenkins 经典的进度条其实是"按历史时长估算", 不是真实进度。
# 这里做两层: ①按 同应用+同元数据参数 的历史成功构建耗时估算百分比与剩余时间
#             ②增量解析构建日志里的 [Pipeline] stage 标记, 得到真实阶段名与阶段序号
PROG_CACHE = {}


def job_samples(job):
    """近 20 次成功构建的样本(编号/耗时/应用/是否含元数据), 缓存 10 分钟。"""
    name = job["job"]
    c = PROG_CACHE.get(name)
    if c and time.time() - c["ts"] < 600:
        return c["samples"]
    samples = []
    try:
        info = http_get_json(job_api(job, "/api/json?tree=builds%5Bnumber,result,duration,"
                                          "actions%5Bparameters%5Bname,value%5D%5D%5D%7B0,20%7D"), timeout=30)
        for b in info.get("builds", []):
            app, meta = None, None
            for a in b.get("actions") or []:
                for p in a.get("parameters") or []:
                    if p.get("name") == "APPNAMES":
                        app = p.get("value")
                    elif p.get("name") == "HAVEMETEDATA":
                        meta = str(p.get("value")).lower() == "true"
            if b.get("result") == "SUCCESS" and b.get("duration"):
                samples.append({"ms": b["duration"], "app": app, "meta": meta})
    except Exception:
        pass
    PROG_CACHE[name] = {"ts": time.time(), "samples": samples}
    return samples


def estimate_ms(job, app, meta):
    """优先用同应用+同参数的历史耗时, 其次同参数, 最后全部历史。返回 (中位数ms, 样本数, 层级)。"""
    sm = job_samples(job)

    def med(xs):
        xs = sorted(xs)
        return xs[len(xs) // 2] if xs else None

    tiers = [
        [s["ms"] for s in sm if s["app"] == app and s["meta"] == meta],
        [s["ms"] for s in sm if s["meta"] == meta],
        [s["ms"] for s in sm],
    ]
    for i, t in enumerate(tiers):
        if t:
            return med(t), len(t), i
    return None, 0, 3


STAGE_CACHE = {}   # job -> {"ts":..., "names":[...]}  流水线全部阶段名(取自最近一次成功构建)


def job_stages(job):
    """流水线的完整阶段列表(用于显示 阶段 i/总数), 缓存 10 分钟。"""
    name = job["job"]
    c = STAGE_CACHE.get(name)
    if c and time.time() - c["ts"] < 600:
        return c["names"]
    names = []
    try:
        info = http_get_json(job_api(job, "/api/json?tree=lastSuccessfulBuild%5Bnumber%5D"), timeout=20)
        n = (info.get("lastSuccessfulBuild") or {}).get("number")
        if n:
            txt = http_get(job_api(job, f"/{n}/logText/progressiveText?start=0"), timeout=30)
            names = re.findall(r"\[Pipeline\] stage\r?\n\[Pipeline\] \{ \((.+?)\)", txt)
    except Exception:
        pass
    STAGE_CACHE[name] = {"ts": time.time(), "names": names}
    return names


def fmt_dur(ms):
    s = int(ms // 1000)
    if s < 60:
        return f"{s} 秒"
    m, s = divmod(s, 60)
    return f"{m} 分 {s} 秒" if s else f"{m} 分钟"


def scan_stage_log(t, job, build):
    """增量读取构建日志, 累积真实阶段信息(已开始的阶段名 / 已完成的阶段数)。"""
    off = t.get("log_off", 0)
    req = urllib.request.Request(job_api(job, f"/{build}/logText/progressiveText?start={off}"), headers=AUTH)
    with OPENER.open(req, timeout=20) as resp:
        chunk = resp.read().decode("utf-8", "ignore")
        new_off = int(resp.headers.get("X-Text-Size") or (off + len(chunk)))
    if chunk:
        t["stages_seen"] = t.get("stages_seen", []) + re.findall(
            r"\[Pipeline\] stage\r?\n\[Pipeline\] \{ \((.+?)\)", chunk)
        t["stage_done"] = t.get("stage_done", 0) + len(re.findall(r"\[Pipeline\] // stage", chunk))
    t["log_off"] = new_off


def progress_of(t, job, build, b):
    """算出该构建的进度信息(百分比/阶段/预计剩余)。"""
    try:
        scan_stage_log(t, job, build)
    except Exception:
        pass
    now = int(time.time() * 1000)
    # 注意: 该流水线构建的 Jenkins timestamp 字段不可靠, 优先用我们自己记录的开始时间
    start = t.get("started_ms") or b.get("timestamp") or now
    el = max(0, now - start)
    exp, n, tier = estimate_ms(job, t["app"], t["meta"])
    src = {0: f"同应用同参数 {n} 次", 1: f"同参数 {n} 次", 2: f"历史 {n} 次"}.get(tier, "无历史样本")
    pct = min(97, max(1, round(el / exp * 100))) if exp else None
    stages = t.get("stages_seen") or []
    done = min(t.get("stage_done", 0), len(stages))
    cur = stages[-1] if stages else None
    names = job_stages(job)
    if cur and cur in names:
        idx, total = names.index(cur) + 1, len(names)
    else:
        idx, total = (len(stages) or None), (len(names) or (len(stages) or None))
    return {"pct": pct, "eta_ms": (max(0, exp - el) if (exp and el < exp) else None),
            "est_ms": exp, "est_src": src, "elapsed_ms": el,
            "stage": cur, "stage_i": idx, "stage_n": total}


# ================= 任务(每个应用一个任务) =================
TASKS = {}          # id -> task dict
TASK_LOCK = threading.Lock()
_TASK_SEQ = [0]
_STORE_DIRTY = threading.Event()
MAX_TASKS = 300


def _upd(t, **kw):
    with TASK_LOCK:
        old_state = t.get("state")
        old_build = t.get("build")
        t.update(kw)
        cur_state, cur_build = t.get("state"), t.get("build")
        info = {"tid": t.get("id"), "cloud": t.get("cloud"), "app": t.get("app"),
                "build": cur_build, "meta": t.get("meta"), "java": t.get("java", True)}
        msg = t.get("msg") or ""
    _STORE_DIRTY.set()
    # 只记状态变化/出构建号/失败, 避免每个进度百分比都写一条
    if old_state != cur_state:
        jlog("build", f"状态 {old_state} → {cur_state}: {msg}", **info)
    elif cur_build and cur_build != old_build:
        jlog("build", f"构建号 #{cur_build}: {msg}", **info)
    elif cur_state in ("failed", "error") and msg:
        jlog("build", f"({cur_state}) {msg}", **info)


def _mark_dirty():
    _STORE_DIRTY.set()


def save_tasks():
    """把任务列表写入本地存档(先写临时文件再改名, 避免写坏)。"""
    try:
        with TASK_LOCK:
            snap = [dict(t) for t in sorted(TASKS.values(), key=lambda x: x["seq"])]
        tmp = HIST_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False, indent=0)
        os.replace(tmp, HIST_FILE)
    except Exception:
        pass


def _store_loop():
    """有变更就落盘(攒 1 秒合并写入, 避免构建轮询时频繁写盘)。"""
    while True:
        _STORE_DIRTY.wait()
        time.sleep(1.0)
        _STORE_DIRTY.clear()
        save_tasks()


def load_tasks():
    """启动时载入历史任务, 恢复任务编号计数。返回载入的任务列表。"""
    try:
        with open(HIST_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []
    out = []
    if isinstance(data, list):
        for t in data:
            if isinstance(t, dict) and t.get("id") and t.get("seq"):
                TASKS[t["id"]] = t
                _TASK_SEQ[0] = max(_TASK_SEQ[0], int(t["seq"]))
                out.append(t)
    return out


def task_list():
    with TASK_LOCK:
        return [dict(t) for t in sorted(TASKS.values(), key=lambda x: x["seq"], reverse=True)]


# ================= MC 升级自动化(金蝶苍穹管理中心) =================
# 流程: 下载构建补丁 -> 驱动浏览器在 MC 上传补丁 -> 选中最新补丁 -> 配置升级选项 -> 确认并执行升级
MC_DIR = os.path.join(HERE, "mc")
MC_HIST = os.path.join(HERE, ".mc_history.json")
MC_PREFS = os.path.join(HERE, ".mc_prefs.json")      # 记住上次选择的 MC 环境/数据中心
MC_PWD_FILE = os.path.join(HERE, ".mc_pwd.json")     # MC 各环境密码维护(优先于内置默认)
MC_PWD_TRY = 3                                       # 登录失败后自动 +1/-1 方向各试的次数(不含原密码)
MC_DC_CACHE = os.path.join(HERE, ".mc_dc_cache.json")  # 数据中心列表缓存
# 升级选项默认模板(mc_defaults, 2026-11-16 二次调整): 「✎ 升级参数」按打包内容三档分别预选
# (code=仅代码 / meta=仅元数据 / full=全部), 保存后每次升级都跟随对应档位的模板;
# 弹窗/批量里临时改的选项仅本次有效, 不写入记忆; 未保存过的档位按内置默认推算
# (仅代码→应用仓库, 仅元数据→数据中心+元数据重建, 全部→三个都勾, 其余不勾)
PATCH_DIR = os.path.join(HERE, "patches")
MC_LOCK = threading.Lock()
MC_TASKS = {}            # id -> mc task dict
_MC_SEQ = [0]
_MC_DIRTY = threading.Event()
# MC 集群级互斥: 同一时间只能有一个升级在跑(MC 升级向导是独占的, 并发会互相顶掉),
# 后到的任务置 queued 排队, 前一个跑完(含被取消)后 notify 放行
MC_RUN_COND = threading.Condition()
MC_RUN_BUSY = False
MC_MODE_DEFAULT = os.environ.get("MC_MODE", "full")   # full=确认后自动执行升级; check=停在最终确认
BUILD_RETRY = 1   # 构建失败自动重试次数(总尝试 = 1+1 次); 仍失败跳过该项部署, 不卡整批(2026-12-21 用户要求由2改1)

# MC 环境列表(可按需增改; name 仅用于界面显示)
# 生产发布已恢复(2026-11-12); 生产服务重启于 2026-12-14 用户要求全放开(自动+手动, 与测试环境一致):
#   - 生产升级完按「MC升级完自动重启服务」开关自动/预约重启, 任务行也能点「立即/预约重启」;
#   - 容器平台「生产平台」恢复可用(区域 sg-prod, namespace sg8-prod)。
#   保留的红线(与重启无关, 别动): 生产升级的目标数据中心归属校验(dc_targets_check)、
#   含生产发布/重启必须前端二次确认。PROD_SVC_RESTART 可一键切回封堵(False)。
# 密码不随源码分发: 首次使用请在界面「🔑 MC 账号密码」维护(存本地 .mc_pwd.json), 或设环境变量 MC_ENVS_JSON
MC_ENVS = {
    "151": {"name": "测试环境 151", "url": "http://10.88.7.151:8090/mc", "user": "robot", "pwd": ""},
    "141": {"name": "测试环境 141", "url": "http://10.88.7.141:8090/mc", "user": "robot", "pwd": ""},
    "184": {"name": "测试环境 184", "url": "http://10.99.1.184:8090/mc", "user": "robot", "pwd": ""},
    "59": {"name": "测试环境 59", "url": "http://10.88.7.59:8090/mc", "user": "robot", "pwd": ""},
    "prod": {"name": "生产环境", "url": "http://10.88.20.12:8090/mc", "user": "robot", "pwd": "",
             "prod": True},
}
_jenv = os.environ.get("MC_ENVS_JSON")
if _jenv:
    try:
        MC_ENVS.update(json.loads(_jenv))
    except Exception:
        pass


# ---- 生产环境策略 ----
# 2026-12-14 用户拍板: 生产重启(自动+手动)全放开, 与测试环境完全一致。
# PROD_SVC_RESTART 是总开关: True=放开(当前); 改成 False 可一键回到"生产永不重启"的封堵状态。
# 注意 is_prod_env() 仍保留(用于数据中心校验/二次确认日志等), 不再用于禁止重启。
PROD_SVC_RESTART = True
PROD_BLOCK_MSG = "生产服务重启已被管理员关闭(PROD_SVC_RESTART=False), 请到服务平台人工重启"
PROD_CONFIRM_MSG = "包含生产环境, 需要确认后才能发起"
PROD_DC_CHECK_MSG = "生产升级的目标数据中心必须属于生产环境"


def is_prod_env(env_key):
    """是否生产环境: key=prod / 配置带 prod 标记 / 名称含「生产」"""
    cfg = MC_ENVS.get(env_key) or {}
    return (str(env_key) == "prod" or bool(cfg.get("prod"))
            or "生产" in str(cfg.get("name", "")))


def env_blocked(env_key):
    """历史兼容名: 语义 = 该环境是不是生产(只用于重启/容器平台/自动升级这些禁止场景)"""
    return is_prod_env(env_key)


# ---- 生产操作时段管控(2026-12-17 用户定稿) ----
# 生产环境的写操作(上传补丁/升级/重启/预约)只允许两个窗口:
#   中午 11:45-13:00, 晚上 21:00-22:00; 其余时间(凌晨/上午/下午/深夜)一律直接拒绝。
# 测试环境不受此限制。窗口为闭区间(含起止分钟)。
PROD_WRITE_WINDOWS = ((11, 45, 13, 0), (21, 0, 22, 0))
PROD_WINDOW_TEXT = "11:45-13:00、21:00-22:00"


def _in_prod_window(hm):
    """'HH:MM' 是否落在允许窗口(闭区间, 含起止分钟)。"""
    m = re.match(r"^(\d{1,2}):(\d{2})$", str(hm or ""))
    if not m:
        return False
    mins = int(m.group(1)) * 60 + int(m.group(2))
    for sh, sm, eh, em in PROD_WRITE_WINDOWS:
        if sh * 60 + sm <= mins <= eh * 60 + em:
            return True
    return False


def _hm2min(hm):
    """'HH:MM' -> 当天分钟数(用于比较两个时刻先后); 非法返回 None。"""
    m = re.match(r"^(\d{1,2}):(\d{2})$", str(hm or "").strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def next_prod_window_ts(now=None):
    """下一个生产允许窗口的开始时刻(时间戳): 今天 11:45 / 今天 21:00 / 明天 11:45 中最早且晚于 now+5s 的一个。
    用于「窗口外构建完成 → 自动把升级顺延到下一个窗口」(预约升级)。"""
    now = time.time() if now is None else float(now)
    lt = time.localtime(now)
    for day in (0, 1):
        base = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + day, 0, 0, 0, 0, 0, -1))
        for sh, sm, _eh, _em in sorted(PROD_WRITE_WINDOWS):
            ts = base + sh * 3600 + sm * 60
            if ts > now + 5:
                return int(ts)
    return int(now + 3600)   # 理论上到不了这里(明天 11:45 一定晚于 now)


def prod_write_allowed(envs, when_hm=None):
    """生产写操作时段校验。返回 (ok, 错误信息)。
    envs: 环境 key 或 key 列表; 全是测试环境则恒放行。
    when_hm: 要校验的目标时刻 'HH:MM'(预约目标/延迟生效时刻); 不传则校验当前时刻。
    传了 when_hm 但格式不对 → 直接拒绝(不再静默退回当前时刻, 防止校验错位)。"""
    keys = [envs] if isinstance(envs, str) else list(envs or [])
    if not any(is_prod_env(k) for k in keys):
        return True, ""
    if when_hm not in (None, ""):
        hm = str(when_hm).strip()
        if not re.match(r"^\d{1,2}:\d{2}$", hm):
            return False, f"生产操作需校验目标时刻, 但时间格式无效({when_hm!r}), 应为 HH:MM, 已拒绝"
        label = "目标时刻"
    else:
        hm = time.strftime("%H:%M")
        label = "当前时刻"
    if _in_prod_window(hm):
        return True, ""
    return False, (f"生产操作仅允许在 {PROD_WINDOW_TEXT} 两个时段进行，"
                   f"{label} {hm} 不在允许窗口内，已拒绝")


# ---- 数据中心安全校验: 防止其它环境的数据中心被误打到当前环境(尤其是生产) ----
# 2026-12-22: 特定应用(安阳/东特二开)用了本部专属数据, 发到别的数据中心会串数据 —— 只能发本部数据中心。
# 本部判定(按该环境的数据中心列表): 优先取名字含 "本部数据中心" 的项(151/141=本部数据中心, prod=沙钢集团本部数据中心);
# 若该环境完全没有这类项(如 184 只有「本部、物流」), 则精确的「本部」即视为本部数据中心。"本部成本还原"始终不算。
HQ_ONLY_APPS = {"sggk_ay_ext", "sggk_dttg_ext", "sggk_im_ay_ext"}
HQ_DC_KEYWORD = "本部数据中心"

# 2026-12-22: 抚顺的云(抚顺钢铁云/抚顺供应链云)用了抚顺专属数据, 只能发抚顺数据中心。
# 按「云」判定而非应用名 —— 抚顺供应链云的应用(sggk_conm_ext/sggk_im_ext...)跟本部完全同名,
# 且抚顺钢铁云未来可能加新应用; 用 job/cloud 里的云名判断才能精准覆盖, 不误伤本部同名应用。
FS_ONLY_CLOUDS = ("抚顺钢铁云", "抚顺供应链云")
FS_DC_KEYWORD = "抚顺数据中心"

# 2026-12-22: 物流/道通专属应用 —— 只能发各自对应的数据中心。
# sggk_sgwl_ext(物流云) 只能发物流数据中心; sggk_dtqh_ext(道通应用) 只能发道通的数据中心
#   (道通期货数据中心 + 道通资本数据中心, 2026-12-22 用户确认这两个都是道通的, 都要能选)。
# 此外, 其它应用打这两个数据中心时只有「仅代码」补丁才允许(本部应用下建了物流文件夹, 代码可共用;
# 但元数据打过去会串数据) —— 含元数据的其它应用禁止打物流/道通数据中心。
# 判定按数据中心名关键词(各环境叫法: 物流=物流数据中心/物流, 道通=道通期货数据中心/道通资本数据中心)。
# 匹配用短词(能同时覆盖「道通期货」「道通资本」两种叫法), 展示用全称。
SPECIAL_DC_APPS = {
    "sggk_sgwl_ext": "物流",
    "sggk_dtqh_ext": "道通",
}
SPECIAL_DC_LABEL = {"物流": "物流数据中心", "道通": "道通数据中心(期货/资本)"}
SPECIAL_DC_KEYWORDS = ("物流", "道通")


def _tj_apps(t):
    """从任务对象取应用名列表(兼容 apps 列表与单个 app 字段)"""
    return [str(a).strip() for a in (list((t or {}).get("apps") or [])
                                     or ([(t or {}).get("app")] if (t or {}).get("app") else [])) if str(a).strip()]


def _is_fs_cloud(cloud=None, job=None):
    """按云名 / job 名判断本次升级是否属于抚顺的云(抚顺钢铁云/抚顺供应链云)。
    用 job 名前缀判断最可靠: 批量校验里的 cloud 可能是 cnname_raw(抚顺供应链云→"供应链云", 与本部同名),
    而 job 名(如 抚顺钢铁云_流水线_8.0_8.0_upgrade_dev)一定带完整云名。"""
    c = str(cloud or "").strip()
    j = str(job or "").strip()
    for fs in FS_ONLY_CLOUDS:
        if c == fs or j == fs or j.startswith(fs + "_流水线") or j.startswith(fs + "_"):
            return True
    return False


def _hq_dc_names_from(all_dcs):
    """从某环境全部数据中心名里挑出算作"本部"的:
    优先含「本部数据中心」; 一个都没有时退回精确的「本部」。"""
    names = [str(x) for x in (all_dcs or []) if str(x).strip()]
    hit = [n for n in names if HQ_DC_KEYWORD in n]
    if hit:
        return hit
    return [n for n in names if str(n).strip() == "本部"]


def _cached_dc_names(env_key):
    """从 .mc_dc_cache.json 读某环境的数据中心名列表(只读缓存, 不触发线上查询)"""
    try:
        with open(os.path.join(HERE, ".mc_dc_cache.json"), encoding="utf-8") as f:
            d = json.load(f)
        e = d.get(env_key) or {}
        if e.get("ok") and e.get("dcs"):
            return [str(x.get("name")) for x in e["dcs"] if x.get("name")]
    except Exception:
        pass
    return []


def _hq_only_dc_check(targets, env_key=None):
    """三应用目标数据中心校验: 必须精确选中本部, 不能空(空=全部数据中心)。
    本部集合按该环境的数据中心列表判定(_hq_dc_names_from); 读不到缓存时按字面宽松判定(含本部数据中心/精确本部)。
    返回 (ok, 错误信息)。"""
    ts = [str(t).strip() for t in (targets or []) if str(t).strip()]
    if not ts:
        return False, "这三个应用只能发本部数据中心: 必须明确勾选本部数据中心(不选 = MC 默认升级全部数据中心, 不允许)"
    allow_dcs = _cached_dc_names(env_key) if env_key else []
    if allow_dcs:
        hq = _hq_dc_names_from(allow_dcs)
        bad = [t for t in ts if t not in hq]
    else:
        # 没读到缓存: 兜底按字面判定 —— 含「本部数据中心」或精确「本部」都算, 「本部成本还原」不算
        bad = [t for t in ts if HQ_DC_KEYWORD not in t and t != "本部"]
    if bad:
        return False, (f"这三个应用只能发本部数据中心, 但选了 {','.join(bad)} "
                       f"(请改选本部数据中心; 本环境本部可选: {'/'.join(hq) if allow_dcs else '含「本部数据中心」或「本部」'})")
    return True, ""


def _fs_dc_names_from(all_dcs):
    """从某环境全部数据中心名里挑出算作"抚顺"的: 名字含「抚顺数据中心」(141=抚顺数据中心, prod=沙钢集团抚顺数据中心)。"""
    names = [str(x) for x in (all_dcs or []) if str(x).strip()]
    return [n for n in names if FS_DC_KEYWORD in n]


def _fs_only_dc_check(targets, env_key=None):
    """抚顺云目标数据中心校验: 必须精确选中抚顺数据中心, 不能空(空=全部数据中心)。
    若该环境没有抚顺数据中心(如151/184/59) -> 直接拒绝(用户 2026-12-22 确认)。
    读不到缓存时按字面宽松判定(含「抚顺数据中心」)。返回 (ok, 错误信息)。"""
    ts = [str(t).strip() for t in (targets or []) if str(t).strip()]
    allow_dcs = _cached_dc_names(env_key) if env_key else []
    name = (MC_ENVS.get(env_key) or {}).get("name", env_key)
    if allow_dcs:
        fs = _fs_dc_names_from(allow_dcs)
        if not fs:
            return False, (f"抚顺的云只能发「{FS_DC_KEYWORD}」, 但「{name}」没有抚顺数据中心"
                           f"(可选: {'/'.join(allow_dcs)}), 已拒绝发起")
        if not ts:
            return False, (f"抚顺的云只能发「{FS_DC_KEYWORD}」: 必须明确勾选({'/'.join(fs)}), "
                           "不选 = MC 默认升级全部数据中心, 不允许")
        bad = [t for t in ts if t not in fs]
        if bad:
            return False, (f"抚顺的云只能发「{FS_DC_KEYWORD}」, 但选了 {','.join(bad)} "
                           f"(请改选: {'/'.join(fs)})")
    else:
        # 没读到缓存: 兜底按字面判定 —— 含「抚顺数据中心」才算, 空也拒
        if not ts:
            return False, f"抚顺的云只能发「{FS_DC_KEYWORD}」: 必须明确勾选, 不选 = 升级全部, 不允许"
        bad = [t for t in ts if FS_DC_KEYWORD not in t]
        if bad:
            return False, f"抚顺的云只能发「{FS_DC_KEYWORD}」, 但选了 {','.join(bad)}"
    return True, ""


def _special_dc_names_from(all_dcs, keyword):
    """从某环境全部数据中心名里挑出算作该专属数据中心的: 名字含短词 keyword
    (keyword=物流 → 匹配「物流」/「物流数据中心」; =道通 → 匹配「道通期货数据中心」/「道通资本数据中心」)。"""
    names = [str(x) for x in (all_dcs or []) if str(x).strip()]
    return [n for n in names if keyword in n]


def _special_app_dc_check(targets, env_key, app, keyword):
    """专属应用(物流/道通)目标数据中心校验: 必须精确选中各自对应的数据中心。
    keyword 为短词(物流/道通), 展示用全称。若该环境没有对应数据中心 -> 直接拒绝(用户确认)。"""
    ts = [str(t).strip() for t in (targets or []) if str(t).strip()]
    allow_dcs = _cached_dc_names(env_key) if env_key else []
    name = (MC_ENVS.get(env_key) or {}).get("name", env_key)
    label = SPECIAL_DC_LABEL.get(keyword, keyword)
    if allow_dcs:
        hit = _special_dc_names_from(allow_dcs, keyword)
        if not hit:
            return False, (f"{app} 只能发「{label}」, 但「{name}」没有对应数据中心"
                           f"(可选: {'/'.join(allow_dcs)}), 已拒绝发起")
        if not ts:
            return False, (f"{app} 只能发「{label}」: 必须明确勾选({'/'.join(hit)}), "
                           "不选 = MC 默认升级全部数据中心, 不允许")
        bad = [t for t in ts if t not in hit]
        if bad:
            return False, (f"{app} 只能发「{label}」, 但选了 {','.join(bad)} (请改选: {'/'.join(hit)})")
    else:
        if not ts:
            return False, f"{app} 只能发「{label}」: 必须明确勾选, 不选 = 升级全部, 不允许"
        bad = [t for t in ts if keyword not in t]
        if bad:
            return False, f"{app} 只能发「{label}」, 但选了 {','.join(bad)}"
    return True, ""


def _special_dc_meta_check(targets, meta):
    """其它应用打物流/道通数据中心: 仅「仅代码」(meta=False)放行, 含元数据(meta=True)拒绝。
    meta=None(未知)时不拦, 以免误伤拿不到打包信息的入口; 底层 mc_start 会拿真实 tj.meta 兜底。"""
    if meta is not True:
        return True, ""
    ts = [str(t).strip() for t in (targets or []) if str(t).strip()]
    bad = [t for t in ts if any(k in t for k in SPECIAL_DC_KEYWORDS)]
    if bad:
        return False, (f"含元数据的补丁不能发物流/道通数据中心(选了 {','.join(bad)}): "
                       "这些应用代码在本部应用下建了文件夹, 仅代码可以打, 但元数据打过去会串数据")
    return True, ""


def dc_targets_check(env_key, targets, apps=None, cloud=None, job=None, meta=None):
    """目标数据中心必须属于该环境。生产环境从严:
    - 没有缓存也拒绝(必须先重读数据中心);
    - targets 为空也拒绝(空=MC 默认全部数据中心, 生产不允许"隐式全量", 要升全部请在弹窗里显式全选)。
    apps: 本次升级涉及的应用名列表; 含三应用(安阳/东特二开)时目标只能本部数据中心。
    cloud/job: 本次升级的云名/job名; 抚顺的云(抚顺钢铁云/抚顺供应链云)目标只能抚顺数据中心。
    meta: 本次补丁是否含元数据(None=未知不校验); 含元数据时其它应用禁止打物流/道通数据中心。
    专属限制优先级最高(所有环境生效), 放在环境归属校验之前。
    返回 (ok, 错误信息)。"""
    ts = [str(t) for t in (targets or []) if str(t).strip()]
    # 2026-12-22: 专属应用(物流/道通)优先级最高 —— 只能发各自对应数据中心(与 meta 无关)
    # 但若专属应用与其它应用混在同一行且补丁含元数据: 其它应用的元数据会涌入专属DC -> 拒绝(仅代码才行)
    _hit = [a for a in SPECIAL_DC_APPS if a in (apps or [])]
    if _hit:
        _others = [a for a in (apps or []) if a not in SPECIAL_DC_APPS]
        if meta is True and _others:
            return False, (f"「{'/'.join(_hit)}」与「{'/'.join(_others)}」混在同一行且补丁含元数据: "
                           "其它应用的元数据会涌入物流/道通数据中心, 请拆成独立行或将打包内容改为「仅代码」")
        app = _hit[0]
        return _special_app_dc_check(targets, env_key, app, SPECIAL_DC_APPS[app])
    # 抚顺云 / 三应用本部 专属限制
    if _is_fs_cloud(cloud, job):
        return _fs_only_dc_check(targets, env_key)
    if any(a in HQ_ONLY_APPS for a in (apps or [])):
        return _hq_only_dc_check(targets, env_key)
    # 其它应用打物流/道通数据中心: 仅代码放行, 含元数据拒绝(meta=None 时不拦)
    _mok, _merr = _special_dc_meta_check(targets, meta)
    if not _mok:
        return _mok, _merr
    allow = _cached_dc_names(env_key)
    name = (MC_ENVS.get(env_key) or {}).get("name", env_key)
    if is_prod_env(env_key):
        if not ts:
            return False, (f"{name}升级必须明确选择数据中心(空 = MC 默认升级全部数据中心, "
                           "生产不允许隐式全量; 要升全部请在数据中心列表里显式全选)")
        if not allow:
            return False, (f"{PROD_DC_CHECK_MSG}: 没有读到「{name}」的数据中心清单缓存, "
                           "请先在该环境点「↻ 重读」读到数据中心后再发起")
        bad = [t for t in ts if t not in allow]
        if bad:
            return False, (f"目标数据中心 {','.join(bad)} 不属于「{name}」"
                           f"(疑似选错了环境或用了别环境的数据中心), 已拒绝发起")
        return True, ""
    if not ts:
        return True, ""   # 测试环境没选 = 交给 MC 默认(MC 侧仍会校验)
    bad = [t for t in ts if t not in allow] if allow else []
    if bad:
        return False, (f"目标数据中心 {','.join(bad)} 不属于「{name}」"
                       f"(疑似选错了环境或用了别环境的数据中心), 已拒绝发起")
    return True, ""


def _mc_load():
    try:
        with open(MC_HIST, encoding="utf-8") as f:
            data = json.load(f)
        for t in data:
            if isinstance(t, dict) and t.get("id"):
                t["proc"] = None
                if t.get("state") in ("preparing", "running"):
                    # 工具重启会杀掉自动化子进程, 中断的任务无法续跑 → 标记失败, 提示重跑
                    t["state"] = "error"
                    t["last_msg"] = "工具重启导致升级中断, 请点「↻ 重跑」重新发起"
                    logs = t.setdefault("logs", [])
                    logs.append(time.strftime("%H:%M:%S ") + t["last_msg"])
                    t["logs"] = logs[-50:]
                MC_TASKS[t["id"]] = t
                _MC_SEQ[0] = max(_MC_SEQ[0], int(t.get("seq", 0)))
    except Exception:
        pass


def _mc_save():
    try:
        with MC_LOCK:
            snap = [{k: v for k, v in t.items() if k != "proc"} for t in MC_TASKS.values()]
        tmp = MC_HIST + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False, indent=0)
        os.replace(tmp, MC_HIST)
    except Exception:
        pass


def _mc_loop():
    while True:
        _MC_DIRTY.wait()
        time.sleep(1.0)
        _MC_DIRTY.clear()
        _mc_save()


def _mc_upd(mt, **kw):
    msg = kw.pop("msg", None)
    with MC_LOCK:
        old_state = mt.get("state")
        mt.update(kw)
        if msg and msg != mt.get("last_msg"):
            mt["last_msg"] = msg
            logs = mt.setdefault("logs", [])
            # 不再按 300 字截断: 批量部署开始等长日志会断在句中(红框问题), 与磁盘 .log 保持完整一致
            logs.append(time.strftime("%H:%M:%S ") + msg[:4000])
            mt["logs"] = logs[-50:]
        cur_state = mt.get("state")
        info = {"mid": mt.get("id"), "cloud": mt.get("cloud"), "env": mt.get("env"),
                "targets": mt.get("targets") or [], "build": mt.get("build"),
                "master": mt.get("master")}
    _MC_DIRTY.set()
    if msg:
        jlog("mc", msg, state=cur_state, **info)
    elif old_state != cur_state:
        jlog("mc", f"状态 {old_state} → {cur_state}", state=cur_state, **info)


def mc_task_list():
    with MC_LOCK:
        items = [{k: v for k, v in t.items() if k != "proc"} for t in
                 sorted(MC_TASKS.values(), key=lambda x: x["seq"], reverse=True)]
    # 派生: 该记录能否手动重启服务(环境已接容器平台 + 已维护映射或开启全部 mservice 兜底)
    no_rule = not svc_rules()
    fb_on = svc_fallback_enabled()
    for t in items:
        env = t.get("env") or ""
        zone = SVC_ENV2ZONE.get(env)
        svcs = svc_for_cloud(t.get("cloud"), env) if zone else []
        fb = bool(fb_on and zone and not svcs)
        # 兜底服务名实际下发时才查容器平台, 轮询接口不查(避免 KCS 慢拖住页面)
        t["svcfallback"] = fb
        if fb:
            svcs = ["全部 mservice"]
        t["svcmap"] = bool(zone and svcs)
        t["svcname"] = "、".join(svcs)
        t["svczone"] = zone or ""
        t["svcnorule"] = no_rule   # 一条映射都没维护 → 前端提示"只能手动重启"
    return items


# ---- MC 选项记忆(上次选的环境/数据中心) ----
# 并发安全: 服务是多线程的(HTTP 线程 + 自动升级后台线程都会读写这个文件),
# 曾经的写法(读-改-写无锁 + 固定 .tmp 名)会把文件写坏 → 下次读到损坏 JSON 返回 {}
# → 再一保存就把 auto_mc/ui 等所有键抹掉(2026-10-19 #121 没自动升级MC就是这个原因)。
PREFS_LOCK = threading.Lock()


def _mc_prefs_read():
    """读文件(调用方需持锁)。损坏时把现场备份为 .corrupt 并返回 {}, 绝不静默覆盖"""
    try:
        with open(MC_PREFS, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception:
        try:
            os.replace(MC_PREFS, MC_PREFS + ".corrupt")
        except Exception:
            pass
        return {}


def _mc_prefs_write(prefs):
    """写文件(调用方需持锁)。tmp 名带线程 id, 避免两个写方互相截断同一个 tmp"""
    tmp = "%s.%d.tmp" % (MC_PREFS, threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(prefs, f, ensure_ascii=False)
    os.replace(tmp, MC_PREFS)


def mc_prefs():
    with PREFS_LOCK:
        return _mc_prefs_read()


def mc_prefs_save(prefs):
    with PREFS_LOCK:
        _mc_prefs_write(prefs)


def mc_prefs_update(fn):
    """原子读-改-写: fn(prefs) 原地修改, 全程持锁。所有要改偏好的地方都必须走这个,
    否则并发下会互相覆盖丢键"""
    with PREFS_LOCK:
        prefs = _mc_prefs_read()
        fn(prefs)
        _mc_prefs_write(prefs)
        return prefs


def mc_prefs_view():
    """给前端看的偏好: mc_defaults=按打包内容三档保存的升级选项默认模板(2026-11-16 二次调整);
    老版本残留的记忆键(mc_opts/opts_oneshot/opts)剔除, 不下发"""
    p = mc_prefs()
    stale = [k for k in ("opts", "opts_oneshot", "mc_opts") if k in p]
    if stale:
        p = dict(p)
        for k in stale:
            p.pop(k, None)
    return p


def mc_oneshot_take():
    """取出升级选项的一次性覆盖并清掉(用完即弃): 保证下次自动升级/重跑重新跟随默认"""
    out = {}

    def _mut(p):
        one = p.pop("opts_oneshot", None)
        if isinstance(one, dict):
            out.update(one)

    mc_prefs_update(_mut)
    return out


def mc_oneshot_drop():
    """丢掉待用的一次性覆盖(本次升级已经带了明确选项时调用)"""

    def _mut(p):
        p.pop("opts_oneshot", None)

    mc_prefs_update(_mut)


def mc_profile_key(java, meta):
    """打包内容三档: 仅代码=code / 仅元数据=meta / 全部=full"""
    if not java and meta:
        return "meta"
    return "full" if (java and meta) else "code"


def mc_default_opts(java, meta):
    """按打包内容档位取「✎ 升级参数」保存的默认选项模板(三档 code/meta/full)。
    该档没保存过返回 {} —— 缺失的选项由 agent 按内置默认推算(应用仓库跟随 java,
    数据中心升级/元数据重建跟随 meta, 其余不勾)。"""
    p = mc_prefs()
    d = p.get("mc_defaults")
    prof = d.get(mc_profile_key(java, meta)) if isinstance(d, dict) else None
    return {str(k): bool(v) for k, v in prof.items()} if isinstance(prof, dict) else {}


# ---- MC 数据中心列表查询(调 node --listdc, 带缓存) ----
# 数据中心列表很稳定, 读到一次就长期保留, 不再按时间过期;
# 需要更新时由界面上的「↻ 重读」带 refresh=1 强制重查。
_MC_DC_LOCK = threading.Lock()
_MC_DC_LOCKS = {}   # env -> Lock(同一环境并发请求只跑一次浏览器)


def _mc_dc_env_lock(env):
    with _MC_DC_LOCK:
        lk = _MC_DC_LOCKS.get(env)
        if lk is None:
            lk = threading.Lock()
            _MC_DC_LOCKS[env] = lk
        return lk


def mc_dc_cache_get(env):
    """取缓存(永久有效)。要强制重读请走 mc_datacenters_cached(..., refresh=True)"""
    try:
        with open(MC_DC_CACHE, encoding="utf-8") as f:
            c = json.load(f).get(env)
        if c and c.get("dcs"):   # 只有真正读到数据中心才算有效, 避免失败结果把缓存"锁死"
            return c
    except Exception:
        pass
    return None


def mc_dc_cache_put(env, data):
    try:
        cache = {}
        try:
            with open(MC_DC_CACHE, encoding="utf-8") as f:
                cache = json.load(f)
        except Exception:
            pass
        cache[env] = {"ts": time.time(), **data}
        tmp = MC_DC_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(tmp, MC_DC_CACHE)
    except Exception:
        pass


# ---- MC 密码维护(MC 会定期改密码, 同事习惯 ±1): 存 .mc_pwd.json, 优先于内置默认 ----
def mc_pwds():
    try:
        with open(MC_PWD_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def mc_pwds_save(d):
    tmp = MC_PWD_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, MC_PWD_FILE)


def _mc_cred(d, env_key):
    """取该环境已维护的凭证(兼容老格式: 值直接是密码字符串)"""
    v = d.get(env_key)
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v:
        return {"pwd": v}
    return {}


def mc_pwd_get(env_key):
    """取该环境当前密码: 优先用维护的密码, 没有则用内置默认"""
    p = _mc_cred(mc_pwds(), env_key).get("pwd")
    if p:
        return str(p)
    return (MC_ENVS.get(env_key) or {}).get("pwd", "")


def mc_user_get(env_key):
    """取该环境当前登录账号: 优先用维护的账号, 没有则用内置默认"""
    u = _mc_cred(mc_pwds(), env_key).get("user")
    if u:
        return str(u)
    return (MC_ENVS.get(env_key) or {}).get("user", "")


def mc_cred_set(env_key, user=None, pwd=None, auto=False):
    """保存账号/密码(只传其中一项时另一项保留); auto=True 表示由自动 ±1 探测得到的密码。
    两项都与内置默认一致时不落盘(保持文件干净)。"""
    if env_key not in MC_ENVS:
        return
    cfg = MC_ENVS[env_key]
    d = mc_pwds()
    c = dict(_mc_cred(d, env_key))
    if user is not None and str(user).strip():
        c["user"] = str(user).strip()
    if pwd is not None and str(pwd).strip():
        c["pwd"] = str(pwd).strip()
    if not c:
        return
    # 与默认完全一致 => 删掉自定义记录
    if c.get("user", cfg.get("user", "")) == cfg.get("user", "") and c.get("pwd", cfg.get("pwd", "")) == cfg.get("pwd", ""):
        if env_key in d:
            d.pop(env_key, None)
            mc_pwds_save(d)
        return
    if d.get(env_key) == c:
        return
    d[env_key] = c
    mc_pwds_save(d)


def mc_node_env(allow_prod=False):
    """给 MC 的 node 子进程准备环境: MC 全部是内网地址, 绝不能走系统/沙箱代理,
    否则 Chromium 会把内网请求丢给本地代理, 报 ERR_CONNECTION_RESET(与 Python 侧
    OPENER 显式用空 ProxyHandler 保持一致)。
    allow_prod=True 时放行生产 MC 地址(仅限用户明确发起的生产发布/只读查数据中心)。"""
    env = dict(os.environ)
    for k in [k for k in env if k.lower() in
              ("http_proxy", "https_proxy", "all_proxy", "ftp_proxy", "no_proxy")]:
        env.pop(k, None)
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"
    env["NODE_PATH"] = os.path.join(MC_DIR, "node_modules")
    if allow_prod:
        env["MC_ALLOW_PROD"] = "1"
    else:
        env.pop("MC_ALLOW_PROD", None)
    return env


def mc_deps_hint():
    """MC 自动化依赖检查: 缺 playwright-core 时返回可操作的中文提示,
    避免同事看到一整段 Node ERR_MODULE_NOT_FOUND 堆栈而不知所措 (2026-12-31)。"""
    if os.path.exists(os.path.join(MC_DIR, "node_modules", "playwright-core", "package.json")):
        return ""
    return ("MC 自动化依赖未安装(playwright-core)：请双击 mc/install-deps.bat(Windows) 或 "
            "mc/install-deps.command(macOS)，或在 mc 目录执行 npm install；"
            "无外网可让管理员发 node_modules 压缩包解压到 mc/node_modules/，装完点「↻ 重读」")


def mc_query_datacenters(env_key, cloud):
    """同步调 node mc-agent.mjs --listdc 查询该环境的数据中心列表(约30-60秒)。
    返回 dict: {multi, dcs:[{name,code}], selected:[...]}"""
    cfg = MC_ENVS.get(env_key)
    if not cfg:
        return {"ok": False, "error": f"未知 MC 环境: {env_key}"}
    node = shutil.which("node")
    agent = os.path.join(MC_DIR, "mc-agent.mjs")
    if not node or not os.path.exists(agent):
        return {"ok": False, "error": "缺少 Node.js 或 mc/mc-agent.mjs"}
    hint = mc_deps_hint()
    if hint:
        return {"ok": False, "error": hint}
    cmd = [node, agent, "--listdc", "--cloud", cloud or "钢铁云",
           "--url", cfg["url"], "--user", mc_user_get(env_key), "--pwd", mc_pwd_get(env_key),
           "--pwdmax", str(MC_PWD_TRY)]
    env = mc_node_env(is_prod_env(env_key))   # 生产只读查数据中心也要放行(白名单校验依赖这份清单)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=180, cwd=MC_DIR, env=env)
        # 先整体扫描: pwd 事件(含自动 +1 试出的密码)要回写维护表, 不能因提前 return 而漏掉
        dc_ev = err_ev = None
        for line in (p.stdout or "").strip().splitlines():
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("step") == "pwd" and ev.get("pwd"):
                mc_cred_set(env_key, pwd=ev["pwd"], auto=ev.get("auto", False))
            elif ev.get("step") == "dc" and dc_ev is None:
                dc_ev = ev
            elif ev.get("step") == "error" and err_ev is None:
                err_ev = ev
        if dc_ev:
            return {"ok": True, "multi": dc_ev.get("multi", False),
                    "dcs": dc_ev.get("dcs", []), "selected": dc_ev.get("selected", [])}
        if err_ev:
            return {"ok": False, "error": err_ev.get("msg", "查询失败")}
        return {"ok": False, "error": (p.stderr or "查询失败").strip()[:200]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "查询数据中心超时"}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


def mc_datacenters_cached(env_key, cloud, refresh=False):
    """数据中心列表统一入口: 默认命中永久缓存直接返回(秒回);
    refresh=True 强制重读(约30-60秒)。同一环境并发请求只跑一次浏览器。"""
    def _hit(c):
        return {"ok": True, "cached": True, "ts": c.get("ts"),
                **{k: c[k] for k in ("multi", "dcs", "selected") if k in c}}

    if not refresh:
        c = mc_dc_cache_get(env_key)
        if c:
            return _hit(c)
    with _mc_dc_env_lock(env_key):
        c = mc_dc_cache_get(env_key)
        # refresh 时: 若刚有别的请求读好了(15 秒内), 直接复用, 避免重复弹浏览器
        if c and (not refresh or time.time() - c.get("ts", 0) < 15):
            return _hit(c)
        data = mc_query_datacenters(env_key, cloud)
        if data.get("ok"):
            mc_dc_cache_put(env_key, data)
            data = {**data, "ts": time.time()}
        elif c:
            # 重读失败(如 MC 暂时访问不通): 退回上一次成功的列表, 不要把已经读到的丢掉
            data = {**_hit(c), "refresh_error": data.get("error")}
        return data


# ---- 数据中心后台查询: 长查询(约30-60秒, 生产更慢)不再挂在 HTTP 请求里同步等。
# 长连接极易被掐断(服务重启/睡眠唤醒/网络抖动), 浏览器端只会看到一个莫名其妙的
# "TypeError: Failed to fetch"; 改成「启动后台任务 + 前端 2 秒轮询」, 单次请求秒回,
# 轮询中途某次失败下一轮自动再试, 对连接抖动免疫。_MC_DC_JOBS 不落盘: 服务重启后
# 任务丢失, 前端轮询会收到"没有进行中的查询"并自动重新发起, 无需人工干预。
_MC_DC_JOBS = {}                    # env -> {"running", "started"|"finished", ...查询结果}
_MC_DC_JOB_LOCK = threading.Lock()
_MC_DC_JOB_MAX = 240                # 后台查询超过这个秒数视为卡死, 允许重新发起


def mc_dc_job_state(env_key):
    with _MC_DC_JOB_LOCK:
        return dict(_MC_DC_JOBS.get(env_key) or {})


def mc_dc_start(env_key, cloud, refresh=False):
    """启动(或复用正在跑的)后台数据中心查询, 立即返回。
    返回 {ok, done:True, ...缓存结果} 或 {ok, done:False, started}"""
    if not refresh:
        c = mc_dc_cache_get(env_key)
        if c:
            return {"ok": True, "done": True, "cached": True, "ts": c.get("ts"),
                    **{k: c[k] for k in ("multi", "dcs", "selected") if k in c}}
    with _MC_DC_JOB_LOCK:
        job = _MC_DC_JOBS.get(env_key)
        if job and job.get("running") and time.time() - job.get("started", 0) <= _MC_DC_JOB_MAX:
            return {"ok": True, "done": False, "started": job.get("started")}
        _MC_DC_JOBS[env_key] = {"running": True, "started": time.time()}

    def _run():
        try:
            data = mc_datacenters_cached(env_key, cloud, refresh=True)
        except Exception as e:
            data = {"ok": False, "error": str(e)[:200]}
        with _MC_DC_JOB_LOCK:
            old = _MC_DC_JOBS.get(env_key) or {}
            _MC_DC_JOBS[env_key] = {**data, "running": False,
                                    "started": old.get("started"), "finished": time.time()}
        print(f"[{time.strftime('%m-%d %H:%M:%S')}] [DC查询] {env_key} 完成: "
              f"{'ok ' + str(len(data.get('dcs', []))) + ' 个数据中心' if data.get('ok') else '失败: ' + str(data.get('error'))[:120]}"
              f"({'缓存' if data.get('cached') else '实查'}, 耗时 {time.time() - (old.get('started') or time.time()):.0f}s)")

    threading.Thread(target=_run, daemon=True, name=f"mcdc-{env_key}").start()
    return {"ok": True, "done": False, "started": _MC_DC_JOBS[env_key]["started"]}


# ===================== 容器平台(10.99.1.187 金蝶云原生平台)服务重启 =====================
# 登录链路: /console/private/login(密码sha256) -> /console/developers 页面取 AJAX_TOKEN
#          -> /console/ajax/srv/get_srv_info?sn=kcs 取一次性 ticket -> 访问 ticket 得 kcsid/kcssd 会话
#          -> /kcs/web/ 页面取 _xsrf; 之后调 /kcs/ajax/* 须带 X-Xsrftoken 头
KCS_CONFIG_FILE = os.path.join(HERE, ".kcs_config.json")
KCS_DEFAULT_PID = "test"   # 自动重启等后台任务固定走测试平台
_KCS_LOCK = threading.RLock()          # 可重入: 401 重试时递归调用 _kcs_call
_KCS_SESS = {}   # pid -> {"cj","op","xsrf"} 每个平台独立会话, 进程内复用

# 2026-12-14 生产平台恢复: 生产重启全放开后, 生产平台重新内置可用。
# 是否屏蔽由总开关 PROD_SVC_RESTART 统一控制(放 False 即恢复"工具不碰生产容器")。
# 密码不随源码分发: 首次使用请在界面「🔑 平台密码」维护(存本地 .kcs_config.json)
KCS_DEF_PLATFORMS = [
    {"id": "test", "name": "测试平台", "base": "http://10.99.1.187", "user": "", "password": ""},
    {"id": "prod", "name": "生产平台(谨慎操作)", "base": "http://10.88.20.63", "user": "", "password": ""},
]

KCS_BLOCK_MSG = "容器平台「生产平台」操作已被管理员关闭(PROD_SVC_RESTART=False)"


def kcs_pid_blocked(pid):
    """是否屏蔽该容器平台: 仅当生产重启总开关关闭时屏蔽生产平台; 放开后一律不屏蔽。"""
    return (not PROD_SVC_RESTART) and str(pid or "").strip().lower() == "prod"


def _kcs_sanitize_platforms(plats):
    """生产重启放开后不再剔除生产平台; 仅当总开关关闭时才过滤。"""
    if PROD_SVC_RESTART:
        return [dict(p) for p in (plats or [])]
    out = []
    for p in plats or []:
        q = dict(p)
        pid = str(q.get("id") or "").strip().lower()
        name = str(q.get("name") or "")
        base = str(q.get("base") or "")
        if pid == "prod" or "生产" in name or "10.88.20.63" in base:
            print(f"[安全屏蔽] 已从容器平台列表剔除生产平台: {q.get('id')} {name} {base}")
            continue
        out.append(q)
    return out


def kcs_platforms():
    """平台列表(归一化); 兼容老的单平台配置格式。生产平台一律过滤。"""
    try:
        with open(KCS_CONFIG_FILE, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        d = {}
    if isinstance(d.get("platforms"), list) and d["platforms"]:
        out = []
        for p in d["platforms"]:
            q = dict(p)
            q.setdefault("id", "test")
            q.setdefault("name", q.get("base") or "平台")
            out.append(q)
        return _kcs_sanitize_platforms(out)
    if d.get("base"):   # 老格式: 单平台 -> 只有一个测试平台
        return _kcs_sanitize_platforms([{"id": "test", "name": "测试平台", "base": d["base"], "user": d.get("user", ""), "password": d.get("password", "")}])
    return _kcs_sanitize_platforms([dict(p) for p in KCS_DEF_PLATFORMS])


def kcs_conf(pid=None):
    """取某个平台的配置; pid 不匹配时回落到第一个平台。"""
    plats = kcs_platforms()
    for p in plats:
        if p.get("id") == (pid or KCS_DEFAULT_PID):
            return p
    return plats[0]


def kcs_conf_save(pid=None, base=None, user=None, password=None):
    """保存某个平台的登录信息(原子写), 并丢弃该平台会话(下次调用按新密码重登)。"""
    plats = kcs_platforms()
    pid = pid or (plats[0].get("id") if plats else KCS_DEFAULT_PID)
    hit = next((p for p in plats if p.get("id") == pid), None)
    if hit is None:
        hit = dict(KCS_DEF_PLATFORMS[0], id=pid)
        plats.append(hit)
    if base:
        hit["base"] = str(base).strip().rstrip("/")
    if user:
        hit["user"] = str(user).strip()
    if password:
        hit["password"] = str(password)
    tmp = KCS_CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"platforms": plats}, f, ensure_ascii=False, indent=1)
    os.replace(tmp, KCS_CONFIG_FILE)
    with _KCS_LOCK:
        _KCS_SESS.pop(pid, None)
        for k in [k for k in _KCS_NS if k[0] == pid]:
            _KCS_NS.pop(k, None)
        _KCS_ZONE_CACHE.pop(pid, None)
    return hit


def _kcs_open(op, req, timeout=20, retries=2, backoff=2):
    """带瞬时抖动重试的 open: 连接被重置/超时等网络类错误重试, HTTP 4xx/5xx 不重试。"""
    last = None
    for attempt in range(retries + 1):
        try:
            with op.open(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            if isinstance(e, urllib.error.HTTPError):
                raise
            last = e
            wake_tunnel(reason="容器平台请求失败: " + type(e).__name__)
            if attempt < retries:
                time.sleep(backoff)
    raise last


def _kcs_req(url, data=None, headers=None, timeout=20, op=None):
    """用指定 KCS 会话 opener(带 cookie)发请求。返回 (status, body_text)。
    HTTPError(401/403等)不抛异常, 由调用方决定是否重新登录重试。"""
    h = {"User-Agent": "Mozilla/5.0 (jenkins-tool)", "Referer": url.split("/kcs/")[0] + "/kcs/web/"}
    if data is not None:
        h["Content-Type"] = "application/x-www-form-urlencoded"
    if headers:
        h.update(headers)
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=h)
    op = op or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        return 200, _kcs_open(op, req, timeout=timeout)
    except urllib.error.HTTPError as e:
        try:
            txt = e.read().decode("utf-8", "replace")
        except Exception:
            txt = ""
        return e.code, txt


def _kcs_sess(pid):
    s = _KCS_SESS.get(pid)
    if s is None:
        s = {"cj": None, "op": None, "xsrf": None}
        _KCS_SESS[pid] = s
    return s


def _kcs_login(pid):
    """完整登录链路, 成功后该平台的会话可用。抛异常表示登录失败。"""
    cf = kcs_conf(pid)
    base = cf["base"].rstrip("/")
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj), urllib.request.ProxyHandler({}))
    s = _kcs_sess(pid)
    s.clear()
    s.update({"cj": cj, "op": op, "xsrf": None})

    def _op(url, data=None, headers=None):
        h = {"User-Agent": "Mozilla/5.0 (jenkins-tool)"}
        if data is not None:
            h["Content-Type"] = "application/x-www-form-urlencoded"
        if headers:
            h.update(headers)
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, headers=h)
        try:
            return _kcs_open(op, req, timeout=20)
        except Exception as e:
            # 2026-12-21 诊断: 登录链路网络异常(连接被 reset/超时)记下具体哪一步 URL 断了。
            jlog("error", "KCS 登录请求异常(网络/超时)", pid=pid,
                 step=url.replace(base, "")[:120], err=type(e).__name__ + ": " + str(e)[:200])
            raise

    # 2026-12-21 诊断: 登录每步记进度, 失败时能看出卡在哪一环(不记密码, user 可留)。
    jlog("http", "KCS 登录开始", pid=pid, base=base, user=cf["user"])
    _op(base + "/console/login")   # 拿 csid
    pw = hashlib.sha256(cf["password"].encode()).hexdigest()
    r = json.loads(_op(base + "/console/private/login", {"loginname": cf["user"], "password": pw}))
    if r.get("errcode") != 0:
        jlog("error", "KCS 登录失败(密码校验)", pid=pid, errcode=r.get("errcode"),
             desc=str(r.get("description_cn") or r.get("description") or "")[:200])
        raise RuntimeError("容器平台登录失败: " + (r.get("description_cn") or r.get("description") or ""))
    home = _op(base + "/console/developers")
    m = re.search(r"AJAX_TOKEN:\s*'([^']+)'", home)
    if not m:
        jlog("error", "KCS 登录失败(取 AJAX_TOKEN)", pid=pid, home_len=len(home))
        raise RuntimeError("容器平台页面取 AJAX_TOKEN 失败")
    info = _op(base + "/console/ajax/srv/get_srv_info?sn=kcs",
               headers={"Atk": m.group(1), "X-Requested-With": "XMLHttpRequest", "Referer": base + "/console/"})
    d = json.loads(info)
    if d.get("errcode") != 0 or not (d.get("data") or {}).get("url"):
        jlog("error", "KCS 登录失败(取 kcs ticket)", pid=pid, errcode=d.get("errcode"),
             desc=str(d.get("description_cn") or d.get("description") or "")[:200])
        raise RuntimeError("容器平台取 kcs ticket 失败: " + (d.get("description_cn") or ""))
    _op(d["data"]["url"])   # ticket 换 kcsid/kcssd
    web = _op(base + "/kcs/web/")
    m = re.search(r"_xsrf:\s*'([^']+)'", web)
    # 旧版 KCS 把 _xsrf 内嵌在页面里(测试 10.99.1.187); 新版不再内嵌, AJAX 不带此头也能调通(生产 10.88.20.63 实测)
    s["xsrf"] = m.group(1) if m else ""
    jlog("http", "KCS 登录成功", pid=pid, xsrf=bool(s["xsrf"]), cookie_count=len(cj))


def _kcs_call(pid, method, path, params=None, form=None, _retried=False):
    """调 /kcs/ajax/* 接口; 会话失效时自动重新登录一次再试。"""
    if kcs_pid_blocked(pid):
        raise RuntimeError(KCS_BLOCK_MSG)
    with _KCS_LOCK:
        s = _kcs_sess(pid)
        if s.get("cj") is None or s.get("xsrf") is None:
            _kcs_login(pid)
        base = kcs_conf(pid)["base"].rstrip("/")
        url = f"{base}/kcs/ajax/{path}"
        if method == "GET" and params:
            url += "?" + urllib.parse.urlencode(params)
        hdr = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}
        if s.get("xsrf"):
            hdr["X-Xsrftoken"] = s["xsrf"]
        code, txt = _kcs_req(url, data=form if method == "POST" else None, headers=hdr, op=s.get("op"))
        try:
            d = json.loads(txt)
        except Exception:
            d = {"errcode": -1, "description_cn": f"响应不是JSON(HTTP {code}): {txt[:120]}"}
        # 2026-12-21 诊断: 每次 KCS 接口调用记 HTTP 状态/errcode/描述(密码字段 jlog 自动打码)。
        # 只记异常(code!=200 或 errcode 非0)避免正常轮询刷屏; zone/list 的详情由 kcs_zone_id_by_name 单独记。
        _ec = d.get("errcode")
        if code != 200 or _ec not in (0, None):
            jlog("error", f"KCS接口异常 {method} {path}", pid=pid, http=code, errcode=_ec,
                 desc=str(d.get("description_cn") or d.get("description") or "")[:200], raw=txt[:300])
        if code in (401, 403) or d.get("errcode") in (401, 403):
            if _retried:
                raise RuntimeError("容器平台会话失效且重登后仍失败: " + str(d.get("description_cn") or d.get("description") or txt[:120]))
            s.clear()
            s.update({"cj": None, "op": None, "xsrf": None})   # 强制下轮重登
            return _kcs_call(pid, method, path, params, form, _retried=True)
        return d


def kcs_switch_zone(pid, zid):
    """把 KCS 会话切到指定区域(环境)。
    会话在创建时绑定了用户"当前区域"(kcssd 里的 zid), cluster/list、service/list 只对
    会话所在区域生效 —— 查询别的环境前必须先 namespace/switch。"""
    zid = int(zid)
    ns = _KCS_NS.get((pid, zid))
    if ns is None:
        ov = KCS_NS_OVERRIDE.get((pid, kcs_zone_name_by_id(pid, zid)))
        if ov:
            ns = ov   # 显式指定: 不跟随会话的"上次停留命名空间", 避免跟错
        else:
            d = _kcs_call(pid, "GET", "namespace/list", {"zid": zid})
            lst = (d.get("data") or []) if d.get("errcode") == 0 else []
            sel = [x for x in lst if x.get("selected")] or lst
            ns = (sel[0] or {}).get("namespace") if sel else ""
        _KCS_NS[(pid, zid)] = ns
    if ns:
        _kcs_call(pid, "POST", "namespace/switch", form={"zid": zid, "namespace": ns})


_KCS_NS = {}   # (pid, zid) -> namespace 切换缓存


def kcs_zone_clusters(pid):
    """所有 zone + 其下集群: [{zid,name,clusters:[{id,name}]}]; 只列有集群的。
    manager 是平台管理分区(非业务环境), 测试/生产的下拉里都不展示。"""
    with _KCS_LOCK:   # 遍历各区域要反复 switch, 整段串行化避免与并发查询互相切乱会话
        zs = _kcs_call(pid, "GET", "zone/list").get("data") or []
        out = []
        for z in zs:
            if str(z.get("name") or "").strip().lower() == "manager":
                continue
            zid = z.get("id")
            try:
                kcs_switch_zone(pid, zid)
            except Exception:
                pass
            cl = (_kcs_call(pid, "GET", "cluster/list", {"zid": zid}).get("data") or {}).get("cluster") or []
            if cl:
                out.append({"zid": zid, "name": z.get("name"), "region": z.get("region"),
                            "clusters": [{"id": c.get("id"), "name": c.get("name")} for c in cl]})
        return out


def kcs_services(pid, zid):
    """某 zone 的全部服务(接口单页上限10条, 自动翻页), 附带运行状态。
    先把会话切到该区域, 否则接口返回空列表。
    2026-12-28: 整个「切区域 + 分页查询」用 _KCS_LOCK 串行化 —— KCS 会话同一时刻只能绑定
    一个区域, 自动重启的等待线程与页面手动查询并发时, 另一个请求的 namespace/switch
    会插进来, 导致列表查回别的区域(如选着 sg-uat-two 却显示 shagang-uat-80 的服务)。"""
    with _KCS_LOCK:
        kcs_switch_zone(pid, zid)
        out, page = [], 1
        while True:
            d = _kcs_call(pid, "GET", "service/list", {"zid": zid, "page": page, "pagesize": 10})
            if d.get("errcode") != 0:
                raise RuntimeError(d.get("description_cn") or d.get("description") or "查询服务列表失败")
            data = d.get("data") or {}
            lst = data.get("service") or []
            out.extend(lst)
            if not lst or len(out) >= (data.get("total") or 0):
                break
            page += 1
            if page > 30:
                break
        r = []
        for s in out:
            try:
                imgs = json.loads(s.get("image_url") or "[]")
            except Exception:
                imgs = []
            r.append({
                "id": s.get("id"), "name": s.get("name"), "dname": s.get("dname"),
                "cid": s.get("cid"), "cname": s.get("cname"),
                "status": s.get("status"), "run": s.get("run_count"),
                "desired": s.get("desired_count"), "reason": (s.get("reason") or "")[:120],
                "image": "、".join(str(x) for x in imgs),
                "lstime": s.get("lstime"), "ctime": s.get("ctime"),
            })
        return r


def kcs_restart(pid, zid, sid, strategy=1):
    """strategy: 1=滚动重启(新实例就绪再停旧实例, 默认) 2=快速重启(先停全部再启动, 服务暂不可用)
    2026-12-14 生产重启放开: pid/区域不再硬拦截, 仅当总开关 PROD_SVC_RESTART 关闭时才挡生产。"""
    if kcs_pid_blocked(pid):
        jlog("error", f"⛔ 已拒绝重启: 平台 {pid} 命中生产屏蔽(总开关已关闭)", zid=zid, sid=sid)
        raise RuntimeError(KCS_BLOCK_MSG)
    # 仅当总开关关闭时, 按 zid 反查区域名兜底拒绝生产(放开后 sg-prod 正常放行)
    if not PROD_SVC_RESTART:
        zname = kcs_zone_name_by_id(pid, zid) or ""
        if "prod" in zname.lower() or "生产" in zname:
            jlog("error", f"⛔ 已拒绝重启: 区域 {zname} 疑似生产环境(总开关已关闭)", zid=zid, sid=sid, zone=zname)
            raise RuntimeError(f"区域「{zname}」疑似生产环境, 已拒绝重启")
    # 生产时段管控(2026-12-17): 生产平台/生产区域的下发时刻必须在允许窗口内, 否则拒绝。
    # 放在最底层统一兜底: 手动/自动/预约/容器平台面板 所有重启都经过这里, 不会漏。
    # 反查区域名可能触发 zone/list 查询: 失败不能连累重启(测试平台仍放行, 生产靠 pid=prod 兜底判断)
    try:
        _zname = kcs_zone_name_by_id(pid, zid) or ""
    except Exception:
        _zname = ""
    _is_prod_target = (str(pid).strip().lower() == "prod" or "prod" in _zname.lower() or "生产" in _zname)
    if _is_prod_target:
        _wok, _werr = prod_write_allowed(["prod"])
        if not _wok:
            jlog("error", "⛔ 已拒绝重启: 生产操作时段外", pid=pid, zid=zid, sid=sid, zone=_zname, reason=_werr)
            raise RuntimeError(_werr + f"（生产重启仅允许在 {PROD_WINDOW_TEXT} 两个时段；可在「容器平台服务」面板用「⏰ 预约重启」选窗口内时间）")
    if strategy not in (1, 2):
        strategy = 1
    jlog("svc", f"下发重启: 服务 {sid}（zid={zid}, {'滚动' if strategy == 1 else '快速'}重启）",
         zid=zid, sid=sid, strategy=strategy)
    d = _kcs_call(pid, "POST", "service/restart", form={"zid": zid, "id": sid, "strategy": strategy})
    if d.get("errcode") != 0:
        msg = d.get("description_cn") or d.get("description") or "重启指令失败"
        jlog("error", f"重启失败: 服务 {sid} → {msg}", zid=zid, sid=sid)
        raise RuntimeError(msg)
    jlog("svc", f"重启指令已接受: 服务 {sid}", zid=zid, sid=sid)
    return True


KCS_ST = {2: ["运行中", "ok"], 3: ["更新中", "wait"], 1: ["启动中", "wait"],
          0: ["未运行", "err"], 4: ["异常", "err"], 5: ["已暂停", "wait"], 6: ["停止", "err"]}

# ---- 预约重启(生产/测试都不方便立即重启时, 预约到指定时间自动下发) ----
KCS_SCHED_FILE = os.path.join(HERE, ".kcs_schedule.json")
KCS_SCHED_LOCK = threading.RLock()
_KCS_SCHED = []          # 预约列表, 持久化到 .kcs_schedule.json(工具重启不丢)
KCS_SCHED_GRACE = 600    # 工具恰好重启错过到点的预约, 10 分钟内仍补执行, 超过则跳过


def _kcs_sched_load():
    global _KCS_SCHED
    try:
        with open(KCS_SCHED_FILE, encoding="utf-8") as f:
            d = json.load(f)
        _KCS_SCHED = d if isinstance(d, list) else []
    except Exception:
        _KCS_SCHED = []


def _kcs_sched_save():
    tmp = KCS_SCHED_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_KCS_SCHED, f, ensure_ascii=False, indent=1)
    os.replace(tmp, KCS_SCHED_FILE)


def kcs_sched_add(pid, zid, sid, name, zone, strategy, run_at):
    item = {"id": int(time.time() * 1000), "pid": pid, "zid": int(zid), "sid": int(sid),
            "name": name, "zone": zone, "strategy": 2 if strategy == 2 else 1,
            "run_at": int(run_at), "state": "pending", "created": int(time.time()),
            "fired": 0, "result": ""}
    with KCS_SCHED_LOCK:
        _KCS_SCHED.append(item)
        _kcs_sched_save()
    return item


def kcs_sched_cancel(sched_id):
    with KCS_SCHED_LOCK:
        for s in _KCS_SCHED:
            if s["id"] == sched_id and s["state"] == "pending":
                s["state"], s["result"] = "canceled", "手动取消"
                _kcs_sched_save()
                return True
    return False


def _kcs_sched_exec(s):
    """真正下发一次预约重启并记录结果(由 worker 持锁调用)。"""
    sname = "快速重启" if s["strategy"] == 2 else "滚动重启"
    try:
        kcs_restart(s["pid"], s["zid"], s["sid"], s["strategy"])
        s["state"], s["fired"] = "done", int(time.time())
        s["result"] = f"{sname}指令已下发"
        print(f"[预约重启] {s['name']}({s['zone']}) {sname} 已下发")
    except Exception as e:
        s["state"], s["fired"] = "failed", int(time.time())
        s["result"] = str(e)[:160]
        print(f"[预约重启] {s['name']}({s['zone']}) 失败: {e}")


def _kcs_sched_worker():
    # 启动时处理错过的预约: 10 分钟内补执行, 太久就跳过(不搞突然袭击)
    now = time.time()
    missed = [s for s in _KCS_SCHED if s.get("state") == "pending" and s.get("run_at", 0) <= now]
    for s in missed:
        if now - s["run_at"] <= KCS_SCHED_GRACE:
            with KCS_SCHED_LOCK:
                if s["state"] == "pending":
                    _kcs_sched_exec(s)
        else:
            s["state"], s["fired"], s["result"] = "failed", int(time.time()), "到点时工具未在运行, 已跳过"
            print(f"[预约重启] 跳过过期预约: {s['name']} (run_at={s['run_at']})")
    if missed:
        _kcs_sched_save()
    while True:
        time.sleep(20)
        now = time.time()
        with KCS_SCHED_LOCK:
            due = [x for x in _KCS_SCHED if x.get("state") == "pending" and x.get("run_at", 0) <= now]
            for s in due:
                _kcs_sched_exec(s)   # 持锁内执行, 不会与取消竞态
            if due:
                _kcs_sched_save()

# ---- MC 升级完成后自动重启对应环境的服务(容器平台) ----
# 不再内置任何「云→服务」默认: 要重启哪些服务全看「服务映射」里维护的规则(.svc_map.json),
# 一条都没有 = 不自动重启; 某朵云没维护 = 该云不重启, 只能手动。
# MC 环境 -> 容器平台区域; 2026-12-14 生产重启放开: 生产升级完按开关自动/手动重启 sg-prod
SVC_ENV2ZONE = {"151": "shagang-uat-80", "141": "shagang-sit-80", "184": "sg-sit", "59": "sg-uat-two",
                "prod": "sg-prod"}
# MC 环境 -> 容器平台(pid); 生产走生产平台, 其余用测试平台
SVC_ENV_PID = {"prod": "prod"}
_KCS_ZONE_CACHE = {}   # pid -> {"ts": float, "map": {区域名: zid}}


def _kcs_zone_map(pid):
    """zone/list 全量映射 {区域名: zid}，缓存 10 分钟；过期/空时刷新。"""
    c = _KCS_ZONE_CACHE.setdefault(pid, {"ts": 0.0, "map": {}})
    if time.time() - c["ts"] > 600 or not c["map"]:
        d = _kcs_call(pid, "GET", "zone/list")
        zs = d.get("data") or []
        c["map"] = {str(z.get("name")): z.get("id") for z in zs if z.get("name")}
        c["ts"] = time.time()
        # 2026-12-21 诊断: zone/list 原始返回落日志, 定位"未找到区域"根因。
        # 旧代码 .get("data") or [] 会把 errcode!=0(会话失效/权限/网络)吞成空 map 且缓存 10 分钟,
        # 期间查任何区域都失败, 重启清缓存后才恢复 —— 必须记下 errcode/desc/区域名。
        jlog("http", "KCS zone/list 刷新", pid=pid, errcode=d.get("errcode"),
             desc=str(d.get("description_cn") or d.get("description") or "")[:200],
             zonecount=len(zs), zones=[str(z.get("name")) for z in zs][:30])
        if not zs:
            jlog("error", "KCS zone/list 返回空区域列表(查区域必然失败)", pid=pid,
                 errcode=d.get("errcode"),
                 desc=str(d.get("description_cn") or d.get("description") or "")[:200],
                 raw=json.dumps(d, ensure_ascii=False)[:500])
    return c["map"]


def kcs_zone_id_by_name(pid, name):
    """按区域名取 zid(zone/list 一次拿全, 缓存 10 分钟)"""
    m = _kcs_zone_map(pid)
    hit = m.get(name)
    if not hit:
        c = _KCS_ZONE_CACHE.get(pid) or {}
        jlog("error", "KCS 未找到指定区域", pid=pid, want=name,
             cached_at=(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(c.get("ts") or 0)) if c.get("ts") else "never"),
             zones=list(m.keys())[:30])
    return hit


def kcs_zone_name_by_id(pid, zid):
    """按 zid 反查区域名(复用 _kcs_zone_map 缓存)。找不到返回空串。"""
    try:
        zid = int(zid)
    except (TypeError, ValueError):
        return ""
    for name, zid2 in _kcs_zone_map(pid).items():
        try:
            if int(zid2) == zid:
                return name
        except (TypeError, ValueError):
            continue
    return ""


# 个别 zone 下业务服务不在默认命名空间: {(pid, zone名): namespace}。
# 2026-12-14 生产平台恢复: sg-prod(zid=2) 的业务服务全在 sg8-prod, 必须显式指定,
# 不能跟随会话"上次停留"的选中态(2026-11-09 踩坑: 会切到 sg-prod 空命名空间看不到服务)。
KCS_NS_OVERRIDE = {("prod", "sg-prod"): "sg8-prod"}


# ---- 云 -> 服务 映射维护(界面可改, 存 .svc_map.json) ----
# 规则全部由用户维护, 没有内置默认; 优先级: 环境专属规则 > 全部环境规则(同级先命中先生效)
# 2026-12-24: 新增兜底开关 default_all_mservice(2026-12-25 起默认 True=开启);
# 开启后, 未配置映射的云默认重启该环境容器平台里所有 mservice 开头的服务; 可在界面关闭。
SVC_MAP_FILE = os.path.join(HERE, ".svc_map.json")
SVC_MAP_LOCK = threading.Lock()
_SVC_RULES_CACHE = {"mtime": None, "rules": [], "default_all_mservice": True}


def _svc_rules_read():
    """读文件(调用方持锁)。损坏时备份 .corrupt 并返回 ([], True)。
    svc 兼容两种写法: 旧的单个字符串 / 新的字符串数组(一朵云重启多个服务), 统一归一成列表。
    返回 (rules, default_all_mservice)。"""
    default_ms = True
    try:
        with open(SVC_MAP_FILE, encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return [], True
    except Exception:
        try:
            os.replace(SVC_MAP_FILE, SVC_MAP_FILE + ".corrupt")
        except Exception:
            pass
        return [], True
    if isinstance(d, dict):
        default_ms = bool(d.get("default_all_mservice", True))
        raw = d.get("rules")
    else:
        raw = d
    out = []
    for r in raw or []:
        if not isinstance(r, dict):
            continue
        cloud = str(r.get("cloud") or "").strip()
        svcs = r.get("svc")
        if isinstance(svcs, str):
            svcs = [s.strip() for s in svcs.split(",") if s.strip()]
        elif isinstance(svcs, list):
            svcs = [str(s).strip() for s in svcs if str(s).strip()]
        else:
            svcs = []
        svcs = list(dict.fromkeys(svcs))   # 去重保序
        env = str(r.get("env") or "").strip()
        note = str(r.get("note") or "").strip()
        if cloud and svcs:
            out.append({"cloud": cloud, "env": env, "svc": svcs, "note": note})
    return out, default_ms


def _svc_map_load():
    """按文件 mtime 刷新缓存(按 mtime 缓存, 手工改文件也能生效)"""
    try:
        mt = os.path.getmtime(SVC_MAP_FILE)
    except OSError:
        return
    if _SVC_RULES_CACHE["mtime"] != mt:
        with SVC_MAP_LOCK:
            if _SVC_RULES_CACHE["mtime"] != mt:
                _SVC_RULES_CACHE["rules"], _SVC_RULES_CACHE["default_all_mservice"] = _svc_rules_read()
                _SVC_RULES_CACHE["mtime"] = mt


def svc_rules():
    """当前生效的用户规则"""
    _svc_map_load()
    return list(_SVC_RULES_CACHE["rules"])


def svc_fallback_enabled():
    """「未配置映射的云 → 默认重启全部 mservice」开关(默认 False)"""
    _svc_map_load()
    return bool(_SVC_RULES_CACHE["default_all_mservice"])


def svc_rules_save(rules, default_all_mservice=None):
    """校验并原子写入; 返回 (ok, error)。
    svc 接受字符串数组(前端下拉多选)或逗号分隔字符串(兼容旧格式), 统一存成数组。
    default_all_mservice=None 时保留当前开关值。"""
    clean, seen = [], set()
    for r in rules or []:
        if not isinstance(r, dict):
            continue
        cloud = str(r.get("cloud") or "").strip()
        svcs = r.get("svc")
        if isinstance(svcs, str):
            svcs = [s.strip() for s in svcs.split(",") if s.strip()]
        elif isinstance(svcs, list):
            svcs = [str(s).strip() for s in svcs if str(s).strip()]
        else:
            svcs = []
        svcs = list(dict.fromkeys(svcs))
        env = str(r.get("env") or "").strip()
        note = str(r.get("note") or "").strip()[:60]
        if not cloud or not svcs:
            continue   # 空行直接忽略(界面新增了没填的行)
        if env and env not in MC_ENVS:
            return False, f"环境 {env} 不存在"
        for s in svcs:
            if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", s):
                return False, f"服务名不合法: {s}（只允许字母/数字/点/下划线/中划线）"
        key = (env, cloud)
        if key in seen:
            return False, f"重复规则：{env or '全部环境'} / {cloud}（一朵云的多个服务配在同一行的「服务名」里）"
        seen.add(key)
        clean.append({"cloud": cloud, "env": env, "svc": svcs, "note": note})
    if default_all_mservice is None:
        default_ms = svc_fallback_enabled()
    else:
        default_ms = bool(default_all_mservice)
    with SVC_MAP_LOCK:
        tmp = SVC_MAP_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"rules": clean, "default_all_mservice": default_ms}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, SVC_MAP_FILE)
        _SVC_RULES_CACHE["mtime"] = os.path.getmtime(SVC_MAP_FILE)
        _SVC_RULES_CACHE["rules"] = clean
        _SVC_RULES_CACHE["default_all_mservice"] = default_ms
    return True, ""


def kcs_mservice_names(env):
    """某环境容器平台里所有 mservice 开头的服务名(只读查询, 带 120s 缓存)。
    返回 (names, err); err 非空表示查询失败(此时 names 可能为空)。"""
    names, err = kcs_svcnames_for_env(env)
    return [n for n in (names or []) if n.startswith("mservice")], err


def svc_for_cloud(cloud, env=None, fallback=False):
    """该云升级完要重启的服务名列表(保持配置顺序, 已去重); 没维护规则返回 []
    (fallback=False 时不自动重启, 需手动重启)。
    只认界面里维护的规则: 该环境专属规则 > 全部环境规则, 同级取先命中的一条(一条规则可配多个服务)。
    fallback=True 且未命中规则、且开启了「未配置映射默认重启全部 mservice」时,
    兜底返回该环境容器平台所有 mservice 开头的服务名(只读查询, 查不到返回 [])。"""
    c = cloud or ""
    rules = svc_rules()
    for r in rules:
        if r["env"] and r["env"] == (env or "") and r["cloud"] in c:
            return list(r["svc"])
    for r in rules:
        if not r["env"] and r["cloud"] in c:
            return list(r["svc"])
    if fallback and svc_fallback_enabled() and SVC_ENV2ZONE.get(env or ""):
        names, err = kcs_mservice_names(env)
        if err and not names:
            jlog("error", "兜底重启全部 mservice: 查询服务列表失败", cloud=c, env=env, err=err)
        if names:
            jlog("mc", f"云「{c}」未配置服务映射 → 按兜底规则使用全部 mservice({len(names)} 个)",
                 cloud=c, env=env, svcs=names)
            return names
    return []


_KCS_SVCNAME_CACHE = {}   # (pid, zone) -> {"ts": float, "names": [服务名...]} TTL 120s


def kcs_svcnames_for_env(env):
    """「服务映射」下拉框数据: 某环境(或全部环境的并集)可重启的服务名列表。
    只读查询(区域+服务列表), 带 120s 缓存, 避免每行每选一次环境都打一轮接口。
    返回 (names, err): err 非空表示查询失败(此时 names 可能为空)。"""
    zones, seenz = [], set()
    if env:
        z = SVC_ENV2ZONE.get(env)
        if z:
            zones = [(SVC_ENV_PID.get(env, KCS_DEFAULT_PID), z)]
        # env 没接入容器平台 → zones 为空, 直接返回空列表
    else:
        for e, z in SVC_ENV2ZONE.items():
            if z in seenz:
                continue
            seenz.add(z)
            zones.append((SVC_ENV_PID.get(e, KCS_DEFAULT_PID), z))
    names, errs = [], []
    for pid, zone in zones:
        key = (pid, zone)
        c = _KCS_SVCNAME_CACHE.get(key)
        if not c or time.time() - c["ts"] > 120:
            try:
                zid = kcs_zone_id_by_name(pid, zone)
                if not zid:
                    raise RuntimeError(f"容器平台未找到区域 {zone}")
                ns = sorted({s.get("name") for s in kcs_services(pid, zid) if s.get("name")})
                c = {"ts": time.time(), "names": ns}
                _KCS_SVCNAME_CACHE[key] = c
            except Exception as e:
                errs.append(f"{zone}: {str(e)[:80]}")
                continue
        for n in c["names"]:
            if n not in names:
                names.append(n)
    if errs and not names:
        return [], "；".join(errs)
    return names, ""


def _svc_run_at(at_str):
    """HH:MM → 今天该时刻的时间戳(已过就返回过去时间, 由调用方按"立即执行"处理)"""
    hh, mm = int(at_str[:2]), int(at_str[3:5])
    now = time.localtime()
    return time.mktime((now.tm_year, now.tm_mon, now.tm_mday, hh, mm, 0, 0, 0, -1))


def _svc_restart_thread(mt, cloud):
    """手动重启的后台执行体: 结束后清掉持有权/正在重启标记"""
    try:
        svc_restart_after_upgrade(mt, cloud, claimed=True)   # mc_svc_manual 已认领 svcowner
    finally:
        with MC_LOCK:
            mt["svcdoing"] = False
            mt["svcowner"] = False
            _MC_DIRTY.set()


def mc_svc_manual(task_id, at="", strategy=None):
    """对某条已升级完成的 MC 记录(重新)预约重启 / 立即重启对应服务。
    at="HH:MM" → 预约到点执行; at="" → 立即重启。已有等待中的预约时: 改期 / 改成立即执行。
    strategy: 1=滚动 2=快速; 传了就对本条任务临时覆盖(不传沿用建任务时的快照)。"""
    at = str(at or "").strip()
    if at and not re.match(r"^\d{2}:\d{2}$", at):
        return False, "时间格式应为 HH:MM"
    try:
        strategy = int(strategy) if strategy not in (None, "") else None
    except (TypeError, ValueError):
        strategy = None
    if strategy not in (None, 1, 2):
        return False, "重启方式无效(1=滚动重启, 2=快速重启)"
    with MC_LOCK:
        mt = MC_TASKS.get(task_id or "")
        if not mt:
            return False, "任务不存在"
        if mt.get("state") not in ("success", "partial"):
            return False, "只有升级完成(或部分成功)的任务才能手动重启服务"
        env = mt.get("env") or ""
        # 2026-12-14 生产手动重启放开(与测试一致); 仅当总开关关闭时才拦, 可一键切回封堵
        if not PROD_SVC_RESTART and (is_prod_env(env) or any(is_prod_env(e) for e in (mt.get("envs") or []))):
            return False, PROD_BLOCK_MSG
        # 生产时段管控(2026-12-17): 立即重启校验当前时刻; 预约重启校验目标时刻。窗口外直接拒绝。
        _prod_keys = [env] + list(mt.get("envs") or [])
        _wok, _werr = prod_write_allowed(_prod_keys, when_hm=(at or None))
        if not _wok:
            jlog("error", "⛔ 手动重启拒绝: 生产操作时段外", mid=task_id, env=env, at=at or None, reason=_werr)
            if at:
                return False, (f"预约重启时刻 {at} 不能重启生产: 生产只允许在 {PROD_WINDOW_TEXT} 两个时段重启，"
                               f"请重选预约时间")
            return False, _werr + f"（可改用「⏰ 预约重启」选 {PROD_WINDOW_TEXT} 内的时间）"
        zone = SVC_ENV2ZONE.get(env)
        if not zone:
            return False, f"{(MC_ENVS.get(env) or {}).get('name', env)} 未接入容器平台, 无法重启"
        if not svc_for_cloud(mt.get("cloud"), env, fallback=True):
            if not svc_rules():
                return False, "还没有维护任何「云→服务」映射, 也无法兜底重启全部 mservice, 请到容器平台面板手动重启（或在「🔧 服务映射」里开启兜底/补充规则）"
            return False, f"「{mt.get('cloud')}」没有维护对应的服务映射, 无法自动重启, 请先到「🔧 服务映射」补充"
        # 显式指定重启方式 → 只覆盖本条任务(建任务时锁的是默认快照, 这里允许用户改)
        if strategy:
            mt["svcstrategy"] = strategy
            mt["svcstrat_override"] = True
            _MC_DIRTY.set()
        if mt.get("svcwait"):   # 已在等待预约点: 交给等待循环处理(改期/立即/取消)
            if at:
                mt["svcat"] = at
                mt["svccancel"] = False
                mt["svcnow"] = False
            else:
                mt["svcnow"] = True
                mt["svccancel"] = False
            _MC_DIRTY.set()
            return True, ""
        if mt.get("svcdoing") or mt.get("svcowner"):
            return False, "该任务正在重启, 请稍候"
        mt["svcowner"] = True   # 持有重启权(防 worker 自动重启与手动重启并发双发)
        if not at:   # 立即重启: 用 svcdoing 防重复点击
            mt["svcdoing"] = True
        else:        # 预约: 先置等待标记, 防止重复起线程
            mt["svcwait"] = True
        mt["svcrestart"] = True
        mt["svccancel"] = False
        mt["svcnow"] = False
        mt["svcat"] = at
        _MC_DIRTY.set()
        cloud = mt.get("cloud")
    threading.Thread(target=_svc_restart_thread, args=(mt, cloud), daemon=True).start()
    return True, ""


def svc_restart_after_upgrade(mt, cloud, claimed=False):
    """MC 升级成功后自动重启该环境对应服务(入口包装: 原子认领 svcowner 防双重下发)。
    claimed=True 表示调用方(mc_svc_manual)已持有 svcowner 认领; 否则在这里原子认领,
    避免升级完成瞬间"自动重启"与"手动立即/预约重启"同时进入造成两套等待循环/双重下发。
    svcdoing 只表示"正在真正下发重启"(前端据此置灰按钮), 与持有权分离。"""
    # 生产兜底仅当总开关关闭时生效; 2026-12-14 放开后生产自动重启正常下发(与测试一致)
    if not PROD_SVC_RESTART and (is_prod_env(mt.get("env") or "") or any(is_prod_env(e) for e in (mt.get("envs") or []))):
        _mc_upd(mt, msg="· 生产服务重启已被管理员关闭(PROD_SVC_RESTART=False): 请到服务平台人工重启")
        return
    if not claimed:
        with MC_LOCK:
            if mt.get("svcowner") or mt.get("svcdoing"):
                _mc_upd(mt, msg="· 已有重启在执行, 跳过本次重复触发")
                return
            mt["svcowner"] = True
            _MC_DIRTY.set()
    try:
        # 自动链路实时读开关: 升级期间用户取消勾选「自动重启服务」→ 到重启这一步时不再触发
        # (手动重启 claimed=True 不受开关影响, 是用户的明确意图)
        if not claimed and mt.get("svcrestart") and not mc_prefs().get("auto_restart"):
            _mc_upd(mt, msg="· 「自动重启服务」开关当时已关闭(升级过程中被取消勾选), 本次不自动重启; 需要时点「立即重启」或去容器平台面板")
            return
        _svc_do_restart_body(mt, cloud, manual=claimed)
    finally:
        if not claimed:
            with MC_LOCK:
                mt["svcowner"] = False
                _MC_DIRTY.set()


def _svc_do_restart_body(mt, cloud, manual=False):
    """重启实际执行体(由 svc_restart_after_upgrade 在持有 svcdoing 认领后调用)。
    manual=True 表示手动重启(预约等待期间不检查全局开关); 自动链路每轮实时读开关。"""
    if not mt.get("svcrestart"):
        return
    if mt.get("svccancel"):   # 升级中已取消预约: 这次不再自动重启, 用户手动重启
        _mc_upd(mt, msg="· 已取消预约重启: 本次不自动重启, 需要时请到「容器平台服务」面板手动重启")
        return
    env = mt.get("env") or ""
    env_name = (MC_ENVS.get(env) or {}).get("name", env)
    zone = SVC_ENV2ZONE.get(env)
    if not zone:
        _mc_upd(mt, msg=f"· {env_name} 未接入容器平台, 跳过自动重启服务")
        return
    kpid = SVC_ENV_PID.get(env, KCS_DEFAULT_PID)
    svcs = svc_for_cloud(cloud, env, fallback=True)
    if not svcs:
        if not svc_rules():
            _mc_upd(mt, msg="· 还没有维护任何「云→服务」映射, 且未开启全部 mservice 兜底, 不会自动重启; 请到「容器平台服务 → 🔧 服务映射」补充, 或手动重启")
        else:
            _mc_upd(mt, msg=f"· 「{cloud}」没有维护对应的服务映射, 且未开启全部 mservice 兜底, 不会自动重启; 请到「🔧 服务映射」补充, 或手动重启")
        return
    # 预约时间(任务创建时的快照 HH:MM): 升级完成早于预约点就等到点再重启; 已过点则立即执行
    at_str = str(mt.get("svcat") or "").strip()
    if re.match(r"^\d{2}:\d{2}$", at_str):
        run_at = _svc_run_at(at_str)
        if time.time() < run_at:
            with MC_LOCK:   # 标记"正在等待预约点", 前端据此显示预约徽章/取消预约按钮
                mt["svcwait"] = True
                _MC_DIRTY.set()
            _mc_upd(mt, msg=f"⏰ 等待预约时间 {at_str} 再自动重启 {'、'.join(svcs)} …(右侧可「取消预约」/「立即重启」/改期)")
            while True:
                # 每轮重读: 支持等半路改期、改成立即重启、取消预约
                with MC_LOCK:
                    cur = str(mt.get("svcat") or "").strip()
                    now_req = bool(mt.get("svcnow"))
                    canceled = bool(mt.get("svccancel"))
                    if now_req:
                        mt["svcnow"] = False
                        mt["svccancel"] = False
                        mt["svcat"] = ""
                        _MC_DIRTY.set()
                    elif canceled or not cur:
                        mt["svcat"] = ""
                        mt["svcwait"] = False
                        _MC_DIRTY.set()
                # state 此时已是 success(升级成功事件先置终态再进本函数), 不能只认 running
                if mt.get("cancel") or mt.get("state") not in ("running", "success"):
                    with MC_LOCK:
                        mt["svcat"] = ""
                        mt["svcwait"] = False
                        _MC_DIRTY.set()
                    _mc_upd(mt, msg=f"· MC任务已取消, 不再执行预约的重启(原定 {at_str})")
                    return
                if not manual and not mc_prefs().get("auto_restart"):
                    # 等待期间用户取消了主面板「自动重启服务」勾选 → 不再触发(手动预约不受影响)
                    with MC_LOCK:
                        mt["svcat"] = ""
                        mt["svcwait"] = False
                        _MC_DIRTY.set()
                    _mc_upd(mt, msg=f"· 「自动重启服务」开关在等待期间被关闭, 已取消原定 {at_str} 的重启(可手动重启)")
                    return
                if now_req:   # 改为立即重启
                    _mc_upd(mt, msg=f"⚡ 已改为立即重启(原预约 {at_str})")
                    break
                if canceled or not cur:   # 取消预约 → 这次不自动重启
                    _mc_upd(mt, msg=f"· 已取消预约重启(原定 {at_str}): 本次不自动重启, 需要时可点右侧「立即重启」或到容器平台面板手动重启")
                    return
                if cur != at_str:   # 等待期间改期
                    at_str = cur
                    run_at = _svc_run_at(at_str)
                    _mc_upd(mt, msg=f"⏰ 预约重启时间已改为 {at_str}")
                    continue
                if time.time() >= run_at:
                    _mc_upd(mt, msg=f"⏰ 已到预约时间 {at_str}, 开始自动重启 …")
                    break
                time.sleep(3)
        else:
            _mc_upd(mt, msg=f"· 预约时间 {at_str} 已过(升级完成晚了), 立即执行重启")
    with MC_LOCK:   # 预约已消费: 清掉快照/等待标记, 前端不再显示"预约重启"徽章
        mt["svcat"] = ""
        mt["svcwait"] = False
        _MC_DIRTY.set()
    # 生产时段管控(2026-12-17): 真正下发重启前按当前时刻校验(预约已在入口校验目标时刻,
    # 这里是兜底——防预约等待被改成"立即"后落在窗口外)。窗口外直接拒绝, 不下发。
    _dkeys = [mt.get("env") or ""] + list(mt.get("envs") or [])
    _wok, _werr = prod_write_allowed(_dkeys)
    if not _wok:
        _mc_upd(mt, msg=f"· {_werr}（本次未下发重启, 请在窗口内手动重启或预约重启）")
        jlog("error", "⛔ 自动重启拒绝: 生产操作时段外", mid=mt.get("id"), env=mt.get("env"), reason=_werr)
        return
    # 方式在这里才读: 等待预约期间用户可能在弹窗里改了方式(覆盖本条任务)
    strategy = mt.get("svcstrategy") if mt.get("svcstrategy") in (1, 2) else 1
    sname = "快速重启" if strategy == 2 else "滚动重启"
    multi = len(svcs) > 1
    _mc_upd(mt, msg=f"🔁 自动重启服务({sname}{f', {len(svcs)} 个同时下发' if multi else ''}): "
                    f"{zone} / {'、'.join(svcs)} …")
    try:
        zid = kcs_zone_id_by_name(kpid, zone)
        if not zid:
            raise RuntimeError(f"容器平台未找到区域 {zone}")
        cur = kcs_services(kpid, zid)   # 只查一次列表, 多个服务都在里面找
        jlog("http", "KCS 服务列表查询成功", pid=kpid, zone=zone, zid=zid, count=len(cur))
    except Exception as e:
        jlog("error", "自动重启: 容器平台查询失败", mid=mt.get("id"), pid=kpid, zone=zone,
             err=type(e).__name__ + ": " + str(e)[:300])
        _mc_upd(mt, msg=f"⚠️ 自动重启服务失败: {str(e)[:150]}")
        return
    jobs = []   # [(服务名, 服务id)]
    for svc in svcs:
        hit = next((s for s in cur if s.get("name") == svc), None)
        if hit:
            jobs.append((svc, hit["id"]))
        else:
            _mc_upd(mt, msg=f"⚠️ 区域 {zone} 下未找到服务 {svc}, 跳过该服务")
    if not jobs:
        return

    def _fire(svc, sid):
        """单个服务的重启下发(各线程并行, 互不等待)"""
        try:
            kcs_restart(kpid, zid, sid, strategy)
            _mc_upd(mt, msg=f"✅ 已下发重启({sname}): {zone} / {svc}（约 1~3 分钟恢复）")
        except Exception as e:
            _mc_upd(mt, msg=f"⚠️ 自动重启服务失败({svc}): {str(e)[:150]}")

    # 多个服务同时下发: 全部线程一起 start, 而不是一个下发完再下一个
    ths = [threading.Thread(target=_fire, args=(svc, sid), daemon=True) for svc, sid in jobs]
    for th in ths:
        th.start()
    for th in ths:
        th.join(timeout=60)   # 下发一般秒级返回, 最多等 1 分钟

    def _wait_recovered():
        """统一等恢复: 每 15s 拉一次列表, 哪个服务回到运行中就写日志, 全部恢复或 6 分钟超时结束"""
        pending = dict(jobs)   # 服务名 -> 服务id
        for _ in range(24):
            time.sleep(15)
            try:
                now = kcs_services(kpid, zid)
            except Exception:
                continue
            for svc in list(pending):
                s = next((x for x in now if x.get("id") == pending[svc]), None)
                if s and s.get("status") == 2:
                    pending.pop(svc)
                    if multi:
                        # 多服务(全部重启): 逐条只记进度, 不弹桌面通知; 全部恢复后统一发一条汇总
                        _mc_upd(mt, msg=f"· 服务已恢复运行: {svc}（{zone}，{len(jobs)-len(pending)}/{len(jobs)}）")
                    else:
                        _mc_upd(mt, msg=f"✅ 服务已恢复运行: {svc}（{zone}）")
            if not pending:
                if multi:
                    _mc_upd(mt, msg=f"✅ 全部服务重启完成: {len(jobs)} 个（{zone}）")
                return
        _mc_upd(mt, msg=f"⚠️ 未能确认 {'、'.join(pending)} 恢复(超时 6 分钟), 请到容器平台面板查看")

    threading.Thread(target=_wait_recovered, daemon=True).start()


def download_patch(job_name, num):
    """把本次构建的补丁包下载到本地 patches/ 目录(已存在直接复用)。返回 (本地路径, 文件名)。"""
    hit = find_patch({"job": job_name}, num)
    if not hit:
        return None, None
    url, fname = hit
    local = os.path.join(PATCH_DIR, fname)
    if not os.path.exists(local):
        os.makedirs(PATCH_DIR, exist_ok=True)
        hdr = dict(AUTH)
        hdr["User-Agent"] = "Mozilla/5.0 (patch-tool)"
        req = urllib.request.Request(url, headers=hdr)
        with OPENER.open(req, timeout=300) as resp, open(local + ".part", "wb") as f:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
        os.replace(local + ".part", local)
    return local, fname


def patches_cleanup():
    """清理本地补丁包缓存(patches/) —— 「清理已结束」时顺带执行, 省磁盘。
    保留两类文件: ① 仍被进行中(preparing/running)MC 任务引用的补丁(正在上传要用);
    ② 1 小时内还在写的 .part 临时文件(可能有任务正在下载, 删了会让下载失败)。
    返回 (删除个数, 释放字节数, 保留个数)。"""
    keep = set()
    with MC_LOCK:
        for mt in MC_TASKS.values():
            if mt.get("state") in ("preparing", "running"):
                p = mt.get("patch")
                if p:
                    keep.add(os.path.abspath(p))
    removed = freed = kept = 0
    try:
        names = os.listdir(PATCH_DIR)
    except OSError:
        return 0, 0, 0
    for n in names:
        f = os.path.join(PATCH_DIR, n)
        if not os.path.isfile(f):
            continue
        try:
            if os.path.abspath(f) in keep or (n.endswith(".part") and time.time() - os.path.getmtime(f) < 3600):
                kept += 1
                continue
            sz = os.path.getsize(f)
            os.remove(f)
            removed += 1
            freed += sz
        except OSError:
            continue   # 正被占用/权限问题: 留给下次清理
    return removed, freed, kept


def mc_start(tj, mode=None, env_key=None, targets=None, opts=None, svcrestart=None, svcstrategy=None, master=None, metadelay=None, svcat=None):
    """tj: 一条 Jenkins 任务。创建 MC 升级任务并启动后台自动化。
    env_key: MC_ENVS 的 key; targets: 要升级的数据中心名列表(空=该环境默认全部)
    opts: 升级选项覆盖 {选项名: bool}; 未传的选项由 agent 按默认规则(元数据重建默认追随补丁 meta)
    svcrestart: 升级成功后是否自动重启该环境对应服务(容器平台); None=读当前开关
    svcat: 预约重启 HH:MM(仅 svcrestart 显式传入时生效); None=读当前开关/默认立即
    master: 总控任务 id(多环境升级的子任务挂在其下, 取消时联动)
    metadelay: 元数据延迟生效 HH:MM(仅补丁含代码+元数据时有意义):
        先只升应用仓库(代码白天先上, 不重启不生效), 到点自动补跑元数据(数据中心升级+元数据重建),
        补跑完成才走自动重启 —— 生产发布"白天发包、晚上重启"流程用, 避免元数据先行引用未加载的新插件类"""
    mode = mode or MC_MODE_DEFAULT
    env_key = env_key if env_key in MC_ENVS else next(iter(MC_ENVS))
    targets = [t for t in (targets or []) if t]
    # 数据中心归属校验: 目标 DC 必须属于该环境(生产中无缓存直接拒), 防别的环境 DC 误打到生产
    _ok, _err = dc_targets_check(env_key, targets, apps=_tj_apps(tj), cloud=tj.get("cloud"),
                                 job=tj.get("job"), meta=bool(tj.get("meta")))
    if not _ok:
        jlog("error", f"⛔ 已拒绝 MC 升级: {_err}", env=env_key, targets=targets, cloud=tj.get("cloud"))
        raise RuntimeError(_err)
    opts = {str(k): bool(v) for k, v in (opts or {}).items()}
    metadelay = str(metadelay or "").strip()
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", metadelay):
        metadelay = ""
    if not (metadelay and tj.get("meta") and tj.get("java", True)):
        metadelay = ""   # 仅元数据/仅代码的补丁没有两段式意义
    # 生产时段管控(2026-12-17): 最底层兜底 —— 生产真正创建 MC 升级(上传补丁/升级)的时刻必须在允许窗口内。
    # 入口时刻在窗口内、但构建/等前一项跑完才真正升级(批量、重跑、延迟触发)时由这里拦截, 不会越窗上传。
    _wok, _werr = prod_write_allowed(env_key)
    if not _wok:
        jlog("error", f"⛔ 已拒绝 MC 升级: {_werr}", env=env_key, cloud=tj.get("cloud"),
             tid=tj.get("id"), build=tj.get("build"))
        raise RuntimeError(_werr)
    if metadelay and is_prod_env(env_key):
        # 元数据延迟补跑同样是生产写操作: 延迟时刻必须也落在允许窗口内, 否则当场拒绝
        _mok, _merr = prod_write_allowed(env_key, when_hm=metadelay)
        if not _mok:
            jlog("error", f"⛔ 已拒绝 MC 升级(元数据延迟时刻不在允许时段): {_merr}",
                 env=env_key, metadelay=metadelay, cloud=tj.get("cloud"))
            raise RuntimeError(f"元数据延迟生效时间 {metadelay} 不在生产允许时段内: {_merr}")
    if svcrestart is None:
        p = mc_prefs()
        svcrestart = bool(p.get("auto_restart"))
        svcstrategy = p.get("auto_restart_strategy")
        # 预约重启开关: 勾了才使用预约时间; 老配置没有这个键时回退为"填了时间即预约"
        svon = p.get("auto_restart_on")
        svon = bool(p.get("auto_restart_at")) if svon is None else bool(svon)
        svcat = str(p.get("auto_restart_at") or "").strip() if svon else ""
    else:
        svcat = str(svcat or "").strip() if svcat is not None else ""
    if svcstrategy not in (1, 2):
        svcstrategy = 1
    if not re.match(r"^\d{2}:\d{2}$", svcat or ""):
        svcat = ""
    # 2026-12-14 生产自动重启放开: 生产升级完按开关自动/预约重启(与测试一致)。
    # 仅当总开关 PROD_SVC_RESTART 关闭时才强制忽略, 可一键切回封堵。
    if not PROD_SVC_RESTART and is_prod_env(env_key) and svcrestart:
        svcrestart = False
        jlog("mc", "生产服务重启已被管理员关闭(PROD_SVC_RESTART=False), 已忽略「升级完自动重启」",
             env=env_key, cloud=tj.get("cloud"))
    # 记录"这个任务最终会重启哪个服务": 前端据此只通知最终结果(要重启就等到重启完成再通知,
    # 不重启才通知 MC 升级完成), 避免连着弹好几条。未映射的云/环境都是 None(会通知 MC 结果)
    svc_plan = None
    if svcrestart and SVC_ENV2ZONE.get(env_key):
        _mapped = svc_for_cloud(tj.get("cloud", ""), env_key)
        svc_plan = _mapped or (["全部 mservice"] if svc_fallback_enabled() else [])
    with MC_LOCK:
        _MC_SEQ[0] += 1
        mid = "mc%d" % _MC_SEQ[0]
        mt = {"id": mid, "seq": _MC_SEQ[0], "cloud": tj.get("cloud", ""), "job": tj.get("job", ""),
              "build": tj.get("build"), "meta": bool(tj.get("meta")), "mode": mode,
              "tid": tj.get("id"), "env": env_key, "targets": list(targets), "opts": opts,
              "svcrestart": bool(svcrestart), "svc": svc_plan, "svcstrategy": int(svcstrategy),
              "svcat": svcat, "master": master, "metadelay": metadelay,
              "state": "preparing", "pct": 0, "last_msg": "", "logs": [],
              "fname": None, "patch": None, "cancel": False,
              "started": time.strftime("%m-%d %H:%M:%S")}
        MC_TASKS[mid] = mt
    threading.Thread(target=mc_worker, args=(mt, tj, mode), daemon=True).start()
    jlog("mc", f"创建 MC 升级任务: {tj.get('cloud')} → {MC_ENVS.get(env_key, {}).get('name', env_key)}"
               f"（{'、'.join(targets) or '全部数据中心'}）构建#{tj.get('build')}",
         mid=mid, cloud=tj.get("cloud"), job=tj.get("job"), build=tj.get("build"),
         env=env_key, targets=targets, meta=bool(tj.get("meta")), java=tj.get("java", True),
         opts=opts, mode=mode, svcrestart=bool(svcrestart), svcstrategy=int(svcstrategy),
         svcat=svcat, master=master, metadelay=metadelay, tid=tj.get("id"))
    return mt


def _mc_wait_metadelay(mt):
    """等待元数据补升的预约时间(mt["metadelay"] HH:MM)。等待不占全局升级槽。
    到点(或预约已过)返回 True; 等待期间任务被取消/出错返回 False。"""
    at_str = str(mt.get("metadelay") or "").strip()
    hh, mm = int(at_str[:2]), int(at_str[3:5])
    now = time.localtime()
    run_at = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, hh, mm, 0, 0, 0, -1))
    if time.time() < run_at:
        _mc_upd(mt, msg=f"⏰ 应用仓库升级完成, 等待预约时间 {at_str} 再补跑元数据(数据中心升级+元数据重建)…")
        while time.time() < run_at:
            if mt.get("cancel") or mt.get("state") not in ("running",):
                _mc_upd(mt, msg=f"· 任务已取消/出错, 不再执行预约的元数据补升(原定 {at_str})")
                return False
            time.sleep(10)
        _mc_upd(mt, msg=f"⏰ 已到预约时间 {at_str}, 开始元数据补升 …")
    else:
        _mc_upd(mt, msg=f"· 预约时间 {at_str} 已过, 立即补跑元数据(数据中心升级+元数据重建)")
    # 生产时段管控(2026-12-17): 数据中心升级/元数据重建补跑同样是生产写操作, 到点执行前再校验当前时刻
    _mdkeys = [mt.get("env") or ""] + list(mt.get("envs") or [])
    _mok, _merr = prod_write_allowed(_mdkeys)
    if not _mok:
        _mc_upd(mt, state="error",
                msg=f"⛔ {_merr}（应用仓库已升级; 数据中心升级/元数据重建未补跑, 请在允许时段到 MC 页面手动补跑或重新升级）")
        jlog("error", "⛔ 元数据补升拒绝: 生产操作时段外", mid=mt.get("id"), env=mt.get("env"), reason=_merr)
        return False
    return True


def _mc_run_agent(mt, tj, cmd, env, suppress_success=False, reset_pct=False):
    """跑一遍 mc-agent: 抢全局升级槽 → Popen → 处理事件 → 释放槽。
    返回 {"rc": 退出码, "state": 结束时任务状态, "cancel": 是否被取消}。
    suppress_success: 两段式的第一段(只升应用仓库)用 —— upgrade 100% 不置最终 success,
        成功时任务保持 running(由调用方继续第二段);
    reset_pct: 第二段(元数据补升)用 —— 进度按本遍事件重新计算, 不与第一段取 max。"""
    global MC_RUN_BUSY
    with MC_RUN_COND:
        while MC_RUN_BUSY and not mt.get("cancel") and mt.get("state") != "cancelled":
            if mt.get("state") != "queued":
                _mc_upd(mt, state="queued", pct=0,
                        msg="排队中: MC 同一时间只能执行一个升级, 等待当前升级完成…")
            MC_RUN_COND.wait(timeout=5)
        if mt.get("cancel") or mt.get("state") == "cancelled":
            return {"rc": -1, "state": mt.get("state") or "cancelled", "cancel": True}
        MC_RUN_BUSY = True
        if mt.get("state") == "queued":
            _mc_upd(mt, state="running", msg="排队结束, 开始执行 MC 自动化…")
    try:
        cmdline = mask_secret(" ".join(str(x) for x in cmd))
        jlog("agent", "启动 MC 自动化", mid=mt.get("id"), cmd=cmdline,
             targets=mt.get("targets") or [], env=mt.get("env"), build=mt.get("build"),
             patch=mt.get("fname"), suppress_success=suppress_success, reset_pct=reset_pct)
        # 每个任务独立一份原始输出(逐行), 便于离线看 agent 的每一步判断
        raw_path = os.path.join(LOG_DIR, f"mc-{mt.get('id')}-{time.strftime('%H%M%S')}.log")
        raw_f = None
        try:
            raw_f = open(raw_path, "a", encoding="utf-8")
            raw_f.write(f"# {time.strftime('%Y-%m-%d %H:%M:%S')} MC 自动化\n# CMD: {cmdline}\n")
            raw_f.flush()
        except Exception:
            raw_f = None
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, encoding="utf-8", errors="replace",
                             bufsize=1, cwd=MC_DIR, env=env)
        with MC_LOCK:
            mt["proc"] = p
        for line in p.stdout:
            line = line.strip()
            if not line:
                continue
            if raw_f:
                try:
                    raw_f.write(time.strftime("%H:%M:%S ") + mask_secret(line) + "\n")
                    raw_f.flush()
                except Exception:
                    pass
            try:
                ev = json.loads(line)
            except Exception:
                _mc_upd(mt, msg=line[:4000])
                continue
            step = ev.get("step", "")
            msg = ev.get("msg", "")
            pct = ev.get("pct") or 0
            ok = ev.get("ok", True)
            if step == "pwd":
                # agent 探明当前有效密码(可能是自动 +1 得到的) → 回写维护表
                if ev.get("pwd"):
                    mc_cred_set(mt.get("env") or "", pwd=ev["pwd"], auto=ev.get("auto", False))
                _mc_upd(mt, pct=max(int(mt.get("pct") or 0), pct), msg=msg)
            elif step == "error":
                _mc_upd(mt, state="error", msg=msg)
            elif step == "upgrade" and pct == 100:
                if suppress_success:
                    _mc_upd(mt, msg=msg + "(第一段完成, 元数据按预约时间补跑)")
                else:
                    _mc_upd(mt, state="success", pct=100, msg=msg)
            elif not ok:
                _mc_upd(mt, msg=msg)
            else:
                new_pct = pct if reset_pct else max(int(mt.get("pct") or 0), pct)
                _mc_upd(mt, pct=new_pct, msg=msg)
        rc = p.wait()
        if raw_f:
            try:
                raw_f.write(f"# 退出码 {rc}\n")
                raw_f.close()
            except Exception:
                pass
            raw_f = None
        jlog("agent", f"MC 自动化结束, 退出码 {rc}", mid=mt.get("id"),
             state=mt.get("state"), targets=mt.get("targets") or [],
             raw_log=os.path.relpath(raw_path, HERE))
    finally:
        with MC_RUN_COND:
            MC_RUN_BUSY = False   # 无论成功失败/取消都放行下一个; 预约等待在门外, 不占槽
            MC_RUN_COND.notify_all()
    with MC_LOCK:
        mt["proc"] = None
    if mt.get("cancel"):
        _mc_upd(mt, state="cancelled", msg="已取消(自动化已中止)")
        return {"rc": rc, "state": "cancelled", "cancel": True}
    return {"rc": rc, "state": mt.get("state") or "running", "cancel": False}


def mc_worker(mt, tj, mode):
    # 任务创建时的自动重启快照在这里固化: 之后 mc_svc_manual(立即/预约重启)会把
    # mt["svcrestart"] 改成 True, 升级完成那刻再读就会把"用户手动发起的重启"误当成自动重启 → 双重下发
    svcrestart_snap = bool(mt.get("svcrestart"))
    try:
        _mc_upd(mt, msg="下载构建补丁包…")
        local, fname = download_patch(tj["job"], tj["build"])
        if not local:
            _mc_upd(mt, state="error", msg="未找到本次构建的补丁包(Jenkins appstore 目录)")
            return
        _mc_upd(mt, patch=local, fname=fname, state="running", pct=8, msg="补丁已就绪: " + fname)
        node = shutil.which("node")
        if not node:
            _mc_upd(mt, state="error", msg="本机未安装 Node.js, 无法执行 MC 自动化")
            return
        agent = os.path.join(MC_DIR, "mc-agent.mjs")
        if not os.path.exists(agent):
            _mc_upd(mt, state="error", msg="缺少 mc/mc-agent.mjs 自动化脚本")
            return
        hint = mc_deps_hint()
        if hint:
            _mc_upd(mt, state="error", msg=hint)
            return
        base_cmd = [node, agent, "--patch", local,
                    "--cloud", tj.get("cloud") or "",
                    "--meta", "1" if tj.get("meta") else "0",
                    "--java", "1" if tj.get("java", True) else "0",
                    "--mode", mode]
        cfg = MC_ENVS.get(mt.get("env") or "", {})
        if cfg:
            base_cmd += ["--url", cfg["url"], "--user", mc_user_get(mt["env"]),
                         "--pwd", mc_pwd_get(mt["env"]), "--pwdmax", str(MC_PWD_TRY)]
        if mt.get("targets"):
            base_cmd += ["--targets", ",".join(mt["targets"])]
        env = mc_node_env(is_prod_env(mt.get("env") or ""))   # 仅当本任务就是生产发布时才放行生产 MC 地址
        two_phase = bool(mt.get("metadelay"))

        def _cmd(opts_override=None, meta_flag=None):
            cmd = list(base_cmd)
            if meta_flag is not None:
                i = cmd.index("--meta")
                cmd[i + 1] = "1" if meta_flag else "0"
            opts = dict(mt.get("opts") or {})
            if opts_override:
                opts.update({k: bool(v) for k, v in opts_override.items()})
            if opts:
                cmd += ["--opts", json.dumps(opts, ensure_ascii=False)]
            return cmd

        if two_phase:
            # 两段式: 先只升应用仓库(代码上去, 不重启不生效), 到预约时间再补跑元数据,
            # 补跑完成才触发自动重启 —— 元数据与新 jar 尽量同时生效, 避免窗口期报"类不存在"
            _mc_upd(mt, msg=f"🔔 元数据延迟生效已开启({mt['metadelay']}): 本段只升应用仓库, 元数据稍后补跑")
            r1 = _mc_run_agent(mt, tj, _cmd({"执行数据中心升级": False, "执行元数据重建": False},
                                            meta_flag=0), env,
                               suppress_success=True)
            if r1["cancel"] or r1["state"] in ("error", "cancelled"):
                return   # 状态已由 _mc_run_agent 置好
            if r1["rc"] != 0 or r1["state"] != "running":
                _mc_upd(mt, state="error", msg=f"应用仓库升级阶段异常(退出码={r1['rc']}, 状态={r1['state']}), 请到 MC 页面确认")
                return
            if not _mc_wait_metadelay(mt):
                return
            r2 = _mc_run_agent(mt, tj,
                               _cmd({"执行数据中心升级": True, "执行元数据重建": True,
                                     "执行应用仓库升级": False, "执行静态资源升级": False}, meta_flag=1),
                               env, reset_pct=True)
            if r2["cancel"] or r2["state"] in ("error", "cancelled"):
                return
            if r2["state"] != "success":
                _mc_upd(mt, state="error", msg=f"元数据补升阶段异常(退出码={r2['rc']}, 状态={r2['state']}), 请到 MC 页面确认当前状态")
                return
            _mc_upd(mt, state="success", pct=100, msg="✅ 元数据补升完成: 代码与元数据均已生效")
        else:
            r1 = _mc_run_agent(mt, tj, _cmd(), env)
            if r1["cancel"] or r1["state"] in ("error", "cancelled"):
                return
            if r1["state"] != "success":
                _mc_upd(mt, state="error", msg=f"自动化脚本异常退出(code={r1['rc']}), 请到 MC 页面确认当前状态")
        if mt.get("cancel"):
            _mc_upd(mt, state="cancelled", msg="已取消(自动化已中止)")
        elif mt["state"] == "success" and svcrestart_snap:
            # 升级成功 → 按创建时快照自动重启该环境对应服务(只处理已映射的环境/云)
            svc_restart_after_upgrade(mt, tj.get("cloud") or mt.get("cloud") or "")
    except Exception as e:
        _mc_upd(mt, state="error", msg=str(e)[:300])
    finally:
        # 独立单环境任务(无 master)收尾: 把 MC 终态同步回构建行 t.mc_state。
        # 否则详情里 MC 记录已"升级完成", 顶层徽章却卡在"MC升级中"(2026-12-15 反馈)。
        # 有 master 的子任务由父级 _multi_worker/_batch_worker 回写聚合状态, 这里不碰, 免得两套状态打架。
        if not mt.get("master"):
            with MC_LOCK:
                _st = (MC_TASKS.get(mt["id"]) or {}).get("state")
            _map = {"success": "success", "partial": "partial",
                    "error": "error", "cancelled": "error"}
            if _st in _map:
                _kw = {"mc_state": _map[_st]}
                with TASK_LOCK:
                    _cur = (TASKS.get(tj.get("id") or "") or {}).get("msg") or ""
                # 只在文案还停在"进行中"时改成终态, 不覆盖父级(自动升级/批量)已写好的结果文案
                if ("MC升级中" in _cur) or ("开始 MC 升级" in _cur):
                    _ename = MC_ENVS.get(mt.get("env") or "", {}).get("name", mt.get("env") or "")
                    _kw["msg"] = ("✅ MC升级成功" if _st == "success"
                                  else ("⚠️ MC升级部分成功" if _st == "partial"
                                        else "❌ MC升级未成功")) + " → " + _ename
                _tj_upd(tj, **_kw)


def auto_mc_on():
    """是否开启"构建成功后自动升级MC"(存在 .mc_prefs.json, 关掉浏览器也生效)"""
    return bool(mc_prefs().get("auto_mc"))


def auto_mc_envs():
    """自动升级MC的目标环境列表(多选); 未配置时回退到最后一次使用的环境。
    生产可参与自动升级(2026-11-12), 生产升级完的自动重启于 2026-12-14 放开(受 PROD_SVC_RESTART 总开关控制);
    构建前 run() 里对"自动升级环境含生产"有二次确认"""
    p = mc_prefs()
    envs = [e for e in (p.get("auto_mc_envs") or []) if e in MC_ENVS]
    if envs:
        return envs
    e = p.get("env")
    if e in MC_ENVS:
        return [e]
    return [next(iter(MC_ENVS))]


def _env_busy(env):
    with MC_LOCK:
        return any(m.get("env") == env and m.get("state") in ("preparing", "running", "queued")
                   for m in MC_TASKS.values())


def mc_cancel(task_id):
    """取消一条 MC 升级: 杀掉自动化子进程并标记 cancelled。返回 (ok, 错误信息)。
    联动规则:
    - 总控任务(有 envs): 连带取消挂在它名下的子任务(master==本任务id), 整批全停;
    - 子任务被取消: 只停这一项, 总控继续部署后面的项(符合"取消卡住项、后面继续"的预期)。
      要停整批请点总控行的取消, 或用顶部「一键急停」;
    - 排队中(queued)的任务同样可以取消。"""
    with MC_LOCK:
        mt = MC_TASKS.get(task_id or "")
        if not mt or mt.get("state") not in ("preparing", "running", "queued"):
            return False, "该任务不在运行中"
        mt["cancel"] = True
        mt["state"] = "cancelled"
        victims = [mt]
        if mt.get("envs"):   # 总控任务: 连带取消它自己的子任务(整批全停)
            for o in MC_TASKS.values():
                if o.get("master") == mt["id"] and o.get("state") in ("preparing", "running", "queued"):
                    o["cancel"] = True
                    o["state"] = "cancelled"
                    victims.append(o)
        # 子任务被取消时【不】连带取消总控: 让批量跳过该项继续部署后面的。
        # 批量部署阶段 while 见子任务 state=cancelled 即 break, 该项记失败, for 继续下一项
        # (见 _batch_worker 阶段2), 总控 cancel 标志保持 False。
        _MC_DIRTY.set()
    for v in victims:
        p = v.get("proc")
        if p:
            try:
                p.kill()
            except Exception:
                pass
    return True, ""


def mc_stop_all():
    """🛑 一键急停: 停掉当前所有正在执行/排队的 MC 升级任务 + 构建任务。
    用于「点错了想立刻刹车」——不用逐个找行点取消, 也不会因为只取消了子构建而被批量当成失败又自动重试。
    顺序: 先取消 MC 总控(置 cancel 标志 → 批量构建重试循环下一轮自行退出, 不再冒出新构建),
          再取消全部在跑的构建, 双保险。预约重启等待中(state=success)的任务不在此列(各行有「取消预约」)。
    返回 (mc_n, build_n): 实际取消的数量。"""
    with MC_LOCK:
        mc_ids = [mt["id"] for mt in MC_TASKS.values()
                  if mt.get("state") in ("preparing", "running", "queued")]
    with TASK_LOCK:
        build_ids = [t["id"] for t in TASKS.values()
                     if t.get("state") not in ("success", "failed", "cancelled", "error")]
    mn = 0
    for mid in mc_ids:
        ok, _ = mc_cancel(mid)   # 置 cancel + 杀子进程 + 联动子任务
        if ok:
            mn += 1
    bn = 0
    for tid in build_ids:
        if cancel_task(tid) is not None:
            bn += 1
    if mn or bn:
        jlog("mc", f"🛑 一键急停: 取消 {mn} 个 MC 任务 + {bn} 个构建任务")
    return mn, bn


def mc_svcat_cancel(task_id):
    """取消一条 MC 升级任务预约的自动重启 —— 这次不再自动重启, 用户手动到容器平台面板重启。
    任务还在等预约时间时通过 svccancel 标志从等待循环退出; 还在升级中的任务到收尾时看标志跳过重启。"""
    with MC_LOCK:
        mt = MC_TASKS.get(task_id or "")
        # 等待预约重启的任务 state 已是 success(升级成功先置终态), 也要允许取消
        if not mt or mt.get("state") not in ("preparing", "running", "queued", "success"):
            return False, "该任务不在运行中, 无需取消预约"
        if not (mt.get("svcat") or "").strip():
            return False, "该任务没有预约重启"
        at_str = mt["svcat"]
        mt["svccancel"] = True
        mt["svcat"] = ""
        mt["svcwait"] = False
        _MC_DIRTY.set()
    _mc_upd(mt, msg=f"· 已取消预约重启(原定 {at_str}): 这次不会自动重启, 需要时请到「容器平台服务」面板手动重启")
    return True, ""


def _auto_mc_run(t, envs):
    """自动链路: 按记住的环境参数逐环境升级; 升级选项按本补丁打包内容对应的默认模板执行"""
    p = mc_prefs()
    # 升级选项: 取「✎ 升级参数」里该打包内容档位(code/meta/full)保存的默认模板;
    # 该档没保存过=空 dict, agent 按打包内容推内置默认
    opts = mc_default_opts(bool(t.get("java", True)), bool(t.get("meta")))
    # 元数据延迟生效(主界面开关): 仅"全部(代码+元数据)"的补丁有效, 仅代码/仅元数据时 mc_start 内自动归一为立即生效
    metadelay = str(p.get("meta_delay_at") or "").strip() if p.get("meta_delay_on") else ""
    mc_run_sequence(t, envs, p.get("targets") or {}, opts, metadelay=metadelay)


def mc_start_multi(tj, mode, envs, targets_map, opts, metadelay=None):
    """多环境手动升级: 多于 1 个环境才建总控行(用于进度/日志展示), 后台线程顺序逐环境升级;
    单环境直接建一条任务行, 不再产生"总控+子任务"两行几乎一样的重复行"""
    # 每个环境各自校验数据中心归属: 生产从严(必须命中生产清单), 防别的环境 DC 被打到生产
    _apps = _tj_apps(tj)
    for _e in (envs or []):
        _ok, _err = dc_targets_check(_e, (targets_map or {}).get(_e) or [], apps=_apps,
                                     cloud=tj.get("cloud"), job=tj.get("job"), meta=bool(tj.get("meta")))
        if not _ok:
            jlog("error", f"⛔ 已拒绝 MC 升级: {_err}", env=_e,
                 targets=(targets_map or {}).get(_e) or [], cloud=tj.get("cloud"))
            raise RuntimeError(_err)
    if len(envs) == 1:
        return mc_start(tj, mode, envs[0], targets_map.get(envs[0]) or [], opts, metadelay=metadelay)
    with MC_LOCK:
        _MC_SEQ[0] += 1
        mid = "mc%d" % _MC_SEQ[0]
        mt = {"id": mid, "seq": _MC_SEQ[0], "cloud": tj.get("cloud", ""), "job": tj.get("job", ""),
              "build": tj.get("build"), "meta": bool(tj.get("meta")), "mode": mode,
              "tid": tj.get("id"), "env": "、".join(envs), "envs": list(envs),
              "targets": [t for e in envs for t in (targets_map.get(e) or [])],
              "targets_map": {e: list(targets_map.get(e) or []) for e in envs},
              "opts": dict(opts or {}),
              "state": "preparing", "pct": 0, "last_msg": "", "logs": [],
              "fname": None, "patch": None, "cancel": False,
              "started": time.strftime("%m-%d %H:%M:%S")}
        MC_TASKS[mid] = mt
    threading.Thread(target=_multi_worker, args=(mt, tj, mode, list(envs), dict(targets_map), dict(opts or {}), metadelay),
                     daemon=True).start()
    return mt


def mc_upgrade_launch(t, mode, envs, targets_map, opts, metadelay=None):
    """按「手动升级MC」同一路径发起升级(单/多环境统一)。供 /api/mc/upgrade 与「预约升级」到点执行共用。
    失败(数据中心不归属/生产时段外等)抛 RuntimeError。"""
    envs = [e for e in (envs or []) if e in MC_ENVS]
    tmap = {e: list((targets_map or {}).get(e) or []) for e in envs}
    if len(envs) == 1:
        return mc_start(t, mode, envs[0], tmap[envs[0]], opts, metadelay=metadelay)
    return mc_start_multi(t, mode, envs, tmap, opts, metadelay=metadelay)


def _pending_upgrade_sched(tid):
    """该构建任务是否已有等待中的「预约升级」记录。没有返回 None。"""
    if not tid:
        return None
    with SCHED_LOCK:
        for p in SCHED_PLANS:
            if (p.get("kind") == "upgrade" and p.get("state") == "waiting"
                    and (p.get("payload") or {}).get("tid") == tid):
                q = dict(p)
                q["at_label"] = sched_label(p["at"])
                return q
    return None


def _auto_hold_upgrade(t, envs, targets_map=None, opts=None, mode=None, metadelay="", plan=None,
                       at_ts=None):
    """构建成功但此刻不在生产允许窗口: 自动把升级顺延到下一个窗口开始(11:45 / 21:00),
    生成一条 waiting 的「预约升级」(到点自动上传补丁并升级; 可在「⏰ 预约任务」改期/取消)。
    at_ts: 指定升级时刻(预约「打包时间 + 升级时间」场景: 构建成功后不立即升级, 等到这个时刻再升级)。
    已有等待中的预约则不重复创建。返回 (预约 dict(含 at_label), 是否新建)。"""
    tid = t.get("id")
    pend = _pending_upgrade_sched(tid)
    if pend:
        return pend, False
    envs = [e for e in (envs or []) if e in MC_ENVS]
    if not envs:
        return None, False
    at = int(at_ts or next_prod_window_ts())
    # 元数据延迟: 顺延场景里若延迟时刻不在窗口内(如 20:55)就丢掉延迟, 到点整体升级, 免得被 mc_start 拒绝
    md = str(metadelay or "").strip()
    if md and any(is_prod_env(e) for e in envs) and not _in_prod_window(md):
        jlog("mc", f"自动顺延预约升级: 元数据延迟时刻 {md} 不在窗口内, 已忽略延迟(到点整体升级)", tid=tid)
        md = ""
    payload = {"tid": tid, "cloud": t.get("cloud"), "job": t.get("job"),
               "build": t.get("build"), "fname": t.get("fname"),
               "meta": bool(t.get("meta")), "java": t.get("java", True),
               "envs": envs,
               "targets_map": {e: [str(x) for x in ((targets_map or {}).get(e) or [])] for e in envs},
               "opts": dict(opts or {}), "mode": mode or MC_MODE_DEFAULT, "metadelay": md,
               "auto": at_ts is None,   # auto=True: 系统因窗口外自动顺延生成的预约; False=按预约的升级时间生成
               "sched": at_ts is not None}
    if plan:
        payload["plan"] = [dict(s) for s in plan]
    if at_ts is not None:
        note = (f"预约升级: {t.get('cloud')} 补丁 {t.get('fname') or ('#' + str(t.get('build')))} → "
                + "、".join(MC_ENVS[e]["name"] for e in envs) + f" · {sched_label(at)}")
    else:
        note = (f"自动顺延: {t.get('cloud')} 补丁 {t.get('fname') or ('#' + str(t.get('build')))} → "
                + "、".join(MC_ENVS[e]["name"] for e in envs))
    p = sched_add("upgrade", at, payload, note)
    jlog("mc", f"⏸ 已生成预约升级到 {sched_label(at)}" + ("(按预约升级时间)" if at_ts is not None
             else "(构建完成时不在生产窗口, 自动顺延)"), tid=tid, sid=p["id"], envs=envs)
    q = dict(p)
    q["at_label"] = sched_label(p["at"])
    return q, True


def sched_cancel_upgrade_for(tid, reason="已被手动升级取代"):
    """取消某构建任务所有等待中的「预约升级」(手动发起升级/重跑后调用, 防止到点重复升级)。返回取消条数。"""
    n = 0
    if not tid:
        return 0
    with SCHED_LOCK:
        for p in SCHED_PLANS:
            if (p.get("kind") == "upgrade" and p.get("state") == "waiting"
                    and (p.get("payload") or {}).get("tid") == tid):
                p["state"], p["result"] = "cancelled", reason
                n += 1
        if n:
            _sched_save()
            jlog("sched", f"取消该任务的等待中预约升级 {n} 条: {reason}", tid=tid)
    return n


def _tj_upd(tj, **kw):
    """把 MC 升级进度同步回构建任务行(tj 为任务 dict 副本, 按 id 找到真实任务更新)"""
    with TASK_LOCK:
        real = TASKS.get(tj.get("id") or "")
        if real is not None:
            real.update(kw)
    _mark_dirty()


def _multi_worker(mt, tj, mode, envs, targets_map, opts, metadelay=None):
    """多环境总控: 下载一次补丁, 然后顺序逐环境跑 agent(每个环境独立 MC 任务行)"""
    try:
        _mc_upd(mt, msg=f"准备补丁 → 共 {len(envs)} 个环境: {'、'.join(MC_ENVS[e]['name'] for e in envs)}")
        local, fname = download_patch(tj["job"], tj["build"])
        if not local:
            _mc_upd(mt, state="error", msg="未找到本次构建的补丁包(Jenkins appstore 目录)")
            _tj_upd(tj, mc_state="error", msg="❌ MC升级失败: 未找到本次构建的补丁包")
            return
        node = shutil.which("node")
        if not node:
            _mc_upd(mt, state="error", msg="本机未安装 Node.js, 无法执行 MC 自动化")
            _tj_upd(tj, mc_state="error", msg="❌ MC升级失败: 本机未安装 Node.js")
            return
        _tj_upd(tj, mc_state="running",
                msg="🚀 MC升级中 → " + "、".join(
                    f"{MC_ENVS[e]['name']}（{_dc_label(e, targets_map)}）" for e in envs) + "…")
        results = []
        for env in envs:
            # 每个环境建一条独立 MC 任务(复用已下载的补丁), 顺序执行; 挂在总控下便于取消联动
            try:
                sub = mc_start(tj, mode, env, targets_map.get(env) or [], opts, master=mt["id"], metadelay=metadelay)
            except Exception as e:
                # 含生产时段外被 mc_start 拒绝(RuntimeError): 记该环境失败, 剩余环境继续各自判断
                _mc_upd(mt, msg=f"{MC_ENVS[env]['name']} ✗ 发起失败: {str(e)[:200]}")
                _tj_upd(tj, msg=f"❌ MC升级({MC_ENVS[env]['name']})发起失败: {str(e)[:160]}")
                results.append(False)
                continue
            _mc_upd(sub, patch=local, fname=fname)  # 复用已下载的补丁, 不重复下载
            _mc_upd(mt, msg=f"{MC_ENVS[env]['name']} → 任务 {sub['id']}")
            while True:
                with MC_LOCK:
                    st = (MC_TASKS.get(sub["id"]) or {}).get("state")
                if st in (None, "success", "error", "cancelled"):
                    break
                time.sleep(5)
            ok = st == "success"
            results.append(ok)
            _mc_upd(mt, msg=f"{MC_ENVS[env]['name']} {'✓ 完成' if ok else '✗ 失败/出错'}")
            _tj_upd(tj, msg=f"🚀 MC升级中 → {MC_ENVS[env]['name']}（{_dc_label(env, targets_map)}）"
                            f" {'✓ 完成' if ok else '✗ 失败/出错'}")
            with MC_LOCK:
                stop_now = mt.get("cancel") or mt.get("state") == "cancelled"
            if stop_now:   # MC_LOCK 不可重入, _mc_upd 要拿同一把锁, 必须出了锁块再调
                _mc_upd(mt, state="cancelled", msg="已取消(剩余环境不再升级)")
                _tj_upd(tj, mc_state="error", msg="❌ MC升级已取消(剩余环境未升级)")
                return
        oks, total = sum(results), len(results)
        env_txt = "、".join(f"{MC_ENVS[e]['name']}（{_dc_label(e, targets_map)}）" for e in envs)
        if oks == total:
            _tj_upd(tj, mc_state="success", msg="✅ MC升级全部成功 → " + env_txt)
        elif oks:
            _tj_upd(tj, mc_state="partial", msg=f"⚠️ MC升级部分成功 ({oks}/{total})")
        else:
            _tj_upd(tj, mc_state="error", msg="❌ MC升级失败 → " + env_txt)
        # 总控 MC 记录行的状态必须跟随真实结果, 不能无条件显示"升级完成"
        if oks == total:
            _mc_upd(mt, state="success", pct=100,
                    msg=f"多环境升级全部成功: {'、'.join(envs)} (详见各环境任务行)")
        elif oks:
            _mc_upd(mt, state="partial", pct=100,
                    msg=f"多环境升级部分成功 ({oks}/{total}): {'、'.join(envs)} (详见各环境任务行)")
        else:
            _mc_upd(mt, state="error", pct=100,
                    msg=f"多环境升级失败: {'、'.join(envs)} (详见各环境任务行)")
    except Exception as e:
        _mc_upd(mt, state="error", msg=f"多环境升级异常: {e}")
        _tj_upd(tj, mc_state="error", msg=f"❌ MC升级异常: {e}")


def _dc_label(env, targets_map):
    """该环境本次升级的数据中心显示名: 有明确配置就列出, 没配置表示走 MC 默认(全部)"""
    lst = [str(x) for x in ((targets_map or {}).get(env) or [])]
    return "、".join(lst) if lst else "全部数据中心"


def job_last_build(job_name):
    """该流水线最近一次成功构建号; 查不到(没成功构建过/网络异常)返回 None。"""
    try:
        info = http_get_json(job_api({"job": job_name},
                                     "/api/json?tree=lastSuccessfulBuild%5Bnumber%5D"), timeout=20)
        return (info.get("lastSuccessfulBuild") or {}).get("number")
    except Exception:
        return None


_BT_LABEL = {"code": "仅代码", "meta": "仅元数据", "all": "全部"}


def _orig_build_params(job_name, num):
    """查原构建的 Jenkins 参数(APPNAMES/HAVEMETEDATA/HAVEJAVA), 供 MC 记录重跑重新构建用。
    返回 (apps, meta, java); 查不到返回 ([], False, True)。"""
    try:
        info = http_get_json(job_api({"job": job_name},
                                     f"/{num}/api/json?tree=actions%5Bparameters%5Bname,value%5D%5D"),
                             timeout=25)
        apps, meta, java = [], False, True
        for a in info.get("actions") or []:
            for p in a.get("parameters") or []:
                n = p.get("name")
                if n == "APPNAMES" and p.get("value"):
                    apps.append(str(p["value"]))
                elif n == "HAVEMETEDATA":
                    meta = str(p.get("value")).lower() == "true"
                elif n == "HAVEJAVA":
                    java = str(p.get("value")).lower() == "true"
        return apps, meta, java
    except Exception:
        return [], False, True


def _mc_record_apps(mt):
    """从 MC 升级记录还原当初构建的应用清单与打包内容(MC 记录重跑=重新构建要用):
    优先关联的构建任务 → 批量总控的子项 → 原构建的 Jenkins 参数。返回 (apps, meta, java)。"""
    with TASK_LOCK:
        t = TASKS.get(mt.get("tid") or "")
        if t and (t.get("apps") or (t.get("app") or "").strip()):
            return list(t.get("apps") or [t["app"]]), bool(t.get("meta")), bool(t.get("java", True))
    for b in (mt.get("batch") or []):   # 批量总控: 任一构建子项的 apps
        if b.get("apps"):
            return list(b["apps"]), bool(b.get("meta")), bool(b.get("java", True))
    job, num = mt.get("job"), mt.get("build")
    if job and num:
        apps, meta, java = _orig_build_params(job, num)
        if apps:
            return apps, meta, java
    return [], bool(mt.get("meta")), True


def _mc_record_restart(mt):
    """还原 MC 记录当初的重启方式(重跑重新构建时回放用):
    单环境记录自带快照 → 多环境总控取子记录快照 → 批量总控/都没有则按当前「自动重启」开关。
    返回 (svcrestart, svcstrategy, svcat)。"""
    if "svcrestart" in mt:   # mc_start 单环境记录: 快照就在记录上
        return (bool(mt.get("svcrestart")),
                mt.get("svcstrategy") if mt.get("svcstrategy") in (1, 2) else 1,
                str(mt.get("svcat") or "").strip())
    with MC_LOCK:
        sub = next((m for m in MC_TASKS.values()
                    if m.get("master") == mt.get("id") and "svcrestart" in m), None)
    if sub:   # 多环境总控: 子记录里存了当初的开关快照
        return (bool(sub.get("svcrestart")),
                sub.get("svcstrategy") if sub.get("svcstrategy") in (1, 2) else 1,
                str(sub.get("svcat") or "").strip())
    p = mc_prefs()   # 批量总控(统一由总控重启)/老记录: 按当前开关
    svat = str(p.get("auto_restart_at") or "").strip()
    svon = bool(p.get("auto_restart_on")) if p.get("auto_restart_on") is not None else bool(svat)
    return bool(p.get("auto_restart")), p.get("auto_restart_strategy") or 1, (svat if svon else "")


def job_last_build_for_apps(job_name, apps):
    """最近一次「恰好构建了这些应用」的成功构建号(应用集合完全一致才算, 避免拿混合补丁冒充单应用补丁)。
    Jenkins builds 列表新→旧, 命中即返回; 没有返回 None。"""
    want = set(apps)
    try:
        info = http_get_json(job_api({"job": job_name},
                                     "/api/json?tree=builds%5Bnumber,result,actions%5Bparameters%5Bname,value%5D%5D%5D%7B0,20%7D"),
                             timeout=25)
        for b in info.get("builds", []):
            if b.get("result") != "SUCCESS":
                continue
            got = []
            for a in b.get("actions") or []:
                for p in a.get("parameters") or []:
                    if p.get("name") == "APPNAMES" and p.get("value"):
                        got.append(p["value"])
            if got and set(got) == want:
                return b["number"]
    except Exception:
        pass
    return None


def mc_batch_run(items, metadelay=None, opts=None, deploy_at=None):
    """批量部署: items=[{job, cloud, env, targets, meta, build_first, apps}]。
    建一条总控任务行, 后台线程两阶段执行:
    - 阶段1 并行构建: 所有 build_first 项的构建一次性全部触发、同时跑(各构建互不相干,
      构建列表里有独立任务行, 可看进度/可取消), 省时间;
    - 阶段2 顺序部署: 按清单顺序逐项升级 —— build_first 项用阶段1出的补丁,
      普通项找最近成功补丁(指明应用时精确匹配), 一项跑完再下一项。
    metadelay: 元数据延迟生效 HH:MM(可选) —— 勾选后走「延迟部署」: 各行先只升应用仓库
    (代码白天先上, 不重启不生效), 全部发起完到点统一补跑元数据, 适合生产白天发包晚上生效;
    仅代码/仅元数据的行在 mc_start 内部自动忽略延迟(两段式只对代码+元数据有意义)。
    opts: 批量各行共用的升级选项(前端「⚙ 升级选项」保存的记忆); 未记忆的键由 agent 按各行打包内容默认。
    deploy_at: 「现在打包、到点只部署」模式(2026-12-17) —— {"at": 时间戳, "label": "今天 21:00"}。
        阶段1构建完成后【不】立即部署, 而是自动登记一条「批量部署」预约(batch_deploy)到该时刻,
        到点按这批已构建好的补丁逐项部署(不再重新构建)。
    预填草稿(模式/应用/勾环境/选数据中心/含元数据)由前端存 prefs.batch_items, 下次打开直接回填。"""
    metadelay = str(metadelay or "").strip()
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", metadelay):
        metadelay = ""
    with MC_LOCK:
        _MC_SEQ[0] += 1
        mid = "mc%d" % _MC_SEQ[0]
        envs = list(dict.fromkeys(it["env"] for it in items))   # 去重保序: 总控取消时联动子任务
        mt = {"id": mid, "seq": _MC_SEQ[0], "cloud": "🚀 批量部署",
              "job": "、".join(dict.fromkeys(it["job"] for it in items)),
              "build": None, "meta": any(it.get("build_first") and it.get("meta") for it in items),
              "mode": "full",
              "tid": None, "env": "", "envs": envs,
              "batch": [{"cloud": it["cloud"], "env": it["env"],
                         "targets": list(it["targets"]), "meta": bool(it["meta"]),
                         "btype": it.get("btype") or ("all" if it.get("meta") else "code"),
                         "java": bool(it.get("java", True)),
                         "build_first": bool(it.get("build_first")),
                         "build": it.get("build"),
                         "apps": list(it.get("apps") or [])} for it in items],
              "targets": [], "opts": {}, "metadelay": metadelay,
              "deploy_at": deploy_at if isinstance(deploy_at, dict) else None,
              "state": "preparing", "pct": 0, "last_msg": "", "logs": [],
              "fname": None, "patch": None, "cancel": False,
              "started": time.strftime("%m-%d %H:%M:%S")}
        MC_TASKS[mid] = mt
    _opts = {str(k): bool(v) for k, v in opts.items()} if isinstance(opts, dict) else {}
    threading.Thread(target=_batch_worker, args=(mt, items, metadelay, _opts), daemon=True).start()
    jlog("batch", f"发起批量部署: {len(items)} 项" + (f"(元数据延迟 {metadelay})" if metadelay else ""),
         mid=mid, metadelay=metadelay or None,
         items=[{"cloud": it["cloud"], "env": it["env"], "targets": it["targets"],
                 "apps": it.get("apps") or [], "btype": it.get("btype"),
                 "build_first": bool(it.get("build_first"))} for it in items])
    return mt


def _batch_wait_env(mt, env, ename):
    """等目标环境空闲(同一环境不允许并发升级), 最多 30 分钟。返回 True=可以继续。"""
    deadline = time.time() + 1800
    while time.time() < deadline:
        if mt.get("cancel") or mt.get("state") == "cancelled":
            _mc_upd(mt, state="cancelled", msg="已取消(剩余项不再部署)")
            return False
        if not _env_busy(env):
            return True
        time.sleep(10)
    _mc_upd(mt, msg=f"{ename} 长时间被占用")
    return False


def _batch_build_all(mt, bf_items):
    """批量「并行构建阶段」: 所有 build_first 项的构建一次性全部触发(各构建互不相干,
    并行跑省时间), 每 3s 轮询把每个构建的进度汇总透传到总控行, 等全部到终态。
    有构建失败自动重试 BUILD_RETRY 次(每次重新触发一个新构建), 重试仍失败该项标记
    None(部署阶段跳过, 不影响其它项)。bf_items=[(idx, it)]。
    返回 {idx: 构建任务dict t} 与 {idx: 构建dict(成功)或None};
    总控取消 → 联动取消全部仍在跑的构建并返回 None。"""
    tasks, done = {}, {}
    cancelled = set()   # 2026-12-22: 用户主动取消的构建项 —— 不自动重试、不部署(取消=停)。
    # 背景: 用户取消单项构建后, 旧逻辑把 state=cancelled 当成"构建失败"计入 fails → 自动重试冒出新构建,
    # 新构建成功又触发 MC 部署, 违背"取消=停"预期(2026-12-22 14:02 实测: 取消后 #27 重试并升级到 151)。
    bf_map = dict(bf_items)   # idx -> it
    for idx, it in bf_items:
        apps = [a for a in (it.get("apps") or []) if a]
        # batch_mid 必须带: 第一波构建不标的话, 构建成功时 maybe_auto_mc 会抢跑自动升级,
        # 批量总控随后又按清单部署一遍 → 同一补丁重复升级(2026-11-13 16:44 实测复现)
        tasks[idx] = new_task(it["cloud"], {"job": it["job"], "cnname": it["cloud"]},
                              apps, bool(it.get("meta")), java=bool(it.get("java", True)),
                              batch_mid=mt["id"])
    parts = []
    for _, it in bf_items:
        bt = _BT_LABEL.get(it.get("btype") or ("all" if it.get("meta") else "code"), "全部")
        parts.append(f"{it['cloud']}[{','.join(it.get('apps') or [])}]（{bt}）")
    _mc_upd(mt, msg=f"🔨 并行构建阶段: 同时触发 {len(bf_items)} 个构建（"
                    + "、".join(parts)
                    + "）, 构建任务见上方列表, 全部构建完成后开始逐项部署")

    def _spawn(idx, attempt):
        it = bf_map[idx]
        apps = [a for a in (it.get("apps") or []) if a]
        # batch_mid: 标记为批量部署的构建任务 —— 构建成功后不走「自动升级MC」(由批量总控自己部署)
        tasks[idx] = new_task(it["cloud"], {"job": it["job"], "cnname": it["cloud"]},
                              apps, bool(it.get("meta")), java=bool(it.get("java", True)),
                              batch_mid=mt["id"])

    # 构建阶段总超时: 防某个构建任务中途被「清理已结束」删掉后 TASKS.get() 恒空 →
    # st=None 永远不算终态 → 死循环卡住整批(2026-12-14 实测: 用户 clear 掉已取消的构建后批量永远"进行中")。
    WAVE_TIMEOUT = 3600   # 1 小时兜底(正常构建几分钟); 到点仍未终态的项按失败处理, 让部署阶段继续走
    wave_deadline = time.time() + WAVE_TIMEOUT
    lost = set()   # 构建任务被外部清理/状态丢失的项: 按失败跳过, 且不自动重试(防与用户手动重跑撞车重复升级)

    def _wait_wave(idxs, attempt):
        """等一批构建到终态(总控取消 → 联动取消并返回 False)。
        构建任务中途被删(如用户点了「清理已结束」)视为该项失败, 不当成"还在跑"死等。"""
        while True:
            if mt.get("cancel") or mt.get("state") == "cancelled":
                for t in tasks.values():
                    cancel_task(t["id"])
                _mc_upd(mt, state="cancelled", msg="已取消(全部构建已中止, 不再部署)")
                return False
            timed_out = time.time() >= wave_deadline
            still, parts = [], []
            for idx in idxs:
                it = bf_map[idx]
                with TASK_LOCK:
                    bt = dict(TASKS.get(tasks[idx]["id"]) or {})
                st = bt.get("state")
                if st == "cancelled":
                    # 用户主动取消构建(非总控取消): 记录并跳过, 绝不重试、绝不部署
                    cancelled.add(idx)
                    with MC_LOCK:
                        mt.setdefault("_cancelled_idx", []).append(idx)
                    done[idx] = None
                elif st in ("success", "failed", "error"):
                    done[idx] = bt if (st == "success" and bt.get("build")) else None
                elif timed_out or st is None or st == "":
                    # 兜底到时 / 任务对象已从 TASKS 消失(被「清理已结束」清掉): 标记失败且不再重试,
                    # 否则重试会重新构建、与用户手动重跑撞车导致同一应用部署两遍
                    done[idx] = None
                    lost.add(idx)
                    _mc_upd(mt, msg=f"⚠️ {it['cloud']} 的构建任务已丢失(可能被清理), 跳过该项(不自动重试, 如需部署请手动重跑)")
                else:
                    still.append(idx)
                    p = []
                    if st == "building":
                        if bt.get("build"):
                            p.append(f"#{bt['build']}")
                        if bt.get("pct") is not None:
                            p.append(f"{bt['pct']}%")
                        if bt.get("stage"):
                            p.append(bt["stage"])
                    elif st == "queued":
                        p.append("排队中")
                    if p:
                        parts.append(f"{it['cloud']} " + " ".join(p))
            if parts and still:
                with MC_LOCK:   # 进度透传只刷 last_msg(不进日志)
                    mt["last_msg"] = "🔨 并行构建" + (f"(重试{attempt})" if attempt else "") + ": " + " · ".join(parts)
            if not still:
                return True
            time.sleep(3)

    pending = [idx for idx, _ in bf_items]
    attempt = 0
    while True:
        if not _wait_wave(pending, attempt):
            return None, None
        # lost 项(构建被清理)不重试: 重试会重建、与用户手动重跑撞车造成重复部署; 直接留给部署阶段跳过
        # 取消的项绝不重试: 用户已明确取消, 重试冒出新构建并部署违背"取消=停"预期
        fails = [idx for idx in pending if not done.get(idx) and idx not in lost and idx not in cancelled]
        if not fails:
            break
        if attempt >= BUILD_RETRY:
            _mc_upd(mt, msg=f"🔨 构建重试已达上限({BUILD_RETRY}次): "
                            + "、".join(bf_map[i]['cloud'] for i in fails) + " 仍失败, 部署阶段将跳过这些项")
            break
        attempt += 1
        why = []
        for i in fails:
            lm = str((TASKS.get(tasks[i]["id"]) or {}).get("last_msg") or "构建失败")[:80]
            why.append(f"{bf_map[i]['cloud']}({lm})")
        _mc_upd(mt, msg=f"🔨 {len(fails)} 个构建失败, 自动重试(第{attempt}/{BUILD_RETRY}次): " + "、".join(why))
        jlog("batch", f"构建失败自动重试 第{attempt}/{BUILD_RETRY}次", mid=mt.get("id"),
             fails=[{"cloud": bf_map[i]["cloud"], "env": bf_map[i]["env"],
                     "apps": bf_map[i].get("apps"), "reason": why[n]} for n, i in enumerate(fails)])
        for idx in fails:
            done.pop(idx, None)
            _spawn(idx, attempt)
        pending = fails
    oks = [idx for idx, b in done.items() if b]
    _mc_upd(mt, msg=f"🔨 构建阶段结束: {len(oks)}/{len(bf_items)} 成功"
                    + (f"（{', '.join('#' + str(done[i]['build']) + ' ' + bf_map[i]['cloud'] for i in oks)}）" if oks else ", 全部未成功"))
    return tasks, done


def _batch_env_restart(mt, env, dones):
    """批量同一环境的所有项都部署完后的统一重启: 实时读主面板开关(升级过程中改了也生效)。
    dones=[(子任务id, cloud, ok)]。按「云→服务」映射去重, 每个服务只重启一次;
    有映射的取该项任一成功子任务走 mc_svc_manual(预约/立即/方式都按当前偏好)。
    2026-12-14 生产重启放开: 生产与测试一样按开关统一重启; 仅总开关关闭时跳过。"""
    ename = MC_ENVS[env]["name"]
    if not PROD_SVC_RESTART and is_prod_env(env):
        _mc_upd(mt, msg=f"🔁 {ename}: 生产服务重启已被管理员关闭, 请人工到服务平台重启")
        return
    p = mc_prefs()   # 关键: 此刻才读开关 —— 批量没跑完之前取消勾选"自动重启"就不会触发
    if not p.get("auto_restart"):
        _mc_upd(mt, msg=f"🔁 {ename}: 全部数据中心部署完, 但「自动重启服务」当时已关闭, 不触发重启(可手动重启)")
        return
    strategy = p.get("auto_restart_strategy")
    svon = p.get("auto_restart_on")
    svon = bool(p.get("auto_restart_at")) if svon is None else bool(svon)
    svcat = str(p.get("auto_restart_at") or "").strip() if svon else ""
    # 该环境部署成功过的云 → 服务(按服务名去重, 不同云/同云多服务都可能映射同一服务)
    seen, miss = {}, []
    for sid, cloud, ok in dones:
        if not ok:
            continue
        svcs = svc_for_cloud(cloud, env)
        if not svcs:
            miss.append((sid, cloud))
            continue
        for svc in svcs:
            if svc not in seen:
                seen[svc] = (sid, cloud)
    # 2026-12-24: 开启「未映射云默认重启全部 mservice」后, 全部 mservice 已包含显式映射的服务,
    # 因此只挑一个未映射云的成功子任务发一次 mc_svc_manual(它内部同样走兜底), 避免重复下发
    if miss:
        if svc_fallback_enabled():
            seen = {"__DEFAULT_ALL_MSERVICE__": miss[0]}
            _mc_upd(mt, msg=f"⚠ {ename}: 「{miss[0][1]}」等 {len(miss)} 朵云未维护服务映射, 按兜底规则统一重启本环境全部 mservice")
        else:
            for sid, cloud in miss:
                _mc_upd(mt, msg=f"⚠ {ename}: 「{cloud}」没有维护服务映射, 该云不自动重启(请手动)")
    if not seen:
        _mc_upd(mt, msg=f"🔁 {ename}: 没有部署成功的项(或都没有服务映射), 不重启")
        return
    for svc, (sid, cloud) in seen.items():
        label = "全部 mservice（兜底）" if svc == "__DEFAULT_ALL_MSERVICE__" else svc
        # 重启记录挂在该服务第一个成功子任务名下, 先写一条说明避免误读成"升级一个重启一个"
        st = MC_TASKS.get(sid)
        if st:
            _mc_upd(st, msg=f"🔁 {ename}: 本环境全部数据中心已部署完, 按金蝶流程统一重启一次服务"
                            f"(mservice 是集群级服务, 一次重启对本环境所有数据中心生效)")
        ok2, err = mc_svc_manual(sid, at=svcat, strategy=strategy)
        if ok2:
            _mc_upd(mt, msg=(f"🔁 {ename}: 所有数据中心部署完 → 已{'预约 ' + svcat + ' ' if svcat else ''}重启 "
                             f"{label}（{cloud}）{' · ' + ('滚动' if strategy == 1 else '快速') + '重启' if strategy in (1, 2) else ''}"))
        else:
            _mc_upd(mt, msg=f"⚠ {ename}: {label} 重启下发失败: {err}(请到容器平台面板手动重启)")


def _batch_deploy_delayed(mt, items, btasks, bdone, metadelay, results, env_dones, _bres_sync, opts=None):
    """批量「元数据延迟生效」部署。与普通模式的区别:
    - 每项发起后【不阻塞等待终态】—— 若仍逐项等, 第一项会卡到预约时间,
      后面各项失去「白天先上代码」的意义;
    - 各项先只升应用仓库(全局升级槽保证 MC 操作逐项串行), 发起完统一等终态,
      各子任务自己到点补跑元数据(_mc_wait_metadelay 等待不占升级槽);
    - 不做「等环境空闲」: 等预约时间的子任务会把环境占住, 并发防护由全局升级槽兜底;
    - 全部到终态后按环境分组, 仍走「同环境全部项完成统一重启一次」(生产被 _batch_env_restart 拦截)。"""
    _opts = {str(k): bool(v) for k, v in (opts or {}).items()}

    def _item_opts(it):
        # 前端没带明确选项 => 每项按自己打包内容档位取「⚙ 升级参数」保存的默认模板
        return _opts if _opts else mc_default_opts(bool(it.get("java", True)), bool(it.get("meta")))

    total = len(items)
    subs = []   # (idx, it, 子任务dict, 构建任务dict或None)
    for idx, it in enumerate(items, 1):
        if mt.get("cancel") or mt.get("state") == "cancelled":
            _mc_upd(mt, state="cancelled", msg="已取消(剩余项不再部署)")
            return
        env = it["env"]
        ename = MC_ENVS[env]["name"]
        bt, t = None, None
        if it.get("build_first"):
            bt = bdone.get(idx)
            if not bt:
                _sm = "已取消, 跳过部署" if idx in (mt.get("_cancelled_idx") or []) else "构建未成功, 跳过部署"
                results.append((f"{it['cloud']}→{ename}", False, _sm))
                _bres_sync()
                _mc_upd(mt, msg=f"[{idx}/{total}] ✗ {it['cloud']}: {_sm}")
                continue
            t = btasks[idx]
            _tj_upd(t, mc_state="queued", msg="构建成功 · 批量部署: 开始 MC 升级(元数据延迟)")
            tj = t
        else:
            apps = [a for a in (it.get("apps") or []) if a]
            build = (it.get("build") or job_last_build_for_apps(it["job"], apps) if apps
                     else (it.get("build") or job_last_build(it["job"])))
            if not build:
                why = (f"没有「恰好只构建 {','.join(apps)}」的成功构建(可在该项改用「构建后部署」)"
                       if apps else "找不到最近一次成功构建")
                _mc_upd(mt, msg=f"[{idx}/{total}] ✗ {it['cloud']}: {why}, 跳过")
                results.append((f"{it['cloud']}→{ename}", False, why))
                _bres_sync()
                continue
            tj = {"id": "", "job": it["job"], "build": build, "cloud": it["cloud"],
                  "meta": bool(it.get("meta")), "java": bool(it.get("java", True)),
                  "apps": list(apps)}
        try:
            sub = mc_start(tj, "full", env, it["targets"], dict(_item_opts(it)), svcrestart=False,
                           master=mt["id"], metadelay=metadelay)
        except Exception as e:
            results.append((f"{it['cloud']}→{ename}", False, f"发起失败: {str(e)[:160]}"))
            _bres_sync()
            _mc_upd(mt, msg=f"[{idx}/{total}] ✗ {it['cloud']} → {ename}: 发起失败 {e}")
            continue
        subs.append((idx, it, sub, t))
        _mc_upd(mt, msg=f"[{idx}/{total}] 🔔 {it['cloud']} → {ename}（{'、'.join(it['targets']) or '全部数据中心'}）"
                        f"已发起, 先只升应用仓库, 元数据 {metadelay} 补跑")
    _bres_sync()
    if not subs:
        return
    _mc_upd(mt, msg=f"⏰ {len(subs)} 项应用仓库升级已全部排队, 各项到 {metadelay} 后自动补跑元数据(数据中心升级+元数据重建)…")
    # 统一等全部子任务到终态(点总控「取消」会联动取消子任务, 这里轮询时一并退出)
    while True:
        if mt.get("cancel") or mt.get("state") == "cancelled":
            return
        with MC_LOCK:
            sts = [(MC_TASKS.get(sub["id"]) or {}).get("state") for _, _, sub, _ in subs]
        if all(st in (None, "success", "error", "cancelled", "partial") for st in sts):
            break
        done_n = sum(1 for st in sts if st in (None, "success", "error", "cancelled", "partial"))
        _mc_upd(mt, msg=f"⏳ 元数据延迟部署({metadelay}): 已结束 {done_n}/{len(subs)} 项, 等待到点补跑…")
        time.sleep(5)
    for (idx, it, sub, t), st in zip(subs, sts):
        env = it["env"]
        ename = MC_ENVS[env]["name"]
        ok = st == "success"
        if t:
            _tj_upd(t, mc_state=st if st != "success" else "success",
                    msg=f"MC升级{'成功' if ok else '未成功(' + str(st) + ')'} · 批量部署第 {idx} 项(元数据延迟)")
        results.append((f"{it['cloud']}→{ename}", ok,
                        f"MC升级{'成功' if ok else '未成功(' + str(st) + ')'}(元数据延迟 {metadelay})"))
        env_dones.setdefault(env, []).append((sub["id"], it["cloud"], ok))
    _bres_sync()
    for env in dict.fromkeys(it["env"] for _, it, _, _ in subs):
        if env_dones.get(env):
            _batch_env_restart(mt, env, env_dones[env])


def _defer_item(it, build, fname=None):
    """构造「批量部署」预约里的一项(2026-12-17): build_first=False + 固定当时构建出的补丁号 build,
    到点按这个补丁部署, 不会再去找最新构建(防到点前别人又构建了新包被误部署)。"""
    try:
        bno = int(build)
    except Exception:
        bno = build
    return {"job": it["job"], "cloud": it.get("cloud") or it["job"], "env": it["env"],
            "targets": list(it.get("targets") or []),
            "btype": it.get("btype") or ("all" if it.get("meta") else "code"),
            "meta": bool(it.get("meta")), "java": bool(it.get("java", True)),
            "build_first": False, "apps": list(it.get("apps") or []),
            "build": bno, "fname": fname or ""}


def _batch_deploy_hold(mt, def_items, metadelay="", opts=None, at_ts=None, auto=False):
    """登记一条「批量部署」预约(kind=batch_deploy): 到点用已构建好的补丁批量部署(不再重新构建)。
    at_ts 不传 = 下一个生产允许窗口开始时刻(窗口外自动顺延); auto=True 表示系统自动顺延生成。
    已有同源(src_mid)等待中的批量部署预约则不重复创建。返回预约 dict(含 at_label) 或 None。"""
    if not def_items:
        return None
    with SCHED_LOCK:
        for p in SCHED_PLANS:
            if (p.get("kind") == "batch_deploy" and p.get("state") == "waiting"
                    and (p.get("payload") or {}).get("src_mid") == mt.get("id")):
                q = dict(p)
                q["at_label"] = sched_label(p["at"])
                return q
    at = int(at_ts or next_prod_window_ts())
    if at <= int(time.time()) + 5:
        # 构建耗时超出预定的部署时刻(如 20:50 才开始打包、21:00 才打完): 已过点 → 窗口内则稍后立即部署,
        # 已出窗则顺延到下一个允许窗口(生产); 测试环境 15 秒后部署
        _now = int(time.time())
        _hms = time.strftime("%H:%M", time.localtime(_now))
        if any(is_prod_env(it.get("env")) for it in def_items) and not _in_prod_window(_hms):
            at = next_prod_window_ts()
        else:
            at = _now + 15
    md = str(metadelay or "").strip()
    if md and any(is_prod_env(it.get("env")) for it in def_items) and not _in_prod_window(md):
        jlog("batch", f"批量部署预约: 元数据延迟时刻 {md} 不在窗口内, 已忽略延迟(到点整体部署)", mid=mt.get("id"))
        md = ""
    payload = {"items": def_items, "metadelay": md,
               "opts": {str(k): bool(v) for k, v in (opts or {}).items()},
               "auto": bool(auto), "src_mid": mt.get("id")}
    note = "批量部署 " + "、".join(f"{it.get('cloud')}→{MC_ENVS.get(it.get('env'), {}).get('name', it.get('env'))}"
                                  for it in def_items)
    p = sched_add("batch_deploy", at, payload, note)
    jlog("batch", f"⏸ 已登记批量部署预约 → {sched_label(at)}: {note}", mid=mt.get("id"), sid=p["id"],
         auto=bool(auto), items=[{"cloud": it.get("cloud"), "env": it.get("env"),
                                  "build": it.get("build"), "fname": it.get("fname")} for it in def_items])
    q = dict(p)
    q["at_label"] = sched_label(at)
    return q


def _batch_worker(mt, items, metadelay=None, opts=None):
    """批量部署总控, 两阶段执行:
    阶段1 并行构建: 所有「构建后部署」项的构建一次性全部触发、同时跑(各构建互不相干),
      总控行汇总透传每个构建的进度; 有构建失败不中断, 只跳过对应项的部署。
    阶段2 部署: 按清单顺序逐项升级 —— build_first 项直接用阶段1出的补丁,
      普通项找最近成功补丁(指明应用时精确匹配)。
      普通模式(未勾元数据延迟): 顺序阻塞, 一项跑完再下一项, 同一环境不允许并发升级;
      延迟模式(metadelay=HH:MM): 各项先只升应用仓库、发起后不阻塞, 到点统一补跑元数据。
    opts: 批量各行共用的升级选项(前端明确传来的), 传给每个 mc_start; 没传时每项按打包内容档位取默认模板。
    每项的 MC 升级不自带重启(svcrestart=False); 同一环境的所有项全部部署完后,
    统一重启该环境对应服务一次(实时读「自动重启」开关, 中途取消勾选即不触发)。
    点总控行的「取消」: 构建阶段联动取消全部构建; 部署阶段联动取消进行中的子任务并停止后续项。
    点【子任务行】的「取消」: 只停这一项(该项记失败并跳过), 总控继续部署后面的项, 不受影响。"""
    _opts = {str(k): bool(v) for k, v in (opts or {}).items()}

    def _item_opts(it):
        # 前端没带明确选项 => 每项按自己打包内容档位取「⚙ 升级参数」保存的默认模板
        return _opts if _opts else mc_default_opts(bool(it.get("java", True)), bool(it.get("meta")))

    total = len(items)
    try:
        node = shutil.which("node")
        if not node:
            _mc_upd(mt, state="error", msg="本机未安装 Node.js, 无法执行 MC 自动化")
            return
        _mc_upd(mt, msg=f"批量部署开始 → 共 {total} 项: " + "；".join(
            (f"🔨{it['cloud']}[{','.join(it.get('apps') or [])}]→{MC_ENVS[it['env']]['name']}"
             if it.get("build_first") else
             f"{it['cloud']}{'[' + ','.join(it.get('apps') or []) + ']' if it.get('apps') else ''}→{MC_ENVS[it['env']]['name']}")
            + f"（{'、'.join(it['targets']) or '全部数据中心'}）" for it in items))
        # ---- 阶段1: 并行构建所有 build_first 项 ----
        bf_items = [(idx, it) for idx, it in enumerate(items, 1) if it.get("build_first")]
        btasks, bdone = {}, {}
        if bf_items:
            btasks, bdone = _batch_build_all(mt, bf_items)
            if btasks is None:   # 已取消
                return
        # ---- 阶段1.5: 「现在打包、到点只部署」模式 ----
        # 构建已完成, 此刻不部署: 把这次构建出的补丁(固定 build 号)登记成一条「批量部署」预约,
        # 到点由调度器按这批补丁逐项部署(不重新构建); 本总控到此结束(状态 wait=待预约部署)
        _dep = mt.get("deploy_at") if isinstance(mt.get("deploy_at"), dict) else None
        if _dep:
            _dits = []
            for idx, it in enumerate(items, 1):
                if it.get("build_first"):
                    bt = bdone.get(idx)
                    if bt:
                        _dits.append(_defer_item(it, bt["build"], bt.get("fname")))
                else:
                    apps_ = [a for a in (it.get("apps") or []) if a]
                    b_ = it.get("build") or (job_last_build_for_apps(it["job"], apps_) if apps_
                                             else job_last_build(it["job"]))
                    if b_:
                        _dits.append(_defer_item(it, b_))
            if not _dits:
                _mc_upd(mt, state="error", pct=100, msg="批量打包全部失败, 没有可预约部署的补丁")
                return
            _bad = total - len(_dits)
            _sp = _batch_deploy_hold(mt, _dits, metadelay or "", _opts, at_ts=_dep.get("at"), auto=False)
            with MC_LOCK:
                mt["deploy_sched_id"] = _sp["id"] if _sp else None
            for idx, it in enumerate(items, 1):
                if it.get("build_first") and bdone.get(idx) and btasks.get(idx):
                    _tj_upd(btasks[idx], mc_state="wait",
                            msg=f"📦 打包成功 · 已预约批量部署 {_sp['at_label']}（到点自动部署, 不再重新构建）")
            _mc_upd(mt, state="wait", pct=100,
                    msg=(f"📦 批量打包完成 {len(_dits)}/{total} 项" + (f"（失败 {_bad} 项, 不参与部署）" if _bad else "")
                         + f" · 已预约批量部署 {_sp['at_label']}（到点按这批补丁逐项部署, 不再重新构建；"
                           f"可在「⏰ 预约任务」改期 / 取消 / 立即开始）"))
            return
        # ---- 阶段2: 部署 ----
        env_dones = {}   # env -> [(子任务id, cloud, ok)]
        results = []   # (cloud→env, ok, 说明)
        defer_list = []   # 窗口外未部署的生产项: (idx, 带 build 号的部署项) → 本批跑完统一登记「批量部署」预约
        _sp_at = ""

        def _bres_sync():
            """把每项结果同步到总控记录(mt["batch_res"]), 前端详情/清单徽章用"""
            with MC_LOCK:
                mt["batch_res"] = [{"n": n, "ok": ok, "msg": m} for n, ok, m in results]
                _MC_DIRTY.set()

        def _skip_msg(idx):
            """未部署原因: 用户主动取消的项显示"已取消", 其余(构建失败)显示"构建未成功" """
            return "已取消, 跳过部署" if idx in (mt.get("_cancelled_idx") or []) else "构建未成功, 跳过部署"
        if metadelay:
            # 延迟模式: 各项先只升应用仓库(发起后不阻塞), 到点统一补跑元数据
            _batch_deploy_delayed(mt, items, btasks, bdone, metadelay, results, env_dones, _bres_sync, _opts)
            if mt.get("cancel") or mt.get("state") == "cancelled":
                return
        else:
            env_left = {}   # env -> 该环境剩余项数(用于"全部部署完统一重启")
            for it in items:
                env_left[it["env"]] = env_left.get(it["env"], 0) + 1
            for idx, it in enumerate(items, 1):
                env = it["env"]
                ename = MC_ENVS[env]["name"]
                if mt.get("cancel") or mt.get("state") == "cancelled":
                    _mc_upd(mt, state="cancelled", msg="已取消(剩余项不再部署)")
                    return
                _wok, _werr = prod_write_allowed([env])
                if not _wok:
                    # 2026-12-17 调整: 跑制品(构建)随时可跑, 生产部署必须在窗口内 → 窗口外的生产项先不部署,
                    # 收进 defer_list; 本批结束后统一自动顺延登记一条「批量部署」预约到下一个允许窗口
                    # (11:45 / 21:00), 到点按这次构建出的补丁部署, 不用手动一个个预约
                    _di = None
                    if it.get("build_first"):
                        _bt = bdone.get(idx)
                        if _bt:
                            _di = _defer_item(it, _bt["build"], _bt.get("fname"))
                    else:
                        _apps = [a for a in (it.get("apps") or []) if a]
                        _b = it.get("build") or (job_last_build_for_apps(it["job"], _apps) if _apps
                                                 else job_last_build(it["job"]))
                        if _b:
                            _di = _defer_item(it, _b)
                    if _di:
                        defer_list.append((idx, _di))
                        jlog("mc", "⏸ 批量部署暂缓: 生产操作时段外, 待统一顺延预约", mid=mt.get("id"), env=env,
                             cloud=it.get("cloud"), build=_di.get("build"), reason=_werr)
                    else:
                        _sm = _skip_msg(idx)
                        results.append((f"{it['cloud']}→{ename}", False, _sm))
                        _bres_sync()
                        _mc_upd(mt, msg=f"[{idx}/{total}] ✗ {it['cloud']}: {_sm}")
                    env_left[env] -= 1
                    if env_left[env] <= 0 and env_dones.get(env):
                        _batch_env_restart(mt, env, env_dones[env])
                    continue
                # 等目标环境空闲(同一环境不允许并发升级), 最多 30 分钟
                if not _batch_wait_env(mt, env, ename):
                    return
                sub = None
                if it.get("build_first"):
                    bt = bdone.get(idx)
                    if not bt:
                        _sm = _skip_msg(idx)
                        results.append((f"{it['cloud']}→{ename}", False, _sm))
                        _bres_sync()
                        _mc_upd(mt, msg=f"[{idx}/{total}] ✗ {it['cloud']}: {_sm}")
                    else:
                        t = btasks[idx]
                        _tj_upd(t, mc_state="queued", msg="构建成功 · 批量部署: 开始 MC 升级")
                        _mc_upd(mt, msg=f"[{idx}/{total}] ✅ {it['cloud']} 构建完成 #{bt['build']}"
                                        f"（{bt.get('fname') or '补丁'}）, 开始部署 → {ename}"
                                        f"（{'、'.join(it['targets']) or '全部数据中心'}）")
                        sub = mc_start(t, "full", env, it["targets"], dict(_item_opts(it)), svcrestart=False, master=mt["id"])
                        while True:
                            with MC_LOCK:
                                mst = (MC_TASKS.get(sub["id"]) or {}).get("state")
                            if mst in (None, "success", "error", "cancelled", "partial"):
                                break
                            time.sleep(5)
                        ok = mst == "success"
                        _tj_upd(t, mc_state=mst if mst != "success" else "success",
                                msg=f"MC升级{'成功' if ok else '未成功(' + str(mst) + ')'} · 批量部署第 {idx} 项")
                        results.append((f"{it['cloud']}→{ename}", ok,
                                        f"构建 #{bt['build']} · MC升级{'成功' if ok else '未成功(' + str(mst) + ')'}"))
                        _bres_sync()
                        _mc_upd(mt, msg=f"[{idx}/{total}] {it['cloud']} → {ename} {'✓ 完成' if ok else '✗ 失败/出错'}")
                else:
                    apps = [a for a in (it.get("apps") or []) if a]
                    # 用已有补丁: 预约批量部署带固定 build 号(用当初的补丁, 防被新构建顶掉);
                    # 否则指明了应用 → 找"恰好只构建了这些应用"的构建(不会拿混合补丁冒充)
                    build = (it.get("build") or job_last_build_for_apps(it["job"], apps) if apps
                             else (it.get("build") or job_last_build(it["job"])))
                    if not build:
                        why = (f"没有「恰好只构建 {','.join(apps)}」的成功构建(可在该项改用「构建后部署」)"
                               if apps else "找不到最近一次成功构建")
                        _mc_upd(mt, msg=f"[{idx}/{total}] ✗ {it['cloud']}: {why}, 跳过")
                        results.append((f"{it['cloud']}→{ename}", False, why))
                        _bres_sync()
                    else:
                        tj = {"id": "", "job": it["job"], "build": build, "cloud": it["cloud"],
                              "meta": bool(it.get("meta")), "java": bool(it.get("java", True)),
                              "apps": list(apps)}
                        _mc_upd(mt, msg=f"[{idx}/{total}] {it['cloud']}{'[' + ','.join(apps) + ']' if apps else ''} → {ename}"
                                        f"（{'、'.join(it['targets']) or '全部数据中心'}）· 用构建 #{build} 开始部署…")
                        # svcrestart=False: 单项不重启, 等该环境全部项部署完由 _batch_env_restart 统一重启
                        sub = mc_start(tj, "full", env, it["targets"], dict(_item_opts(it)), svcrestart=False, master=mt["id"])
                        while True:
                            with MC_LOCK:
                                st = (MC_TASKS.get(sub["id"]) or {}).get("state")
                            if st in (None, "success", "error", "cancelled", "partial"):
                                break
                            time.sleep(5)
                        ok = st == "success"
                        results.append((f"{it['cloud']}→{ename}", ok,
                                        f"用构建 #{build} · MC升级{'成功' if ok else '未成功(' + str(st) + ')'}"))
                        _bres_sync()
                        _mc_upd(mt, msg=f"[{idx}/{total}] {it['cloud']} → {ename} {'✓ 完成' if ok else '✗ 失败/出错'}")
                env_left[env] -= 1
                if sub:
                    env_dones.setdefault(env, []).append((sub["id"], it["cloud"],
                                                          (MC_TASKS.get(sub["id"]) or {}).get("state") == "success"))
                if env_left[env] <= 0 and env_dones.get(env):
                    _batch_env_restart(mt, env, env_dones[env])
        # 窗口外未部署的生产项: 统一自动顺延登记一条「批量部署」预约(下一个允许窗口开始: 11:45 / 21:00)
        if defer_list:
            _dits = [x[1] for x in defer_list]
            _sp = _batch_deploy_hold(mt, _dits, metadelay or "", _opts, at_ts=None, auto=True)
            _sp_at = (_sp or {}).get("at_label", "")
            for idx, _di in defer_list:
                _btask = btasks.get(idx)
                if _btask:
                    _tj_upd(_btask, mc_state="wait",
                            msg=f"⏸ 构建成功 · 当前不能升级生产（窗口外）；已自动预约批量部署 {_sp_at}，到点自动部署（不再重构建）")
                results.append((f"{_di['cloud']}→{MC_ENVS[_di['env']]['name']}", False,
                                f"⏸ 窗口外未部署, 已自动预约批量部署 {_sp_at}"))
            _bres_sync()
            _mc_upd(mt, msg=f"⏸ {len(_dits)} 个生产项窗口外未部署 → 已自动预约批量部署 {_sp_at}"
                            f"（到点自动按这批补丁部署, 可在「⏰ 预约任务」改期 / 取消 / 立即开始）")
        oks = sum(1 for _, ok, _ in results if ok)
        _bres_sync()
        _done_total = total - len(defer_list)
        if defer_list and oks == _done_total:
            _mc_upd(mt, state="wait", pct=100,
                    msg=f"批量部署完成 {oks} 项；{len(defer_list)} 个生产项窗口外 → 已自动预约批量部署 {_sp_at}（到点自动执行）")
        elif defer_list:
            _mc_upd(mt, state="partial", pct=100,
                    msg=f"批量部署: {oks}/{_done_total} 成功; {len(defer_list)} 个生产项窗口外已自动预约批量部署 {_sp_at}: "
                        + "；".join(f"{n}{'✓' if ok else '✗'}" for n, ok, _ in results))
        elif oks == total:
            _mc_upd(mt, state="success", pct=100, msg=f"批量部署全部完成 ({oks}/{total})")
        elif oks:
            _mc_upd(mt, state="partial", pct=100,
                    msg=f"批量部署部分成功 ({oks}/{total}): " + "；".join(
                        f"{n}{'✓' if ok else '✗'}" for n, ok, _ in results))
        else:
            _mc_upd(mt, state="error", pct=100, msg=f"批量部署全部失败 ({oks}/{total})")
    except Exception as e:
        _mc_upd(mt, state="error", msg=f"批量部署异常: {e}")


def mc_run_sequence(t, envs, targets_map, opts, metadelay=None):
    """按顺序逐环境发起 MC 升级(每个环境等上一个跑完, 避免同时开多个浏览器/并发升级同一环境)。
    targets_map: {环境key: [数据中心名]}; 某环境无配置 = 使用该环境 MC 默认(全部)。
    全程把进度/结果同步回构建任务行(t): mc_state=queued/running/success/partial/error。"""
    results = []   # (env, "success"/"error"/"skip", 失败信息)
    for env in envs:
        name = MC_ENVS[env]["name"]
        deadline = time.time() + 1800  # 等该环境空闲, 最多 30 分钟
        while time.time() < deadline:
            if not _env_busy(env):
                break
            time.sleep(10)
        else:
            _upd(t, mc_state="running", msg=f"⚠️ {name} 长时间被占用, 跳过自动升级")
            results.append((env, "skip", "环境长时间被占用"))
            continue
        targets = [str(x) for x in (targets_map.get(env) or [])]
        try:
            mt = mc_start(t, "full", env, targets, opts, metadelay=metadelay)
        except Exception as e:
            _upd(t, mc_state="running", msg=f"❌ 自动升级MC({name})发起失败: {e}")
            results.append((env, "error", str(e)[:120]))
            continue
        _upd(t, mc_state="running", msg=f"🚀 MC升级中 → {name}（{_dc_label(env, targets_map)}）…")
        last_pct = -1
        while True:  # 等本环境升级结束再处理下一个, 期间把进度同步回任务行
            with MC_LOCK:
                m = MC_TASKS.get(mt["id"]) or {}
                st, pct, mmsg = m.get("state"), int(m.get("pct") or 0), (m.get("last_msg") or "")
            if st in (None, "success", "error", "cancelled"):
                break
            if pct != last_pct:
                last_pct = pct
                _upd(t, mc_state="running", msg=f"🚀 MC升级中 → {name} ({pct}%)")
            time.sleep(5)
        if st == "success":
            results.append((env, "success", ""))
            _upd(t, mc_state="running", msg=f"✅ MC升级成功 → {name}（{_dc_label(env, targets_map)}）")
        elif st == "cancelled":
            results.append((env, "error", "已取消"))
            _upd(t, mc_state="running", msg=f"⏹ MC升级已取消 → {name}, 剩余环境不再升级")
            break
        else:
            results.append((env, "error", mmsg[:120]))
            _upd(t, mc_state="running", msg=f"❌ MC升级失败 → {name}: {mmsg[:120]}")
    oks = [e for e, s, _ in results if s == "success"]
    bads = [(e, m) for e, s, m in results if s != "success"]
    if not bads:
        _upd(t, mc_state="success",
             msg="✅ MC升级全部成功 → " + "、".join(
                 f"{MC_ENVS[e]['name']}（{_dc_label(e, targets_map)}）" for e in oks))
    elif oks:
        _upd(t, mc_state="partial",
             msg="⚠️ MC升级部分成功 → 成功: " + "、".join(
                 f"{MC_ENVS[e]['name']}（{_dc_label(e, targets_map)}）" for e in oks)
                 + "；失败: " + "、".join(MC_ENVS[e]["name"] for e, _ in bads))
    else:
        _upd(t, mc_state="error",
             msg="❌ MC升级失败 → " + "、".join(
                 f"{MC_ENVS[e]['name']}（{_dc_label(e, targets_map)}）" for e, _ in bads))


def batch_rerun_plan_for(t):
    """批量构建子任务重跑(2026-12-21): 从它当初在批量里部署的记录还原「这一项的环境参数」。
    背景: 批量子任务部署时产生的 MC 记录带 master(tid=本构建任务), 被 rerun_plan_for 的
    「只取顶层」过滤排除 → plan 为空 → 重跑退化成普通构建, 走上方全局勾选环境(误发测试59根因)。
    这里专门取这些带 master 的子记录还原 env/数据中心/升级选项; 重启方式实时读当前开关
    (单条重跑没有批量总控的统一重启环节, 按开关才与批量行为一致)。
    没有子记录(构建成功但部署被跳过)时兜底从批量总控 batch 清单按 cloud+apps 匹配还原。"""
    plan = []
    with MC_LOCK:
        subs = [dict(m) for m in MC_TASKS.values()
                if m.get("tid") == t["id"] and m.get("master")]
    subs.sort(key=lambda m: m.get("seq", 0))
    p = mc_prefs()
    svat = str(p.get("auto_restart_at") or "").strip()
    svon = p.get("auto_restart_on")
    svon = bool(svat) if svon is None else bool(svon)
    svr = bool(p.get("auto_restart"))
    svst = p.get("auto_restart_strategy") or 1
    svca = svat if svon else ""
    for m in subs:
        env = m.get("env") or ""
        if env not in MC_ENVS:
            continue
        plan.append({"env": env, "env_name": MC_ENVS[env]["name"],
                     "targets": list(m.get("targets") or []),
                     "opts": dict(m.get("opts") or {}),
                     "svcrestart": svr, "svcstrategy": svst, "svcat": svca,
                     "metadelay": str(m.get("metadelay") or "").strip(),
                     "mode": m.get("mode") or MC_MODE_DEFAULT, "src_batch": True})
    if not plan:
        # 兜底: 该构建任务没成功部署过(没有子记录) → 从批量总控清单匹配这一项
        with MC_LOCK:
            mt = dict(MC_TASKS.get(t.get("batch_mid") or "") or {})
        apps = set(t.get("apps") or ([t["app"]] if t.get("app") else []))
        for b in (mt.get("batch") or []):
            if b.get("cloud") != t.get("cloud"):
                continue
            if apps and set(b.get("apps") or []) != apps:
                continue
            env = b.get("env") or ""
            if env not in MC_ENVS:
                continue
            plan.append({"env": env, "env_name": MC_ENVS[env]["name"],
                         "targets": list(b.get("targets") or []),
                         "opts": mc_default_opts(bool(b.get("java", True)), bool(b.get("meta"))),
                         "svcrestart": svr, "svcstrategy": svst, "svcat": svca,
                         "metadelay": "", "mode": MC_MODE_DEFAULT, "src_batch": True})
            break
    # 同一环境只留第一条(后续是手动补跑, 不属于当初流程)
    seen, uniq = set(), []
    for s in plan:
        if s["env"] in seen:
            continue
        seen.add(s["env"])
        uniq.append(s)
    jlog("mc", f"批量子任务重跑环境还原: {t.get('id')} → "
              + ("、".join(f"{s['env_name']}（{'、'.join(s['targets']) or '全部数据中心'}）" for s in uniq) or "无(仅重新构建)"),
         tid=t.get("id"), mid=t.get("batch_mid"), envs=[s["env"] for s in uniq])
    return uniq


def rerun_plan_for(t):
    """从该构建任务关联的 MC 升级记录还原「当初这套任务是怎么执行的」:
    升级了哪些环境/数据中心、用了什么选项、重启方式/预约时间、元数据延迟 —— 重跑时按原样重放。
    只取顶层记录(排除批量/多环境的子任务, 它们由各自的总控记录描述), 按发起顺序展开。
    没有升级过 MC 的任务返回 [](重跑就只重新构建)。
    批量构建子任务(带 batch_mid)走 batch_rerun_plan_for 按批量自己设的环境参数还原,
    不走顶层记录(它们的 MC 记录带 master 本就被排除), 更不回退到上方全局勾选环境。"""
    if t.get("batch_mid"):
        return batch_rerun_plan_for(t)
    if t.get("rerun_plan"):
        # 该任务本身就是重跑出来的: 它继承的重跑快照就是「当初的完整流程」, 优先以它为准。
        # 不能只查 MC 记录 —— 若它还没走到 MC 就被取消(2026-12-28: 59 重跑被取消后再次重跑),
        # 查不到记录会退化成空 plan, maybe_auto_mc 随即落到全局勾选环境(151), 与原环境不符。
        plan = [dict(s) for s in t["rerun_plan"]]
        jlog("mc", f"重跑环境还原: {t.get('id')} 沿用其重跑快照 → "
                  + "、".join(f"{s.get('env_name') or s.get('env')}（{'、'.join(s.get('targets') or []) or '全部数据中心'}）"
                              for s in plan),
             tid=t.get("id"), envs=[s.get("env") for s in plan])
        return plan
    with MC_LOCK:
        tops = [dict(m) for m in MC_TASKS.values()
                if m.get("tid") == t["id"] and not m.get("master") and not m.get("batch")]
    tops.sort(key=lambda m: m.get("seq", 0))
    plan = []
    for m in tops:
        steps = []
        if m.get("envs"):   # 多环境总控: 按当时的 targets_map 逐环境展开
            for e in m["envs"]:
                steps.append({"env": e, "targets": list((m.get("targets_map") or {}).get(e) or [])})
        else:
            steps.append({"env": m.get("env") or "", "targets": list(m.get("targets") or [])})
        for s in steps:
            if s["env"] in MC_ENVS:
                plan.append({"env": s["env"], "env_name": MC_ENVS[s["env"]]["name"],
                             "targets": s["targets"],
                             "opts": dict(m.get("opts") or {}),
                             "svcrestart": bool(m.get("svcrestart")),
                             "svcstrategy": m.get("svcstrategy") if m.get("svcstrategy") in (1, 2) else 1,
                             "svcat": str(m.get("svcat") or "").strip(),
                             "metadelay": str(m.get("metadelay") or "").strip(),
                             "mode": m.get("mode") or MC_MODE_DEFAULT})
    # 同一环境只保留第一条记录: 该环境下后续的 MC 记录是当时的手动重试/补跑,
    # 不属于"当初的流程", 全部重放会导致同一环境连续升级多次(2026-11-11 踩坑)
    seen = set()
    uniq = []
    for s in plan:
        if s["env"] in seen:
            continue
        seen.add(s["env"])
        uniq.append(s)
    return uniq


def _rerun_mc_run(t, plan):
    """重跑的后半程: 构建成功后按原任务快照逐环境升级(含当初的重启方式/预约时间/元数据延迟)。
    顺序执行, 一项跑完再下一项(与当初手动/自动逐环境升级的节奏一致)。"""
    for i, s in enumerate(plan, 1):
        with MC_LOCK:
            if t.get("cancel"):
                return
        names = f"({i}/{len(plan)}) {MC_ENVS[s['env']]['name']}（{'、'.join(s['targets']) or '全部数据中心'}）"
        _upd(t, mc_state="running", msg=f"🔁 重跑: 开始 MC 升级 → {names}")
        try:
            mt = mc_start(t, s.get("mode") or MC_MODE_DEFAULT, s["env"], s["targets"], s.get("opts") or {},
                          svcrestart=True if s.get("svcrestart") else False,
                          svcstrategy=s.get("svcstrategy") or 1,
                          svcat=s.get("svcat") or "", metadelay=s.get("metadelay") or "")
        except Exception as e:
            # 含被 mc_start 的生产时段校验拒绝: 明确落到任务行, 不让线程静默死掉把状态挂在"升级中"
            _upd(t, mc_state="error", msg=f"🔁 重跑: {names} 发起失败: {str(e)[:200]}")
            jlog("error", f"⛔ 重跑 MC 升级发起失败/被拒: {e}", tid=t.get("id"), env=s.get("env"))
            return
        while True:
            with MC_LOCK:
                st = (MC_TASKS.get(mt["id"]) or {}).get("state")
            if st in (None, "success", "error", "cancelled", "partial"):
                break
            time.sleep(5)
        if st == "cancelled":
            _upd(t, mc_state="error", msg="🔁 重跑: MC 升级已取消, 后续环境不再执行")
            return


def maybe_auto_mc(t):
    """构建成功且补丁已就绪时, 按上次使用的 MC 参数(数据中心/选项)到所选环境自动发起升级。
    开关在"构建完成的那一刻"读取: 中途关掉即不触发; 历史成功任务不会被追溯触发(本函数只在完成瞬间调用一次)。
    任务带 rerun_plan(重跑)时不看全局开关 —— 重跑就是要按当初的完整流程再来一遍。"""
    if t.get("automc_done"):
        return
    t["automc_done"] = True
    if t.get("batch_mid"):
        # 属于批量部署总控的构建任务: 批量总控会按清单(带各自的数据中心)自己部署,
        # 自动升级不能抢跑 —— 2026-11-13 晚生产事故根因(自动升级抢跑打全数据中心 + 批量再打一遍)
        _upd(t, msg="构建成功 · 属于批量部署, 由批量总控统一部署, 不触发自动升级MC")
        return
    if t.get("rerun_plan"):
        if not t.get("fname"):
            _upd(t, msg="构建成功, 但未找到补丁包, 跳过重跑的 MC 升级")
            return
        plan = t["rerun_plan"]
        names = "、".join(f"{s['env_name']}（{'、'.join(s['targets']) or '全部数据中心'}）" for s in plan)
        # 生产时段管控(2026-12-17 调整): 重跑=跑制品, 已不受时段限制; 构建成功这一刻若在窗口外 → 不自动升级,
        # 改为「待预约升级」提示(若已有窗口内预约则提示到点自动执行), 不再判失败
        _wok, _werr = prod_write_allowed([s.get("env") for s in plan])
        if not _wok:
            # 2026-12-17 调整: 窗口外不再只提示 —— 自动顺延生成一条「预约升级」到下一个允许窗口(11:45/21:00),
            # 到点自动按重跑原流程升级+重启; 用户可在「⏰ 预约任务」里改期/取消
            _penvs = [s.get("env") for s in plan if s.get("env") in MC_ENVS]
            _pend, _new = _auto_hold_upgrade(
                t, _penvs,
                targets_map={s["env"]: list(s.get("targets") or []) for s in plan if s.get("env") in MC_ENVS},
                mode=(plan[0].get("mode") if plan else None), plan=plan)
            if _pend and _new:
                _upd(t, mc_state="wait",
                     msg=f"⏸ 构建成功 · 当前不在生产窗口；已自动预约升级 {_pend['at_label']}"
                         f"（到点按原流程升级+重启，可在「⏰ 预约任务」改期/取消）")
            elif _pend:
                _upd(t, mc_state="wait",
                     msg=f"⏸ 构建成功 · 当前不能升级生产（窗口外）；已预约升级 {_pend['at_label']}，到点自动执行")
            else:
                _upd(t, mc_state="wait",
                     msg="⏸ 构建成功 · 当前不能升级生产（窗口外）：请点「🚀 升级MC → ⏰ 预约升级」"
                         f"选允许时段（{PROD_WINDOW_TEXT}），或窗口内手动升级")
            jlog("mc", "⏸ 重跑未自动升级: 生产操作时段外, 已自动顺延预约升级" if _new
                 else "⏸ 重跑未自动升级: 生产操作时段外, 待预约升级", tid=t.get("id"), reason=_werr)
            return
        t["mcauto"] = True
        _upd(t, mc_state="queued", msg=f"🔁 重跑: 构建成功, 按原任务继续 MC 升级 → {names}"
                                       f"（含服务重启, 不再看当前「自动重启」开关）")
        threading.Thread(target=_rerun_mc_run, args=(t, [dict(s) for s in plan]), daemon=True).start()
        return
    if t.get("is_rerun"):
        # 重跑任务但没有可还原的 MC 升级记录(原任务从未升级过/记录已清理): 只重新构建,
        # 绝不回落到当前全局勾选环境自动升级 (2026-12-28: 59 重跑被取消后二次重跑, plan 丢失 → 误升 151)
        _upd(t, msg="构建成功 · 重跑任务无可还原的 MC 升级记录, 仅重新构建; 如需升级请手动选择环境")
        jlog("mc", "重跑任务无可还原的 MC 升级记录, 已跳过自动升级(不回落全局环境)", tid=t.get("id"))
        return
    # 预约时勾了「打包后自动升级」: 本次构建用预约时快照的 auto_up_envs, 不受「自动升级MC」全局开关影响
    _force_envs = [e for e in (t.get("auto_up_envs") or []) if e in MC_ENVS]
    if not _force_envs and not auto_mc_on():
        # 开关在完成一刻是关的: 明确写进行状态, 避免事后困惑"为什么没自动升级"
        _upd(t, msg="构建成功 · 自动升级MC当时未开启, 未触发")
        return
    if not t.get("fname"):
        _upd(t, msg="构建成功, 但未找到补丁包, 跳过自动 MC 升级")
        return
    envs = _force_envs or auto_mc_envs()
    names = "、".join(MC_ENVS[e]["name"] for e in envs)
    # 预约了指定升级时间(2026-12-17): 构建成功后不立即升级, 生成一条预约升级到该时刻(窗口内)再自动上传升级
    _uat = t.get("auto_up_at") if isinstance(t.get("auto_up_at"), dict) else None
    if _uat and int(_uat.get("at") or 0) > time.time() + 5:
        _p2 = mc_prefs()
        _md2 = str(_p2.get("meta_delay_at") or "").strip() if _p2.get("meta_delay_on") else ""
        _pend, _new = _auto_hold_upgrade(
            t, envs, targets_map=(_p2.get("targets") or {}),
            opts=mc_default_opts(bool(t.get("java", True)), bool(t.get("meta"))),
            mode=MC_MODE_DEFAULT, metadelay=_md2, at_ts=_uat.get("at"))
        if _pend and _new:
            _upd(t, mc_state="wait",
                 msg=f"⏸ 构建成功 · 已预约升级 {_pend['at_label']}（到点自动上传补丁并升级，可在「⏰ 预约任务」改期/取消）")
        elif _pend:
            _upd(t, mc_state="wait",
                 msg=f"⏸ 构建成功 · 已预约升级 {_pend['at_label']}，到点自动执行")
        else:
            _upd(t, mc_state="wait", msg="⏸ 构建成功 · 预约升级未能创建(无有效环境)，请手动升级")
        jlog("mc", "⏸ 自动升级已延后: 按预约的升级时间生成预约升级", envs=envs, tid=t.get("id"),
             at=_uat.get("hm") or _uat.get("label"))
        return
    # 生产时段管控(2026-12-17 调整): 构建(跑制品)不受时段限制; 构建成功这一刻若含生产且不在窗口 →
    # 自动顺延生成一条「预约升级」到下一个允许窗口(11:45/21:00), 到点自动上传补丁并升级; 不再只提示
    _wok, _werr = prod_write_allowed(envs)
    if not _wok:
        _p = mc_prefs()
        _md = str(_p.get("meta_delay_at") or "").strip() if _p.get("meta_delay_on") else ""
        _pend, _new = _auto_hold_upgrade(
            t, envs, targets_map=(_p.get("targets") or {}),
            opts=mc_default_opts(bool(t.get("java", True)), bool(t.get("meta"))),
            mode=MC_MODE_DEFAULT, metadelay=_md)
        if _pend and _new:
            _upd(t, mc_state="wait",
                 msg=f"⏸ 构建成功 · 当前不在生产窗口；已自动预约升级 {_pend['at_label']}"
                     f"（到点自动上传补丁并升级，可在「⏰ 预约任务」改期/取消）")
        elif _pend:
            _upd(t, mc_state="wait",
                 msg=f"⏸ 构建成功 · 当前不能升级生产（窗口外）；已预约升级 {_pend['at_label']}，到点自动执行")
        else:
            _upd(t, mc_state="wait",
                 msg="⏸ 构建成功 · 当前不能升级生产（窗口外）：请点「🚀 升级MC → ⏰ 预约升级」"
                     f"选允许时段（{PROD_WINDOW_TEXT}），或窗口内手动升级")
        jlog("mc", "⏸ 自动升级未执行: 生产操作时段外, 已自动顺延预约升级" if _new
             else "⏸ 自动升级未执行: 生产操作时段外, 待预约升级", envs=envs, tid=t.get("id"), reason=_werr)
        return
    if any(is_prod_env(e) for e in envs):
        # 生产参与自动升级(2026-11-12)+自动重启(2026-12-14)都已放开; 留一条显眼日志便于事后追溯
        jlog("mc", "⚠️ 自动升级环境包含生产: 升级完将按「自动重启服务」开关重启生产服务(总开关 PROD_SVC_RESTART=%s)" % PROD_SVC_RESTART,
             envs=envs, cloud=t.get("cloud"), tid=t.get("id"), build=t.get("build"))
    t["mcauto"] = True   # 标记"这条构建后面还有 MC 升级": 前端据此不再单独通知构建成功
    _upd(t, mc_state="queued", msg=f"🔁 自动升级MC已排队 → {names}")
    # 传真实任务 dict(非副本): mc_run_sequence 会把 MC 升级进度/结果同步回这一行
    threading.Thread(target=_auto_mc_run, args=(t, list(envs)), daemon=True).start()


def new_task(cloud, job, apps, meta, java=True, rerun_plan=None, batch_mid=None, auto_up_envs=None,
             auto_up_at=None, is_rerun=False):
    """apps: 应用名列表。单个应用=独立构建; 多个=合并为一个构建, 出一个补丁包。

    meta/java 对应 Jenkins HAVEMETEDATA/HAVEJAVA: meta=False,java=True=仅代码;
    都 true=全部; meta=True,java=False=仅元数据。meta 仍表示"补丁是否含元数据",
    供 MC 升级(元数据重建默认跟随)与耗时估算使用。
    rerun_plan: 重跑快照(原任务的 MC 升级步骤); 构建成功后按它重放完整流程。
    batch_mid: 属于某次批量部署总控(mc7 等)的构建任务 —— 构建成功后不走「自动升级MC」,
      由批量总控自己按清单部署(2026-11-13: 双链路曾把生产重复打了两遍, 自动升级那遍还是全数据中心)。"""
    with TASK_LOCK:
        _TASK_SEQ[0] += 1
        tid = f"t{_TASK_SEQ[0]}"
        t = {"id": tid, "seq": _TASK_SEQ[0], "cloud": cloud, "job": job["job"], "app": ",".join(apps),
             "apps": list(apps),
             "meta": bool(meta), "java": bool(java), "state": "queued", "queue_id": None, "build": None,
             "fname": None, "msg": "已提交, 等待 Jenkins 队列…", "cancel": False,
             "pct": None, "eta_ms": None, "elapsed_ms": None, "stage": None,
             "stage_i": None, "stage_n": None, "est_ms": None, "est_src": None,
             "started_ms": None,
             "log_off": 0, "stages_seen": [], "stage_done": 0,
             "automc_done": False,
             "is_rerun": bool(is_rerun),
             "rerun_plan": [dict(s) for s in (rerun_plan or [])],
             "batch_mid": batch_mid,
             "auto_up_envs": list(auto_up_envs or []),   # 预约「打包后自动升级」: 构建完用这份环境快照升级
             "auto_up_at": dict(auto_up_at) if isinstance(auto_up_at, dict) else None,  # 预约的升级时刻(到点才升级)
             "created": time.time()}
        TASKS[tid] = t
        if len(TASKS) > MAX_TASKS:
            for k in sorted(TASKS, key=lambda x: TASKS[x]["seq"])[:len(TASKS) - MAX_TASKS]:
                if TASKS[k]["state"] not in ("queued", "building"):
                    TASKS.pop(k, None)
    threading.Thread(target=task_worker, args=(t, job), daemon=True).start()
    _mark_dirty()
    jlog("build", f"提交构建: {cloud} [{','.join(apps)}] 打包内容="
                  f"{'仅元数据' if (meta and not java) else ('全部' if meta else '仅代码')}",
         tid=tid, cloud=cloud, job=job["job"], apps=apps, meta=bool(meta), java=bool(java),
         rerun_plan=rerun_plan or [])
    return t


def wait_queue(t, job, qid):
    """等待队列中的任务进入执行器, 返回构建号; 取消/异常返回 None(状态已更新)。"""
    miss = 0
    while True:
        if t["cancel"]:
            if qid:
                try:
                    http_post(f"{JENKINS_URL}/queue/cancelItem?id={qid}")
                except Exception:
                    pass
            _upd(t, state="cancelled", msg="已取消(已从队列移除)")
            return None
        if qid is None:
            _upd(t, state="error", msg="未能取得队列编号, 无法跟踪该任务")
            return None
        try:
            q = http_get_json(f"{JENKINS_URL}/queue/item/{qid}/api/json?tree=id,executable%5Bnumber%5D,cancelled,why")
            miss = 0
        except Exception:
            miss += 1
            if miss >= 8:   # 队列项已消失(构建已结束或已被清理), 不再空转
                _upd(t, state="error", msg="队列项已失效(可能已执行或已取消), 请到 Jenkins 查看")
                return None
            time.sleep(3)
            continue
        if q.get("cancelled"):
            _upd(t, state="cancelled", msg="已取消")
            return None
        ex = q.get("executable")
        if ex:
            return ex["number"]
        why = (q.get("why") or "等待空闲执行器").strip()
        _upd(t, msg="排队中 · " + why[:60])
        time.sleep(3)


def watch_build(t, job, build, resume=False):
    """跟踪构建直到结束, 成功后定位补丁包。resume=True 表示工具重启后接续跟踪。"""
    _upd(t, build=build, state="building", pct=1,
         started_ms=t.get("started_ms") or int(time.time() * 1000),
         msg=(f"已接续跟踪 · #{build}") if resume else f"构建中 · #{build}")
    res = None
    miss = 0
    while True:
        if t["cancel"]:
            try:
                http_post(job_api(job, f"/{build}/stop"))
            except Exception:
                pass
            return _upd(t, state="cancelled", msg="已取消(已中止构建)")
        try:
            b = http_get_json(job_api(job, f"/{build}/api/json?tree=building,result,timestamp,duration"))
            miss = 0
        except Exception:
            miss += 1
            if miss >= 15:
                return _upd(t, state="error", msg=f"读取构建 #{build} 状态失败(可能已被删除), 请到 Jenkins 查看")
            time.sleep(4)
            continue
        if not b.get("building"):
            res = b.get("result")
            break
        try:
            pr = progress_of(t, job, build, b)
            parts = ["已用 " + fmt_dur(pr["elapsed_ms"])]
            if pr["pct"] is not None:
                parts.append(f"{pr['pct']}%")
            if pr["stage"]:
                parts.append(f"阶段 {pr['stage_i']}/{pr['stage_n']} {pr['stage']}")
            if pr["eta_ms"]:
                parts.append("预计还需 " + fmt_dur(pr["eta_ms"]))
            elif pr["pct"] is not None:
                parts.append("已超出预估时长")
            _upd(t, msg="构建中 · " + " · ".join(parts), **pr)
        except Exception:
            pass
        time.sleep(5)

    # ---- 取补丁 ----
    if res == "SUCCESS":
        hit = None
        for _ in range(12):
            try:
                hit = find_patch(job, build)
            except Exception:
                hit = None
            if hit:
                break
            time.sleep(4)
        if hit:
            _upd(t, state="success", fname=hit[1], msg="构建成功")
        else:
            _upd(t, state="success", fname=None, msg="构建成功(未找到补丁包, 可稍后在 Jenkins 查看)")
        maybe_auto_mc(t)
    else:
        _upd(t, state="failed", msg=f"构建结束: {res}")


def task_worker(t, job):
    """后台推进一个任务(单应用或多应用合并)的完整生命周期: 触发 -> 排队 -> 构建 -> 取补丁。"""
    try:
        if t["cancel"]:
            return _upd(t, state="cancelled", msg="已取消")
        qid = trigger_build(job, t["apps"], meta=t["meta"], java=t.get("java", True))
        jlog("build", f"已触发 Jenkins 构建, 排队号 {qid}", tid=t["id"], job=job["job"],
             apps=t["apps"], meta=t["meta"], java=t.get("java", True))
        _upd(t, queue_id=qid, state="queued", msg="排队中(等待执行器)…")
        build = wait_queue(t, job, qid)
        if build:
            jlog("build", f"进入执行器, 构建号 #{build}", tid=t["id"], job=job["job"], build=build)
            watch_build(t, job, build)
        else:
            jlog("build", f"未等到执行器(取消或异常): {t.get('msg')}", tid=t["id"], job=job["job"])
    except Exception as e:
        jlog("error", f"构建任务异常: {e}", tid=t["id"], job=job["job"])
        _upd(t, state="error", msg=str(e))


def resume_task(t):
    """工具重启后接续跟踪: 队列中的继续等, 构建中的继续看进度, 直到出补丁。"""
    job = {"job": t["job"], "cnname": t["cloud"], "apps": t.get("apps") or []}
    try:
        if t.get("build"):
            watch_build(t, job, t["build"], resume=True)
        elif t.get("queue_id"):
            b = wait_queue(t, job, t["queue_id"])
            if b:
                watch_build(t, job, b, resume=True)
        else:
            _upd(t, state="error", msg="工具重启前状态未知, 请到 Jenkins 查看")
    except Exception as e:
        _upd(t, state="error", msg=str(e))


def cancel_task(tid):
    with TASK_LOCK:
        t = TASKS.get(tid)
        if not t:
            return None
        if t["state"] in ("success", "failed", "cancelled", "error"):
            return dict(t)
        t["cancel"] = True
        t["msg"] = "正在取消…"
        snap = dict(t)
    # 立即执行取消动作(worker 里还有一次兜底)
    try:
        if snap["state"] == "queued" and snap.get("queue_id"):
            http_post(f"{JENKINS_URL}/queue/cancelItem?id={snap['queue_id']}")
        elif snap["state"] == "building" and snap.get("build"):
            job = {"job": snap["job"]}
            http_post(job_api(job, f"/{snap['build']}/stop"))
    except Exception:
        pass
    return snap


# ================= 预约跑任务(有人下班前才提交代码, 到点自动开始) =================
# 只负责"什么时候开始": 到点后按创建时的参数原样发起(构建 → 交给 new_task; 批量 → 交给 mc_batch_run),
# 后续流程与手动点「开始构建」完全一致(含自动升级MC/自动重启)。
SCHED_FILE = os.path.join(HERE, ".sched.json")
SCHED_LOCK = threading.RLock()
SCHED_PLANS = []             # 预约列表, 持久化到 .sched.json(工具重启不丢)
SCHED_GRACE = 3 * 3600       # 到点时工具没在跑: 3 小时内启动仍补跑, 超过则标"已错过"
MAX_SCHED = 100              # 只保留最近 100 条(含已执行的), 防止文件无限增长
_SCHED_SEQ = 0               # 同一毫秒建两条也不会撞 id


def _sched_load():
    global SCHED_PLANS
    try:
        with open(SCHED_FILE, encoding="utf-8") as f:
            d = json.load(f)
        SCHED_PLANS = d if isinstance(d, list) else []
    except Exception:
        SCHED_PLANS = []


def _sched_save():
    tmp = SCHED_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(SCHED_PLANS, f, ensure_ascii=False, indent=1)
    os.replace(tmp, SCHED_FILE)


def sched_label(ts):
    """时间戳 -> '今天 18:30' / '明天 09:00' / '11-12 09:00'"""
    lt, now = time.localtime(ts), time.localtime()
    hm = time.strftime("%H:%M", lt)
    try:
        dd = (time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
              - time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0, 0, 0, -1))) / 86400
    except Exception:
        dd = 99
    if dd == 0:
        return "今天 " + hm
    if dd == 1:
        return "明天 " + hm
    return time.strftime("%m-%d ", lt) + hm


def sched_epoch(hhmm):
    """'18:30' -> (时间戳, 说明)。没到点=今天, 已过=明天(界面上会显示"今天/明天")。"""
    m = re.match(r"^(\d{1,2}):(\d{2})$", str(hhmm or "").strip())
    if not m:
        return None, ""
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return None, ""
    now = time.localtime()
    ts = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, h, mi, 0, 0, 0, -1))
    if ts <= time.time() + 5:
        ts += 86400
    return ts, sched_label(ts)


def sched_add(kind, at, payload, note=""):
    global _SCHED_SEQ
    with SCHED_LOCK:
        _SCHED_SEQ += 1
        p = {"id": "s%d-%d" % (int(time.time() * 1000), _SCHED_SEQ), "kind": kind, "at": int(at),
             "payload": payload, "note": note, "state": "waiting",
             "created": int(time.time()), "fired_at": 0, "result": ""}
        SCHED_PLANS.append(p)
        # 只保留最近的若干条(未执行的永不裁掉)
        if len(SCHED_PLANS) > MAX_SCHED:
            keep = [x for x in SCHED_PLANS if x.get("state") in ("waiting", "firing")]
            gone = [x for x in SCHED_PLANS if x not in keep]
            gone.sort(key=lambda x: x.get("created", 0))
            drop = set(id(x) for x in gone[:max(0, len(SCHED_PLANS) - MAX_SCHED)])
            SCHED_PLANS[:] = [x for x in SCHED_PLANS if id(x) not in drop]
        _sched_save()
    jlog("sched", f"新增预约 {kind} → {sched_label(int(at))}", sid=p["id"], kind=kind,
         at=time.strftime("%Y-%m-%d %H:%M", time.localtime(int(at))), note=note)
    return p


def sched_cancel(pid):
    with SCHED_LOCK:
        for p in SCHED_PLANS:
            if p["id"] == pid and p["state"] in ("waiting", "missed", "error"):
                p["state"], p["result"] = "cancelled", "手动取消"
                _sched_save()
                jlog("sched", f"取消预约 {pid}", sid=pid, kind=p.get("kind"), note=p.get("note"))
                return True
    return False

def sched_del(pid):
    """从列表里彻底删掉一条已结束的预约(waiting/firing 不允许删, 防误删待执行任务)。"""
    with SCHED_LOCK:
        for p in SCHED_PLANS:
            if p["id"] == pid:
                if p["state"] in ("waiting", "firing"):
                    return False
                SCHED_PLANS.remove(p)
                _sched_save()
                jlog("sched", f"删除预约记录 {pid}", sid=pid, kind=p.get("kind"), state=p.get("state"))
                return True
    return False

def sched_clear_done():
    """清理全部已结束的预约(fired/cancelled/missed/error), 返回删掉的条数。"""
    with SCHED_LOCK:
        keep = [p for p in SCHED_PLANS if p.get("state") in ("waiting", "firing")]
        n = len(SCHED_PLANS) - len(keep)
        if n:
            SCHED_PLANS[:] = keep
            _sched_save()
            jlog("sched", f"清理已结束预约 {n} 条")
        return n

def sched_list():
    with SCHED_LOCK:
        ps = [dict(p) for p in SCHED_PLANS]
    # 未执行的按时间正序在前, 其余按创建时间倒序(最近的在前面)
    wait = sorted([p for p in ps if p["state"] in ("waiting", "firing")], key=lambda x: x["at"])
    done = sorted([p for p in ps if p["state"] not in ("waiting", "firing")],
                  key=lambda x: x.get("created", 0), reverse=True)[:12]
    out = wait + done
    for p in out:
        p["at_label"] = sched_label(p["at"])
        _pl0 = p.get("payload") or {}
        if p["kind"] == "build" and _pl0.get("auto_up"):
            p["kind_label"] = "打包+定时升级" if _pl0.get("upgrade_at") else "打包+升级"
        elif p["kind"] == "batch" and _pl0.get("deploy_at"):
            p["kind_label"] = "打包→部署"
        else:
            p["kind_label"] = {"batch": "批量一条龙", "batch_deploy": "批量部署", "upgrade": "升级MC"}.get(p["kind"], "构建")
        # 详情行: 前端「详情」展开直接渲染
        det = []
        if p["kind"] in ("batch", "batch_deploy"):
            for it in ((p.get("payload") or {}).get("items") or []):
                btype = it.get("btype") or ("all" if it.get("meta") else "code")
                if p["kind"] == "batch_deploy":
                    sub_ = (f"补丁: #{it.get('build')} {it.get('fname') or ''}".strip()
                            + " · 已构建, 到点只部署不重打"
                            + (f" · 应用: {','.join(it.get('apps') or [])}" if it.get("apps") else "")
                            + (" · 窗口外自动顺延" if _pl0.get("auto") else " · 现在打包→到点部署"))
                else:
                    sub_ = (f"打包内容: {_BT_LABEL.get(btype, '全部')}"
                            + (f" · 应用: {','.join(it.get('apps') or [])}" if it.get("apps") else ""))
                    if p["kind"] == "batch" and _pl0.get("deploy_at"):
                        sub_ += (f" · 到点先打包, 打包完成后于 {_pl0['deploy_at'].get('label', '')} 只部署(不重建)")
                det.append({"main": f"{it.get('cloud')} → {MC_ENVS.get(it.get('env'), {}).get('name', it.get('env'))}"
                                    f"（{'、'.join(it.get('targets') or []) or '全部数据中心'}）",
                            "sub": sub_})
        elif p["kind"] == "upgrade":
            pl = p.get("payload") or {}
            for e in (pl.get("envs") or []):
                det.append({"main": f"{pl.get('cloud') or ''} → {MC_ENVS.get(e, {}).get('name', e)}"
                                    f"（{'、'.join((pl.get('targets_map') or {}).get(e) or []) or '全部数据中心'}）",
                            "sub": f"补丁: {pl.get('fname') or ('#' + str(pl.get('build')))}"
                                   + (" · 含元数据" if pl.get("meta") else " · 仅代码")
                                   + (f" · 元数据延迟到 {pl.get('metadelay')}" if pl.get("metadelay") else "")
                                   + (" · 重跑完整流程(按原重启方式)" if pl.get("plan") else "")
                                   + (" · 窗口外自动顺延" if pl.get("auto") else "")})
        else:
            pl = p.get("payload") or {}
            det.append({"main": f"{pl.get('cloud')}（{('、'.join(pl.get('apps') or [])) or '未指明应用'}）",
                        "sub": f"打包内容: {('含元数据' if pl.get('meta') else '仅代码')}"
                               + ("" if pl.get("java", True) else " · 不打java")
                               + f" · 模式: {'合并' if pl.get('mode') == 'combined' else '独立'}"
                               + ((f" · 打包完成后于 {pl['upgrade_at'].get('label', '')} 自动升级MC → "
                                   if pl.get("upgrade_at") else " · 打包完成自动升级MC → ")
                                  + '、'.join(MC_ENVS.get(e, {}).get('name', e) for e in (pl.get('auto_up_envs') or []))
                                  if pl.get("auto_up") else "")})
        p["detail"] = det
    return out


def sched_fire_now(pid):
    """立即开始一条预约(不等点)。"""
    with SCHED_LOCK:
        p = next((x for x in SCHED_PLANS if x["id"] == pid), None)
        if not p:
            return False, "预约不存在"
        if p["state"] not in ("waiting", "error"):
            return False, "已过期的预约不会执行, 如还需跑请「重新预约」" if p["state"] == "missed" else "该预约已结束"
        p["state"] = "firing"
        _sched_save()
        snap = dict(p)
    ok, res = _sched_fire(snap)
    with SCHED_LOCK:
        for q in SCHED_PLANS:
            if q["id"] == pid:
                q["state"] = "fired" if ok else "error"
                q["fired_at"] = int(time.time())
                q["result"] = res
                break
        _sched_save()
    return ok, res


def _sched_fire(p):
    """到点执行一条预约: 按创建时的参数原样发起。返回 (成功?, 说明)"""
    pl = p.get("payload") or {}
    if p["kind"] == "build":
        cloud = pl.get("cloud") or ""
        job = pick_cloud(fetch_all_jobs(), cloud)
        if not job:
            return False, f"找不到流水线/云: {cloud}"
        apps = [a for a in (pl.get("apps") or []) if not job.get("apps") or a in job["apps"]]
        if not apps:
            return False, "应用已不在该流水线的打包范围内"
        meta, java = bool(pl.get("meta")), pl.get("java", True)
        # 预约时勾了「打包后自动升级」: 把当时的环境快照挂到每条构建任务上, 构建完成后按窗口规则
        # 自动升级(窗口内立即升级; 窗口外自动顺延生成一条预约升级到下一个允许窗口)
        _upenvs = [e for e in (pl.get("auto_up_envs") or []) if e in MC_ENVS] if pl.get("auto_up") else []
        _upat = pl.get("upgrade_at") if (pl.get("auto_up") and isinstance(pl.get("upgrade_at"), dict)) else None
        tasks = []
        if pl.get("mode") == "combined" or len(apps) == 1:
            tasks.append(new_task(job["cnname"], job, apps, meta, java, auto_up_envs=_upenvs, auto_up_at=_upat))
        else:
            for a in apps:
                tasks.append(new_task(job["cnname"], job, [a], meta, java, auto_up_envs=_upenvs, auto_up_at=_upat))
        up_txt = ""
        if pl.get("auto_up"):
            up_txt = ((f"（打包完成后于 {_upat.get('label', '')} 自动升级MC → "
                       if _upat else "（打包后自动升级MC → ")
                      + f"{'、'.join(MC_ENVS[e]['name'] for e in _upenvs) or '自动'}）")
            jlog("sched", f"预约打包+升级: 到点构建 {len(tasks)} 个任务, 完成后自动升级 {_upenvs or '默认环境'}"
                 + (f" (升级时间 {_upat.get('label')})" if _upat else ""), sid=p.get("id"))
        ids = [nt["id"] for nt in tasks]
        return True, f"已提交 {len(ids)} 个构建: {', '.join(apps)}{up_txt}"
    if p["kind"] == "batch":
        items = pl.get("items") or []
        if not items:
            return False, "批量清单为空"
        # 预约「打包时间 + 部署时间」(2026-12-17): 此刻只打包(随时可跑), 打包完登记一条批量部署预约到 deploy_at;
        # 生产时段校验看部署时刻(没设部署时间就按当前时刻整体开始)
        _dep = pl.get("deploy_at") if isinstance(pl.get("deploy_at"), dict) else None
        if _dep:
            _dhm = _dep.get("hm") or time.strftime("%H:%M", time.localtime(_dep.get("at") or 0))
            _wok, _werr = prod_write_allowed([it.get("env") for it in items], when_hm=_dhm)
        else:
            _wok, _werr = prod_write_allowed([it.get("env") for it in items])
        if not _wok:
            jlog("error", "⛔ 预约批量执行拒绝: 生产操作时段外", sid=p.get("id"), reason=_werr)
            return False, f"⛔ 未执行: {_werr}"
        _md = str(pl.get("metadelay") or "").strip()
        if _dep and _md and any(is_prod_env(it.get("env")) for it in items) and not _in_prod_window(_md):
            jlog("sched", f"预约批量: 元数据延迟时刻 {_md} 不在窗口内, 已忽略延迟", sid=p.get("id"))
            _md = ""
        mt = mc_batch_run(items, metadelay=_md, opts=pl.get("opts") or {}, deploy_at=_dep)
        _dt = f", 打包完成后于 {_dep.get('label')} 只部署(不重建)" if _dep else ""
        return True, f"批量打包已发起({len(items)} 项{_dt})：{mt['id']}"
    if p["kind"] == "batch_deploy":
        # 预约批量部署(2026-12-17): 「现在打包、到点只部署」或窗口外自动顺延登记的 ——
        # 到点按已构建好的补丁(每项固定 build 号)逐项部署, 不再重新构建
        items = pl.get("items") or []
        if not items:
            return False, "批量部署清单为空"
        _wok, _werr = prod_write_allowed([it.get("env") for it in items])
        if not _wok:
            jlog("error", "⛔ 预约批量部署执行拒绝: 生产操作时段外", sid=p.get("id"), reason=_werr)
            return False, f"⛔ 未执行: {_werr}（请重选窗口内的预约时间）"
        _md = str(pl.get("metadelay") or "").strip()
        if _md and any(is_prod_env(it.get("env")) for it in items) and not _in_prod_window(_md):
            jlog("sched", f"预约批量部署: 元数据延迟时刻 {_md} 不在窗口内, 已忽略延迟", sid=p.get("id"))
            _md = ""
        mt = mc_batch_run([dict(it) for it in items], metadelay=_md, opts=pl.get("opts") or {})
        return True, f"批量部署已发起({len(items)} 项, 用已构建补丁, 不再重建)：{mt['id']}"
    if p["kind"] == "upgrade":
        # 预约升级: 对某条已构建成功的任务补丁, 到点自动上传 MC 并升级(生产只允许预约到窗口内时刻)
        tid = pl.get("tid") or ""
        with TASK_LOCK:
            t = TASKS.get(tid)
            t = dict(t) if t else None
        if not t:
            return False, "原构建任务已不存在(可能已被清理), 无法执行预约升级; 请重新构建后再升级"
        if t.get("state") != "success" or not t.get("build"):
            return False, "原任务尚未构建成功/补丁不可用, 无法执行预约升级"
        envs = [e for e in (pl.get("envs") or []) if e in MC_ENVS]
        if not envs:
            return False, "预约缺少有效的 MC 环境"
        # 到点这一刻再校验一次(防"立即开始"/到点延迟落在窗口外): 窗口外拒绝, 提示重选预约时间
        _wok, _werr = prod_write_allowed(envs)
        if not _wok:
            jlog("error", "⛔ 预约升级执行拒绝: 生产操作时段外", sid=p.get("id"), reason=_werr)
            return False, f"⛔ 未执行: {_werr}（请重选窗口内的预约时间）"
        mode = pl.get("mode") or MC_MODE_DEFAULT
        opts = pl.get("opts") if isinstance(pl.get("opts"), dict) else {}
        metadelay = str(pl.get("metadelay") or "").strip()
        # 重跑完整流程的预约(构建完窗口外自动顺延生成的那种): 按当初快照逐环境升级+重启(svcrestart/svcat 都原样)
        plan = pl.get("plan") if isinstance(pl.get("plan"), list) else []
        if plan:
            _tj_upd(t, mc_state="queued",
                    msg=f"⏰ 预约升级(重跑完整流程)已到点发起 → {'、'.join(MC_ENVS[e]['name'] for e in envs)}")
            threading.Thread(target=_rerun_mc_run, args=(t, [dict(s) for s in plan]), daemon=True).start()
            return True, f"已按重跑完整流程发起预约升级({len(plan)} 个环境)"
        # 兜底: 顺延生成的预约若带了个不在窗口内的元数据延迟时刻(如 20:55), 丢弃延迟改为到点整体升级
        if metadelay and any(is_prod_env(e) for e in envs) and not _in_prod_window(metadelay):
            jlog("sched", f"预约升级: 元数据延迟时刻 {metadelay} 不在窗口内, 已忽略延迟", sid=p.get("id"))
            metadelay = ""
        _tj_upd(t, mc_state="queued",
                msg=f"⏰ 预约升级已到点发起 → {'、'.join(MC_ENVS[e]['name'] for e in envs)}")
        try:
            mt = mc_upgrade_launch(t, mode, envs, pl.get("targets_map") or {}, opts, metadelay=metadelay)
        except Exception as e:
            jlog("error", f"⛔ 预约升级发起失败: {str(e)[:200]}", sid=p.get("id"))
            _tj_upd(t, mc_state="wait",
                    msg=f"⏸ 预约升级发起失败: {str(e)[:160]}（请重选预约时间或窗口内手动升级）")
            return False, f"发起失败: {str(e)[:200]}"
        return True, f"已发起预约升级: {mt['id']}"
    return False, "未知的预约类型: " + str(p["kind"])


def _sched_tick():
    """扫一遍到点的预约(单独抽出来, 便于测试)。"""
    now, due = time.time(), []
    with SCHED_LOCK:
        for p in SCHED_PLANS:
            if p.get("state") != "waiting" or p["at"] > now:
                continue
            if now - p["at"] > SCHED_GRACE:
                p["state"] = "missed"
                p["result"] = "已过期自动作废, 不会再执行(如还需跑请重新预约)"
                jlog("sched", f"预约 {p['id']} 已过期({sched_label(p['at'])}), 自动作废不执行", sid=p["id"])
                continue
            p["state"] = "firing"   # 先占位, 防止重复触发
            due.append(dict(p))
        if due:
            _sched_save()
    for p in due:
        ok, res = False, ""
        try:
            jlog("sched", f"到点执行预约 {p['id']} ({p['kind']})", sid=p["id"], kind=p["kind"],
                 note=p.get("note"))
            print(f"[预约任务] 到点执行 {p['id']} ({p['kind']}) …")
            ok, res = _sched_fire(p)
        except Exception as e:
            res = "执行失败: " + str(e)[:180]
            jlog("error", f"预约执行异常 {p['id']}: {e}", sid=p["id"])
        jlog("sched", f"预约{'成功' if ok else '失败'} {p['id']}: {res}", sid=p["id"], ok=ok)
        with SCHED_LOCK:
            for q in SCHED_PLANS:
                if q["id"] == p["id"]:
                    q["state"] = "fired" if ok else "error"
                    q["fired_at"] = int(time.time())
                    q["result"] = res
                    break
            _sched_save()
        print(f"[预约任务] {p['id']} {'成功' if ok else '失败'}: {res}")


def _sched_loop():
    """每 10 秒扫一遍到点的预约; 顺手处理"到点时工具没在跑"的补跑/错过。"""
    while True:
        time.sleep(10)
        try:
            _sched_tick()
        except Exception as e:
            print("[预约任务] 调度异常:", e)


def batch_items_validate(items_in):
    """批量清单校验(立即发起和预约发起共用): 返回 (标准化 items, 错误列表)。"""
    if not isinstance(items_in, list) or not items_in:
        return [], ["没有可部署的项"]
    jobs_now = fetch_all_jobs()
    items, errs = [], []
    for i, it in enumerate(items_in, 1):
        jn = str(it.get("job") or "").strip()
        jd = next((j for j in jobs_now if j.get("job") == jn), None)
        if not jd:
            errs.append(f"第 {i} 项: 找不到流水线 {jn}")
            continue
        env = str(it.get("env") or "")
        if env not in MC_ENVS:
            errs.append(f"第 {i} 项: 未知 MC 环境 {env}")
            continue
        build_first = bool(it.get("build_first"))
        apps = [str(a).strip() for a in (it.get("apps") or []) if str(a).strip()]
        # 打包内容三态: btype/code→仅代码(meta=False,java=True), meta→仅元数据(meta=True,java=False),
        # all→全部; 旧草稿只传 meta 时按老规则还原(java 恒 True)。校验前先算好, 供数据中心校验用。
        btype = str(it.get("btype") or ("all" if it.get("meta") else "code"))
        if btype not in ("code", "meta", "all"):
            btype = "all" if it.get("meta") else "code"
        # 数据中心归属校验: 防止别的环境的数据中心被误打到该环境(尤其生产)
        # 三应用本部限制: 勾选了具体应用就按勾选的判; 没勾(=打包整条流水线)则按流水线全部应用判
        _chk_apps = apps if apps else (jd.get("apps") or [])
        _ok, _err = dc_targets_check(env, it.get("targets") or [], apps=_chk_apps,
                                     cloud=jd.get("cloud"), job=jn, meta=btype in ("meta", "all"))
        if not _ok:
            errs.append(f"第 {i} 项: {_err}")
            continue
        if apps:
            # 指明了应用: 必须在该流水线打包范围内(构建模式=只构建这些应用)
            known = jd.get("apps") or []
            bad = [a for a in apps if known and a not in known]
            if bad:
                errs.append(f"第 {i} 项: 应用 {','.join(bad)} 不在流水线 {jn} 的打包范围内")
                continue
        elif build_first:
            errs.append(f"第 {i} 项: 「构建后部署」需要至少勾选 1 个应用")
            continue
        items.append({"job": jn, "cloud": jd.get("cnname_raw") or jd.get("cnname") or jn,
                      "env": env, "targets": [str(x) for x in (it.get("targets") or []) if x],
                      "btype": btype, "meta": btype in ("meta", "all"), "java": btype != "meta",
                      "build_first": build_first, "apps": apps})
    return items, errs


# ================= Web =================
PAGE = r"""<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>补丁一条龙 · Jenkins</title>
<style>
:root{--p:#2563eb;--ok:#16a34a;--bg:#f1f5f9;--card:#fff;--tx:#0f172a;--sub:#64748b;--line:#e2e8f0;
      --sur:#f8fafc;--sur2:#f1f5f9;--acc:#eff6ff;--acc-tx:#1d4ed8;
      --warn:#fef3c7;--warn-tx:#b45309;--dc:#dbeafe;--opt:#fef9c3;--opt-tx:#854d0e;
      --bar:#e2e8f0;--bar-a:#cbd5e1;--bar-b:#e2e8f0;
      --err:#dc2626;--err-bg:#fee2e2;--err-tx:#b91c1c;--err-line:#fecaca;--err-hov:#fef2f2;
      --okb:#dcfce7;--okb-tx:#15803d;--runb:#dbeafe;--waitb:#f1f5f9;--waitb-tx:#64748b;--canb:#f1f5f9;--canb-tx:#94a3b8;
      --ovl:rgba(15,23,42,.45);color-scheme:light}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:var(--bg);color:var(--tx);min-height:100vh}
header{background:#0f172a;color:#fff;padding:14px 24px;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
header h1{font-size:17px;font-weight:600}
header .sub{color:#94a3b8;font-size:12px}
/* 顶部外观切换: 头部两种主题下都是深色底, 所以控件用半透明白 */
header .hsel{margin-left:auto;background:rgba(255,255,255,.1);color:#e2e8f0;border:1px solid rgba(255,255,255,.2);
  border-radius:8px;padding:5px 8px;font-size:12px;font-family:inherit;cursor:pointer;color-scheme:dark}
header .hsel:hover{background:rgba(255,255,255,.16)}
header .hsel option{background:#111a2c;color:#e2e8f0}
header .whoami{background:rgba(56,189,248,.12);color:#7dd3fc;border:1px solid rgba(125,211,252,.28);
  border-radius:8px;padding:5px 10px;font-size:12px;white-space:nowrap;cursor:default;max-width:280px;
  overflow:hidden;text-overflow:ellipsis}
header .whoami b{color:#e0f2fe;font-weight:600}
header .ver{background:rgba(148,163,184,.14);color:#cbd5e1;border:1px solid rgba(148,163,184,.28);
  border-radius:8px;padding:4px 9px;font-size:11px;font-weight:600;white-space:nowrap;cursor:pointer;
  font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
header .ver:hover{background:rgba(148,163,184,.24)}
header .ver.new{background:rgba(251,191,36,.16);color:#fcd34d;border-color:rgba(251,191,36,.45)}
.vpnbar{background:#7f1d1d;color:#fee2e2;border-bottom:1px solid #ef4444;padding:10px 24px;
  display:flex;align-items:center;gap:12px;font-size:13px;flex-wrap:wrap}
.vpnbar b{color:#fff}
.vpnbar button{background:rgba(255,255,255,.16);color:#fff;border:1px solid rgba(255,255,255,.4);
  border-radius:6px;padding:4px 10px;font-size:12px;cursor:pointer;font-family:inherit}
.vpnbar button:hover{background:rgba(255,255,255,.28)}
.wrap{max-width:1040px;margin:24px auto;padding:0 16px;display:grid;grid-template-columns:250px 1fr;gap:16px}
@media(max-width:720px){.wrap{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden}
.card h2{font-size:13px;color:var(--sub);padding:12px 16px;border-bottom:1px solid var(--line);font-weight:500;display:flex;justify-content:space-between;align-items:center}
.fold-btn{cursor:pointer;user-select:none;display:inline-block;width:16px;color:var(--sub);transition:transform .15s;font-size:11px}
.fold-btn.closed{transform:rotate(-90deg)}
.fold-hd{cursor:pointer;user-select:none}
.fold-hd:hover{color:var(--tx)}
.mc-page{display:flex;gap:10px;align-items:center;justify-content:flex-end;padding:10px 2px 0;font-size:12px;color:var(--sub)}
.mc-page button:disabled{opacity:.4;cursor:default}
#clouds{max-height:520px;overflow:auto}
.cloud{padding:11px 16px;cursor:pointer;display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid var(--line);font-size:14px}
.cloud:last-child{border-bottom:none}
.cloud:hover{background:var(--sur)}
.cloud.sel{background:var(--acc);color:var(--acc-tx);font-weight:600}
.cloud .n{font-size:11px;color:var(--sub)}
.full{grid-column:1/-1}
.main{padding:18px 20px}
.apps{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0 4px}
.app{border:1.5px solid var(--line);border-radius:8px;padding:7px 12px;cursor:pointer;font-size:13px;user-select:none;background:var(--card)}
.app.on{border-color:var(--p);background:var(--acc);color:var(--acc-tx);font-weight:600}
.app.on-else{border-color:var(--p);color:var(--p);font-weight:600;background:var(--card)}   /* 批量清单: 在其它行里的应用(淡高亮, 再点一下也加进当前行, 可同时在多行) */
.row{display:flex;align-items:center;gap:14px;margin-top:18px;flex-wrap:wrap}
/* 打包内容单独占一整行(flex-basis:100% 强制换行), 与构建模式区分开 */
.btypeline{flex-basis:100%;display:flex;align-items:center;gap:14px;flex-wrap:wrap}
.btypeline .tt{font-size:12px;color:var(--sub)}
.toggle{display:flex;align-items:center;gap:7px;font-size:14px;cursor:pointer;user-select:none}
.toggle .dim2{color:var(--sub);font-size:12px}
.autopick{display:flex;align-items:center;gap:8px;padding-left:6px;border-left:1px solid var(--line)}
.autopick .tt{font-size:12px;color:var(--sub)}
.autoinfo{display:none;margin-top:10px;border:1px dashed var(--line);border-radius:8px;padding:8px 12px;font-size:12px;color:var(--sub);line-height:1.8}
.autoinfo .t{font-weight:600;color:var(--tx)}
.autoinfo .dim{opacity:.75}
.autoinfo .btns{margin-top:6px;display:flex;gap:8px;align-items:center}
.autoinfo button{border:1px solid var(--line);background:var(--card);border-radius:7px;padding:3px 10px;font-size:11px;cursor:pointer;color:var(--sub)}
.autoinfo button:hover{background:var(--sur2);color:var(--tx)}
.autoedit{display:none;margin-top:8px;border:1px dashed var(--line);border-radius:8px;padding:10px 12px}
.autoedit .ttl{font-size:12px;font-weight:600;margin-bottom:6px}
.autoedit .foot{display:flex;justify-content:flex-end;gap:8px;align-items:center;margin-top:10px}
.autoedit .foot .dim{margin-right:auto}
.abenv{display:flex;align-items:center;gap:5px;font-size:13px;cursor:pointer;border:1px solid var(--line);border-radius:14px;padding:2px 10px;user-select:none}
.abenv:hover{background:var(--sur2)}
.abenv.on{border-color:var(--p);background:var(--acc);color:var(--acc-tx)}
.abenv input{accent-color:var(--p)}
button.go{background:var(--p);color:#fff;border:none;border-radius:9px;padding:10px 26px;font-size:15px;cursor:pointer;font-weight:600;transition:transform .15s,box-shadow .15s,filter .15s}
button.go:not(:disabled):hover{transform:translateY(-2px);box-shadow:0 6px 18px rgba(0,0,0,.3),inset 0 1px 0 rgba(255,255,255,.28);filter:brightness(1.08)}
button.go:not(:disabled):active{transform:translateY(0);box-shadow:0 2px 6px rgba(0,0,0,.25)}
button.go:disabled{opacity:.5;cursor:not-allowed}
button.go.stop{background:#dc2626}
#log{margin-top:16px;font-size:13px;line-height:2;background:#0f172a;color:#e2e8f0;border-radius:10px;padding:12px 16px;min-height:40px;max-height:300px;overflow-y:auto;display:none;white-space:pre-wrap}
#log .ok{color:#4ade80}#log .err{color:#f87171}#log .dim{color:#94a3b8}
.logbar{display:flex;align-items:center;gap:6px;margin-top:16px;font-size:11px;color:var(--sub)}
.logbar span{font-weight:700;letter-spacing:1px}
.logbar .mini-btn:first-of-type{margin-left:auto}
.logbar+#log{margin-top:8px}
.spin{display:inline-block;width:13px;height:13px;border:2px solid #64748b;border-top-color:#e2e8f0;border-radius:50%;animation:s .8s linear infinite;vertical-align:-2px;margin-right:6px}
@keyframes s{to{transform:rotate(360deg)}}
#tasks{padding:10px 14px 14px}
.tk{display:flex;align-items:center;gap:10px;padding:9px 12px;border:1px solid var(--line);border-radius:9px;margin-top:8px;font-size:13px;background:var(--card);flex-wrap:wrap}
.pbar{flex:1 0 100%;height:7px;background:var(--bar);border-radius:5px;overflow:hidden}
.pbar i{display:block;height:100%;background:linear-gradient(90deg,#3b82f6,#2563eb);border-radius:5px;transition:width .6s ease}
.pbar.q i{width:100%;background:repeating-linear-gradient(45deg,var(--bar-a) 0 8px,var(--bar-b) 8px 16px);animation:mv 1.2s linear infinite}
@keyframes mv{to{background-position:32px 0}}
.tk .nm{font-weight:600;min-width:130px;word-break:break-all}
.tk .sp{flex:1;color:var(--sub);font-size:12px;word-break:break-all}
.badge{font-size:11px;border-radius:20px;padding:2px 10px;font-weight:600;white-space:nowrap}
.b-wait{background:var(--waitb);color:var(--waitb-tx)}
.b-run{background:var(--runb);color:var(--acc-tx)}
.b-ok{background:var(--okb);color:var(--okb-tx)}
.b-err{background:var(--err-bg);color:var(--err-tx)}
.b-cancel{background:var(--canb);color:var(--canb-tx)}
.mtag{font-size:11px;border-radius:20px;padding:2px 8px;font-weight:600;white-space:nowrap;background:var(--warn);color:var(--warn-tx)}
.mtag.dc{background:var(--dc);color:var(--acc-tx)}
.mtag.opt{background:var(--opt);color:var(--opt-tx)}
.mtag.warn{background:var(--err-hov);color:var(--err);font-weight:500}
.mtag.yellow{background:var(--warn);color:var(--warn-tx);font-weight:500}
.mtag.strat{background:var(--sur2);color:var(--sub);font-weight:500}
/* ===== 批量一条龙: 底部开关条 + 扁平清单表格(应用 / 环境 / 数据中心) ===== */
/* 选项分组行: 构建 / MC 升级 / 服务重启, 左侧小标签固定, 内容换行 */
.optrow{display:flex;align-items:flex-start;gap:8px 12px;flex-wrap:wrap;padding:10px 0 0;margin-top:2px}
.opt-tt{flex:none;font-size:12px;font-weight:700;color:var(--sub);background:var(--sur);
  border:1px solid var(--line);border-radius:6px;padding:4px 10px;letter-spacing:.08em;white-space:nowrap}
.bm-bar{display:flex;align-items:center;gap:12px;margin-top:12px;padding-top:12px;border-top:1px dashed var(--line);flex-wrap:wrap}
.bm-bar .toggle,.bm-bar .go{white-space:nowrap}
.bm-bar .sp{flex:1}
.bm-toggle{display:inline-flex;align-items:center;gap:9px;cursor:pointer;user-select:none;min-width:0;flex-shrink:1;
  padding:7px 13px;border:1.5px solid var(--line);border-radius:9px;background:var(--card);transition:border-color .15s,background .15s}
.bm-toggle:hover{border-color:var(--sub)}
.bm-toggle:has(input:checked){border-color:var(--p);background:var(--acc)}
.bm-toggle input{width:15px;height:15px;accent-color:var(--p);cursor:pointer;flex-shrink:0}
.bm-toggle-t{font-weight:700;font-size:13px;white-space:nowrap;flex-shrink:0}
.bm-toggle-s{font-size:12px;color:var(--sub);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
.bm-head{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin-top:14px}
.bm-head-t{font-weight:700;font-size:13px}
.bm-head-s{font-size:12px;color:var(--sub)}
.bm-head .sp{flex:1}
.bm-addbtn{background:var(--acc);color:var(--acc-tx);border-color:var(--p);font-weight:700}
.bm-table{border:1px solid var(--line);border-radius:10px;overflow:hidden;margin-top:8px;background:var(--card)}
.bm-tr{display:grid;grid-template-columns:minmax(130px,.8fr) 118px 148px minmax(180px,1.6fr) 34px;gap:12px;align-items:center;
  padding:8px 14px;border-top:1px solid var(--line);cursor:pointer}
.bm-tr:first-child{border-top:none}
.bm-tr.cur{background:var(--sur);box-shadow:inset 3px 0 0 var(--p)}
.bm-curtag{font-style:normal;font-size:11px;font-weight:700;color:var(--acc-tx);background:var(--acc);border-radius:5px;padding:2px 8px;white-space:nowrap}
.bm-th{background:var(--sur);padding:7px 14px;font-size:12px;color:var(--sub);font-weight:600}
.bm-tr select{width:100%;min-width:0;border:1px solid var(--line);background:var(--card);color:var(--tx);
  border-radius:7px;padding:6px 8px;font-size:13px;font-family:inherit}
.bm-app{display:flex;align-items:center;gap:6px;flex-wrap:wrap;min-width:0;font-size:13px;font-weight:600}
.bm-app em{font-style:normal;font-size:11px;font-weight:400;color:var(--sub);border:1px solid var(--line);border-radius:5px;padding:1px 5px;white-space:nowrap}
.bm-badge{font-style:normal;font-weight:600;font-size:12px;background:var(--sur2);border:1px solid var(--line);border-radius:6px;padding:2px 7px}
.bm-badge .bx{font-style:normal;margin-left:5px;cursor:pointer;color:var(--sub);font-weight:700;padding:0 1px}
.bm-badge .bx:hover{color:#d64541}
.bm-mup{font-style:normal;font-size:11px;color:var(--sub);border:1px dashed var(--line);border-radius:6px;padding:2px 7px;cursor:pointer;white-space:nowrap}
.bm-mup:hover{border-color:var(--p);color:var(--p)}
.bm-dc{display:flex;gap:6px;flex-wrap:wrap;font-size:12.5px;align-items:center}
.bm-dc label{display:inline-flex;align-items:center;gap:5px;cursor:pointer;border:1.5px solid var(--line);
  border-radius:7px;padding:3px 9px;background:var(--card);transition:border-color .15s,background .15s}
.bm-dc label:has(input:checked){border-color:var(--p);background:var(--acc);font-weight:600}
.bm-dc .dim{font-size:12px}
.bm-x{border:none;background:none;color:var(--sub);cursor:pointer;font-size:14px;line-height:1;padding:5px 7px;border-radius:6px}
.bm-x:hover{background:var(--err-bg);color:var(--err-tx)}
.bm-empty{padding:16px;color:var(--sub);font-size:13px;border:1px dashed var(--line);border-radius:10px;margin-top:8px}
.bm-foot{display:flex;align-items:center;gap:10px;padding:7px 14px;border-top:1px solid var(--line);background:var(--sur)}
.bm-delay{display:flex;align-items:center;gap:10px;padding:8px 14px;border-top:1px dashed var(--line);font-size:13px;flex-wrap:wrap}
.bm-delay .dim2{font-size:12px;color:var(--sub)}
.bm-opts{border-top:1px dashed var(--line);padding:8px 14px;font-size:13px}
.bm-opts-hd{display:flex;align-items:center;gap:10px;font-weight:600}
.bm-opts-hd .dim2{font-weight:400}
.bm-add{border:none;background:none;color:var(--acc-tx);cursor:pointer;font-size:12.5px;padding:2px 0}
.bm-add:hover{text-decoration:underline}
/* ===== MC 升级选项弹窗 ===== */
.mc-modal{position:fixed;inset:0;background:var(--ovl);z-index:50;display:flex;align-items:center;justify-content:center}
.mc-box{background:var(--card);border-radius:14px;width:min(560px,94vw);max-height:86vh;overflow:auto;padding:20px 22px;box-shadow:0 20px 60px rgba(0,0,0,.25)}
.mc-box h3{font-size:16px;margin-bottom:14px}
.mc-sec{border:1px solid var(--line);border-radius:10px;padding:10px 12px;margin-top:10px}
.mc-sec .t{font-size:12px;font-weight:600;color:var(--sub);margin-bottom:8px}
.mc-env{display:flex;align-items:center;gap:8px;padding:6px 4px;cursor:pointer;font-size:13px;border-radius:7px}
.mc-env:hover{background:var(--sur)}
.mc-env input{accent-color:var(--p)}
.mc-env .u{color:var(--sub);font-size:11px;margin-left:auto}
.mc-dc{display:flex;align-items:center;gap:8px;padding:5px 4px;font-size:13px;cursor:pointer;border-radius:7px}
.mc-dc:hover{background:var(--sur)}
.mc-dc input{accent-color:var(--p)}
.mc-dc .code{color:var(--sub);font-size:11px}
.mc-meta{font-size:12px;color:var(--sub);line-height:1.6}
.mc-meta b{color:var(--tx)}
.mc-foot{display:flex;justify-content:flex-end;gap:10px;margin-top:16px}
.mc-loading{color:var(--sub);font-size:12px;padding:8px 4px}
.mc-err{color:var(--err);font-size:12px;padding:8px 4px}
.mc-dcbar{display:flex;align-items:center;gap:8px;font-size:11px;color:var(--sub);padding:2px 4px 7px;border-bottom:1px dashed var(--line);margin-bottom:7px}
.mc-dcblock{border:1px dashed var(--line);border-radius:8px;padding:8px 10px;margin-bottom:10px}
.mc-dcblock:last-child{margin-bottom:0}
.mc-dchead{font-size:12px;font-weight:600;margin-bottom:6px;display:flex;align-items:center;gap:8px}
.mc-dchead .u{color:var(--sub);font-size:11px;font-weight:400;margin-left:auto}
.mc-pwdrow{display:flex;align-items:center;gap:10px;padding:7px 0;border-bottom:1px dashed var(--line)}
.mc-pwdrow .nm{flex:1;font-size:13px;display:flex;flex-direction:column}
.mc-pwdrow .nm .u{color:var(--sub);font-size:11px}
.mc-pwdrow .pwd-in{border:1px solid var(--line);border-radius:7px;padding:5px 9px;font-size:13px;width:180px;font-family:inherit}
.mc-pwdrow .user-in{width:120px}
.mc-pwdrow .pwd-in:focus{outline:none;border-color:var(--p)}
.mc-dcbar .sp{margin-left:auto}
.mc-dcbar button{border:1px solid var(--line);background:var(--card);border-radius:6px;padding:3px 9px;font-size:11px;cursor:pointer;color:var(--sub)}
.mc-dcbar button:hover{background:var(--sur2);color:var(--tx)}
.mc-remember{background:var(--acc);color:var(--acc-tx);border-radius:6px;padding:2px 7px;font-size:11px}
.dc-ts{color:var(--sub);font-size:11px}
.mc-dchead .dc-reload{padding:2px 8px;font-size:11px;flex:none;border-radius:6px}
.mc-dchead .dc-reload:hover{background:var(--sur2);color:var(--tx);border-color:var(--p)}
.tk button{border:1px solid var(--line);background:var(--card);border-radius:7px;padding:5px 12px;font-size:12px;cursor:pointer;white-space:nowrap}
.tk button.danger{color:var(--err);border-color:var(--err-line)}
.tk button.danger:hover{background:var(--err-hov)}
.tk a.mini{background:var(--ok);color:#fff;text-decoration:none;border-radius:7px;padding:5px 12px;font-size:12px;font-weight:600;white-space:nowrap}
.empty{color:var(--sub);font-size:13px;padding:14px 4px;text-align:center}
/* ===== 预约任务 ===== */
.sched-hd{font-size:12px;color:var(--sub);padding:12px 2px 2px;font-weight:600}
.schedrow{display:flex;align-items:center;gap:9px;padding:8px 12px;border:1px dashed var(--p);border-radius:9px;margin-top:8px;font-size:13px;background:var(--acc);flex-wrap:wrap}
.sched-detail{padding:6px 14px 8px;font-size:12px;line-height:1.8;border:1px dashed var(--line);border-top:none;border-radius:0 0 9px 9px;margin-top:-6px;margin-bottom:6px;background:var(--acc)}
.logmodal{position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:90;display:flex;align-items:center;justify-content:center}
.logbox{width:min(1100px,94vw);max-height:86vh;background:var(--card);border:1px solid var(--line);border-radius:12px;display:flex;flex-direction:column;overflow:hidden}
.loghd{display:flex;align-items:center;gap:8px;padding:10px 14px;border-bottom:1px solid var(--line)}
.logtext{margin:0;padding:12px 14px;overflow:auto;font-size:12px;line-height:1.6;white-space:pre-wrap;word-break:break-all;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;flex:1}.schedrow .sr-at{font-weight:700;color:var(--p);white-space:nowrap}
.schedrow .sr-kind{font-size:11px;color:var(--sub);border:1px solid var(--line);border-radius:6px;padding:1px 6px;background:var(--card);white-space:nowrap}
.schedrow .sr-note{color:var(--tx);font-size:12.5px;word-break:break-all;flex:1;min-width:160px}
.schedrow .sr-res{color:var(--sub);font-size:11.5px;max-width:34%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.schedrow .sp{flex:1}
.schedrow .mini-btn{background:var(--card)}
.sched-tg{border-left:1px solid var(--line);padding-left:10px}
#schedPanel{margin-top:10px;padding:12px 14px;border:1px solid var(--line);border-radius:10px;background:var(--card)}
.sch-hd{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;font-size:13px;font-weight:600;margin-bottom:10px}
.sch-hd .dim{font-weight:400;font-size:12px}
.sch-grid{display:flex;gap:14px 34px;flex-wrap:wrap}
.sch-fld{display:flex;align-items:center;gap:8px;font-size:13px;flex-wrap:wrap}
.sch-fld .sch-lbl{font-weight:600;white-space:nowrap;min-width:108px}
.sch-fld input[type=time]{border:1px solid var(--line);background:var(--card);color:var(--tx);border-radius:7px;padding:4px 8px;font-size:13px}
.sch-clr{border:1px solid var(--line);background:transparent;color:var(--sub);border-radius:6px;padding:2px 8px;font-size:11px;cursor:pointer}
.sch-clr:hover{background:var(--sur2);color:var(--tx)}
.sch-tip{font-size:12px}
.sch-plan{margin-top:10px;padding:8px 10px;border-radius:8px;background:var(--sur2);font-size:12.5px;line-height:1.6;color:var(--tx)}
.sch-plan b{color:var(--p)}
.sch-plan.warn{color:var(--err)}
/* ===== 容器平台服务面板 ===== */
.kcsbar{display:flex;align-items:center;gap:10px;font-size:13px;flex-wrap:wrap;padding:12px 16px 0}
#kcs{padding:4px 16px 16px}
.kcsbar select{border:1px solid var(--line);background:var(--card);color:var(--tx);border-radius:7px;padding:5px 10px;font-size:13px}
.kcsbar .kcs-clu{color:var(--sub);font-size:12px}
.kcsbar .kcs-upd{color:var(--sub);font-size:12px}
.kcsbatch{display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:8px 16px 0;font-size:13px}
.kcsbatch label{display:flex;align-items:center;gap:5px;cursor:pointer}
.kcsbatch input[type=checkbox],.kcs-srv input[type=checkbox]{cursor:pointer;flex:none}
.kcs-srv{display:flex;align-items:center;gap:10px;padding:9px 12px;border:1px solid var(--line);border-radius:9px;margin-top:8px;font-size:13px;background:var(--card);flex-wrap:wrap}
.kcs-srv .nm{font-weight:600;min-width:120px}
.kcs-srv .img{color:var(--sub);font-size:12px;flex:1;min-width:180px;word-break:break-all}
.kcs-srv .tm{color:var(--sub);font-size:12px;white-space:nowrap}
.kcs-srv button{border:1px solid var(--line);background:var(--card);border-radius:7px;padding:5px 12px;font-size:12px;cursor:pointer;white-space:nowrap}
.kcs-srv button:hover{background:var(--sur2)}
.kcs-srv button.danger{color:var(--err);border-color:var(--err-line)}
.kcs-srv .rsn{color:var(--err);font-size:12px}
.kcs-f{display:flex;align-items:center;gap:10px;padding:8px 0;border-bottom:1px dashed var(--line)}
.kcs-f label{width:76px;font-size:13px;color:var(--sub);flex:none}
.kcs-f input{flex:1;border:1px solid var(--line);border-radius:7px;padding:6px 10px;font-size:13px;font-family:inherit;background:var(--card);color:var(--tx)}
.kcs-f input:focus{outline:none;border-color:var(--p)}
.prodtag{display:inline-block;background:var(--err-bg);color:var(--err-tx);font-size:10px;font-weight:700;border-radius:5px;padding:1px 5px;margin-left:5px;vertical-align:1px}
.mini-btn{border:1px solid var(--line);background:var(--card);border-radius:7px;padding:4px 12px;font-size:12px;cursor:pointer;color:var(--sub)}
.mini-sel{border:1px solid var(--line);background:var(--card);border-radius:7px;padding:4px 6px;font-size:12px;color:var(--tx);cursor:pointer}
.mini-sel:disabled{opacity:.45;cursor:default}
.svcbar{display:inline-flex;align-items:center;gap:4px;margin-left:2px}
.svcbar .mini-sel{padding:2px 4px;font-size:11px}
.svcbar .mini-btn{padding:3px 8px;font-size:11px}
/* MC 升级记录行: 上下两行(上=标识/操作, 下=补丁文件/日志/时间/动作), 避免单行拥挤 */
/* 记录详情展开块: 点击「详情」后显示补丁包/环境/数据中心/选项/重启 + 完整执行日志 */
.mcdet{border-top:1px solid var(--line);background:var(--sur);padding:10px 14px;font-size:12.5px}
.tk-mcsub{border-top:1px dashed var(--line);margin-top:9px;padding-top:9px}
.tk-mctt{font-weight:700;font-size:12.5px;margin-bottom:7px;display:flex;align-items:center;gap:8px}
/* 批量部署: 清单逐项一行(应用多也放得下), 详情里逐项结果 */
.bm-list{display:flex;flex-wrap:wrap;gap:4px;margin:5px 0 2px}
.bm-it{font-size:11px;background:var(--sur2);border:1px solid var(--line);border-radius:6px;
  padding:2px 7px;color:var(--sub);white-space:nowrap;max-width:100%;overflow:hidden;text-overflow:ellipsis}
.bm-it.ok{color:var(--ok);border-color:var(--ok)}
.bm-it.bad{color:var(--err);border-color:var(--err)}
.bm-detlist{margin:8px 0 2px;display:flex;flex-direction:column;gap:3px}
.bm-det{font-size:12px;padding:2px 0}
.bm-mtlog{border-top:1px dashed var(--line);margin-top:9px;padding-top:9px}
.mcdet .kv{display:flex;flex-wrap:wrap;gap:5px 16px;margin-bottom:9px}
.mcdet .kv span b{color:var(--sub);font-weight:600;margin-right:4px}
.mcdet .kv span{display:inline-flex;align-items:baseline}
.mcdet .logs{max-height:240px;overflow:auto;background:var(--bg,var(--card));border:1px solid var(--line);border-radius:8px;padding:8px 10px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;line-height:1.7;white-space:pre-wrap;word-break:break-all}
#mctasks .tk{flex-direction:column;align-items:stretch;gap:6px;padding:8px 12px}
#mctasks .mc-row1,#mctasks .mc-row2{display:flex;align-items:center;gap:10px;min-width:0;flex-wrap:wrap}
#mctasks .mc-row2 .sp{flex:1;min-width:0}
/* 服务映射维护弹窗的行 */
.svcrow{display:grid;grid-template-columns:1.05fr .95fr 1.55fr .8fr auto;gap:6px;align-items:start;margin-top:6px}
.svcrow input,.svcrow select{border:1px solid var(--line);background:var(--card);border-radius:7px;padding:5px 8px;
  font-size:12px;color:var(--tx);min-width:0;font-family:inherit}
.svcrow.svchead{margin-top:12px;font-size:11px;color:var(--sub);align-items:center}
.svcrow.svchead span{padding-left:2px}
.sv-svcs{display:flex;flex-wrap:wrap;gap:4px;align-items:center;border:1px solid var(--line);background:var(--card);
  border-radius:7px;padding:3px 6px;min-height:29px}
.sv-chip{display:inline-flex;align-items:center;gap:4px;background:var(--sur2);border:1px solid var(--line);
  border-radius:6px;padding:1px 5px;font-size:11px;color:var(--tx);white-space:nowrap}
.sv-chip b{cursor:pointer;color:var(--sub);font-weight:400;padding:0 1px}
.sv-chip b:hover{color:var(--err)}
.sv-svcadd{border:none!important;background:transparent!important;padding:1px 2px!important;font-size:11px!important;
  color:var(--sub)!important;max-width:118px;cursor:pointer}
/* ===== 深色模式: 由 html[data-theme] 决定 =====
   深色/浅色/跟随系统统一在 <head> 的小脚本里换算成 data-theme=dark|light,
   「跟随系统」时若系统外观变化会重新换算, 所以这里不再用 prefers-color-scheme 媒体查询 */
:root[data-theme="dark"]{
  color-scheme:dark;
  --bg:#0b1220;--card:#111a2c;--tx:#e2e8f0;--sub:#8fa0b8;--line:#243044;
  --sur:#18233a;--sur2:#1e293b;--acc:#1d3557;--acc-tx:#7cb0ff;
  --warn:#3d2f0c;--warn-tx:#fbbf24;--dc:#1d3557;--opt:#39300c;--opt-tx:#fde047;
  --bar:#243044;--bar-a:#334155;--bar-b:#1a2438;
  --err:#f87171;--err-bg:#3d1a1a;--err-tx:#fca5a5;--err-line:#6b2222;--err-hov:#2e1414;
  --okb:#123121;--okb-tx:#4ade80;--runb:#1d3557;--waitb:#1e293b;--waitb-tx:#8fa0b8;--canb:#1e293b;--canb-tx:#64748b;
  --ovl:rgba(0,0,0,.65);
}
:root[data-theme="dark"] header{background:#0a101d}
</style>
<script>
/* 主题: 尽早执行, 避免深色系统下先闪一下浅色。auto=跟随系统(默认) */
(function(){
  var m='auto';
  try{ m=localStorage.getItem('wb_theme')||'auto'; }catch(e){}
  if(m!=='light'&&m!=='dark')m='auto';
  var dark=(m==='dark')||(m==='auto'&&window.matchMedia&&window.matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.setAttribute('data-theme',dark?'dark':'light');
})();
</script>
</head>
<body>
<header>
  <h1>🏭 补丁一条龙</h1>
  <span class="ver" id="ver" title="当前工具版本号，点击复制版本信息发给管理员核对是否最新版">v…</span>
  <span class="sub">选云 → 选应用 → 每个应用独立构建 · 可随时单独取消</span>
  <span class="whoami" id="whoami" title="当前工具所在电脑（用户名@计算机名），日志里也按这个记录，方便追责">🖥 <b>…</b></span>
  <select id="themesel" class="hsel" onchange="themeSet(this.value)" title="外观：深色 / 浅色 / 跟随系统">
    <option value="auto">🖥 跟随系统</option>
    <option value="light">☀️ 浅色</option>
    <option value="dark">🌙 深色</option>
  </select>
  <button class="mini-btn" id="notifybtn" onclick="notifyToggle()" style="margin-left:8px"></button>
  <button class="mini-btn" onclick="logOpen()" style="margin-left:6px" title="查看最近运行日志，或打包下载发给别人分析">📜 日志</button>
</header>
<div id="vpnbar" class="vpnbar" style="display:none">
  <b>⚠️ <span id="vpnmsg">内网连接异常，自动敲醒失败，请检查 VPN（aTrust）连接</span></b>
  <button onclick="vpnRetry()">↻ 立即重试</button>
  <span style="color:#fecaca">连上 VPN 后工具会自动恢复，无需手动打开内网网页</span>
</div>
<div id="logmodal" class="logmodal" style="display:none">
  <div class="logbox">
    <div class="loghd">
      <b>运行日志</b>
      <span class="dim" id="loginfo"></span>
      <span class="sp"></span>
      <button class="mini-btn" onclick="logReload()">↻ 刷新</button>
      <button class="mini-btn" onclick="logDownload(1)">📦 今天</button>
      <button class="mini-btn" onclick="logDownload(3)">📦 近3天</button>
      <button class="mini-btn" onclick="$('logmodal').style.display='none'">✕ 关闭</button>
    </div>
    <pre id="logtext" class="logtext">加载中…</pre>
  </div>
</div>
<div class="wrap">
  <div class="card">
    <h2>选择产品云</h2>
    <div id="clouds"><div class="cloud">加载中…</div></div>
  </div>
  <div class="card">
    <h2 id="jobTitle">请先选择左侧的产品云</h2>
    <div class="main">
      <div class="apps" id="apps"></div>
      <div class="optrow">
        <span class="opt-tt">构建</span>
        <label class="toggle"><input type="radio" name="mode" value="split" checked> 每应用独立构建<span class="dim2">（可单独取消）</span></label>
        <label class="toggle"><input type="radio" name="mode" value="combined"> 合并为一个构建<span class="dim2">（出一个补丁）</span></label>
        <div class="btypeline">
          <span class="tt">打包内容：</span>
          <label class="toggle"><input type="radio" name="btype" value="code" checked> 仅代码</label>
          <label class="toggle"><input type="radio" name="btype" value="meta"> 仅元数据</label>
          <label class="toggle"><input type="radio" name="btype" value="all"> 全部<span class="dim2">（代码+元数据和数据库脚本）</span></label>
        </div>
        <label class="toggle"><input type="checkbox" id="auto" checked> 跑完自动下载补丁<span class="dim2">（存到本机下载目录，仅本地留存；MC 升级不需要）</span></label>
      </div>
      <div class="optrow" id="optrow-mc">
        <span class="opt-tt">MC 升级</span>
        <label class="toggle"><input type="checkbox" id="automc"> 构建成功后自动升级MC<span class="dim2">（右侧勾选环境即开启；用上次的 MC 参数；关掉浏览器也会执行）</span></label>
        <span class="autopick" id="autopick"><span class="tt">升级到：</span></span>
        <button class="mini-btn" id="optsbtn" type="button" onclick="optsEditToggle()" title="配置升级选项默认模板：按打包内容三档（仅代码/仅元数据/全部）分别预选，保存后以后升级自动跟随，弹窗/批量不再单独问">⚙ 升级参数</button>
        <button class="mini-btn" id="autoeditbtn" type="button" onclick="autoEditToggle()" title="调整自动升级的数据中心（按环境分组勾选）">✎ 数据中心</button>
      </div>
      <div id="autoedit" class="autoedit"></div>
      <div id="optsedit" class="autoedit"></div>
      <div class="optrow">
        <span class="opt-tt">服务重启</span>
        <label class="toggle"><input type="checkbox" id="autorestart"> MC升级完自动重启服务<span class="dim2">（默认随打包内容：仅元数据不重启，仅代码/全部重启；重启哪个服务看「🔧 服务映射」里的配置——没配置的云默认兜底重启该环境全部 mservice，可在映射里关闭；一朵云可配多个服务同时重启；生产环境走生产平台 sg-prod，红字环境请谨慎）</span></label>
        <select id="ars" class="mini-sel" title="自动重启使用的方式">
          <option value="1">滚动重启</option>
          <option value="2">快速重启</option>
        </select>
        <label class="toggle" title="预约重启：勾选后填时间, MC升级完成后等到该时刻才自动重启(到点前可在 MC 升级记录里取消预约); 不勾=升级完成立即重启"><input type="checkbox" id="aron"> 预约重启</label>
        <input id="arst" type="time" class="mini-sel" title="预约重启时间：升级完成后等到该时刻才自动重启；到点前可在 MC 升级记录里点「取消预约」改为立即重启" style="padding:4px 6px">
        <label class="toggle" title="元数据延迟生效(生产错峰发布用)：勾选后自动升级先只升应用仓库(代码白天先上, 服务不重启就不加载, 不影响在线业务)；元数据(数据中心升级+元数据重建)到右侧时间自动补跑, 补跑完才触发自动重启。仅打包内容为「全部(代码+元数据)」的补丁生效, 仅代码/仅元数据自动忽略。"><input type="checkbox" id="mmdauto"> 元数据延迟生效<span class="dim2">（先只升代码，到点补跑元数据）</span></label>
        <input id="mmdautot" type="time" class="mini-sel" value="20:55" title="元数据自动补跑时间：到该时刻自动补跑数据中心升级+元数据重建" style="padding:4px 6px">
      </div>
      <div class="bm-bar">
        <label class="bm-toggle" title="批量一条龙：一次把补丁按顺序打到多个环境/多个数据中心。上方勾选的应用会自动出现在下方清单，每行选环境和数据中心">
          <input type="checkbox" id="batchon" onchange="bmToggle(this.checked)">
          <span class="bm-toggle-t">🔥 批量一条龙</span>
          <span class="bm-toggle-s">多个环境 / 多个数据中心，一次打完</span>
        </label>
        <span class="sp"></span>
        <label class="toggle sched-tg" title="预约：勾上后在下方分别填「预约打包时间」和「预约升级时间」（批量模式为「预约部署时间」）。留空打包=现在立刻打包；留空升级=打包完立即执行。预约存在服务端，关掉浏览器也会执行"><input type="checkbox" id="schedon" onchange="schedSyncGo()"> ⏰ 预约</label>
        <button class="go" id="go" disabled>🚀 开始构建</button>
        <button class="go stop" onclick="mcStopAll()" title="一键急停：停掉当前所有正在运行/排队的 MC 升级和构建任务。点错了想立刻刹车时用，避免只取消了子构建又被批量自动重试">⏹ 一键急停</button>
      </div>
      <div id="schedPanel" style="display:none">
        <div class="sch-hd"><span>⏰ 预约时间</span><span class="dim" id="schHdTip">两个时间至少填一个，留空表示立即执行</span></div>
        <div class="sch-grid">
          <div class="sch-fld">
            <span class="sch-lbl">📦 预约打包时间</span>
            <input id="schPkg" type="time" class="mini-sel" onchange="schedSyncGo()">
            <button type="button" class="sch-clr" onclick="schClear('pkg')" title="清空 = 现在立刻打包">清空</button>
            <span class="dim sch-tip" id="schPkgTip">留空 = 现在立刻打包</span>
          </div>
          <div class="sch-fld">
            <span class="sch-lbl" id="schUpLbl">⏰ 预约升级时间</span>
            <input id="schUp" type="time" class="mini-sel" onchange="schedSyncGo()">
            <button type="button" class="sch-clr" onclick="schClear('up')" title="清空 = 打包完立即执行">清空</button>
            <span class="dim sch-tip" id="schUpTip">留空 = 打包完立即升级</span>
          </div>
        </div>
        <div class="sch-plan" id="schPlan"></div>
      </div>
      <div id="batchpanel" style="display:none">
        <div class="bm-head">
          <span class="bm-head-t">部署清单</span>
          <span class="bm-head-s">一行 = 一个补丁。点「<b>＋ 另起一行</b>」建新行，再点上方应用就落进带 <b>⬅ 落到这里</b> 标记的行；再点一下=拿掉；应用在别的行时再点一下=也加进当前行（同一应用可打多个环境）。</span>
          <span class="sp"></span>
          <button class="mini-btn bm-addbtn" onclick="bmNewRow()" title="新建一个空行并设为当前行，之后点上方应用都落到这一行">＋ 另起一行</button>
          <button class="mini-btn" onclick="bmMergeAll()" title="所有行并成一行：全部应用打成一个补丁，环境/数据中心沿用第一行">⇇ 全部并一行</button>
          <button class="mini-btn" onclick="bmSplitAll()" title="全部拆开：每个应用一行，各自继承所在行的环境/数据中心">⇏ 全部拆开</button>
        </div>
        <div id="bmrows"></div>
        <div class="bm-opts"><div class="bm-opts-hd"><span class="dim2">⚙ 升级选项按主界面「⚙ 升级参数」保存的默认模板执行（每行跟随自己的打包内容档位，这里不再单独配置）</span></div></div>
        <div class="bm-delay"><label><input type="checkbox" id="bmmd"> 元数据延迟生效
          <input type="time" id="bmmdt" value="20:55" style="margin-left:6px" disabled></label>
          <span class="dim2" title="勾选后各行先只升应用仓库（代码白天先上、服务不重启就不生效），到指定时间自动补跑元数据（数据中心升级+元数据重建）—— 适合生产「白天发包、晚上生效」。仅代码/仅元数据的行自动忽略延迟。">各行先只升应用仓库，到点统一补跑元数据（适合生产白天发包、晚上生效）</span></div>
      </div>
      <div id="autoinfo" class="autoinfo"></div>
      <div id="logbar" class="logbar" style="display:none"><span>日志</span><button class="mini-btn" onclick="logCopy()" title="复制全部日志内容">⧉ 复制</button><button class="mini-btn" onclick="logClear()" title="清空日志区">🧹 清屏</button></div>
      <div id="log"></div>
    </div>
  </div>
  <div class="card full">
    <h2><span class="fold-hd" onclick="togglePanel('tasks','ftasks')"><span class="fold-btn" id="ftasks">▾</span>任务列表 <span style="font-weight:400">（一行一个构建；多应用可独立构建或合并打包，运行中可取消；进度为估算，阶段名为真实阶段）</span></span>
        <button class="mini-btn" onclick="clearDone()" title="移除已结束的构建任务记录, 并顺带删除本地已下载的补丁包(进行中的任务在用的会保留)">清理已结束</button></h2>
    <div id="schedlist"></div>
    <div id="tasks"><div class="empty">暂无任务。选好应用点「开始构建」即可。</div></div>
  </div>
  <div class="card full">
    <h2><span class="fold-hd" onclick="togglePanel('mctasks','fmctasks')"><span class="fold-btn" id="fmctasks">▾</span>MC 升级记录 <span style="font-weight:400">（把构建出的补丁上传到金蝶 MC 管理中心并执行集群升级；点构建成功任务上的「🚀 升级MC」发起）</span></span>
        <button class="mini-btn" onclick="pwdOpen()" title="维护各 MC 环境的登录账号与密码（MC 会定期改密码）">🔑 MC 账号密码</button>
        <button class="mini-btn" onclick="clearMc()" title="移除已结束的 MC 升级记录, 并顺带删除本地已下载的补丁包(进行中的任务在用的会保留)">清理已结束</button></h2>
    <div id="mctasks"><div class="empty">暂无 MC 升级记录。</div></div>
  </div>
  <div class="card full">
    <h2><span class="fold-hd" onclick="togglePanel('kcs','fkcs')"><span class="fold-btn" id="fkcs">▾</span>容器平台服务 <span style="font-weight:400">（金蝶云原生平台 · 手动重启各环境的服务；状态实时查询，重启后自动跟踪到恢复运行）</span></span>
        <button class="mini-btn" onclick="kcsPwdOpen()" title="维护容器平台登录账号/密码（改完立即验证并生效）">🔑 平台密码</button>
        <button class="mini-btn" onclick="svcMapOpen()" title="维护「哪朵云升级完要重启哪个服务」；不确定的可以自己补充">🔧 服务映射</button>
        <button class="mini-btn" onclick="kcsRefresh()" title="重新查询服务列表；环境列表没加载出来时会自动重新初始化">↻ 刷新</button></h2>
    <div id="kcsbar" class="kcsbar"></div>
    <div id="kcsbatch" class="kcsbatch">
      <label title="全选 / 取消全选当前环境可重启的服务"><input type="checkbox" id="kcsall" onchange="kcsSelectAll(this.checked)"> 全选</label>
      <label title="只勾选当前环境所有 mservice 开头的服务（不含重启中），与「未映射云默认重启全部 mservice」一致"><input type="checkbox" id="kcsmsall" onchange="kcsSelectMservice(this.checked)"> 全选 mservice</label>
      <span id="kcscnt" class="dim">已选 0 个</span>
      <button class="mini-btn" id="kcsbatchbtn" onclick="kcsBatchRestart()" disabled>🔄 批量重启</button>
      <button class="mini-btn" onclick="kcsClearSel()">清空选择</button>
      <span class="dim" style="font-size:12px">勾选多个服务后一键下发（支持立即 / 预约、滚动 / 快速重启）</span>
    </div>
    <div id="kcssched" style="display:flex;flex-direction:column;gap:6px;margin:8px 0"></div>
    <div id="kcs"><div class="empty">加载中…</div></div>
  </div>
</div>
<div id="mcmodal" class="mc-modal" style="display:none" onclick="if(event.target===this)mcClose()">
  <div class="mc-box">
    <h3>🚀 上传 MC 并升级</h3>
    <div id="mcbody"></div>
    <div class="mc-foot" style="align-items:center">
      <span class="dim" style="margin-right:auto;display:flex;align-items:center;gap:6px">⏰ 预约升级时间
        <input type="time" id="mcat" title="预约升级：到点自动上传补丁并升级（含生产时必须选 11:45-13:00 或 21:00-22:00 内的时间）"></span>
      <button class="mini-btn" id="mcgoat" onclick="mcGo(true)" title="填好预约时间后点这里：到点自动上传补丁并升级（含生产时预约时间必须在 11:45-13:00 / 21:00-22:00 内）">⏰ 预约升级</button>
      <button class="mini-btn" onclick="mcClose()">取消</button>
      <button class="go" id="mcgo" onclick="mcGo()">确认升级</button>
    </div>
  </div>
</div>
<div id="pwdmodal" class="mc-modal" style="display:none" onclick="if(event.target===this)pwdClose()">
  <div class="mc-box">
    <h3>🔑 MC 环境账号密码维护</h3>
    <div class="mc-meta">各 MC 环境的登录账号与密码都在这里维护，保存后优先于内置默认；登录失败时会自动按「原密码 +1/+2/+3、-1/-2/-3」尝试，
      试出有效密码后自动回写到这里；连续失败则提示你手动修改。</div>
    <div id="pwdbody"><div class="mc-loading">加载中…</div></div>
    <div class="mc-foot">
      <button class="mini-btn" onclick="pwdClose()">取消</button>
      <button class="go" onclick="pwdSave()">保存</button>
    </div>
  </div>
</div>
<div id="svcmapmodal" class="mc-modal" style="display:none" onclick="if(event.target===this)svcMapClose()">
  <div class="mc-box" style="max-width:780px">
    <h3>🔧 云 → 服务 映射维护</h3>
    <div class="mc-meta">升级完成后的自动重启、以及记录行里的「预约重启 / 立即重启」，都按这里的规则找要重启的服务：
      云和环境都从下拉里选（云名用包含匹配，如「供应链」能匹配「供应链云」「抚顺供应链云」）；限定了环境的规则优先于「全部环境」。
      <b>一朵云可以配多个服务，重启时会同时下发</b>；<b>没有配置的云默认兜底重启该环境全部 mservice</b>（可在下方关闭；关闭后则不会自动重启，也不能「立即重启」）。
      云→服务规则没有内置预设，全部由你维护。</div>
    <div id="svcmapbody"><div class="mc-loading">加载中…</div></div>
    <div class="mc-foot">
      <button class="mini-btn" onclick="svcMapClose()">取消</button>
      <button class="go" id="svcmapsave" onclick="svcMapSave()">保存</button>
    </div>
  </div>
</div>
<div id="kcsmodal" class="mc-modal" style="display:none" onclick="if(event.target===this)kcsPwdClose()">
  <div class="mc-box">
    <h3>🔑 容器平台登录维护</h3>
    <div class="mc-meta">平台账号密码变动时改这里，保存后立即用新密码登录验证一次；验证通过后面板自动恢复，失败时保留填写内容可继续修改。会话过期会自动用这里的密码重登。</div>
    <div id="kcspwdbody"><div class="mc-loading">加载中…</div></div>
    <div class="mc-foot">
      <button class="mini-btn" onclick="kcsPwdClose()">取消</button>
      <button class="go" id="kcspwdsave" onclick="kcsPwdSave()">保存并验证</button>
    </div>
  </div>
</div>
<div id="kcsrmodal" class="mc-modal" style="display:none" onclick="if(event.target===this)kcsRestartClose()">
  <div class="mc-box">
    <h3 id="kcsrh3">🔄 重启服务</h3>
    <div class="mc-meta" id="kcsrname"></div>
    <div id="kcsrprod" class="mc-err" style="display:none;margin-bottom:8px"></div>
    <div>
      <label class="mc-env" style="align-items:flex-start"><input type="radio" name="kcsrstrategy" value="1" checked style="margin-top:3px"><span>滚动重启<span class="u">新的实例启动成功后才会停止旧的实例(推荐)</span></span></label>
      <label class="mc-env" style="align-items:flex-start"><input type="radio" name="kcsrstrategy" value="2" style="margin-top:3px"><span>快速重启<span class="u">先停止所有旧的实例再启动新的实例, 重启过程会使服务暂时不可用</span></span></label>
    </div>
    <div style="margin-top:10px;font-size:13px;display:flex;align-items:center;gap:10px;flex-wrap:wrap">
      <span>执行时间：</span>
      <label><input type="radio" name="kcsrrun" value="now" checked onchange="$('kcsrat').disabled=true"> 立即</label>
      <label><input type="radio" name="kcsrrun" value="at" onchange="$('kcsrat').disabled=false;$('kcsrat').focus()"> 预约</label>
      <input id="kcsrat" type="datetime-local" disabled style="border:1px solid var(--line);background:var(--card);color:var(--tx);border-radius:7px;padding:5px 8px;font-size:13px">
    </div>
    <div class="mc-foot">
      <button class="mini-btn" onclick="kcsRestartClose()">取消</button>
      <button class="go" id="kcsrgo" onclick="kcsRestartGo()">确定重启</button>
    </div>
  </div>
</div>
<div id="mcsvcmodal" class="mc-modal" style="display:none" onclick="if(event.target===this)mcSvcDlgClose()">
  <div class="mc-box">
    <h3 id="mcsvch3">⏰ 预约重启服务</h3>
    <div class="mc-meta" id="mcsvcname"></div>
    <div>
      <label class="mc-env" style="align-items:flex-start"><input type="radio" name="mcsvcstrat" value="1" style="margin-top:3px"><span>滚动重启<span class="u">新实例就绪后再停旧实例，过程中服务不中断（推荐）</span></span></label>
      <label class="mc-env" style="align-items:flex-start"><input type="radio" name="mcsvcstrat" value="2" style="margin-top:3px"><span>快速重启<span class="u">先停全部实例再启动，重启过程中服务暂不可用（见效快）</span></span></label>
    </div>
    <div id="mcsvctimerow" style="margin-top:10px;font-size:13px;display:flex;align-items:center;gap:8px;flex-wrap:wrap">
      <span>重启时间：</span>
      <input id="mcsvcat" type="time" class="mini-sel" style="padding:4px 8px;font-size:13px">
      <span class="dim" style="font-size:12px">升级还没跑完时会等升级完成后再重启</span>
    </div>
    <div class="mc-foot">
      <button class="mini-btn" onclick="mcSvcDlgClose()">取消</button>
      <button class="go" id="mcsvcgo" onclick="mcSvcDlgGo()">确定预约</button>
    </div>
  </div>
</div>
<script>
let JOBS=[], sel=null, picked=new Set(), TASKS=[], seenState={}, running=false;
// 2026-12-22: 这三个应用(安阳/东特二开)用了本部专属数据, 只能发本部数据中心。
// 本部判定(按该环境全部数据中心列表): 优先名字含"本部数据中心"; 一个都没有时(如184只有"本部、物流")取精确的"本部"。
// "本部成本还原"始终不算。前端限制勾选 + 后端兜底(dc_targets_check 同样判定, 所有环境生效)。
const HQ_ONLY_APPS=['sggk_ay_ext','sggk_dttg_ext','sggk_im_ay_ext'];
const HQ_DC_KEYWORD='本部数据中心';
function hqHasApp(apps){return (apps||[]).some(a=>HQ_ONLY_APPS.includes(a));}
function hqFilterDcs(apps,dcs){
  if(!hqHasApp(apps))return (dcs||[]);
  const list=(dcs||[]).map(n=>String(n));
  const hit=list.filter(n=>n.includes(HQ_DC_KEYWORD));
  return hit.length?hit:list.filter(n=>n.trim()==='本部');
}
// 2026-12-22: 抚顺的云(抚顺钢铁云/抚顺供应链云)只能发抚顺数据中心。按「云」判定(不按应用名):
// 抚顺供应链云应用跟本部同名, 且抚顺钢铁云以后可能加应用; 用 job/cloud 里的云名判断才精准。
// 与后端 dc_targets_check / _is_fs_cloud 一致。
const FS_ONLY_CLOUDS=['抚顺钢铁云','抚顺供应链云'];
const FS_DC_KEYWORD='抚顺数据中心';
function fsHasCloud(cloud,job){
  const c=String(cloud||'').trim(), j=String(job||'').trim();
  return FS_ONLY_CLOUDS.some(fs=>c===fs||j===fs||j.startsWith(fs+'_流水线')||j.startsWith(fs+'_'));
}
function fsFilterDcs(cloud,job,dcs){
  return (dcs||[]).map(n=>String(n)).filter(n=>n.includes(FS_DC_KEYWORD));
}
// 2026-12-22: 物流/道通专属应用 —— 只能发各自对应数据中心(与 meta 无关)。
// sggk_sgwl_ext→物流(物流数据中心/物流), sggk_dtqh_ext→道通(道通期货数据中心+道通资本数据中心)。
const SPECIAL_DC_APPS={'sggk_sgwl_ext':'物流','sggk_dtqh_ext':'道通'};
const SPECIAL_DC_LABEL={'物流':'物流数据中心','道通':'道通数据中心(期货/资本)'};
function specialAppOf(apps){const a=(apps||[]).find(x=>SPECIAL_DC_APPS[x]);return a?SPECIAL_DC_APPS[a]:'';}
function specialFilterDcs(keyword,dcs){return (dcs||[]).map(n=>String(n)).filter(n=>n.includes(keyword));}
// 统一的数据中心限制。返回 {on, allowed, label, names, disabled, tip}
//   on/allowed/label/names: 专属限制(抚顺云/三应用本部/物流道通应用) —— 只显示 allowed
//   disabled: 含元数据时禁止勾选的DC(其它应用打物流/道通) —— 显示为灰、勾不了
//   tip: 展示给用户的提示文案
function dcLimit(apps,cloud,job,dcs,meta){
  const list=(dcs||[]).map(n=>String(n));
  // 专属应用优先级最高(与 meta 无关)
  const sp=specialAppOf(apps);
  if(sp){
    const allowed=specialFilterDcs(sp,list);
    // 专属应用与其它应用混在一行 + 含元数据 -> 其它应用元数据会涌入专属DC: 该行禁用(仅代码才行)
    const otherApps=(apps||[]).filter(x=>!SPECIAL_DC_APPS[x]);
    const mixBlock=(meta===true&&otherApps.length>0);
    return {on:true,allowed,disabled:mixBlock?allowed.slice():[],mixBlock:mixBlock,label:SPECIAL_DC_LABEL[sp],names:(apps||[]).find(x=>SPECIAL_DC_APPS[x]),
      tip:mixBlock?('⚠ 该行含专属应用与其它应用('+otherApps.join('/')+')且打包内容含元数据, 其它应用元数据会涌入「'+SPECIAL_DC_LABEL[sp]+'」; 请拆成独立行, 或把打包内容改为「仅代码」'):
          ('只能发「'+SPECIAL_DC_LABEL[sp]+'」'+(allowed.length?'':'，但本环境没有对应数据中心，请改选环境'))};
  }
  if(fsHasCloud(cloud,job))return {on:true,allowed:fsFilterDcs(cloud,job,list),disabled:[],label:'抚顺',names:'抚顺的云',tip:'只能发「抚顺数据中心」'};
  if(hqHasApp(apps))return {on:true,allowed:hqFilterDcs(apps,list),disabled:[],label:'本部',names:HQ_ONLY_APPS.join('/')+' 中的应用',tip:'只能发本部数据中心'};
  // 其它应用 + 含元数据: 物流/道通DC 禁用勾选(仅代码才放行)
  let disabled=[];
  if(meta===true){disabled=list.filter(n=>n.includes('物流')||n.includes('道通'));}
  return {on:false,allowed:list,disabled,label:'',names:'',tip:disabled.length?'含元数据的补丁不能发物流/道通数据中心（仅代码可以）':''};
}
function dcCbDisabled(lim,n){return lim.disabled&&lim.disabled.map(String).includes(String(n));}
// 生产操作时段(与后端 PROD_WRITE_WINDOWS 一致): 仅 11:45-13:00、21:00-22:00 允许, 其余时间被拒绝
const PROD_WINDOW_TIP='\n\n⏰ 生产升级/重启仅在 11:45-13:00、21:00-22:00 两个时段允许（跑制品/构建随时可以）；窗口外请用「⏰ 预约升级 / ⏰ 预约重启」选窗口内时间，或预约后让系统自动顺延到下一个允许窗口；立即执行会被系统拒绝。';
const $=id=>document.getElementById(id);
const esc=s=>String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
const STATE={queued:['b-wait','排队中'],building:['b-run','构建中'],success:['b-ok','成功'],
             failed:['b-err','失败'],cancelled:['b-cancel','已取消'],error:['b-err','出错']};
const MCST={queued:['b-wait','MC排队'],running:['b-run','MC升级中'],success:['b-ok','MC升级成功'],
            partial:['b-run','MC部分成功'],error:['b-err','MC升级失败'],wait:['b-wait','待预约升级']};
function log(msg){
  const l=$('log'),bar=$('logbar');
  if(msg===null){l.innerHTML='';l.style.display='none';bar.style.display='none';return;}
  l.style.display='block';bar.style.display='flex';
  // 用户在底部附近(贴底跟随)才自动滚下去; 往上翻历史时不打扰
  const follow = l.scrollHeight - l.scrollTop - l.clientHeight < 40;
  l.innerHTML+=`<div>${msg}</div>`;
  if(follow)l.scrollTop=l.scrollHeight;
}
function logClear(){log(null);}
function logCopy(){
  const txt=[...document.querySelectorAll('#log > div')].map(d=>d.textContent).join('\n');
  (navigator.clipboard&&navigator.clipboard.writeText?navigator.clipboard.writeText(txt):Promise.reject())
    .then(()=>log('<span class="dim">⧉ 已复制日志到剪贴板</span>'))
    .catch(()=>log('<span class="err">⧉ 复制失败(浏览器限制), 请手动选择复制</span>'));
}
async function api(url,opt){
  const c=new AbortController();const t=setTimeout(()=>c.abort(),15000);
  try{const r=await fetch(url,{...opt,signal:c.signal});return await r.json();}
  finally{clearTimeout(t);}
}
function saveAs(url,fname){ // 触发浏览器保存
  const a=document.createElement('a');
  a.href=url;a.download=fname||'';a.style.display='none';
  document.body.appendChild(a);a.click();
  setTimeout(()=>a.remove(),1500);
}
let VER='',WHOAMI='',VPNFAILS=0;
function browserKnock(){
  // 浏览器侧打一下内网入口, 复现"打开网页唤醒"效果(不读响应, 仅触发 aTrust 隧道重建)
  ['http://10.88.7.146:5432/','http://10.88.7.151:8090/mc/'].forEach(u=>{
    try{const im=new Image();im.referrerPolicy='no-referrer';im.src=u+'?knock='+Date.now();}catch(e){}
  });
}
async function vpnRetry(){
  const el=$('vpnmsg');if(el)el.textContent='正在敲醒内网隧道…';
  try{await api('/api/tunnel',{method:'POST'});}catch(e){}
  browserKnock();
  setTimeout(checkTunnel,3500);
}
async function checkTunnel(){
  try{
    const d=await api('/api/tunnel');
    if(!d||!d.ok)return;
    const bar=$('vpnbar');if(!bar)return;
    if(d.vpn&&!d.vpn.ok){
      bar.style.display='flex';
      const el=$('vpnmsg');if(el)el.textContent=d.vpn.msg||'内网连接异常，请检查 VPN（aTrust）连接';
      if(VPNFAILS<2){VPNFAILS++;browserKnock();}
    }else{bar.style.display='none';VPNFAILS=0;}
  }catch(e){}
}
function verCopy(){
  const el=$('ver');if(!el||!VER)return;
  const info='v'+VER+(WHOAMI?(' · '+WHOAMI):'');
  const done=()=>{const old=el.textContent;el.textContent='✓ 已复制';setTimeout(()=>{el.textContent=old;},1500);};
  if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(info).then(done).catch(()=>{});}
  else{const ta=document.createElement('textarea');ta.value=info;document.body.appendChild(ta);ta.select();
    try{document.execCommand('copy');done();}catch(e){}ta.remove();}
}
function cmpVer(a,b){
  const x=String(a).split('.').map(Number),y=String(b).split('.').map(Number);
  for(let i=0;i<Math.max(x.length,y.length);i++){const p=x[i]||0,q=y[i]||0;if(p!==q)return p>q?1:-1;}
  return 0;
}
async function checkVersion(){
  // 静默比对 GitHub 上的最新版本: 无外网/超时一律忽略, 不影响工具任何功能
  try{
    const c=new AbortController();const t=setTimeout(()=>c.abort(),4000);
    const r=await fetch('https://raw.githubusercontent.com/Acensen/jenkins-tool/main/version.txt',{signal:c.signal,cache:'no-store'});
    clearTimeout(t);
    if(!r.ok)return;
    const remote=(await r.text()).trim();
    if(!remote||cmpVer(remote,VER)<=0)return;
    const el=$('ver');if(!el)return;
    el.classList.add('new');el.title='GitHub 最新版 '+remote+'，当前 '+VER+'，请更新 jenkins-app.py';
    el.textContent='v'+VER+' · 有新版';
  }catch(e){}
}
async function init(){
  api('/api/whoami').then(d=>{   // 顶部显示当前电脑的用户名@计算机名 + 版本号(与日志里记录的同一份)
    if(!d||!d.ok)return;
    const el=$('whoami');if(!el)return;
    el.innerHTML='🖥 <b>'+esc(d.user)+'@'+esc(d.host)+'</b>';
    el.title='当前工具所在电脑：'+d.user+'@'+d.host+'（每条运行日志都按这个记录）';
    WHOAMI=d.user+'@'+d.host;
    VER=d.version||'';
    const ve=$('ver');
    if(ve){ve.textContent='v'+(VER||'?');ve.onclick=verCopy;
      ve.title='当前工具版本 '+VER+'（'+WHOAMI+'），点击复制版本信息发给管理员核对是否最新版';}
    checkVersion();
  }).catch(()=>{});
  try{
    const d=await api('/api/jobs');
    if(!d.ok)throw d.error||'加载失败';
    JOBS=d.jobs;
    $('clouds').innerHTML=JOBS.map((j,i)=>`<div class="cloud" onclick="pick(${i})">${j.cnname}<span class="n">${j.apps.length}个应用</span></div>`).join('');
    await applyUiPrefs();   // 先用服务端记住的构建选项回填(跨浏览器/重开都有效)
    restoreSel();
  }catch(e){
    $('clouds').innerHTML=`<div class="cloud" onclick="init()">⚠️ 加载失败(${e}) — 点击重试</div>`;
    browserKnock();checkTunnel();   // 内网隧道休眠时立刻敲醒, 敲不醒则提示检查 VPN
  }
  // 自动升级MC 开关 + 目标环境多选(存服务端, 关掉浏览器也生效); 开关与环境勾选完全联动
  try{
    const [ev,pf]=await Promise.all([api('/api/mc/envs'),api('/api/mc/prefs')]);
    const envs=(ev&&ev.envs)||[];
    MCENVS_MAIN=envs;             // 主界面用(参数编辑器显示环境名)
    const prefs=(pf&&pf.prefs)||{};
    // 生产可参与「构建后自动升级」(2026-11-12); 生产升级完的自动重启于 2026-12-14 放开(受总开关控制)
    const autoEnvs=envs;
    let chosen=(prefs.auto_mc_envs||[]).filter(k=>autoEnvs.some(e=>e.key===k));
    if(!chosen.length&&prefs.auto_mc&&prefs.env&&autoEnvs.some(e=>e.key===prefs.env))chosen=[prefs.env];
    AUTOMC_DEF=chosen[0]||prefs.env||'';
    $('autopick').innerHTML='<span class="tt">升级到：</span>'+autoEnvs.map(e=>
      `<label class="abenv${chosen.includes(e.key)?' on':''}" title="${e.name}"><input type="checkbox" class="abenv-cb" value="${e.key}" ${chosen.includes(e.key)?'checked':''}>${e.name}${e.prod?'<span class="prodtag">生产</span>':''}</label>`).join('');
    document.querySelectorAll('.abenv-cb').forEach(c=>c.onchange=abenvChange);
    const any=syncAutomc(true);   // 按环境勾选情况同步总开关
    AUTOPREFS=prefs;              // 供参数预览面板使用
    api('/api/svc/rules').then(d=>{   // 「云→服务」映射条数 + 兜底开关
      if(d&&d.ok){SVCMAP_COUNT=(d.rules||[]).length;SVCMAP_DEFAULT=!!d.default_all_mservice;renderAutoInfo();}
    }).catch(()=>{});
    syncArPref();                 // 预约重启/元数据延迟开关: 页面打开立即同步, 不等 20s 轮询
    syncMdPref();
    renderAutoInfo();
    if(any!==!!prefs.auto_mc)     // 存储不一致时以环境勾选为准, 静默写回服务端
      api('/api/mc/prefs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({auto_mc:any})}).catch(()=>{});
    $('automc').onchange=automcToggle;
    try{ if(localStorage.getItem('bm_on')==='1')bmToggle(true); }catch(e){}   // 批量模式: 按上次开关状态恢复(草稿在 bmToggle 里回填)
  }catch(e){}
  UI_READY=true;   // 初始化完成, 之后用户改动才回写服务端
}
let AUTOMC_DEF='', AUTOMC_ON=null, AUTOPREFS={}, MCENVS_MAIN=[];   // 默认环境 / 开关状态 / MC 偏好 / 环境列表
let SVCMAP_COUNT=null, SVCMAP_DEFAULT=true;    // 映射条数(null=未加载) + 未映射云默认重启全部 mservice 开关(默认开启)
/* 把服务端记忆的「预约重启/元数据延迟」开关和时间刷到界面(输入中不覆盖);
   初始化和 20s 轮询都用它, 保证页面打开即同步 */
function syncArPref(){
  const ar=$('autorestart'), aron=$('aron'), arst=$('arst');
  if(aron){
    aron.disabled=!(ar&&ar.checked);
    aron.checked=!!AUTOPREFS.auto_restart_on;
    if(arst){
      if(arst!==document.activeElement)arst.value=AUTOPREFS.auto_restart_at||'';
      arst.disabled=!(ar&&ar.checked)||!aron.checked;
    }
  }
}
function syncMdPref(){
  const mmda=$('mmdauto'), mmdat=$('mmdautot');
  if(mmda){
    mmda.checked=!!AUTOPREFS.meta_delay_on;
    if(mmdat){
      if(mmdat!==document.activeElement)mmdat.value=AUTOPREFS.meta_delay_at||'20:55';
      mmdat.disabled=!mmda.checked;
    }
  }
}
/* 正在保存中的偏好键(点击即记入, 保存成功后移除): 20s 轮询取回的可能是旧值,
   用它覆盖, 避免用户刚勾的开关被拉回旧状态 */
const AR_PENDING={};
setInterval(refreshAutoPrefs,20000);
async function refreshAutoPrefs(){   // 偏好可能被「升级MC」弹窗更新, 定期同步并刷新预览
  try{
    const p=await api('/api/mc/prefs');
    if(!p||!p.ok)return;
    AUTOPREFS=p.prefs||{};
    Object.assign(AUTOPREFS, AR_PENDING);   // 在途保存的键用本地值覆盖, 防止拉回旧值
    // 弹窗里改了环境 => 主界面的自动升级环境勾选同步(保持两边一致)
    const want=(AUTOPREFS.auto_mc_envs||[]);
    const cbs=[...document.querySelectorAll('.abenv-cb')];
    // 勾选状态一律以服务端为准(包括 want 为空 => 全部取消):
    // 之前只在 want 非空时同步, 文件里的开关意外丢失后界面还显示"已开启", 让人以为自动升级会触发
    if(cbs.length){
      let changed=false;
      cbs.forEach(c=>{
        const on=want.includes(c.value);
        if(c.checked!==on){c.checked=on;changed=true;}
        c.closest('.abenv').classList.toggle('on',on);
      });
      if(changed)syncAutomc(false);   // 总开关跟随环境勾选
    }
    const ar=$('autorestart');   // 自动重启默认随打包内容(仅元数据不重启); 用户本次手动改过的保留
    if(ar&&ar.dataset.touched!=='1'){
      const want=AR_MANUAL!==null?AR_MANUAL:(btypeVal()!=='meta');
      if(ar.checked!==want){
        ar.checked=want;
        api('/api/mc/prefs',{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({auto_restart:want})}).catch(()=>{});   // 静默同步, 后台自动升级取同一值
      }
    }
    const ars=$('ars');   // 自动重启方式(滚动/快速), 服务端记忆
    if(ars){
      ars.value=(AUTOPREFS.auto_restart_strategy===2)?'2':'1';
      ars.disabled=!(ar&&ar.checked);   // 没勾自动重启时置灰
    }
    syncArPref();
    syncMdPref();
    renderAutoInfo();
  }catch(e){}
}
function renderAutoInfo(){
  const box=$('autoinfo'); if(!box)return;
  const envs=[...document.querySelectorAll('.abenv-cb:checked')].map(c=>c.value);
  const ed=$('autoedit');
  if(!envs.length){box.style.display='none';box.innerHTML='';if(ed){ed.style.display='none';ed.innerHTML='';}return;}
  const tg=AUTOPREFS.targets||{};
  const lines=envs.map(k=>{
    const list=tg[k];
    if(list&&list.length){
      if(!MCDCCACHE[k])ensureDcInfo(k);   // 也拉一次: 用于校验已选的数据中心是否还存在
      // 已单独选过: 若 MC 侧某个数据中心已不存在(改名/下线), 标出来提醒重新选
      const cc=MCDCCACHE[k], dcs=cc?((cc.dcs||[]).map(x=>x.name)):null;
      const stale=dcs?list.filter(n=>!dcs.includes(n)):[];
      const txt=list.map(n=>(dcs&&!dcs.includes(n))?`<s title="MC 上已不存在该数据中心, 建议点开编辑器重选">${n}</s>`:n).join('、');
      return `<div>· <b>${k}</b> 数据中心：${txt}`+
        (stale.length?'<span class="dim">（⚠ 有已不存在的项，请点「✎ 数据中心」重选）</span>':'')+`</div>`;
    }
    // 没单独选过 = 用 MC 默认(全部): 直接把数据中心名字列出来, 免得还要点开编辑器才知道
    const c=MCDCCACHE[k];
    if(c){
      const names=(c.dcs||[]).map(x=>x.name);
      const txt=names.length?`全部 ${names.length} 个 → ${names.join('、')}`:'全部';
      return `<div>· <b>${k}</b> 数据中心：<span class="dim">MC 默认（${txt}）</span></div>`;
    }
    ensureDcInfo(k);   // 后台拉一次(有服务端缓存则秒回), 拉完自动刷新预览
    return `<div>· <b>${k}</b> 数据中心：<span class="dim">MC 默认（全部，读取中…）</span></div>`;
  }).join('');
  const defs=(AUTOPREFS.mc_defaults)||{};
  const PROF_TITLES={code:'仅代码',meta:'仅元数据',full:'全部'};
  const curProf=mcProfKey(btypeVal()!=='meta',metaOn());
  const profTxt=['code','meta','full'].map(pk=>{
    const saved=defs[pk]||{}, base=mcProfDef(pk);
    const on=MC_OPTS.filter(n=>saved[n]!==undefined?!!saved[n]:base[n]).map(n=>n.replace('执行',''));
    const tag=Object.keys(saved).length?'':'(内置默认)';
    return `${PROF_TITLES[pk]}→${on.join('+')||'（无）'}${tag}`;
  }).join('；');
  const mdOn=!!AUTOPREFS.meta_delay_on, mdAt=String(AUTOPREFS.meta_delay_at||'').trim();
  const mdTxt=mdOn&&mdAt?`延迟到每天 ${mdAt} 自动补跑（先只升应用仓库）`
             :mdOn?'已开启但未设时间 → 视为立即生效':'随升级立即生效';
  const arSched=String(AUTOPREFS.auto_restart_at||'').trim();
  const rsTxt=!AUTOPREFS.auto_restart?'不自动重启'
             :(AUTOPREFS.auto_restart_on&&arSched)?`预约到每天 ${arSched}（到点前可在 MC 升级记录里取消预约, 改为立即重启）`
             :'升级完成后立即重启';
  const svcEmpty=!!AUTOPREFS.auto_restart&&SVCMAP_COUNT===0&&!SVCMAP_DEFAULT;
  box.innerHTML=`<div class="t">⚙ 升级选项默认模板（点「⚙ 升级参数」修改；升级时按补丁打包内容自动取对应档位，弹窗/批量里不再单独问）</div>${lines}`+
    `<div>· 升级选项默认模板：<b>${profTxt}</b>`+
    `<span class="dim">（升级时按补丁打包内容自动取对应档位 —— 当前打包内容为「${PROF_TITLES[curProf]}」；弹窗/批量里临时改的仅本次有效）</span></div>`+
    `<div>· 元数据生效：<b>${mdTxt}</b>`+
    `<span class="dim">（主界面「元数据延迟生效」开关；仅打包内容为「全部」的补丁生效, 仅代码/仅元数据自动忽略）</span></div>`+
    `<div>· 服务重启：<b>${svcEmpty?'不会执行（未维护服务映射）':rsTxt}</b>`+
    (envs.includes('prod')?'<span class="err">（已勾选生产环境：升级完将按「自动重启服务」开关重启生产服务，请谨慎）</span>':'')+
    `<span class="dim">（主界面「MC升级完自动重启服务」+「预约重启」开关；哪朵云重启哪个服务、一个云重启几个服务，都在「容器平台服务 → 🔧 服务映射」维护；未配置映射的云${SVCMAP_DEFAULT?'默认重启该环境全部 mservice':'不会重启'}）</span></div>`+
    (svcEmpty?'<div class="err">⚠ 还没有维护任何「云→服务」映射，且未开启全部 mservice 兜底 → 升级完成后不会自动重启、记录行也不能「立即重启」，只能到容器平台面板手动重启。请点「🔧 服务映射」补一条或开启兜底。</div>':'');
  box.style.display='block';
  // 编辑器开着时, 环境变化要同步重建(避免残留已取消环境的区块)
  if($('autoedit')&&$('autoedit').style.display==='block'&&$('autoedit').dataset.envs!==envs.join(',')){
    renderAutoEdit();
  }
}
/* ===== 自动升级参数的内联编辑器(主界面只管数据中心; 升级选项在独立的「⚙ 升级参数」面板配置) ===== */
function autoEditToggle(){
  const box=$('autoedit');
  const btn=$('autoeditbtn');
  const wasOpen=box.style.display==='block';
  if(wasOpen){box.style.display='none';box.innerHTML='';}
  else{
    box.style.display='block';
    renderAutoEdit();
    try{box.scrollIntoView({behavior:'smooth',block:'nearest'});}catch(e){}
  }
  if(btn)btn.textContent=wasOpen?'✎ 数据中心':'▲ 收起数据中心';
}
async function renderAutoEdit(){
  const box=$('autoedit');
  const envs=[...document.querySelectorAll('.abenv-cb:checked')].map(c=>c.value);
  if(!envs.length){box.innerHTML='<div class="mc-loading">请先勾选要升级的环境</div>';return;}
  const cloud=(sel&&(sel.cnname_raw||sel.cnname))||'钢铁云';   // 数据中心查询用 MC 侧原始云名
  box.dataset.envs=envs.join(',');
  box.innerHTML=`<div class="ttl">修改自动升级的数据中心（升级选项请点旁边的「⚙ 升级参数」）</div>`;
  envs.forEach(env=>{
    const blk=document.createElement('div');
    blk.className='mc-dcblock';blk.dataset.env=env;
    const info=MCENVS_MAIN.find(e=>e.key===env)||{name:env};
    blk.innerHTML=`<div class="mc-dchead">${info.name||env}<span class="u"></span>`+
      `<button class="mini-btn dc-reload" type="button" onclick="autoReloadDc(this)" title="强制重新读取该环境的数据中心列表">↻ 重读</button></div>`+
      `<div class="mc-dcbody"><div class="mc-loading">正在读取数据中心列表…</div></div>`;
    box.appendChild(blk);
    loadAutoDc(env,blk,cloud);
  });
  const foot=document.createElement('div');
  foot.className='foot';
  foot.innerHTML=`<span class="dim">升级选项在「⚙ 升级参数」里按打包内容三档配置, 这里只管数据中心</span><button class="mini-btn" type="button" onclick="autoEditToggle()">收起</button>`+
    `<button class="go" type="button" onclick="autoEditSave()" style="padding:6px 16px;font-size:13px">保存数据中心</button>`;
  box.appendChild(foot);
}
/* ===== 「⚙ 升级参数」独立配置面板: 按打包内容三档预选升级选项, 保存后长期跟随 ===== */
function optsEditToggle(){
  const box=$('optsedit');
  const btn=$('optsbtn');
  const wasOpen=box.style.display==='block';
  if(wasOpen){box.style.display='none';box.innerHTML='';}
  else{
    box.style.display='block';
    renderOptsEdit();
    try{box.scrollIntoView({behavior:'smooth',block:'nearest'});}catch(e){}
  }
  if(btn)btn.textContent=wasOpen?'⚙ 升级参数':'▲ 收起升级参数';
}
function renderOptsEdit(){
  const box=$('optsedit');
  if(!box)return;
  box.innerHTML=`<div class="ttl">升级选项默认模板（按打包内容三档分别预选, 保存后自动/手动/批量升级都跟随对应档位; 弹窗和批量里不再单独问）</div>`;
  const defs=(AUTOPREFS.mc_defaults)||{};
  const PROF_TITLES=[['code','仅代码'],['meta','仅元数据'],['full','全部(代码+元数据)']];
  const PROF_DEF_DESC={code:'内置默认: 应用仓库',meta:'内置默认: 数据中心升级+元数据重建',full:'内置默认: 应用仓库+数据中心升级+元数据重建'};
  PROF_TITLES.forEach(([pk,title])=>{
    const saved=defs[pk]||{};
    const base=mcProfDef(pk);
    const optBox=document.createElement('div');
    optBox.className='mc-dcblock';optBox.dataset.prof=pk;
    optBox.innerHTML=`<div class="mc-dchead">打包内容 = ${title}<span class="u">${Object.keys(saved).length?'已保存模板':'未保存 → '+PROF_DEF_DESC[pk]}</span></div>`+
      MC_OPTS.map(n=>{
        const on=saved[n]!==undefined?!!saved[n]:base[n];
        const tag=saved[n]!==undefined?'已保存':'内置默认';
        return `<label class="mc-env"><input type="checkbox" class="autoopt-cb" data-prof="${pk}" value="${n}" ${on?'checked':''}>${n}<span class="u">${tag}</span></label>`;
      }).join('');
    box.appendChild(optBox);
  });
  const foot=document.createElement('div');
  foot.className='foot';
  foot.innerHTML=`<span class="dim">保存后长期跟随对应档位, 想恢复内置默认就照内置默认勾一遍再保存</span><button class="mini-btn" type="button" onclick="optsEditToggle()">收起</button>`+
    `<button class="go" type="button" onclick="optsEditSave()" style="padding:6px 16px;font-size:13px">保存升级参数</button>`;
  box.appendChild(foot);
}
async function optsEditSave(){
  const mc_defaults={code:{},meta:{},full:{}};
  document.querySelectorAll('#optsedit .autoopt-cb').forEach(c=>{mc_defaults[c.dataset.prof][c.value]=c.checked;});
  try{
    const d=await api('/api/mc/prefs',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({mc_defaults})});
    if(!d.ok)throw d.error;
    await refreshAutoPrefs();
    const sum=['code','meta','full'].map(pk=>{
      const on=Object.keys(mc_defaults[pk]).filter(k=>mc_defaults[pk][k]).map(k=>k.replace('执行','')).join('+')||'无';
      return {code:'仅代码',meta:'仅元数据',full:'全部'}[pk]+'='+on;
    }).join(' · ');
    log(`<span class="ok">⚙ 升级参数模板已保存：${sum}</span>`);
    optsEditToggle();   // 收起
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
}
const _DCINFO_BUSY={},_DCINFO_FAIL={};
async function ensureDcInfo(env){
  // 预览面板要显示"MC 默认全部"具体是哪些数据中心: 未缓存时后台拉一次
  // (数据中心列表服务端永久缓存, 通常秒回; 失败后 10 分钟内不再自动重试, 免得反复弹浏览器)
  if(_DCINFO_BUSY[env]||MCDCCACHE[env])return;
  if(_DCINFO_FAIL[env]&&Date.now()-_DCINFO_FAIL[env]<600000)return;
  _DCINFO_BUSY[env]=true;
  try{
    const cloud=(sel&&(sel.cnname_raw||sel.cnname))||'钢铁云';   // 数据中心查询用 MC 侧原始云名
    const r=await fetch('/api/mc/datacenters?env='+env+'&cloud='+encodeURIComponent(cloud));
    const d=await r.json();
    if(d.ok){MCDCCACHE[env]=d;delete _DCINFO_FAIL[env];renderAutoInfo();}
    else{_DCINFO_FAIL[env]=Date.now();}
  }catch(e){_DCINFO_FAIL[env]=Date.now();}
  finally{_DCINFO_BUSY[env]=false;}
}
// ===== 数据中心列表: 后台查询 + 轮询 =====
// 长查询(约30-60秒, 生产更慢)不再挂长连接 —— 长连接容易被服务重启/睡眠唤醒/网络抖动掐断,
// 浏览器只报 "TypeError: Failed to fetch"。现在单次请求秒回, 轮询中途某次失败下一轮自动再试。
async function mcDcQuery(envKey,cloud,force,stopCheck){
  for(let arm=0;;arm++){
    const r=await fetch('/api/mc/dcstart?env='+envKey+'&cloud='+encodeURIComponent(cloud)+(force?'&refresh=1':''));
    const d=await r.json();
    if(!d.ok)throw d.error||'启动查询失败';
    if(d.done)return d;                      // 缓存命中: 直接返回
    const res=await new Promise(res=>mcDcPoll(envKey,res,stopCheck));
    // 服务重启会丢掉内存里的后台任务: 重新发起(最多重试 2 次)
    if(res.ok!==false||!String(res.error||'').includes('没有进行中')||arm>=2)return res;
  }
}
async function mcDcPoll(envKey,onDone,stopCheck){
  const t0=Date.now();
  for(;;){
    if(stopCheck&&stopCheck())return;
    if(Date.now()-t0>240000){onDone({ok:false,error:'等待超时(后台查询超过 4 分钟, 稍后点「↻ 重读」再试)'});return;}
    let d=null;
    try{
      const r=await fetch('/api/mc/dcpoll?env='+envKey);
      d=await r.json();
    }catch(e){/* 连接抖动: 2 秒后下一轮再试 */}
    if(d&&(d.ok===false||!d.running)){onDone(d);return;}
    await new Promise(res=>setTimeout(res,2000));
  }
}
function dcTsHtml(d){
  if(!d||!d.ts)return '';
  const s=new Date(d.ts*1000);
  const p=n=>String(n).padStart(2,'0');
  return `<span class="dc-ts" title="数据中心列表读取时间（长期缓存，需要更新点「↻ 重读」）">· 读取于 ${p(s.getMonth()+1)}-${p(s.getDate())} ${p(s.getHours())}:${p(s.getMinutes())}</span>`;
}
async function loadAutoDc(env,blk,cloud,force){
  const bodyEl=blk.querySelector('.mc-dcbody');
  if(force){delete MCDCCACHE[env];bodyEl.innerHTML='<div class="mc-loading">正在重读数据中心列表…(约30-60秒, 生产更慢; 查询在后台进行, 可照常操作页面)</div>';}
  const cache=force?null:MCDCCACHE[env];
  if(cache){paintAutoDc(env,cache,blk);return;}
  try{
    const d=await mcDcQuery(env,cloud,force,()=>!blk.isConnected);
    if(!d.ok)throw d.error||'查询失败';
    MCDCCACHE[env]=d;
    delete _DCINFO_FAIL[env];
    if(!blk.isConnected)return;
    paintAutoDc(env,d,blk);
    renderAutoInfo();
    if(d.refresh_error)bodyEl.insertAdjacentHTML('beforeend',
      '<div class="mc-err">↻ 重读失败: '+String(d.refresh_error).slice(0,120)+'（下面显示的是上次读到的结果）</div>');
  }catch(e){
    if(blk.isConnected)bodyEl.innerHTML='<div class="mc-err">读取失败: '+e+'（可稍后点「↻ 重读」；保存时该项将沿用上次配置）</div>';
  }
}
function autoReloadDc(btn){
  const blk=btn.closest('.mc-dcblock');
  if(blk)loadAutoDc(blk.dataset.env,blk,(sel&&(sel.cnname_raw||sel.cnname))||'钢铁云',true);
}
function paintAutoDc(env,d,blk){
  const bodyEl=blk.querySelector('.mc-dcbody');
  let dcs=d.dcs||[];
  const lim=dcLimit([...picked],sel&&sel.cloud,sel&&sel.job,dcs.map(x=>x.name),undefined);
  if(!dcs.length||!d.multi){bodyEl.innerHTML='<div class="mc-meta">该环境仅 1 个数据中心, 将自动升级全部。</div>';return;}
  let hqLabel='';
  if(lim.on){
    hqLabel=lim.allowed.join('、');
    dcs=dcs.filter(x=>lim.allowed.includes(x.name));
    if(!dcs.length){bodyEl.innerHTML=`<div class="mc-err">⚠ ${lim.tip}。</div>`;return;}
  }
  const last=((AUTOPREFS.targets||{})[env]||[]).filter(n=>dcs.some(x=>x.name===n));
  const def=last.length?last:(d.selected&&d.selected.length?d.selected:dcs.map(x=>x.name));
  bodyEl.innerHTML=
    `<div class="mc-dcbar"><span class="cnt"></span>`+(last.length?'<span class="mc-remember">↺ 已按上次选择回填</span>':'')+dcTsHtml(d)+
    `<span class="sp"></span><button type="button" onclick="autoDcAll(this,true)">全选</button><button type="button" onclick="autoDcAll(this,false)">清空</button></div>`+
    (lim.on?`<div class="mc-meta" style="color:var(--warn,#e8a33d)">⚠ ${lim.names||'该应用'}, ${lim.tip}「${hqLabel}」。</div>`:'')+
    dcs.map(x=>{const dis=dcCbDisabled(lim,x.name);return `<label class="mc-dc" title="${dis?lim.tip:''}"><input type="checkbox" class="autodc-cb" value="${x.name}" ${def.includes(x.name)&&!dis?'checked':''} ${dis?'disabled':''} onchange="autoDcTally(this)">${x.name}${dis?' <span style="color:var(--warn)">(含元数据禁)</span>':''}</label>`;}).join('')+
    `<div class="mc-loading" style="padding-top:6px">不勾选任何项 = 使用 MC 默认（升级全部数据中心）</div>`;
  autoDcTally(bodyEl.querySelector('.mc-dcbar .cnt'));
}
function autoDcAll(btn,on){
  const blk=btn.closest('.mc-dcblock');
  blk.querySelectorAll('.autodc-cb').forEach(c=>{if(!c.disabled)c.checked=on;});
  autoDcTally(blk.querySelector('.mc-dcbar .cnt'));
}
function autoDcTally(cntEl){
  const blk=cntEl.closest('.mc-dcblock');
  const boxes=[...blk.querySelectorAll('.autodc-cb')];
  const n=boxes.filter(c=>c.checked).length;
  cntEl.textContent=n?`已选 ${n}/${boxes.length} 个数据中心`:`未选择（将升级全部 ${boxes.length} 个数据中心）`;
}
async function autoEditSave(){
  const envs=[...document.querySelectorAll('.abenv-cb:checked')].map(c=>c.value);
  const targets={};
  envs.forEach(env=>{
    const blk=document.querySelector(`#autoedit .mc-dcblock[data-env="${env}"]`);
    if(!blk)return;
    const boxes=[...blk.querySelectorAll('.autodc-cb')];
    if(boxes.length)targets[env]=boxes.filter(c=>c.checked).map(c=>c.value);
  });
  try{
    const d=await api('/api/mc/prefs',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({env:envs[0],targets})});
    if(!d.ok)throw d.error;
    await refreshAutoPrefs();
    log(`<span class="ok">⚙ 自动升级数据中心已保存：${envs.map(e=>`${e}(${targets[e]&&targets[e].length?targets[e].join('、'):'MC默认全部'})`).join(' · ')}</span>`);
    autoEditToggle();   // 收起
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
}
function syncAutomc(silent){
  const any=[...document.querySelectorAll('.abenv-cb')].some(c=>c.checked);
  $('automc').checked=any;
  if(silent)AUTOMC_ON=any;
  return any;
}
function autoEditSyncOpen(){   // 全部取消勾选 => 收起编辑器; 勾选时不自动弹出(点「✎ 升级参数」才展开)
  const box=$('autoedit'), btn=$('autoeditbtn');
  if(!box)return;
  const any=[...document.querySelectorAll('.abenv-cb:checked')].length>0;
  if(!any){
    box.style.display='none';box.innerHTML='';
    if(btn)btn.textContent='✎ 数据中心';
  }else if(box.style.display==='block'){
    renderAutoEdit();   // 已展开时勾选变化 => 就地刷新内容, 不动展开状态
  }
}
function abenvChange(c){
  c=c.target||c;
  c.closest('.abenv').classList.toggle('on',c.checked);
  syncAutomc(false);            // 勾了任意环境=>总开关自动开; 全部取消=>自动关
  renderAutoInfo();             // 刷新参数预览
  autoEditSyncOpen();           // 勾选环境 => 参数编辑器就地弹出
  saveAutoMc();
}
function automcToggle(){
  // 打开总开关但没选环境 => 自动补上默认环境; 关闭 => 环境全部取消(完全联动)
  if($('automc').checked&&!document.querySelector('.abenv-cb:checked')){
    const def=[...document.querySelectorAll('.abenv-cb')].find(c=>c.value===AUTOMC_DEF)||document.querySelector('.abenv-cb');
    if(def){def.checked=true;def.closest('.abenv').classList.add('on');}
  }else if(!$('automc').checked){
    document.querySelectorAll('.abenv-cb').forEach(c=>{c.checked=false;c.closest('.abenv').classList.remove('on');});
  }
  renderAutoInfo();
  autoEditSyncOpen();
  saveAutoMc();
}
function saveAutoMc(){
  const on=$('automc').checked;
  const envs=[...document.querySelectorAll('.abenv-cb:checked')].map(c=>c.value);
  api('/api/mc/prefs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({auto_mc:on,auto_mc_envs:envs})})
    .then(()=>{AUTOMC_ON=on;})
    .catch(()=>log('<span class="err">❌ 自动升级MC设置保存失败</span>'));
}
async function saveAutoRestart(){
  const el=$('autorestart'); if(!el)return;
  el.dataset.touched='1';
  const on=el.checked;
  AR_MANUAL=on;   // 本次会话内的手动选择; 切打包内容/刷新页面后恢复按打包内容默认
  const ars=$('ars'); if(ars)ars.disabled=!on;   // 没勾自动重启时重启方式置灰
  const aron=$('aron'); if(aron)aron.disabled=!on;   // 预约重启开关跟随
  const arst=$('arst'); if(arst)arst.disabled=!on||!(aron&&aron.checked);
  try{
    await api('/api/mc/prefs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({auto_restart:on})});
  }catch(e){log('<span class="err">❌ 自动重启服务设置保存失败</span>');}
  el.dataset.touched='';
}
function pick(i){
  document.querySelectorAll('.cloud').forEach((e,k)=>e.classList.toggle('sel',k===i));
  sel=JOBS[i];picked=new Set();
  $('jobTitle').textContent=sel.cnname+' — 选择要部署的应用';
  $('apps').innerHTML=sel.apps.map(a=>`<span class="app" onclick="tg('${a}',this)">${a}</span>`).join('');
  if(BM_ON)bmSyncPicked();   // 批量模式: 新云的图块按清单成员关系着色(当前行/其它行/清单外)
  bmSyncGo();   // 批量模式下按批量项可用性控制按钮; 普通模式 picked 已清空自然禁用
  saveSel();
}
function tg(a,el){
  if(BM_ON){bmAppClick(a);return;}   // 批量模式: 应用落到「当前行」, 由 bmSyncPicked 统一刷图块高亮
  el.classList.remove('on-else');   // 清掉批量模式可能残留的高亮(它不归普通模式管, 不清会卡住取消)
  picked.has(a)?picked.delete(a):picked.add(a);el.classList.toggle('on',picked.has(a));
  bmSyncGo();saveSel();
}
let UI_READY=false;   // 初始化完成前不回写服务端, 防止用默认值覆盖已记忆的选项
function btypeVal(){const r=document.querySelector('input[name=btype]:checked');return r?r.value:'code';}
function metaOn(){return btypeVal()!=='code';}
let AR_MANUAL=null;   // 自动重启的本次手动覆盖: null=跟随打包内容默认(仅元数据不勾); 切打包内容/刷新后清空
function autoRestartWant(){return AR_MANUAL!==null?AR_MANUAL:(btypeVal()!=='meta');}
function saveSel(){ // 记住上次选择的云/应用(localStorage) + 构建选项(服务端, 换浏览器也在)
  let mode='split';
  try{
    mode=(document.querySelector('input[name=mode]:checked')||{}).value||'split';
    localStorage.setItem('patchSel',JSON.stringify(
      {job:sel?sel.job:null,apps:[...picked],btype:btypeVal(),meta:metaOn(),auto:$('auto').checked,mode}));
  }catch(e){}
  if(!UI_READY)return;   // 仅用户主动修改时才写服务端
  api('/api/ui/prefs',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({mode,btype:btypeVal(),meta:metaOn(),auto:$('auto').checked})}).catch(()=>{});
}
async function applyUiPrefs(){   // 启动时回填构建选项: 服务端优先, 首次用本地历史值迁移
  let legacy=null;
  try{legacy=JSON.parse(localStorage.getItem('patchSel')||'null');}catch(e){}
  let ui={};
  try{const d=await api('/api/ui/prefs');ui=(d&&d.ui)||{};}catch(e){}
  const src=Object.keys(ui).length?ui:(legacy||{});
  if(src.mode!=null){const r=document.querySelector(`input[name=mode][value=${src.mode}]`);if(r)r.checked=true;}
  // btype: code/all/meta; 老数据只有 meta 布尔(true=原来的「带元数据和数据库脚本」→ all)
  const bt=src.btype||(src.meta!==undefined?(src.meta?'all':'code'):'code');
  {const r=document.querySelector(`input[name=btype][value=${bt}]`);if(r)r.checked=true;}
  if(src.auto!==undefined)$('auto').checked=!!src.auto;
  if(!Object.keys(ui).length&&legacy&&(legacy.mode!=null||legacy.meta!==undefined)){  // 一次性迁移
    api('/api/ui/prefs',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({mode:src.mode,btype:bt,meta:bt!=='code',auto:src.auto!==false})}).catch(()=>{});
  }
}
function restoreSel(){
  let s=null;
  try{s=JSON.parse(localStorage.getItem('patchSel')||'null');}catch(e){}
  if(!s||!s.job)return;
  const idx=JOBS.findIndex(j=>j.job===s.job);
  if(idx<0)return;
  pick(idx);   // 构建选项(模式/元数据/自动下载)由 applyUiPrefs 从服务端回填, 这里只管云与应用
  const els=document.querySelectorAll('.app');
  (s.apps||[]).forEach(a=>{
    const i=sel.apps.indexOf(a);
    if(i>=0&&els[i]){picked.add(a);els[i].classList.add('on');}
  });
  $('go').disabled=picked.size===0;
  saveSel(); // pick() 时把 apps 存成了空数组, 恢复完勾选后立即存回, 防止连续刷新丢失
}
async function run(){
  if(running||!sel||!picked.size)return;
  const btype=btypeVal(), meta=metaOn(), apps=[...picked],
        mode=document.querySelector('input[name=mode]:checked').value;
  const sched=!!($('schedon')&&$('schedon').checked);
  const pkg=sched?schHM('schPkg'):'', up=sched?schHM('schUp'):'';
  if(sched){
    if(!pkg&&!up){alert('已勾「⏰ 预约」，但「预约打包时间」和「预约升级时间」都是空的。\n\n请至少填一个：\n· 只填「预约打包时间」= 到点才自动打包（是否自动升级跟随「构建成功后自动升级MC」）\n· 只填「预约升级时间」= 现在立刻打包，到点再升级\n· 两个都填 = 到点打包，到点升级');return;}
    if(pkg&&!/^\d{1,2}:\d{2}$/.test(pkg)){alert('预约打包时间格式应为 HH:MM');return;}
    if(up&&!/^\d{1,2}:\d{2}$/.test(up)){alert('预约升级时间格式应为 HH:MM');return;}
    if(pkg&&pkg===up){alert('「预约打包时间」和「预约升级时间」不能相同：\n· 想打包完马上升级 → 升级时间留空\n· 想两个都定在某个点 → 升级时间必须晚于打包时间（比如打包 19:00、升级 21:00）');return;}
    if(up&&!schAutoOn()){alert('填了「预约升级时间」，但还没开启「构建成功后自动升级MC」或没选目标环境。\n\n请先在上方「构建成功后自动升级MC」右侧勾选要升级的环境，再点开始。');return;}
    if(up&&(AUTOPREFS.auto_mc_envs||[]).includes('prod')&&!inProdWin(up)){
      alert(`⏰ 预约升级时间 ${up} 不能升级生产。\n\n生产只允许在 11:45-13:00、21:00-22:00 两个时段升级/发布，请重选「预约升级时间」（选窗口内的时间）。\n（打包/构建随时可以，不受时段限制）`);return;}
  }
  // 自动升级目标含生产 -> 发布前二次确认
  const autoUp=sched&&!!(up||schAutoOn());
  const autoProd=sched?(autoUp&&(AUTOPREFS.auto_mc_envs||[]).includes('prod'))
    :($('automc')&&$('automc').checked&&(AUTOPREFS.auto_mc_envs||[]).includes('prod'));
  if(autoProd&&!confirm('⚠️ 已开启「'+(sched?'预约升级':'构建成功后自动升级MC')+'」，且自动升级的环境包含【生产环境】！\n\n'
    +(sched?(pkg?`将先预约到 ${pkg} 自动打包，打包完成后`:'将现在立刻打包，打包完成后')+(up?`于 ${up} 自动把补丁发布到生产 MC`:'自动把补丁发布到生产 MC（含生产且当前不在窗口时自动顺延到下一个窗口 11:45 / 21:00）')
      :'构建完成后将自动把补丁发布到生产 MC')
    +'；若已勾选「MC升级完自动重启服务」，升级完也会自动重启生产服务。'+PROD_WINDOW_TIP+'\n\n是否确认发布到生产？'))return;
  running=true;$('go').disabled=true;
  try{
    if(sched){
      const envNm=schEnvNames();
      if(!pkg&&up){
        // 现在立刻打包，打包完成后到点自动升级
        const d=await api('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({cloud:sel.cloud,apps,meta,java:btype!=='meta',btype,mode,auto_up:true,upgrade_at:up})});
        if(!d.ok)throw d.error;
        log(`<span class="ok">📦 已立即提交打包（${apps.join(', ')}${apps.length>1&&mode==='combined'?'，合并打包':''}）；打包完成后于 ${d.upgrade_at_label||up} 自动升级MC → ${envNm}</span>`);
        log('<span class="dim">打包完成后会自动生成一条「预约升级」，到点前可在任务列表上方「⏰ 预约任务」里改期/取消</span>');
        TPage=1;const tb=$('tasks');if(tb.style.display==='none')togglePanel('tasks','ftasks');
        loadTasks();jumpToPanel('tasks','ftasks');
      }else{
        // 到点打包（填了升级时间则到点再自动升级）
        const d=await api('/api/sched',{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({kind:'build',at:pkg,cloud:sel.cloud,apps,meta,
            java:btype!=='meta',mode,auto_up:autoUp,upgrade_at:(autoUp&&up)?up:undefined})});
        if(!d.ok)throw d.error;
        if(autoUp&&up){
          log(`<span class="ok">⏰ 已预约打包+定时升级：${d.at_label} 自动开始打包 → ${apps.join(', ')}${apps.length>1&&mode==='combined'?'（合并打包）':''}；打包完成后于 ${d.upgrade_at_label||up} 自动升级MC → ${envNm}（到点前可在「⏰ 预约任务」改期/取消）</span>`);
        }else if(autoUp){
          log(`<span class="ok">⏰ 已预约打包+升级：${d.at_label} 自动开始打包 → ${apps.join(', ')}${apps.length>1&&mode==='combined'?'（合并打包）':''}；打包完成后自动升级MC → ${envNm}（含生产且当前不在窗口时会自动顺延到下一个允许窗口 11:45 / 21:00）</span>`);
        }else{
          log(`<span class="ok">⏰ 已预约打包：${d.at_label} 自动开始 → ${apps.join(', ')}${apps.length>1&&mode==='combined'?'（合并打包）':''}（只打包，不自动升级）</span>`);
        }
        log('<span class="dim">预约保存在服务端，关掉浏览器也会执行；到点前可在任务列表上方「预约任务」里改成立即开始、重新预约或取消</span>');
        loadSched();
        jumpToPanel('tasks','ftasks');
      }
    }else{
      const d=await api('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({cloud:sel.cloud,apps,meta,java:btype!=='meta',btype,mode})});
      if(!d.ok)throw d.error;
      if(d.count>1){
        log(`<span class="ok">🚀 已提交 ${d.count} 个独立构建：${apps.join(', ')}</span>`);
        log('<span class="dim">每个应用单独排队/构建，可在下方任务列表单独取消</span>');
      }else{
        log(`<span class="ok">🚀 已提交 1 个构建：${apps.join(', ')}${apps.length>1?'（合并打包，完成后出一个补丁）':''}</span>`);
      }
      const tb=$('tasks');if(tb.style.display==='none')togglePanel('tasks','ftasks');   // 提交构建时自动展开任务列表
      TPage=1;   // 新构建在最前面, 跳到第一页
      loadTasks();
      jumpToPanel('tasks','ftasks');   // 第一跳: 滚到流水线任务列表, 盯构建进度
    }
  }catch(e){log(`<span class="err">❌ ${e.name==='AbortError'?'请求超时, 请重试':e}</span>`);}
  running=false;$('go').disabled=picked.size===0;
}
async function cancel(id){
  try{
    const d=await api('/api/cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});
    if(!d.ok)throw d.error;
    log('<span class="dim">已发送取消请求…</span>');
    loadTasks();
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
}
async function clearDone(){
  try{
    const d=await api('/api/clear',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    if(d&&d.sched_cleared)log(`<span class="dim">🧹 已清理已结束的预约记录 ${d.sched_cleared} 条</span>`);
    if(d&&d.patches&&d.patches.removed)
      log(`<span class="dim">🧹 已顺带清理本地补丁包 ${d.patches.removed} 个，释放 ${(d.patches.freed/1048576).toFixed(1)} MB${d.patches.kept?`（另有 ${d.patches.kept} 个仍被进行中的升级任务使用，保留）`:''}</span>`);
    loadTasks();loadSched();
  }catch(e){}
}
async function rerun(id){
  try{
    let d=await api('/api/rerun',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});
    if(!d.ok)throw d.error;
    if(d.need_confirm){
      // 原任务带 MC 升级: 提示按当初的完整流程重跑(构建→升级→重启), 含生产环境时强调
      const names=d.plan.map(s=>s.env_name+(s.targets&&s.targets.length?'('+s.targets.join('/')+')':'(全部数据中心)')).join('、');
      const fromBatch=!!(d.plan[0]&&d.plan[0].src_batch);
      const detail=fromBatch
        ? '环境/数据中心/升级选项按这条批量任务当初的设定，重启方式按当前开关。'
        : '重启方式/升级选项都按当初快照。';
      const msg=`${fromBatch?'这条批量任务':'原任务'}的完整流程是：构建 → MC升级 → ${names}（${detail}）\n\n是否按完整流程重跑？\n· 确定 = 构建+MC升级+服务重启一次到位\n· 取消 = 仍然完整执行（不建议中途改参数, 要改请重新发起升级）`;
      if(!confirm(msg+(d.plan.some(s=>s.env==='prod')?'\n\n⚠️ 注意：包含【生产环境】！构建(跑制品)随时会先跑；窗口内构建完成会自动升级，窗口外会停为「待预约升级」，到构建任务行点「🚀 升级MC → ⏰ 预约升级」选窗口内时间即可。'+PROD_WINDOW_TIP:'')))return;
      d=await api('/api/rerun',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id,confirm:true})});
      if(!d.ok)throw d.error;
      log(`<span class="ok">🔁 已按原任务完整重跑：构建 → MC升级 → ${names}（含服务重启）</span>`);
    }else{
      log('<span class="ok">🔁 已按原参数重新提交构建，见任务列表最上方</span>');
    }
    TPage=1;
    loadTasks();
    jumpToPanel('tasks','ftasks');
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
}
function togglePanel(bodyId,btnId){
  const b=$(bodyId),btn=$(btnId);
  const closing=b.style.display!=='none';
  b.style.display=closing?'none':'';
  if(btn)btn.classList.toggle('closed',closing);
  try{const s=JSON.parse(localStorage.getItem('panelFold')||'{}');
      s[bodyId]=closing;localStorage.setItem('panelFold',JSON.stringify(s));}catch(e){}
}
function jumpToPanel(bodyId,btnId){
  // 流程跟随: 展开面板(若折叠)并平滑滚到面板顶部 —— 构建提交->任务列表, 构建完成->MC升级列表, MC完成->服务重启(kcsFocusZone)
  const b=$(bodyId);
  if(!b)return;
  if(b.style.display==='none')togglePanel(bodyId,btnId);
  b.scrollIntoView({behavior:'smooth',block:'start'});
}
function applyPanelFold(){   // 恢复上次的折叠状态(记忆在浏览器)
  try{
    const s=JSON.parse(localStorage.getItem('panelFold')||'{}');
    [['tasks','ftasks'],['mctasks','fmctasks'],['kcs','fkcs']].forEach(([b,k])=>{
      if(s[b]){$(b).style.display='none';const btn=$(k);if(btn)btn.classList.add('closed');}
    });
  }catch(e){}
}
const TPP=10; let TPage=1;   // 任务列表分页: 每页 10 条, 新的在最前
function taskPageGo(p){TPage=Math.max(1,p);renderTasks();}
let TEXP=new Set();   // 展开了详情的构建任务 id(轮询重渲染时保持展开状态)
function tDetail(id){TEXP.has(id)?TEXP.delete(id):TEXP.add(id);renderTasks();}
function renderTasks(){
  const box=$('tasks');
  if(!TASKS.length){box.innerHTML='<div class="empty">暂无任务。选好应用点「开始构建」即可。</div>';return;}
  const total=TASKS.length, pages=Math.max(1,Math.ceil(total/TPP));
  if(TPage>pages)TPage=pages;
  const rows=TASKS.slice((TPage-1)*TPP,TPage*TPP);
  // 轮询会整体重渲染 innerHTML, 日志滚动框会被重建归零 —— 先记下每个展开日志框的滚动位置
  const keepLogs={};
  box.querySelectorAll('.mcdet[data-id]').forEach(d=>{
    const lg=d.querySelector('.logs');
    if(lg)keepLogs[d.dataset.id]={top:lg.scrollTop,atBottom:lg.scrollTop+lg.clientHeight>=lg.scrollHeight-12};
  });
  box.innerHTML=rows.map(t=>{
    const st=STATE[t.state]||['b-wait',t.state];
    let op=`<button class="mini-btn" onclick="tDetail('${t.id}')" title="展开/收起详情：流水线、应用、补丁包、打包内容，以及这次构建升级了哪些环境/数据中心和完整 MC 日志">${TEXP.has(t.id)?'▾ 详情':'▸ 详情'}</button>`;
    if(t.state==='queued'||t.state==='building'){
      op=`<button class="danger" onclick="cancel('${t.id}')">✕ 取消</button>`+op;
    }else{
      op+=`<button class="mini-btn" onclick="rerun('${t.id}')" title="按当初的完整流程重跑：重新构建 + 按原环境/数据中心/选项/重启方式重放 MC 升级（会先弹确认）">🔁 重跑</button>`;
      if(t.state==='success'&&t.build){
        op+=`<a class="mini" href="/api/patch?job=${encodeURIComponent(t.job)}&n=${t.build}" download="${t.fname||''}">⬇️ 下载</a>`;
        op+=`<button class="mini-btn" onclick="mcUpgrade('${t.id}')" title="把本补丁上传到金蝶MC并执行集群升级">🚀 升级MC</button>`;
      }
    }
    const info=(t.build?'#'+t.build+' · ':'')+(t.msg||'')+(t.fname?' · '+t.fname:'');
    let bar='';
    if(t.state==='queued')bar='<div class="pbar q"><i></i></div>';
    else if(t.state==='building'&&t.pct!=null)bar=`<div class="pbar"><i style="width:${t.pct}%"></i></div>`;
    const tip=t.state==='building'&&t.est_src?` title="进度为估算：依据${t.est_src}构建的平均耗时 ${Math.round((t.est_ms||0)/1000)} 秒"`:'';
    const mcst=t.mc_state&&MCST[t.mc_state]?`<span class="badge ${MCST[t.mc_state][0]}" title="${(t.msg||'').replace(/"/g,'&quot;')}">${MCST[t.mc_state][1]}</span>`:'';
    // 详情展开块: 构建信息 + 关联的 MC 升级记录(按 tid 匹配, 多环境升级会有多条)
    const exp=TEXP.has(t.id);
    let det='';
    if(exp){
      const esc=s=>String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
      const kv=[];
      kv.push(`<span><b>流水线</b>${esc(t.job)}</span>`);
      kv.push(`<span><b>应用</b>${esc((t.apps&&t.apps.length?t.apps:(t.app||'').split(',')).join('、'))}</span>`);
      if(t.build)kv.push(`<span><b>构建号</b>#${esc(t.build)}</span>`);
      if(t.fname)kv.push(`<span><b>补丁包</b>${esc(t.fname)}</span>`);
      kv.push(`<span><b>打包内容</b>${t.java===false&&t.meta?'仅元数据':(t.meta?'全部（代码+元数据）':'仅代码')}</span>`);
      if(t.created)kv.push(`<span><b>提交时间</b>${esc(new Date(t.created*1000).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'}))}</span>`);
      const MCST2={preparing:['b-wait','准备补丁'],queued:['b-wait','排队中'],running:['b-run','进行中'],wait:['b-wait','待预约部署'],
                   success:['b-ok','升级完成'],error:['b-err','失败/出错'],partial:['b-run','部分成功'],cancelled:['b-cancel','已取消']};
      const envName=k=>{const e=(typeof MCENVS_MAIN!=='undefined'?MCENVS_MAIN:[]).find(x=>x.key===k);return e?e.name:('MC '+(k||''));};
      const mcs=MCT.filter(m=>m.tid===t.id);
      let mchtml;
      if(mcs.length){
        mchtml=mcs.map(m=>{
          const mst=MCST2[m.state]||['b-wait',m.state];
          const mkv=[];
          mkv.push(`<span><b>目标环境</b>${esc(envName(m.env))}</span>`);
          mkv.push(`<span><b>数据中心</b>${(m.targets&&m.targets.length)?esc(m.targets.join('、')):'全部数据中心'}</span>`);
          mkv.push(`<span><b>升级选项</b>${esc((m.opts&&Object.keys(m.opts).length)?Object.keys(m.opts).filter(k=>m.opts[k]).join('、')||'默认':'默认选项')}</span>`);
          if(m.svcname)mkv.push(`<span><b>重启</b>${esc(m.svcname)}（${esc(m.svczone||'')}）· ${m.svcstrategy===2?'快速':'滚动'}</span>`);
          mkv.push(`<span><b>发起时间</b>${esc(m.started||'')}</span>`);
          return `<div class="tk-mcsub"><div class="tk-mctt">🚀 MC 升级 · ${esc(envName(m.env))} <span class="badge ${mst[0]}">${mst[1]}</span></div><div class="kv">${mkv.join('')}</div><div class="logs">${esc((m.logs||[]).join('\n'))||'（无日志）'}</div></div>`;
        }).join('');
      }else if(t.mc_state){
        mchtml=`<div class="tk-mcsub"><div class="kv"><span><b>MC 升级</b>${esc(t.msg||'')}</span></div></div>`;
      }else{
        mchtml='<div class="dim" style="margin-top:4px">未发起 MC 升级（构建成功后可点行上「🚀 升级MC」手动发起）</div>';
      }
      det=`<div class="mcdet" data-id="t_${t.id}"><div class="kv">${kv.join('')}</div>${mchtml}</div>`;
    }
    return `<div class="tk"><span class="nm">${t.app}</span><span class="badge ${st[0]}">${st[1]}</span>${t.meta?(t.java===false?'<span class="mtag" title="本次构建 HAVEMETEDATA=true, HAVEJAVA=false">仅元数据</span>':'<span class="mtag" title="本次构建勾选了 HAVEMETEDATA=true">含元数据</span>'):''}${mcst}
      <span class="sp"${tip}>${info}</span>${op}${bar}</div>${det}`;
  }).join('')+(pages>1?`<div class="mc-page">
      <button class="mini-btn" onclick="taskPageGo(${TPage-1})" ${TPage<=1?'disabled':''}>‹ 上一页</button>
      <span>第 ${TPage}/${pages} 页 · 共 ${total} 条</span>
      <button class="mini-btn" onclick="taskPageGo(${TPage+1})" ${TPage>=pages?'disabled':''}>下一页 ›</button>
      ${TPage>1&&TASKS.some(t=>t.state==='queued'||t.state==='building')?'<span style="cursor:pointer;color:var(--acc-tx)" onclick="taskPageGo(1)">⚡ 有任务运行中，回第 1 页</span>':''}
    </div>`:'');
  // 恢复日志滚动框位置: 原来在底部(或有新日志)→继续贴底跟随; 在中间→保持原位置
  Object.entries(keepLogs).forEach(([id,v])=>{
    const lg=document.querySelector(`#tasks .mcdet[data-id="${id}"] .logs`);
    if(!lg)return;
    lg.scrollTop=v.atBottom?lg.scrollHeight:v.top;
  });
  // 成功即(可选)自动下载 —— 只对"本页面打开期间"看到从排队/构建转为成功的任务生效,
  // 刷新页面加载到的历史成功任务不会重复触发下载
  TASKS.forEach(t=>{
    const prev=seenState[t.id];
    seenState[t.id]=t.state;
    if(t.state==='success'&&t.fname&&t.build&&prev&&(prev==='queued'||prev==='building')){
      if($('auto').checked){
        saveAs('/api/patch?job='+encodeURIComponent(t.job)+'&n='+t.build, t.fname);
        log(`<span class="ok">✅ 自动保存补丁：${t.app} → ${t.fname}</span>`);
      }else{
        log(`<span class="ok">📦 ${t.app} → ${t.fname}</span> <span class="dim">（点任务行「下载」保存）</span>`);
      }
    }
  });
}
async function loadTasks(){
  try{
    const d=await api('/api/tasks');
    if(!d.ok)return;
    TASKS=d.tasks;btNotifyCheck(TASKS);renderTasks();
  }catch(e){}
  loadSched();
}
/* ===== 预约任务(到点自动开始构建/批量一条龙) ===== */
let SCHEDP=[];
async function loadSched(){
  try{
    const d=await api('/api/sched');
    if(!d.ok)return;
    SCHEDP=d.plans||[];
    renderSched();
  }catch(e){}
}
function renderSched(){
  const box=$('schedlist');if(!box)return;
  const ps=SCHEDP||[];
  if(!ps.length){box.innerHTML='';return;}
  const lbl={waiting:['b-wait','等待开始'],firing:['b-run','正在发起'],fired:['b-ok','已开始'],
             cancelled:['b-cancel','已取消'],missed:['b-err','已过期'],error:['b-err','发起失败']};
  const wait=ps.filter(p=>p.state==='waiting'||p.state==='firing').length;
  box.innerHTML=`<div class="sched-hd">⏰ 预约任务 <span class="dim">（${wait} 条等待中 · 到点自动开始，关掉浏览器也会执行；已过期/已取消的条目用上方「清理已结束」或每行 ✕ 删除）</span></div>`+
    ps.map(p=>{
      const st=lbl[p.state]||['b-wait',p.state];
      const canFire=p.state==='waiting'||p.state==='error';
      const canResched=p.state==='waiting'||p.state==='missed'||p.state==='error';
      const ended=!['waiting','firing'].includes(p.state);
      const ops=(canFire?`<button class="mini-btn" onclick="schedFire('${p.id}')" title="不等预约时间，现在就发起">⚡ 立即开始</button>`:'')+
        (canResched?`<button class="mini-btn" onclick="schedResched('${p.id}')" title="换一个时间重新排期(原条目自动取消)">🕐 重新预约</button>`:'')+
        (p.state==='waiting'?`<button class="mini-btn" onclick="schedCancel('${p.id}')" title="取消这条预约，不会发起">✕ 取消</button>`:'')+
        (ended?`<button class="mini-btn" onclick="schedDel('${p.id}')" title="从列表里删掉这条记录">🗑 删除</button>`:'')+
        ((p.detail&&p.detail.length)?`<button class="mini-btn" onclick="schedDetail('${p.id}')" title="展开看每项的环境/数据中心/打包内容">详情</button>`:'');
      const det=(SCHEDDET===p.id&&p.detail&&p.detail.length)
        ?`<div class="sched-detail">${p.detail.map(x=>`<div>• ${esc(x.main)}<span class="dim"> · ${esc(x.sub||'')}</span></div>`).join('')}</div>`:'';
      return `<div class="schedrow">
        <span class="sr-at">${esc(p.at_label||'')}</span>
        <span class="badge ${st[0]}">${st[1]}</span>
        <span class="sr-kind">${esc(p.kind_label||'')}</span>
        <span class="sr-note" title="${esc(p.note||'')}">${esc(p.note||'')}</span>
        ${p.result?`<span class="sr-res" title="${esc(p.result)}">${esc(p.result)}</span>`:''}
        <span class="sp"></span>${ops}</div>${det}`;
    }).join('');
}
let SCHEDDET=null;
function schedDetail(id){SCHEDDET=(SCHEDDET===id)?null:id;renderSched();}
async function logOpen(){
  $('logmodal').style.display='flex';
  logReload();
}
async function logReload(){
  const t=$('logtext');if(!t)return;
  try{
    const d=await api('/api/logs?n=300');
    if(!d.ok)throw d.error||'读取失败';
    const lines=(d.lines||[]).map(l=>{
      try{const o=JSON.parse(l);
        const who=(o.user||o.host)?` ${o.user||'?'}@${o.host||'?'}`:'';   // 旧日志没这字段时不显示
        return `${o.ts}${who} [${o.cat}] ${o.msg}`;}
      catch(e){return l;}
    });
    t.textContent=lines.join('\n')||'(暂无日志)';
    t.scrollTop=t.scrollHeight;
    $('loginfo').textContent=`（${d.dir} · 保留 ${d.keep_days} 天 · 共 ${(d.files||[]).length} 个文件）`;
  }catch(e){t.textContent='读取失败: '+e;}
}
function logDownload(days){
  location.href='/api/logs/zip?days='+days;
  log(`<span class="ok">📦 已生成日志包(近 ${days} 天, 含当前任务状态快照), 浏览器开始下载…</span>`);
}
async function schedResched(id){
  const p=(SCHEDP||[]).find(x=>x.id===id);if(!p)return;
  const def=(p.at_label||'').match(/(\d{2}:\d{2})/);
  const t=prompt('改期到几点？（HH:MM，今天没到就今天，已过就明天）', def?def[1]:'');
  if(!t)return;
  try{
    const d=await api('/api/sched/reschedule',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id,at:t.trim()})});
    if(!d.ok)throw d.error||'改期失败';
    log(`<span class="ok">🕐 已重新预约：${d.at_label||t} 自动开始（原预约已取消）</span>`);
    loadSched();
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
}
async function schedFire(id){
  try{
    const d=await api('/api/sched/fire',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});
    if(!d.ok)throw d.error||'发起失败';
    log(`<span class="ok">⚡ 已立即开始预约任务：${d.result||''}</span>`);
    loadSched();loadTasks();loadMc();
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
}
async function schedCancel(id){
  try{
    const d=await api('/api/sched/cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});
    if(!d.ok)throw d.error||'取消失败';
    log('<span class="ok">🚫 已取消该预约任务，到点不会再发起</span>');
    loadSched();
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
}
async function schedDel(id){
  try{
    const d=await api('/api/sched/del',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});
    if(!d.ok)throw d.error||'删除失败';
    log('<span class="dim">🗑 已删除该预约记录</span>');
    loadSched();
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
}
/* ===== 外观: 深色 / 浅色 / 跟随系统(默认) ===== */
const THEME_MQ=window.matchMedia?window.matchMedia('(prefers-color-scheme: dark)'):null;
let THEME_MODE=(()=>{try{const v=localStorage.getItem('wb_theme');return (v==='light'||v==='dark')?v:'auto';}catch(e){return 'auto';}})();
function applyTheme(){
  // auto 时实时取系统外观; 具体颜色由 :root[data-theme=dark] 决定
  const dark=THEME_MODE==='dark'||(THEME_MODE==='auto'&&!!(THEME_MQ&&THEME_MQ.matches));
  document.documentElement.setAttribute('data-theme',dark?'dark':'light');
  const s=$('themesel');if(s&&s.value!==THEME_MODE)s.value=THEME_MODE;
}
function themeSet(v){
  THEME_MODE=(v==='light'||v==='dark')?v:'auto';
  try{localStorage.setItem('wb_theme',THEME_MODE);}catch(e){}
  applyTheme();
}
if(THEME_MQ){   // 跟随系统模式下, 系统切换深/浅色时自动跟随
  const onSys=()=>{if(THEME_MODE==='auto')applyTheme();};
  if(THEME_MQ.addEventListener)THEME_MQ.addEventListener('change',onSys);
  else if(THEME_MQ.addListener)THEME_MQ.addListener(onSys);
}
applyTheme();
/* ===== 桌面通知(构建/MC升级/服务重启完成) ===== */
let NOTIFY_ON=localStorage.getItem('wb_notify')==='on';
function notifyBtnLabel(){
  const b=$('notifybtn');if(!b)return;
  b.textContent=NOTIFY_ON?'🔔 通知开':'🔕 通知关';
  b.title=NOTIFY_ON?'已开启完成事件桌面通知，点击关闭':'点击开启完成事件桌面通知（需浏览器授权）';
}
function notifyToggle(){
  if(NOTIFY_ON){NOTIFY_ON=false;localStorage.setItem('wb_notify','off');notifyBtnLabel();
    log('<span class="dim">🔕 已关闭桌面通知</span>');return;}
  if(!('Notification' in window)){log('<span class="err">当前浏览器不支持桌面通知</span>');return;}
  Notification.requestPermission().then(p=>{
    if(p==='granted'){NOTIFY_ON=true;localStorage.setItem('wb_notify','on');notifyBtnLabel();
      notify('🔔 桌面通知已开启','只通知最终结果：勾了自动重启就等重启完成（全部服务重启时等所有服务恢复才通知一次），勾了升级MC就等升级完成，只跑流水线就通知构建完成');}
    else log('<span class="err">通知权限被拒绝，请在浏览器地址栏的网站设置里允许通知</span>');
  });
}
function notify(title,body){
  if(!NOTIFY_ON||!('Notification' in window)||Notification.permission!=='granted')return;
  try{const n=new Notification(title,{body:body||'',tag:title+(body||'')});n.onclick=()=>{window.focus();n.close();};}catch(e){}
}
notifyBtnLabel();
let BTNOT={};   // 构建任务 id -> 上次状态
let BTJUMPED=false;   // 本轮构建的「跳到 MC 升级列表」只做一次(多应用同时跑完时避免反复滚动)
function btNotifyCheck(tasks){
  tasks.forEach(t=>{
    const prev=BTNOT[t.id];BTNOT[t.id]=t.state;
    if(!prev||prev===t.state)return;
    const finalNow=['success','error','cancelled'].includes(t.state)&&['queued','building'].includes(prev);
    if(finalNow){
      // 只通知「最终结果」: 这条构建后面还挂着自动 MC 升级 => 等 MC/重启那步再通知, 构建成功不单独弹
      if(!(t.state==='success'&&t.mcauto)){
        notify(t.state==='success'?'✅ 构建完成':(t.state==='cancelled'?'⏹ 构建已取消':'❌ 构建失败'),
               `${t.cloud} · ${t.app}${t.build?' · #'+t.build:''}`);
      }
      // 第二跳: 勾了自动升级MC的构建跑完 => 滚到 MC 升级任务列表(每轮只跳一次)
      if(t.state==='success'&&t.mcauto&&!BTJUMPED){
        BTJUMPED=true;
        setTimeout(()=>{BTJUMPED=false;},5*60*1000);   // 5 分钟后复位, 允许下一轮构建再次触发
        log('<span class="dim">🖥 构建完成，MC 升级已排队，跳到 MC 升级任务列表</span>');
        jumpToPanel('mctasks','fmctasks');
      }
    }
  });
}
// ===== MC 升级 =====
let MCT=[], MCENVS=null, MCPREFS={}, MCDCCACHE={}, MCCUR=null, MCDCBUSY=false;
function mcUpgrade(id){
  const t=TASKS.find(x=>x.id===id); if(!t)return;
  MCCUR=t;
  $('mcmodal').style.display='flex';
  $('mcbody').innerHTML='<div class="mc-loading">加载 MC 环境与选项…</div>';
  Promise.all([api('/api/mc/envs'),api('/api/mc/prefs')]).then(([e,p])=>{
    if(!e.ok){$('mcbody').innerHTML='<div class="mc-err">加载环境失败: '+(e.error||'')+'</div>';return;}
    MCENVS=e.envs; MCPREFS=(p&&p.prefs)||{};
    mcRender();
    mcSyncDcBlocks();
  }).catch(err=>{$('mcbody').innerHTML='<div class="mc-err">加载失败: '+err+'</div>';});
}
function mcClose(){ if(MCDCBUSY)return; $('mcmodal').style.display='none'; MCCUR=null; }
function mcCheckedEnvs(){
  return [...document.querySelectorAll('input[name=mcenv]:checked')].map(c=>c.value);
}
function mcRender(){
  const t=MCCUR;
  // 环境多选: 默认勾上次的自动环境(若配置了)或上次使用的环境
  let defEnvs=(MCPREFS.auto_mc_envs||[]).filter(k=>MCENVS.some(e=>e.key===k));
  if(!defEnvs.length)defEnvs=MCPREFS.env&&MCENVS.some(e=>e.key===MCPREFS.env)?[MCPREFS.env]:[MCENVS[0].key];
  const envHtml=MCENVS.map(e=>`<label class="mc-env"><input type="checkbox" name="mcenv" value="${e.key}" ${defEnvs.includes(e.key)?'checked':''} onchange="mcSyncDcBlocks()">${e.name}${e.prod?'<span class="prodtag">生产</span>':''}<span class="u">${e.url.replace('http://','').replace('/mc','')}</span></label>`).join('');
  // 升级选项: 弹窗里不再显示, 按主界面「⚙ 升级参数」保存的该打包内容档位默认模板直接执行
  const {prof,eff}=mcProfEff(t.java!==false,!!t.meta);
  const profName={code:'仅代码',meta:'仅元数据',full:'全部'}[prof];
  const savedN=Object.keys((MCPREFS.mc_defaults||{})[prof]||{}).length;
  const optTxt=MC_OPTS.filter(n=>eff[n]).map(n=>n.replace('执行','')).join('+')||'(无)';
  // 元数据延迟生效: 仅"含代码和元数据"的补丁才有意义(仅代码没元数据可延迟, 仅元数据没有代码可先升)。
  // 不适用时也渲染区块但置灰并写明原因, 避免找不到开关的困惑
  const canDelay=(t.java!==false&&t.meta);
  const noWhy=!canDelay?(t.java===false
      ?'本补丁仅元数据：没有代码可先升, 元数据随本次升级立即生效, 无需延迟'
      :'本补丁仅代码：没有元数据可延迟(代码本来就要等服务重启才生效)'):'';
  const delayHtml=`
    <div class="mc-sec"><div class="t">元数据生效时间 <span class="dim">(生产错峰发布用)</span></div>
      <label class="mc-env"><input type="checkbox" id="mmd" ${canDelay?'':'disabled'}> 元数据延迟生效
        <input type="time" id="mmdt" value="20:55" style="margin-left:6px" title="到这个时间自动补跑元数据" disabled>
      </label>
      ${canDelay?`<div class="mc-meta" style="margin-top:6px"><span class="dim">勾选后本次先只升级应用仓库(代码白天先上, 服务不重启就不生效, 不影响在线业务)；元数据(数据中心升级+元数据重建)到指定时间自动补跑, 补跑完才触发自动重启 —— 适合"白天发包、晚上固定时间重启"的生产发布, 避免元数据先行引用还没加载的新插件导致报错。生产环境同样按「自动重启」开关重启(可改预约时间错峰)。不勾 = 元数据随本次升级立即生效(现状)。</span></div>`
                :`<div class="mc-meta" style="margin-top:6px"><span class="dim">⚠ ${noWhy}</span></div>`}
    </div>`;
  $('mcbody').innerHTML=`
    <div class="mc-sec"><div class="t">补丁信息</div>
      <div class="mc-meta">云：<b>${t.cloud}</b> · 补丁：${t.fname||('#'+t.build)}<br>
      打包内容：本补丁<b>${t.java===false?'仅元数据':(t.meta?'含代码和元数据':'仅代码')}</b> → 升级选项按「${profName}」档位的默认模板执行${savedN?'':'(该档未保存过, 用内置默认)'}：<b>${optTxt}</b><br>
      <span class="dim">补丁由服务端自动获取并上传到 MC，无需手动下载；多环境按顺序依次升级</span></div></div>
    <div class="mc-sec"><div class="t">MC 环境 <span class="dim">(可多选, 将按顺序依次升级)</span></div>${envHtml}</div>
    <div class="mc-sec"><div class="t">升级数据中心 <span class="dim">(按环境分别选择)</span></div><div id="mcdc"></div></div>
    ${delayHtml}
    <div class="mc-sec"><div class="t">预约升级 <span class="dim">(可选)</span></div>
      <div class="mc-meta"><span class="dim">选好环境/数据中心后，在底部「⏰ 预约升级时间」选 HH:MM 再点「⏰ 预约升级」，到点自动上传补丁并升级（关掉浏览器也会执行）。
      含生产时必须选 11:45-13:00 或 21:00-22:00 内的时间，否则会提示重选；不选时间点「确认升级」= 立即升级（含生产仅窗口内可立即执行）。</span></div>
    </div>`;
  const mmd=$('mmd');
  if(mmd)mmd.onchange=e=>{const dt=$('mmdt');if(dt)dt.disabled=!e.target.checked;};
}
/* 批量面板「元数据延迟生效」勾选框联动时间框可用性 */
function bmDelayBind(){
  const bmd=$('bmmd');
  if(bmd)bmd.onchange=e=>{const dt=$('bmmdt');if(dt)dt.disabled=!e.target.checked;};
}
bmDelayBind();
/* ===== 升级选项: 三档默认模板(2026-11-16 二次调整) =====
   「✎ 升级参数」按打包内容三档(仅代码 code / 仅元数据 meta / 全部 full)分别预选并保存;
   每次升级(自动/手动/批量)按本补丁档位的模板勾选, 弹窗/批量里临时改的仅本次有效,
   不写入记忆; 未保存过的档位按内置默认推算 */
const MC_OPTS=['执行应用仓库升级','执行静态资源升级','执行数据中心升级','执行元数据重建','jar包热部署','忽略数据中心升级阶段失败','升级前进行合法性校验','脚本拆分升级'];
function mcProfKey(java,meta){return (!java&&meta)?'meta':((java&&meta)?'full':'code');}
function mcProfDef(prof){   // 内置默认: 仅代码→应用仓库; 仅元数据→数据中心+元数据重建; 全部→三个都勾; 其余不勾
  const on=prof==='meta'?['执行数据中心升级','执行元数据重建']
          :prof==='full'?['执行应用仓库升级','执行数据中心升级','执行元数据重建']
          :['执行应用仓库升级'];
  const o={};MC_OPTS.forEach(n=>{o[n]=on.includes(n);});return o;
}
function mcProfEff(java,meta){   // 某档位的有效勾选: 保存过的键按模板, 没保存的键按内置默认
  const d=(typeof AUTOPREFS!=='undefined'&&AUTOPREFS.mc_defaults)||{};
  const prof=mcProfKey(java,meta), saved=d[prof]||{};
  const eff=mcProfDef(prof);
  MC_OPTS.forEach(n=>{if(saved[n]!==undefined)eff[n]=!!saved[n];});
  return {prof,eff,saved};
}
/* ===== 批量升级选项: 面板里不再显示(2026-11-16 用户要求), 每行按自己打包内容档位
   取「⚙ 升级参数」保存的默认模板执行 —— 前端不发 opts, 后端 mc_default_opts 逐项解析 ===== */
/* 按当前勾选的环境同步数据中心区块: 新勾的环境加载列表, 取消的环境移除区块 */
function mcSyncDcBlocks(){
  const box=$('mcdc'); if(!box)return;
  const checked=mcCheckedEnvs();
  box.querySelectorAll('.mc-dcblock').forEach(b=>{if(!checked.includes(b.dataset.env))b.remove();});
  checked.forEach(envKey=>{
    if(box.querySelector(`.mc-dcblock[data-env="${envKey}"]`))return;
    const blk=document.createElement('div');
    blk.className='mc-dcblock';blk.dataset.env=envKey;
    const info=MCENVS.find(e=>e.key===envKey)||{name:envKey};
    blk.innerHTML=`<div class="mc-dchead">${info.name}<span class="u">${info.url.replace('http://','').replace('/mc','')}</span>`+
      `<button class="mini-btn dc-reload" type="button" onclick="mcReloadDc(this)" title="强制重新读取该环境的数据中心列表">↻ 重读</button></div>`+
      `<div class="mc-dcbody"><div class="mc-loading">正在读取数据中心列表…</div></div>`;
    box.appendChild(blk);
    mcLoadDc(envKey,blk);
  });
  mcGoBtnState();
}
async function mcLoadDc(envKey,blk,force){
  const bodyEl=blk.querySelector('.mc-dcbody');
  if(force){delete MCDCCACHE[envKey];bodyEl.innerHTML='<div class="mc-loading">正在重读数据中心列表…(约30-60秒, 生产更慢; 查询在后台进行, 可照常操作页面)</div>';}
  const cached=force?null:MCDCCACHE[envKey];
  if(cached){mcRenderDc(envKey,cached,blk);return;}
  MCDCBUSY=true;$('mcgo').disabled=true;
  try{
    const d=await mcDcQuery(envKey,MCCUR.cloud,force,()=>!blk.isConnected);
    if(!d.ok)throw d.error||'查询失败';
    MCDCCACHE[envKey]=d;
    delete _DCINFO_FAIL[envKey];
    if(!blk.isConnected)return;   // 期间环境被取消勾选
    mcRenderDc(envKey,d,blk);
    if(d.refresh_error)blk.querySelector('.mc-dcbody').insertAdjacentHTML('beforeend',
      '<div class="mc-err">↻ 重读失败: '+String(d.refresh_error).slice(0,120)+'（下面显示的是上次读到的结果）</div>');
  }catch(e){
    if(blk.isConnected)bodyEl.innerHTML='<div class="mc-err">读取数据中心失败: '+e+'（可直接确认升级, 将使用 MC 默认数据中心; 或点「↻ 重读」重试）</div>';
  }finally{MCDCBUSY=false;$('mcgo').disabled=false;}
}
function mcReloadDc(btn){
  const blk=mcDcBlockOf(btn);
  if(blk)mcLoadDc(blk.dataset.env,blk,true);
}
function mcRenderDc(envKey,d,blk){
  const bodyEl=blk.querySelector('.mc-dcbody');
  const last=(MCPREFS.targets||{})[envKey];
  let dcs=d.dcs||[];
  if(!dcs.length||!d.multi){
    bodyEl.innerHTML='<div class="mc-meta">该环境仅 1 个数据中心, 将自动升级全部。</div>';
    return;
  }
  let hqLabel='';
  const _mcurMeta=(MCCUR&&MCCUR.meta!==undefined)?MCCUR.meta:((MCCUR&&MCCUR.java===false)?false:undefined);
  const lim=dcLimit(MCCUR&&MCCUR.apps,MCCUR&&MCCUR.cloud,MCCUR&&MCCUR.job,dcs.map(x=>x.name),_mcurMeta);
  if(lim.on){
    hqLabel=lim.allowed.join('、');
    dcs=dcs.filter(x=>lim.allowed.includes(x.name));
    if(!dcs.length){bodyEl.innerHTML=`<div class="mc-err">⚠ ${lim.tip}。</div>`;return;}
  }
  const all=dcs.map(x=>x.name);
  const remembered=(last||[]).filter(n=>all.includes(n)&&!dcCbDisabled(lim,n));
  const def=remembered.length?remembered:(d.selected&&d.selected.length?d.selected:all);
  const tag=blk.querySelector('.mc-dchead .mc-remember');
  bodyEl.innerHTML=
    `<div class="mc-dcbar"><span class="cnt"></span>`+
    (remembered.length?`<span class="mc-remember" title="来自上次的操作选择">↺ 已按上次选择回填</span>`:'')+dcTsHtml(d)+
    `<span class="sp"></span><button type="button" onclick="mcDcAll(this,true)">全选</button>`+
    `<button type="button" onclick="mcDcAll(this,false)">清空</button></div>`+
    (lim.on?`<div class="mc-meta" style="color:var(--warn,#e8a33d)">⚠ ${lim.names||'该应用'}, ${lim.tip}「${hqLabel}」。</div>`:'')+
    (lim.disabled&&lim.disabled.length?`<div class="mc-meta" style="color:var(--warn,#e8a33d)">⚠ ${lim.tip}</div>`:'')+
    dcs.map(x=>{const dis=dcCbDisabled(lim,x.name);return `<label class="mc-dc" title="${dis?lim.tip:''}"><input type="checkbox" class="mcdc-cb" value="${x.name}" ${def.includes(x.name)&&!dis?'checked':''} ${dis?'disabled':''} onchange="mcDcTally(this)">${x.name}${x.code?`<span class="code">${x.code}</span>`:''}${dis?' <span style="color:var(--warn)">(含元数据禁)</span>':''}</label>`;}).join('')+
    `<div class="mc-loading" style="padding-top:7px">不勾选任何项 = 使用 MC 默认（升级全部数据中心）</div>`;
  if(remembered.length&&!tag){const h=blk.querySelector('.mc-dchead');h.insertAdjacentHTML('beforeend','<span class="mc-remember">↺ 已按上次选择回填</span>');}
  mcDcTally(blk.querySelector('.mc-dcbar .cnt'));
}
function mcDcBlockOf(el){return el.closest('.mc-dcblock');}
function mcDcAll(btn,on){
  mcDcBlockOf(btn).querySelectorAll('input[type=checkbox]').forEach(c=>{if(!c.disabled)c.checked=on;});
  mcDcTally(mcDcBlockOf(btn).querySelector('.mc-dcbar .cnt'));
}
function mcDcTally(cntEl){
  const blk=cntEl.closest('.mc-dcblock');
  const boxes=[...blk.querySelectorAll('input[type=checkbox].mcdc-cb')];
  const n=boxes.filter(c=>c.checked).length;
  cntEl.textContent=n?`已选 ${n}/${boxes.length} 个数据中心`:`未选择（将升级全部 ${boxes.length} 个数据中心）`;
  mcGoBtnState();
}
function mcGoBtnState(){
  $('mcgo').disabled=false;   // 数据中心没读到也允许确认(将用 MC 默认)
}
// 生产允许窗口(与后端 PROD_WRITE_WINDOWS 一致): 11:45-13:00、21:00-22:00(闭区间)
function inProdWin(hm){
  const m=/^(\d{1,2}):(\d{2})$/.exec(String(hm||'').trim()); if(!m)return false;
  const v=parseInt(m[1],10)*60+parseInt(m[2],10);
  return (v>=11*60+45&&v<=13*60)||(v>=21*60&&v<=22*60);
}
async function mcGo(sched){
  // sched=true: 预约升级(按底部「预约升级时间」到点执行); 否则立即升级
  if(!MCCUR)return;
  const envs=mcCheckedEnvs();
  if(!envs.length)return;
  const targets={};   // {env: [数据中心]}
  let dcDesc='';
  envs.forEach(env=>{
    const blk=document.querySelector(`.mc-dcblock[data-env="${env}"]`);
    const boxes=blk?[...blk.querySelectorAll('input[type=checkbox].mcdc-cb')]:[];
    const sel=boxes.filter(c=>c.checked&&!c.disabled).map(c=>c.value);
    targets[env]=sel;
    const name=(MCENVS.find(e=>e.key===env)||{}).name||env;
    dcDesc+=`\n${name}：${sel.length?sel.join('、'):(boxes.length?`未选择 → MC 默认(全部 ${boxes.length} 个)`:'MC 默认(全部)')}`;
  });
  // 升级选项: 弹窗里不再显示, 按主界面「⚙ 升级参数」模板执行(跟随本补丁打包内容档位)
  const opts=(mcProfEff(MCCUR.java!==false,!!MCCUR.meta).eff);
  // 元数据延迟生效(仅含代码+元数据的补丁弹窗里有这个开关)
  let metadelay='';
  const mmd=$('mmd'), mmdt=$('mmdt');
  if(mmd&&mmd.checked&&mmdt&&/^([01]\d|2[0-3]):[0-5]\d$/.test(mmdt.value||''))metadelay=mmdt.value;
  const onNames=MC_OPTS.filter(n=>opts[n]).map(n=>n.replace('执行',''));
  const optTxt=onNames.length?onNames.join(' + '):'(无)';
  const delayTxt=metadelay?`\n元数据生效：延迟到 ${metadelay} 自动补跑(本次先只升应用仓库)`:'\n元数据生效：随本次升级立即生效';
  // 生产必须明确选数据中心: 不选=MC 默认升级全部数据中心, 生产不允许隐式全量(2026-11-13)
  const noDcProd=envs.filter(k=>(MCENVS.find(e=>e.key===k)||{}).prod&&!(targets[k]||[]).length);
  if(noDcProd.length){
    const nm=noDcProd.map(k=>(MCENVS.find(e=>e.key===k)||{}).name||k).join('、');
    alert(`⚠️ ${nm} 没有勾选任何数据中心。\n\n不选 = MC 默认升级该环境全部数据中心, 生产不允许这样发。\n请在下方「数据中心」列表里明确勾选要升级的数据中心后再点「确认升级」。`);
    return;
  }
  const isProd=envs.some(k=>k==='prod');
  // 预约升级: 时间必填; 含生产时预约时刻必须落在允许窗口内(不符合直接提示重选)
  const at=sched?String(($('mcat')&&$('mcat').value)||'').trim():'';
  if(sched){
    if(!at){alert('请先在底部「预约升级时间」里选好时间（HH:MM），再点「⏰ 预约升级」。');return;}
    if(isProd&&!inProdWin(at)){
      alert(`⏰ 预约时间 ${at} 不能升级生产。\n\n生产只允许在 11:45-13:00、21:00-22:00 两个时段升级，请重选预约时间（选窗口内的时间）。`);
      return;
    }
  }
  // 生产环境单独二次确认: 先确认"是否发布到生产", 再确认详细参数
  if(isProd){
    const prodMsg=sched
      ? `⚠️ 本次【预约升级】包含【生产环境】（预约 ${at}）！\n\n到点会自动上传补丁并升级生产；若预约时刻不在允许窗口不会执行，需要重选时间。\n· 补丁已充分测试\n· 升级完会按「自动重启服务」开关重启生产服务`
      : '⚠️ 本次升级包含【生产环境】！\n\n生产环境影响线上业务, 升级前请确认：\n· 补丁已充分测试\n· 发布窗口合适(或已勾选元数据延迟生效)\n· 升级完会按「自动重启服务」开关重启生产服务(可改预约时间错峰/restart 记录行里单独预约)';
    if(!confirm(prodMsg+PROD_WINDOW_TIP+'\n\n是否确认发布到生产？'))return;
  }
  const okTxt=sched
    ? `确认预约到 ${at} 自动上传补丁并升级？\n\n云：${MCCUR.cloud}\n补丁：${MCCUR.fname||('#'+MCCUR.build)}\n环境：${envs.join(' → ')}(按顺序升级)${dcDesc}\n升级选项：${optTxt}${delayTxt}\n\n到点自动开始（可在「⏰ 预约任务」里取消/改期）！`
    : `确认上传补丁到 ${envs.length>1?'这 '+envs.length+' 个环境':'MC '+envs[0]} 并执行集群升级？\n\n云：${MCCUR.cloud}\n补丁：${MCCUR.fname||('#'+MCCUR.build)}\n环境：${envs.join(' → ')}(按顺序升级)${dcDesc}\n升级选项：${optTxt}${delayTxt}\n\n确认后 MC 会自动开始升级！`;
  if(!confirm(okTxt))return;
  // 升级选项不写入记忆(2026-11-16 二次调整): 弹窗里改的仅本次生效, 随升级请求带走;
  // 这里只记住环境/数据中心选择
  const prefsBody={env:envs[0],targets};
  // 生产也可写入自动升级环境(2026-11-12); 生产升级完的自动重启于 2026-12-14 放开(受总开关控制)
  if($('automc').checked)prefsBody.auto_mc_envs=envs;
  api('/api/mc/prefs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(prefsBody)})
    .then(()=>refreshAutoPrefs()).catch(()=>{});
  try{
    const cur=MCCUR;
    const reqBody={id:cur.id,envs,targets,opts,mode:'full',metadelay,confirmed:isProd};
    if(sched)reqBody.at=at;
    const d=await api('/api/mc/upgrade',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(reqBody)});
    if(d.ok){
      if(d.scheduled){
        mcClose();
        log(`<span class="ok">⏰ 已预约 MC 升级: ${cur.cloud} → ${envs.join(' → ')} ${cur.fname||''} @ ${d.at_label||d.at}（到点自动执行，可在「⏰ 预约任务」里取消/改期）</span>`);
        loadSched();
      }else{
        log(`<span class="ok">🚀 已发起 MC 升级: ${cur.cloud} → ${envs.join(' → ')} ${cur.fname||''} (总控任务 ${d.id})</span>`);
        mcClose();MCPage=1;const tb=$('mctasks');if(tb.style.display==='none')togglePanel('mctasks','fmctasks');loadMc();jumpToPanel('mctasks','fmctasks');
      }
    }
    else log(`<span class="err">❌ ${d.error}</span>`);
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
}
async function clearMc(){
  try{
    const d=await api('/api/mc/clear',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    if(d&&d.patches&&d.patches.removed)
      log(`<span class="dim">🧹 已顺带清理本地补丁包 ${d.patches.removed} 个，释放 ${(d.patches.freed/1048576).toFixed(1)} MB${d.patches.kept?`（另有 ${d.patches.kept} 个仍被进行中的升级任务使用，保留）`:''}</span>`);
  }catch(e){}
  loadMc();
}
/* ===== MC 密码维护 ===== */
async function pwdOpen(){
  $('pwdmodal').style.display='flex';
  $('pwdbody').innerHTML='<div class="mc-loading">加载中…</div>';
  try{
    const d=await api('/api/mc/pwds');
    if(!d.ok)throw d.error||'加载失败';
    $('pwdbody').innerHTML=d.envs.map(e=>
      `<div class="mc-pwdrow"><span class="nm">${e.name}${e.prod?'<span class="prodtag">生产</span>':''}<span class="u">${e.custom?'已自定义（默认账号 '+e.defuser+'）':'默认账号 '+e.defuser}</span></span>
        <input type="text" class="pwd-in user-in" data-env="${e.key}" value="${e.user}" placeholder="账号" title="登录账号">
        <input type="text" class="pwd-in" data-env="${e.key}" value="${e.pwd}" placeholder="密码" title="登录密码">
        <button type="button" class="mini-btn" onclick="pwdShift(this,-1)" title="按同事习惯把末尾数字 -1">-1</button>
        <button type="button" class="mini-btn" onclick="pwdShift(this,1)" title="按同事习惯把末尾数字 +1">+1</button>
       </div>`).join('')+
      `<div class="mc-loading">账号密码都以此处为准（与内置默认一致时不落盘）；自动尝试：密码失效后会按 +1、+2、+3、-1、-2、-3 依次试（次数 ${d.pwdmax}），试出有效密码会自动回写</div>`;
  }catch(e){$('pwdbody').innerHTML='<div class="mc-err">'+e+'</div>';}
}
function pwdClose(){$('pwdmodal').style.display='none';}
function pwdShift(btn,dir){
  const inp=btn.closest('.mc-pwdrow').querySelector('.pwd-in:not(.user-in)');
  const m=/^(.*?)(\d+)$/.exec(inp.value.trim());
  if(!m){log('<span class="err">密码末尾没有数字，无法调整</span>');return;}
  const n=parseInt(m[2],10)+dir;
  if(n<0){log('<span class="err">末尾数字已经到 0，无法再减</span>');return;}
  inp.value=m[1]+String(n).padStart(m[2].length,'0');
}
let SVCMAP_CTX={}, SVCMAP_SVCS={};   // SVCMAP_SVCS: env key(''=全部环境) -> {promise,names,err} 服务名下拉缓存
async function svcNames(env){
  const key=env||'';
  if(SVCMAP_SVCS[key])return SVCMAP_SVCS[key].promise;
  const e={promise:null,names:[],err:''};
  e.promise=(async()=>{
    try{
      const d=await api('/api/svc/svcnames?env='+encodeURIComponent(key));
      e.names=d.ok?(d.svcs||[]):[];
      e.err=d.ok?(d.error||''):(d.error||'加载失败');
    }catch(ex){e.err='服务列表加载失败: '+ex;}
    return e;
  })();
  SVCMAP_SVCS[key]=e;
  return e.promise;
}
async function svcMapOpen(){
  $('svcmapmodal').style.display='flex';
  $('svcmapbody').innerHTML='<div class="mc-loading">加载中…</div>';
  SVCMAP_SVCS={};
  try{
    const d=await api('/api/svc/rules');
    if(!d.ok)throw d.error||'加载失败';
    d.clouds=(JOBS||[]).map(j=>j.cnname).filter(Boolean);
    SVCMAP_CTX=d;
    SVCMAP_DEFAULT=!!d.default_all_mservice;
    $('svcmapbody').innerHTML=
      ((d.rules||[]).length||SVCMAP_DEFAULT?'':'<div class="mc-err" style="margin-bottom:8px">当前一条规则都没有：升级完不会自动重启，也不能「立即重启」，只能到容器平台面板手动重启。</div>')+
      `<div class="svcrow svchead"><span>云（下拉选择）</span><span>环境</span><span>服务名（可多个，同时重启）</span><span>备注</span><span></span></div>`+
      `<div id="svcrowlist"></div>`+
      `<div style="margin-top:8px"><button class="mini-btn" onclick="svcRowAdd()">＋ 新增一条</button></div>`+
      `<div style="margin-top:10px"><label class="toggle"><input type="checkbox" id="svcdefaultms" ${SVCMAP_DEFAULT?'checked':''}> 未配置映射的云 → 默认重启该环境全部 mservice<span class="dim2">（默认开启；开启后，没配映射的云升级完会重启该环境容器平台里所有 mservice 开头的服务；仍受「自动重启服务」总开关、生产时段窗口、二次确认约束）</span></label></div>`+
      `<div class="mc-loading" style="margin-top:12px;line-height:1.9;white-space:normal">
         <b>⚠ 没有配置的云 = ${SVCMAP_DEFAULT?'默认重启该环境全部 mservice':'不会自动重启'}</b>（兜底关闭时，升级完成后的自动重启、记录行里的「预约重启 / 立即重启」都关着，只能到容器平台面板手动重启；开启后则按上述规则兜底）。<br>
         一朵云要重启多个服务，就在同一行的「服务名」里一个个加上去，重启时会<b>同时下发</b>；<br>
         环境选「全部环境」时服务下拉是两个平台所有服务的并集；下拉里没有的可以选「✎ 手动输入」。<br>
         保存位置：jenkins-tool/${d.file}</div>`;
    (d.rules||[]).forEach(r=>svcRowAdd(r));
    if(!(d.rules||[]).length)svcRowAdd();
  }catch(e){$('svcmapbody').innerHTML='<div class="mc-err">'+e+'</div>';}
}
function svcCellPick(cell){
  try{return JSON.parse(cell.dataset.svcs||'[]');}catch(e){return [];}
}
function svcCellSet(cell,arr){
  cell.dataset.svcs=JSON.stringify(arr);
  svcCellRender(cell);
}
function svcRowAdd(r){
  const envs=(SVCMAP_CTX.envs)||[];
  const clouds=(SVCMAP_CTX.clouds)||[];
  const curCloud=(r&&r.cloud)||'';
  const curEnv=(r&&r.env)||'';
  let svcs=(r&&r.svc)||[];
  if(typeof svcs==='string')svcs=svcs.split(',');
  svcs=svcs.map(s=>String(s).trim()).filter(Boolean);
  const cl=[...new Set([...clouds,...(curCloud?[curCloud]:[])])];
  const row=document.createElement('div');
  row.className='svcrow';
  row.innerHTML=`<select class="sv-cloud" title="选择云（升级记录里的云名，包含即命中）">
      <option value="">选择云…</option>
      ${cl.map(c=>`<option value="${esc(c)}"${c===curCloud?' selected':''}>${esc(c)}</option>`).join('')}
      <option value="__manual__">✎ 手动输入…</option>
    </select>
    <select class="sv-env" title="限定环境；选「全部环境」对所有环境生效">
      <option value="">全部环境</option>
      ${envs.map(e=>`<option value="${esc(e.key)}"${curEnv===e.key?' selected':''}>${esc(e.name)}${e.zone?' ('+esc(e.key)+')':''}</option>`).join('')}
    </select>
    <div class="sv-svcs" data-svcs="${esc(JSON.stringify(svcs))}"></div>
    <input class="sv-note" placeholder="可选" value="${esc((r&&r.note)||'')}">
    <button class="mini-btn" onclick="this.closest('.svcrow').remove()" title="删除这条">✕</button>`;
  row.querySelector('.sv-env').addEventListener('change',()=>svcCellRender(row.querySelector('.sv-svcs')));
  row.querySelector('.sv-cloud').addEventListener('change',ev=>{
    if(ev.target.value!=='__manual__')return;
    const v=(prompt('输入云名（升级记录里的云名，包含即命中）')||'').trim();
    if(!v){ev.target.value=curCloud;return;}
    const old=[...ev.target.options].find(o=>o.value===v);
    if(old){old.selected=true;return;}
    const o=document.createElement('option');
    o.value=v;o.textContent=v;o.selected=true;
    ev.target.insertBefore(o,ev.target.querySelector('option[value="__manual__"]'));
  });
  $('svcrowlist').appendChild(row);
  svcCellRender(row.querySelector('.sv-svcs'));
}
function svcCellRender(cell){
  if(!cell)return;
  const picked=svcCellPick(cell);
  cell.innerHTML=`<div class="sv-chips" style="display:flex;flex-wrap:wrap;gap:4px;align-items:center;width:100%">`+
    (picked.length?picked.map(s=>`<span class="sv-chip" data-svc="${esc(s)}">${esc(s)}<b onclick="svcChipDel(this)" title="移除">✕</b></span>`).join('')
                  :'<span class="dim" style="font-size:11px">未选服务</span>')+
    `<select class="sv-svcadd" onchange="svcChipAdd(this)"><option value="">＋ 添加服务…</option></select></div>`;
  svcCellFill(cell);
}
async function svcCellFill(cell){
  const row=cell.closest('.svcrow');
  const env=row?row.querySelector('.sv-env').value:'';
  cell._ver=(cell._ver||0)+1;
  const my=cell._ver;
  const sel0=cell.querySelector('.sv-svcadd');
  if(sel0)sel0.disabled=true;
  const r=await svcNames(env);
  if(cell._ver!==my||!cell.isConnected)return;   // 期间环境又改了/行被删了
  const sel=cell.querySelector('.sv-svcadd');
  if(!sel)return;
  const picked=svcCellPick(cell);
  const names=(r.names||[]).filter(n=>!picked.includes(n));
  sel.disabled=false;
  sel.innerHTML='<option value="">＋ 添加服务…</option>'+
    names.map(n=>`<option value="${esc(n)}">${esc(n)}</option>`).join('')+
    `<option value="__manual__">✎ 手动输入…</option>`;
  if(r.err&&!names.length){
    const old=cell.querySelector('.sv-loadhint');
    if(old)old.remove();
    const s=document.createElement('span');
    s.className='sv-loadhint';
    s.style.cssText='font-size:11px;color:var(--err);max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap';
    s.textContent='⚠ '+r.err;
    s.title=r.err;
    cell.querySelector('.sv-chips').appendChild(s);
  }
}
function svcChipAdd(sel){
  const cell=sel.closest('.sv-svcs');
  let v=sel.value;
  if(v==='__manual__'){
    v=(prompt('输入服务名（容器平台里的服务名，如 mservice-scmc）')||'').trim();
    if(!v){sel.value='';return;}
  }
  if(!v)return;
  const picked=svcCellPick(cell);
  if(!picked.includes(v))picked.push(v);
  svcCellSet(cell,picked);
}
function svcChipDel(b){
  const cell=b.closest('.sv-svcs');
  const s=b.closest('.sv-chip').dataset.svc;
  svcCellSet(cell,svcCellPick(cell).filter(x=>x!==s));
}
function svcMapClose(){$('svcmapmodal').style.display='none';}
async function svcMapSave(){
  const rules=[...document.querySelectorAll('#svcrowlist .svcrow')].map(r=>({
    cloud:(r.querySelector('.sv-cloud').value||'').trim(),
    env:r.querySelector('.sv-env').value,
    svc:svcCellPick(r.querySelector('.sv-svcs')),
    note:r.querySelector('.sv-note').value.trim()
  })).filter(r=>(r.cloud&&r.cloud!=='__manual__')||r.svc.length);
  const defMs=!!($('svcdefaultms')&&$('svcdefaultms').checked);
  const btn=$('svcmapsave'); btn.disabled=true; btn.textContent='保存中…';
  try{
    const d=await api('/api/svc/rules',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({rules,default_all_mservice:defMs})});
    if(!d.ok)throw d.error;
    log(`<span class="ok">🔧 云→服务 映射已保存（${rules.length} 条生效；未配置映射的云${defMs?'默认重启全部 mservice':'不会自动重启，只能手动重启'}）</span>`);
    SVCMAP_COUNT=rules.length; SVCMAP_DEFAULT=defMs;
    svcMapClose();
    renderAutoInfo();
    loadMc();   // 刷新记录行里的「预约重启/立即重启」按钮是否可用
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
  finally{btn.disabled=false;btn.textContent='保存';}
}
async function pwdSave(){
  const creds={};
  document.querySelectorAll('#pwdbody .mc-pwdrow').forEach(r=>{
    const uin=r.querySelector('.user-in'), pin=r.querySelector('.pwd-in:not(.user-in)');
    if(!uin||!pin)return;
    creds[pin.dataset.env]={user:uin.value.trim(), pwd:pin.value.trim()};
  });
  const bad=Object.entries(creds).filter(([,c])=>!c.user||!c.pwd).map(([k])=>k);
  if(bad.length){log(`<span class="err">❌ 账号和密码都不能为空：${bad.join('、')}</span>`);return;}
  try{
    const d=await api('/api/mc/pwds',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({creds})});
    if(!d.ok)throw d.error;
    log(`<span class="ok">🔑 MC 账号密码已保存（${Object.keys(creds).join('、')}）</span>`);
    pwdClose();
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
}
const MCPP=10; let MCPage=1;   // MC 升级记录分页: 每页 10 条(与任务列表一致), 列表按时间倒序
let MCEXP=new Set();   // 展开了详情的 MC 记录 id(轮询重渲染时保持展开状态)
function mcDetail(id){MCEXP.has(id)?MCEXP.delete(id):MCEXP.add(id);renderMc();}
function mcPageGo(p){MCPage=Math.max(1,p);renderMc();}
function renderMc(){
  const box=$('mctasks');
  const envName=k=>{const L=[...(typeof MCENVS_MAIN!=='undefined'?MCENVS_MAIN:[]),...(typeof MCENVS!=='undefined'&&MCENVS?MCENVS:[])];
    const e=L.find(x=>x.key===k);return e?e.name:(k||'');};
  // 轮询会整体重渲染 innerHTML, 日志滚动框会被重建归零 —— 先记下每个展开日志框的滚动位置
  const keepLogs={};
  box.querySelectorAll('.mcdet[data-id]').forEach(d=>{
    const lg=d.querySelector('.logs');
    if(lg)keepLogs[d.dataset.id]={top:lg.scrollTop,atBottom:lg.scrollTop+lg.clientHeight>=lg.scrollHeight-12};
  });
  if(!MCT.length){box.innerHTML='<div class="empty">暂无 MC 升级记录。</div>';return;}
  const MCSTATE={preparing:['b-wait','准备补丁'],queued:['b-wait','排队中'],running:['b-run','进行中'],wait:['b-wait','待预约部署'],
                 success:['b-ok','升级完成'],error:['b-err','失败/出错'],partial:['b-run','部分成功'],cancelled:['b-cancel','已取消']};
  const total=MCT.length, pages=Math.max(1,Math.ceil(total/MCPP));
  if(MCPage>pages)MCPage=pages;
  const rows=MCT.slice((MCPage-1)*MCPP,MCPage*MCPP);
  box.innerHTML=rows.map(t=>{
    const st=MCSTATE[t.state]||['b-wait',t.state];
    let bar='';
    if(t.state==='running'&&t.pct)bar=`<div class="pbar"><i style="width:${t.pct}%"></i></div>`;
    const last=(t.logs&&t.logs.length)?t.logs[t.logs.length-1]:(t.last_msg||'');
    const dcTxt=t.targets&&t.targets.length?`<span class="mtag dc" title="本次升级的数据中心">${t.targets.join('、')}</span>`:'';
    const optTxt=(t.opts&&Object.keys(t.opts).length)?`<span class="mtag opt" title="本次勾选的升级选项">${Object.keys(t.opts).filter(k=>t.opts[k]).map(k=>k.replace('执行','')).join('+')||'默认'}</span>`:'';
    const svat=String(t.svcat||'').trim();
    // 等待预约重启的任务 state 已是 success(升级完成先置终态), 所以 success 也算"还在等"
    const live=['preparing','queued','running','success'].includes(t.state);
    // 预约重启状态徽章 + 取消预约(取消=升级完成后改为立即重启, 不再等到预约时间)
    // svcwait: 后端真正进入"等待预约点"时置位 —— 历史遗留(旧bug未清 svcat)的成功记录不显示
    const svLive=live&&!!t.svcwait;
    const svTag=(svat&&svLive)?`<span class="mtag dc" title="升级完成后等到 ${svat} 才自动重启；不想等就点右侧「取消预约」，然后手动重启">⏰ 已预约 ${svat}</span>`:'';
    let mop='';
    if(svat&&svLive){
      mop+=`<button class="mini-btn" onclick="mcSvcatCancel('${t.id}')" title="取消这次预约：本次不再自动重启，需要时到「容器平台服务」面板手动重启">取消预约</button>`;
    }
    if(t.state==='preparing'||t.state==='queued'||t.state==='running'){
      mop+=`<button class="danger" onclick="mcCancel('${t.id}')" title="中止正在执行的 MC 自动化">✕ 取消</button>`;
    }else if(t.state==='success'&&!svLive&&t.build&&!t.batch){
      mop=`<button class="mini-btn" onclick="mcRerun('${t.id}')" title="按本条记录的环境/数据中心/升级选项原样重新发起">↻ 重跑</button>`;
    }
    // 手动重启: 升级完成的记录可直接「预约重启/立即重启」(取消预约后也能再来一次)
    // 重启方式在建任务时锁定 -> 行上用小字明示, 避免"我改了开关怎么还是老方式"的错觉
    const stratName=(t.svcstrategy===2)?'快速重启':'滚动重启';
    const stratTag=`<span class="mtag strat" title="重启方式在点「开始构建」那一刻锁定${t.svcstrat_override?'（本条已被手动覆盖）':''}；之后改顶部「重启方式」开关只影响新任务；要用另一种方式，点「预约重启」/「立即重启」，弹窗里可以临时覆盖本条任务">策略：${stratName}${t.svcstrat_override?'（已覆盖）':''}</span>`;
    const svcLabel=t.svcfallback?'全部 mservice（兜底）':t.svcname;
    const svcBtns=(t.svcmap&&(t.state==='success'||t.state==='partial'))?`
      <span class="svcbar" title="重启 ${svcLabel}（${t.svczone}）">
        <button class="mini-btn" onclick="mcSvcDlg('${t.id}','at')" title="到设定时间自动重启 ${svcLabel}（已有预约则改期）">⏰ 预约重启</button>
        <button class="mini-btn" onclick="mcSvcDlg('${t.id}','now')" ${t.svcdoing?'disabled':''} title="立即重启 ${svcLabel}（约 1~3 分钟恢复）">⚡ 立即重启</button>
      </span>`:'';
    // 未映射云且开启了兜底 -> 明示重启范围
    const svcFbTag=(t.svcfallback&&(t.state==='success'||t.state==='partial'))?
      `<span class="mtag yellow" title="「${esc(t.cloud)}」未配置服务映射, 按兜底规则重启 ${esc(t.svczone)} 环境全部 mservice 开头的服务">未映射 · 兜底全部 mservice</span>`:'';
    // 该环境已接容器平台但该云没维护服务映射且未开启兜底 -> 明确提示只能手动重启
    const svcWarn=(t.svczone&&!t.svcmap&&(t.state==='success'||t.state==='partial'))?
      `<span class="mtag warn" title="${t.svcnorule?'一条「云→服务」映射都没维护, 不知道重启哪个服务':'该云还没有维护对应服务'} → 不会自动/立即重启; 到「容器平台服务 → 🔧 服务映射」补一条或开启全部 mservice 兜底后即可使用, 也可以直接在面板手动重启">⚠ ${t.svcnorule?'未维护服务映射':'该云无映射'} · 请手动重启</span>`:'';
    // 只要这条记录会用到重启方式(已可手动重启 / 正在等预约点), 就把锁定的方式显式写出来
    const stratShow=(!!t.svcmap&&(t.state==='success'||t.state==='partial'))||svLive;
    // 详情展开块: 补丁包/环境/数据中心/升级选项/重启 + 完整执行日志(不再靠悬停)
    const exp=MCEXP.has(t.id);
    let det='';
    if(exp){
      const esc=s=>String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
      const kv=[];
      kv.push(`<span><b>补丁包</b>${esc(t.fname||('构建 #'+(t.build||'?')))}</span>`);
      if(t.batch&&t.batch.length){
        // 批量部署: 每项一行带状态与失败原因(batch_res), 再挂各子任务的完整日志, 最后总控日志
        const items=(t.batch_res||[]).map(r=>
          `<div class="bm-det">${r.ok?'✅':'❌'} ${esc(r.n)}${r.msg?` <span class="dim">· ${esc(r.msg)}</span>`:''}</div>`).join('');
        const kids=MCT.filter(m=>m.master===t.id);
        const kidsHtml=kids.map(m=>{
          const mst=MCSTATE[m.state]||['b-wait',m.state];
          const mkv=[];
          mkv.push(`<span><b>数据中心</b>${(m.targets&&m.targets.length)?esc(m.targets.join('、')):'全部数据中心'}</span>`);
          if(m.fname)mkv.push(`<span><b>补丁包</b>${esc(m.fname)}</span>`);
          if(m.svcname)mkv.push(`<span><b>重启</b>${esc(m.svcname)}（${esc(m.svczone||'')}）</span>`);
          mkv.push(`<span><b>发起时间</b>${esc(m.started||'')}</span>`);
          return `<div class="tk-mcsub"><div class="tk-mctt">🚀 ${esc(m.cloud)} → ${esc(envName(m.env))} <span class="badge ${mst[0]}">${mst[1]}</span></div><div class="kv">${mkv.join('')}</div><div class="logs">${esc((m.logs||[]).join('\n'))||'（无日志）'}</div></div>`;
        }).join('');
        kv.push(`<span><b>部署清单</b>${t.batch.length} 项（逐项状态见下）</span>`);
        det=`<div class="mcdet" data-id="${t.id}"><div class="kv">${kv.join('')}</div>`+
            (items?`<div class="bm-detlist">${items}</div>`:'')+kidsHtml+
            `<div class="bm-mtlog"><div class="tk-mctt">📜 总控日志</div><div class="logs">${esc((t.logs||[]).join('\n'))||'（无日志）'}</div></div></div>`;
      }else{
        kv.push(`<span><b>目标环境</b>MC ${esc(t.env||'')}</span>`);
        kv.push(`<span><b>数据中心</b>${(t.targets&&t.targets.length)?esc(t.targets.join('、')):'全部数据中心'}</span>`);
        kv.push(`<span><b>升级选项</b>${esc((t.opts&&Object.keys(t.opts).length)?Object.keys(t.opts).filter(k=>t.opts[k]).join('、')||'默认':'默认选项')}</span>`);
        if(t.svcname)kv.push(`<span><b>重启</b>${esc(t.svcname)}（${esc(t.svczone||'')}）· ${t.svcstrategy===2?'快速':'滚动'}</span>`);
        kv.push(`<span><b>发起时间</b>${esc(t.started||'')}</span>`);
        det=`<div class="mcdet" data-id="${t.id}"><div class="kv">${kv.join('')}</div><div class="logs">${esc((t.logs||[]).join('\n'))||'（无日志）'}</div></div>`;
      }
    }
    const detBtn=`<button class="mini-btn" onclick="mcDetail('${t.id}')" title="展开/收起详情：补丁包、环境、数据中心、升级选项、重启信息与完整执行日志">${exp?'▾ 详情':'▸ 详情'}</button>`;
    const batchList=(t.batch&&t.batch.length)?`<div class="bm-list">${t.batch.map((b,i)=>{
      const r=(t.batch_res||[])[i];
      return `<span class="bm-it${r?(r.ok?' ok':' bad'):''}" title="批量部署第 ${i+1} 项：先并行构建「构建后部署」项, 再按顺序逐项部署">${r?(r.ok?'✅':'❌')+' ':''}${esc(b.cloud)} → ${esc(envName(b.env))}${(b.targets||[]).length?'（'+esc(b.targets.join('/'))+'）':''}${b.build_first?' · 构建后部署':''}${b.meta?' · 含元数据':''}</span>`;
    }).join('')}</div>`:'';
    return `<div class="tk">
      <div class="mc-row1"><span class="nm">${t.cloud}</span><span class="badge ${st[0]}">${st[1]}</span>${t.batch?`<span class="mtag" title="批量部署：先并行构建全部「构建后部署」项, 再按顺序逐项部署">共 ${t.batch.length} 项</span>`:''}${t.metadelay?`<span class="mtag" title="元数据延迟生效：各行先只升应用仓库(不重启不生效), 到点统一补跑元数据">⏰ 元数据延迟 ${t.metadelay}</span>`:''}${t.meta?'<span class="mtag">含元数据</span>':''}${t.env?`<span class="dim">MC ${t.env}</span>`:''}${svcBtns}${svcFbTag}${svcWarn}${dcTxt}${optTxt}${svTag}${stratShow?stratTag:''}</div>
      ${batchList}
      <div class="mc-row2"><span class="sp" title="${(t.logs||[]).slice(-8).join('\n')}">${t.fname||('构建#'+(t.build||'?'))} · ${last}</span><span class="dim">${t.started||''}</span>${detBtn}${mop}${bar}</div>
      ${det}
    </div>`;
  }).join('')+(pages>1?`    <div class="mc-page">
      <button class="mini-btn" onclick="mcPageGo(${MCPage-1})" ${MCPage<=1?'disabled':''}>‹ 上一页</button>
      <span>第 ${MCPage}/${pages} 页 · 共 ${total} 条</span>
      <button class="mini-btn" onclick="mcPageGo(${MCPage+1})" ${MCPage>=pages?'disabled':''}>下一页 ›</button>
    </div>`:'');
  // 恢复日志滚动框位置: 原来在底部(或有新日志)→继续贴底跟随; 在中间→保持原位置
  Object.entries(keepLogs).forEach(([id,v])=>{
    const lg=document.querySelector(`#mctasks .mcdet[data-id="${id}"] .logs`);
    if(!lg)return;
    lg.scrollTop=v.atBottom?lg.scrollHeight:v.top;
  });
  mcCheckEnvSwitch();
}
// MC 升级完成 => 自动切到对应环境的容器平台服务选项卡(只在本页看到"进行中->成功"时触发)
let MCSEEN={};
function mcCheckEnvSwitch(){
  MCT.forEach(t=>{
    const prev=MCSEEN[t.id];
    MCSEEN[t.id]=t.state;
    if(!prev||prev===t.state)return;                       // 首次加载的历史记录不触发
    if(t.state!=='success')return;
    if(!['preparing','running','queued'].includes(prev))return;
    const envs=(t.envs&&t.envs.length)?t.envs:String(t.env||'').split('、');
    const hit=envs.map(e=>KCS_ENV2ZONE[String(e).trim()]).find(Boolean);
    if(hit){
      log(`<span class="dim">🖥 MC升级完成，自动切换到容器平台 ${hit[0]==='prod'?'生产平台':''} ${hit[1]} 的服务列表</span>`);
      kcsFocusZone(hit[0],hit[1]);
    }
  });
}
async function loadMc(){
  try{
    const d=await api('/api/mctasks');
    if(!d.ok)return;
    MCT=d.tasks;mcNotifyCheck(MCT);renderMc();
  }catch(e){}
}
let MCNOT={};   // MC 任务 id -> {state, logn, lastlog}
function mcNotifyCheck(tasks){
  tasks.forEach(t=>{
    const prev=MCNOT[t.id];
    const logs=t.logs||[];
    MCNOT[t.id]={state:t.state,logn:logs.length,lastlog:logs[logs.length-1]||''};
    if(!prev)return;   // 首次快照只记录, 不触发(历史记录不通知)
    // 多环境总控行不通知(各环境子任务会通知, 总控再通知就重复了)
    if(t.envs&&t.envs.length>1){MCNOT[t.id].skip=true;return;}
    const idx=prev.lastlog?logs.lastIndexOf(prev.lastlog):-1;
    const news=idx>=0?logs.slice(idx+1):(logs.length>(prev.logn||0)?logs.slice(Math.max(0,(prev.logn||0)-(50-logs.length))):[]);
    news.forEach(l=>{
      const txt=l.replace(/^\d{2}:\d{2}:\d{2} · /,'');
      // 「已下发重启」不通知: 勾了自动重启时用户只关心最终是否重启成功
      // 多服务(全部重启)逐条恢复只记进度, 等「全部服务重启完成」统一弹一条通知
      if(l.includes('全部服务重启完成'))notify('✅ 全部服务重启完成',`${t.cloud} · ${txt}`);
      else if(l.includes('✅ 服务已恢复运行'))notify('✅ 服务重启完成',`${t.cloud} · ${txt}`);
      else if(l.includes('自动重启服务失败')||l.includes('未能确认'))notify('⚠️ 自动重启服务未成功',`${t.cloud} · ${txt.slice(0,100)}`);
    });
    if(prev.state===t.state)return;
    if(['success','partial','error'].includes(t.state)&&['preparing','running','queued'].includes(prev.state)){
      // 勾了自动重启(svc 有值) => 升级成功不单独弹, 等「服务重启完成」那一条
      if(t.state==='success'&&t.svc)return;
      const title=t.state==='success'?'✅ MC 升级完成':(t.state==='partial'?'⚠️ MC 升级部分成功':'❌ MC 升级失败');
      notify(title,`${t.cloud} · MC ${t.env||''} · ${(t.last_msg||'').slice(0,80)}`);
    }
  });
}
async function mcCancel(id){
  try{
    const d=await api('/api/mc/cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});
    if(!d.ok)throw d.error;
    log('<span class="dim">⏹ 已发送 MC 升级取消请求…</span>');
    loadMc();
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
}
async function mcStopAll(){
  // 一键急停: 停掉所有正在跑/排队的 MC 任务 + 构建任务。有生产任务时特别提醒(急停会让升级停在半路)。
  // 用前端已有的 MCT(loadMc 每 3s 刷新)判断有没有正在跑的生产任务, 不发多余请求。
  let prod=false;
  try{prod=(MCT||[]).some(m=>['preparing','running','queued'].includes(m.state)
      && (m.env==='prod'||(m.batch||[]).some(b=>b.env==='prod')));}catch(e){}
  const msg='⚠️ 一键急停将停掉【当前所有】正在运行/排队的 MC 升级和构建任务。\n\n'
    +'· 已完成的记录不受影响；正在等预约重启的任务请到该行点「取消预约」\n'
    +(prod?'· ⚠️ 检测到有【生产环境】任务正在跑，急停会让它停在半路，请确认这是想要的结果\n\n':'· 停下半路的升级如需继续，请到该行点「重跑」\n\n')
    +'确认要全部停止吗？';
  if(!confirm(msg))return;
  try{
    const d=await api('/api/mc/stopall',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    if(!d.ok)throw d.error;
    log(`<span class="warn">⏹ 一键急停：已取消 ${d.mc} 个 MC 任务、${d.build} 个构建任务</span>`);
    loadTasks();loadMc();
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
}
async function mcSvcSchedule(id){
  mcSvcDlg(id,'at');
}
async function mcSvcNow(id){
  mcSvcDlg(id,'now');
}
// ===== 手动重启服务弹窗(预约/立即 + 重启方式覆盖) =====
let MCSVC=null;   // {id, mode:'at'|'now'}
function mcSvcDlg(id,mode){
  const t=(MCT||[]).find(x=>x.id===id);
  if(!t)return;
  MCSVC={id,mode};
  const stratName=(t.svcstrategy===2)?'快速重启':'滚动重启';
  $('mcsvch3').textContent=mode==='now'?'⚡ 立即重启服务':'⏰ 预约重启服务';
  $('mcsvcname').innerHTML=`服务：<b>${t.svcname}</b> · 环境：${t.env}${t.env==='prod'?'<span class="err">（生产）</span>':''} · 区域：${t.svczone}`
    +`<br><span class="dim">本条任务当前锁定的方式：<b>${stratName}</b>${t.svcstrat_override?'（已被手动覆盖）':''}，可在下面临时改成本次要用的方式</span>`;
  const rs=document.querySelector(`input[name=mcsvcstrat][value="${t.svcstrategy===2?'2':'1'}"]`);
  if(rs)rs.checked=true;
  const at=$('mcsvcat');
  if(at)at.value=String(t.svcat||'').trim()||((AUTOPREFS&&AUTOPREFS.auto_restart_at)||'21:55');
  $('mcsvctimerow').style.display=mode==='now'?'none':'flex';
  $('mcsvcgo').textContent=mode==='now'?'确定重启':'确定预约';
  $('mcsvcmodal').style.display='flex';
}
function mcSvcDlgClose(){$('mcsvcmodal').style.display='none';MCSVC=null;}
async function mcSvcDlgGo(){
  if(!MCSVC)return;
  const {id,mode}=MCSVC;
  const t=(MCT||[]).find(x=>x.id===id);
  const el=document.querySelector('input[name=mcsvcstrat]:checked');
  const strategy=el?parseInt(el.value,10):1;
  const sname=strategy===2?'快速重启':'滚动重启';
  let at='';
  if(mode==='at'){
    at=($('mcsvcat').value||'').trim();
    if(!/^\d{2}:\d{2}$/.test(at)){log('<span class="err">❌ 请先选择预约时间（HH:MM）</span>');return;}
  }
  // 生产环境二次确认(重启会短暂不可用), 与发布到生产一样必须先确认
  const isProd=t&&(t.env==='prod'||(t.envs||[]).includes('prod'));
  if(isProd&&!confirm(`⚠️ 该任务是【生产环境】！\n\n将对 ${t.svcname} 执行「${sname}」${mode==='at'?'（预约 '+at+'）':'（立即）'}。${PROD_WINDOW_TIP}\n\n是否确认？`))return;
  mcSvcDlgClose();
  try{
    const d=await api('/api/mc/svcrestart',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({id,at,strategy})});
    if(!d.ok)throw d.error;
    log(mode==='at'
      ?`<span class="ok">⏰ 已预约重启（${sname}）：到 ${at} 自动重启 ${t?t.svcname:''}（点「取消预约」可撤销，预约期间也能再点按钮改方式/改期）</span>`
      :`<span class="ok">⚡ 已下发立即重启（${sname}），进度见该任务行日志</span>`);
    loadMc();
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
}
async function mcSvcatCancel(id){
  try{
    const d=await api('/api/mc/svcatcancel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});
    if(!d.ok)throw d.error;
    log('<span class="ok">🚫 已取消预约重启：本次不会自动重启，需要时到「容器平台服务」面板手动重启</span>');
    loadMc();
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
}
// ===== 批量一条龙: 一张清单表。一行 = 一个补丁(一个或多个应用)=====
// 交互模型(「当前行」): 点「＋ 另起一行」新建一行并设为当前行, 之后点上方应用都落到当前行;
// 再点一下当前行里的应用 = 从当前行拿掉; 应用在其它行时再点一下 = 也加进当前行(同一应用可打多个环境, 各行互不影响)。
// 点行的空白处/改某行环境也会把该行设为当前行。分组操作: ⇧并入上行 / 徽章✕拆出 / 全部并一行 / 全部拆开。
let BATCH=[];   // [{job, env, targets, apps, dcs, dcErr}]
let BM_ON=false;   // 批量模式开关(与 #batchon 勾选框同步)
let BM_CUR=0;   // 当前行下标: 新点的应用落到这一行
function bmCurFix(){   // 删行/合并后把当前行下标夹回有效范围
  if(!BATCH.length)BM_CUR=0;
  else if(BM_CUR>=BATCH.length)BM_CUR=BATCH.length-1;
  else if(BM_CUR<0)BM_CUR=0;
}
function bmCurRow(){bmCurFix();return BATCH[BM_CUR]||null;}
function bmToggle(on){
  BM_ON=on;
  const cb=$('batchon');if(cb&&cb.checked!==!!on)cb.checked=!!on;   // 勾选框与状态同步(刷新恢复时勾选框不会自动跟上)
  const bp=$('batchpanel');if(bp)bp.style.display=on?'':'none';
  // 批量模式下「MC 升级」整行和「构建方式」单选都由清单接管, 藏起来避免两套设置打架
  const mcRow=$('optrow-mc');if(mcRow)mcRow.style.display=on?'none':'';
  document.querySelectorAll('input[name=mode]').forEach(r=>{const l=r.closest('label');if(l)l.style.display=on?'none':'';});
  if(on){   // 批量模式同时收起参数编辑器
    const ed=$('autoedit');if(ed){ed.style.display='none';ed.innerHTML='';}
    const btn=$('autoeditbtn');if(btn)btn.textContent='✎ 数据中心';
    const ob=$('optsedit');if(ob){ob.style.display='none';ob.innerHTML='';}
    const obn=$('optsbtn');if(obn)obn.textContent='⚙ 升级参数';
  }
  try{localStorage.setItem('bm_on',on?'1':'0');}catch(e){}
  if(on){
    const draft=(AUTOPREFS&&AUTOPREFS.batch_items)||[];
    BATCH=draft.map(x=>({job:x.job||'',env:x.env||'',targets:(x.targets||[]).slice(),
      apps:(x.apps||[]).slice(),dcs:null,dcErr:'',btype:x.btype||btypeVal()}));
    BM_CUR=0;
    // 回填「元数据延迟生效」草稿(上次勾选的时间)
    const bmdAt=(AUTOPREFS&&AUTOPREFS.batch_metadelay)||'';
    const bmd=$('bmmd'),bmdt=$('bmmdt');
    if(bmd&&bmdt){bmd.checked=!!bmdAt;bmdt.disabled=!bmd.checked;if(bmdAt)bmdt.value=bmdAt;}
    if(!BATCH.length&&sel&&picked.size)bmSeed();   // 没有草稿: 已勾的应用落进一行
    bmSyncPicked();
    bmRender();
    BATCH.forEach((r,i)=>{if(r.job&&r.env)bmLoadDc(i,false);});
  }else{
    bmSave();
    // 退出批量模式: 图块上残留的批量高亮必须清干净(on-else 普通模式点不掉), 并把清单里的应用转为普通勾选,
    // 否则会出现「图块一直是选中态、怎么点都取消不了」的假锁死
    if(sel){
      picked=new Set(BATCH.filter(r=>r.job===sel.job).flatMap(r=>r.apps));
      const jd=JOBS.find(j=>j.job===sel.job);
      const els=[...document.querySelectorAll('#apps .app')];
      if(jd)jd.apps.forEach((a,k)=>{
        const el=els[k];if(!el)return;
        el.classList.remove('on-else');
        el.classList.toggle('on',picked.has(a));
      });
    }
  }
  schedSyncGo();   // 同步按钮文案 + 「打包后自动升级」勾选显隐(批量模式隐藏)
}
function schHM(id){const el=$(id);return el?((el.value||'').trim()):'';}
function schClear(which){
  const el=$(which==='pkg'?$('schPkg'):$('schUp'));if(!el)return;el.value='';
  try{localStorage.removeItem(which==='pkg'?'sched_pkg':'sched_up');}catch(e){}
  schedSyncGo();
}
function schAutoOn(){return !!($('automc')&&$('automc').checked&&(AUTOPREFS.auto_mc_envs||[]).length);}
function schEnvNames(){return (AUTOPREFS.auto_mc_envs||[]).map(e=>(MCENVS.find(x=>x.key===e)||{}).name||e).join('、');}
function schTs(hm){   // 与服务端 sched_epoch 一致: 今天没过=今天, 已过=明天
  const m=/^(\d{1,2}):(\d{2})$/.exec(hm||'');if(!m)return null;
  const now=new Date(),d=new Date(now.getFullYear(),now.getMonth(),now.getDate(),+m[1],+m[2],0);
  if(d.getTime()<=now.getTime()+5000)d.setDate(d.getDate()+1);return d;
}
function schLbl(d){
  const now=new Date(),dd=Math.round((new Date(d.getFullYear(),d.getMonth(),d.getDate())-new Date(now.getFullYear(),now.getMonth(),now.getDate()))/86400000);
  const hm=String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0');
  return (dd===0?'今天 ':dd===1?'明天 ':((d.getMonth()+1)+'-'+d.getDate()+' '))+hm;
}
function schPlan(){   // 预约预览文案
  const pkg=schHM('schPkg'),up=schHM('schUp'),envNm=schEnvNames();
  const pOk=/^\d{1,2}:\d{2}$/.test(pkg),uOk=/^\d{1,2}:\d{2}$/.test(up);
  if(!pOk&&!uOk)return {warn:true,html:'⚠️ 还没填时间：至少填一个 —— 只填「预约打包时间」= 到点打包后立即执行；只填「预约'+((BM_ON)?'部署':'升级')+'时间」= 现在打包，到点再'+((BM_ON)?'部署':'升级')};
  let pd=pOk?schTs(pkg):null,ud=uOk?schTs(up):null;
  if(pd&&ud&&ud.getTime()<=pd.getTime())ud=new Date(ud.getTime()+86400000);   // 升级/部署时间不晚于打包时间 → 顺延到次日
  const pl=pd?schLbl(pd):'现在', ul=ud?schLbl(ud):'';
  if(BM_ON){
    if(pd&&ud)return {html:`将：<b>${pl}</b> 自动并行打包 → <b>${ul}</b> 只批量部署这批补丁（不重新构建）`};
    if(pd)return {html:`将：<b>${pl}</b> 到点整体开始 —— 并行打包，完成后立即逐项部署`};
    return {html:`将：<b>现在</b> 立刻并行打包 → <b>${ul}</b> 只批量部署这批补丁（不重新构建）`};
  }
  if(ud){
    if(!schAutoOn())return {warn:true,html:`⚠️ 填了「预约升级时间 ${ul}」，但还没开启「构建成功后自动升级MC」或没选目标环境：请先在上方「构建成功后自动升级MC」右侧勾选要升级的环境`};
    return {html:pd?`将：<b>${pl}</b> 自动打包 → 打包完成后于 <b>${ul}</b> 自动升级MC → ${envNm}`:`将：<b>现在</b> 立刻打包 → 打包完成后于 <b>${ul}</b> 自动升级MC → ${envNm}`};
  }
  if(schAutoOn())return {html:`将：<b>${pl}</b> 自动打包 → 打包完成后立即升级MC → ${envNm}`};
  return {html:`将：<b>${pl}</b> 只自动打包（未开启「构建成功后自动升级MC」，不自动升级）`};
}
function schedSyncGo(){   // 预约开关 => 显示「预约打包时间 / 预约升级(部署)时间」面板 + 实时预览 + 按钮文案
  const on=!!($('schedon')&&$('schedon').checked);
  const panel=$('schedPanel');if(panel)panel.style.display=on?'':'none';
  const pkg=$('schPkg'),up=$('schUp');
  if(pkg){try{if((pkg.value||'').trim())localStorage.setItem('sched_pkg',pkg.value.trim());else localStorage.removeItem('sched_pkg');}catch(e){}}
  if(up){try{if((up.value||'').trim())localStorage.setItem('sched_up',up.value.trim());else localStorage.removeItem('sched_up');}catch(e){}}
  const ul=$('schUpLbl'),upt=$('schUpTip'),pt=$('schPkgTip'),hd=$('schHdTip');
  if(ul)ul.textContent=BM_ON?'⏰ 预约部署时间':'⏰ 预约升级时间';
  if(upt)upt.textContent=BM_ON?'留空 = 打包完立即部署':'留空 = 打包完立即升级';
  if(pt)pt.textContent='留空 = 现在立刻打包';
  if(hd)hd.textContent=BM_ON?'两个时间至少填一个；留空打包=现在打包，留空部署=打包完立即部署':'两个时间至少填一个；留空打包=现在打包，留空升级=打包完立即升级';
  const plan=$('schPlan');
  if(plan&&on){const r=schPlan();plan.className='sch-plan'+(r.warn?' warn':'');plan.innerHTML=r.html;}
  bmSyncGo();
}
function bmSyncGo(){   // 一个按钮两种含义: 批量模式=开始批量一条龙, 普通模式=开始构建; 勾了预约则按填入的时间显示"预约..."
  const go=$('go');if(!go)return;
  const sched=!!($('schedon')&&$('schedon').checked);
  const pkg=sched?schHM('schPkg'):'',up=sched?schHM('schUp'):'';
  if(BM_ON){
    go.disabled=bmValid().length===0;
    go.textContent=sched?(pkg&&up?'⏰ 预约打包+部署':pkg?'⏰ 预约打包':up?'📦 打包→⏰ 部署':'⏰ 预约批量一条龙'):'🚀 开始批量一条龙';
  }else{
    go.disabled=picked.size===0;
    const autoUp=!!(up||schAutoOn());
    go.textContent=sched?(pkg&&up?'⏰ 预约打包+升级':pkg?(autoUp?'⏰ 预约打包+升级':'⏰ 预约打包'):up?'📦 打包→⏰ 升级':'⏰ 预约'):'🚀 开始构建';
  }
}
function bmKindVal(){return 'build';}   // 「用已有补丁」已下线: 批量一律重新构建
function bmValid(){   // 可执行的清单行: 有流水线、环境、打包应用
  return BATCH.filter(r=>r.job&&r.env&&r.apps.length);
}
function bmSeed(){   // 已勾选的应用 → 落进一行(一个补丁)
  if(!sel)return;
  BATCH=[{job:sel.job,env:'',targets:[],apps:[...picked],dcs:null,dcErr:'',btype:btypeVal()}];
}
function bmSyncPicked(){   // 图块高亮与清单同步: 当前行内=高亮, 其它行内=淡高亮, 清单外=灭
  if(!sel)return;
  const cur=bmCurRow();
  const jd=JOBS.find(j=>j.job===sel.job);
  const els=[...document.querySelectorAll('#apps .app')];
  if(!jd)return;
  jd.apps.forEach((a,k)=>{
    const el=els[k];if(!el)return;
    const inCur=!!(cur&&cur.job===sel.job&&cur.apps.includes(a));
    const inAny=BATCH.some(r=>r.job===sel.job&&r.apps.includes(a));
    el.classList.toggle('on',inCur);
    el.classList.toggle('on-else',!inCur&&inAny);
  });
  picked=new Set(BATCH.filter(r=>r.job===sel.job).flatMap(r=>r.apps));
}
function bmNewRow(){   // ＋ 另起一行: 新建空行并设为当前行, 之后点的应用都落到这行
  const job=(sel&&sel.job)||(BATCH[0]&&BATCH[0].job)||'';
  BATCH.push({job,env:'',targets:[],apps:[],dcs:null,dcErr:'',btype:btypeVal()});
  BM_CUR=BATCH.length-1;
  bmRender();bmSave();
  return BATCH[BM_CUR];
}
function bmSetCur(i){   // 点某行空白处/改它的设置 → 设为当前行
  if(i<0||i>=BATCH.length)return;
  if(BM_CUR===i)return;
  BM_CUR=i;
  bmSyncPicked();bmRender();
}
function bmAppClick(a){   // 批量模式点应用: 落到当前行 / 从当前行拿掉; 在其它行也允许再加进当前行(同一应用可打多个环境)
  let cur=bmCurRow();
  // 当前行是别的云的流水线 → 自动另起一行(本云应用), 避免一个补丁混两个云
  if(cur&&cur.job&&sel&&cur.job!==sel.job){BM_CUR=BATCH.length;cur=null;}
  if(!cur)cur=bmNewRow();
  if(cur.apps.includes(a)){
    cur.apps=cur.apps.filter(x=>x!==a);
    if(!cur.apps.length&&!cur.env){BATCH.splice(BM_CUR,1);bmCurFix();}
  }else{
    cur.apps.push(a);   // 其它行里也有也不动它们 —— 同一应用可同时出现在多行(各自选环境)
  }
  bmSyncPicked();bmRender();bmSave();
  bmSyncGo();
}
function bmMergeAll(){   // 全部并成一行: 所有应用打成一个补丁, 环境/数据中心沿用第一行
  if(BATCH.length<=1){BM_CUR=0;bmRender();bmSave();return;}
  const base=BATCH[0];
  BATCH.slice(1).forEach(r=>r.apps.forEach(a=>{if(!base.apps.includes(a))base.apps.push(a);}));
  BATCH=[base];BM_CUR=0;
  bmSyncPicked();bmRender();bmSave();
}
function bmSplitAll(){   // 全部拆开: 每应用一行, 各自继承所在行的环境/数据中心
  const out=[];
  BATCH.forEach(r=>{
    if(r.apps.length>1)r.apps.forEach(a=>out.push({job:r.job,env:r.env,targets:r.targets.slice(),apps:[a],dcs:r.dcs,dcErr:r.dcErr,btype:r.btype}));
    else out.push(r);
  });
  BATCH=out;BM_CUR=0;
  bmSyncPicked();bmRender();bmSave();
  BATCH.forEach((r,i)=>{if(r.env&&!r.dcs)bmLoadDc(i,false);});
}
function bmSplitApp(i,a){   // 从多应用行拆出一个应用, 插到该行后面单独一行并设为当前行(自己选环境/数据中心)
  const r=BATCH[i];if(!r)return;
  r.apps=r.apps.filter(x=>x!==a);
  BATCH.splice(i+1,0,{job:r.job,env:'',targets:[],apps:[a],dcs:null,dcErr:'',btype:r.btype});
  if(!r.apps.length)BATCH.splice(i,1);
  BM_CUR=r.apps.length?i+1:i;   // 拆出的行成为当前行(原行拆空则占其位)
  bmSyncPicked();bmRender();bmSave();
}
function bmMergeUp(i){   // 把第 i 行并入上一行: 应用合并成一个补丁, 环境/数据中心沿用上一行
  if(i<=0||!BATCH[i]||!BATCH[i-1])return;
  const up=BATCH[i-1],r=BATCH[i];
  r.apps.forEach(a=>{if(!up.apps.includes(a))up.apps.push(a);});
  BATCH.splice(i,1);
  bmCurFix();
  bmSyncPicked();bmRender();bmSave();
}
function bmDel(i){
  const r=BATCH[i];if(!r)return;
  BATCH.splice(i,1);
  bmCurFix();
  // 删行=同时取消上方该行应用的勾选(只动当前云的; 跨云应用/不在上方列表的不动)
  if(sel&&r.job===sel.job){
    const jd=JOBS.find(j=>j.job===sel.job);
    const els=[...document.querySelectorAll('#apps .app')];
    let chg=false;
    r.apps.forEach(a=>{
      if(!picked.has(a))return;
      picked.delete(a);chg=true;
      const idx=jd?jd.apps.indexOf(a):-1;
      if(idx>=0&&els[idx])els[idx].classList.remove('on','on-else');
    });
    if(chg)saveSel();
  }
  bmSyncPicked();bmRender();bmSave();
}
let BATCHSAVE=null;
function bmSave(){   // 预填草稿存服务端(防抖 1s), 下次开启批量模式直接回填
  clearTimeout(BATCHSAVE);
  BATCHSAVE=setTimeout(()=>{
    const items=BATCH.filter(r=>r.job).map(r=>({job:r.job,env:r.env,targets:r.targets.slice(),apps:r.apps.slice(),btype:r.btype||btypeVal()}));
    const bmd=$('bmmd'),bmdt=$('bmmdt');
    const bmdAt=(bmd&&bmd.checked&&bmdt&&/^([01]\d|2[0-3]):[0-5]\d$/.test(bmdt.value||''))?bmdt.value:'';
    api('/api/mc/prefs',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({batch_items:items,batch_metadelay:bmdAt})}).catch(()=>{});
  },1000);
}
function bmRender(){
  const el=$('bmrows');if(!el)return;
  bmCurFix();
  if(!BATCH.length){
    el.innerHTML='<div class="bm-empty">💡 点右侧「＋ 另起一行」建一个补丁行，再点上方应用装进这行；也可以直接点上方应用（自动建行）。一行 = 一个补丁。</div>';
    bmSyncPicked();bmSyncGo();return;
  }
  const head=`<div class="bm-tr bm-th"><span>应用</span><span>打包内容</span><span>MC 环境</span><span>数据中心</span><span></span></div>`;
  const rows=BATCH.map((r,i)=>{
    const envs=MCENVS_MAIN.map(e=>`<option value="${e.key}" ${r.env===e.key?'selected':''}>${e.name}${e.prod?'（生产）':''}</option>`).join('');
    const bts=[['code','仅代码'],['meta','仅元数据'],['all','全部']];
    const btCell=`<select onchange="bmField(${i},'btype',this.value)" title="本行补丁的打包内容：仅代码 / 仅元数据 / 全部（代码+元数据和数据库脚本）">${bts.map(b=>`<option value="${b[0]}" ${(r.btype||btypeVal())===b[0]?'selected':''}>${b[1]}</option>`).join('')}</select>`;
    // 应用列: 本云应用只显示名字; 其它云(切换云之前加的)补一个云名小标签。
    // 多应用行的徽章带 ✕: 点一下把该应用拆出去单独一行; 第 2 行起带「⇧并入上行」
    const jd=JOBS.find(j=>j.job===r.job);
    const cross=r.job&&sel&&r.job!==sel.job?`<em>${jd?jd.cnname:r.job}</em>`:'';
    const curTag=i===BM_CUR?'<i class="bm-curtag" title="当前行：现在点上方应用会落到这一行">⬅ 落到这里</i>':'';
    const appCell=r.apps.length
      ? (r.apps.map(a=>{
          const bx=r.apps.length>1?`<i class="bx" onclick="bmSplitApp(${i},'${a}')" title="把这个应用从该行拆出去单独打（拆出的行自己选环境和数据中心）">✕</i>`:'';
          return `<i class="bm-badge">${a}${bx}</i>`;
        }).join('')
        +(i>0?`<i class="bm-mup" onclick="bmMergeUp(${i})" title="把这一项并入上一行：和上一行打成同一个补丁，环境/数据中心沿用上一行">⇧并入上行</i>`:'')
        +cross)
      : '<span class="dim">点上方应用装进来</span>';
    const del=`<button class="bm-x" onclick="bmDel(${i})" title="删除这一项（同时取消上方该行应用的勾选）">✕</button>`;
    return `<div class="bm-tr${i===BM_CUR?' cur':''}" onclick="bmRowClick(event,${i})">
      <span class="bm-app">${curTag}${appCell}</span>
      <span>${btCell}</span>
      <span><select onchange="bmField(${i},'env',this.value)" title="MC 环境"><option value="">— 选择环境 —</option>${envs}</select></span>
      <div class="bm-dc" id="batchdc_${i}">${r.dcErr?`<span class="err">${r.dcErr}</span>`:r.env?(r.dcs?'':'<span class="dim">读取数据中心…</span>'):'<span class="dim">选环境后自动加载</span>'}</div>
      ${del}
    </div>`;
  }).join('');
  const foot=`<div class="bm-foot"><span class="dim" style="font-size:12px">先并行构建所有行的补丁（每行一个构建, 打包内容按行的「打包内容」）→ 再按顺序逐项升级MC →（跟随上方开关）自动重启 · 同一环境全部数据中心打完才统一重启一次；勾选下方「元数据延迟生效」则各行先只升应用仓库, 到点统一补跑元数据。想「现在先打包、晚上窗口到了再批量部署」：勾上方「⏰ 预约」，「预约打包时间」留空、「预约部署时间」填窗口时间（如 21:00）；不勾预约直接开始的话，窗口外会自动顺延到下一个允许窗口批量部署</span></div>`;
  el.innerHTML=`<div class="bm-table">${head}${rows}${foot}</div>`;
  BATCH.forEach((r,i)=>{if(r.dcs)bmPaintDc(i);});
  bmSyncPicked();
  bmSyncGo();
}
function bmRowClick(ev,i){   // 点行空白处 → 设为当前行(点徽章✕/并入/下拉/勾选框等控件时不抢)
  if(ev.target.closest('select,input,button,label,i.bx,i.bm-mup,div.bm-dc'))return;
  bmSetCur(i);
}
function bmField(i,k,v){
  if(!BATCH[i])return;
  bmSetCur(i);   // 改某行的设置 → 它成为当前行
  BATCH[i][k]=v;
  if(k==='env'){BATCH[i].dcs=null;BATCH[i].dcErr='';bmRender();if(v)bmLoadDc(i,false);}
  if(k==='btype'&&BATCH[i].dcs){bmPaintDc(i);}   // 打包内容变了: 含元数据→禁用物流/道通DC, 即时重绘
  bmSave();
}
async function bmLoadDc(i,refresh){
  const r=BATCH[i];if(!r||!r.env)return;
  const job=(JOBS.find(j=>j.job===r.job));
  const cloud=(job&&(job.cnname_raw||job.cnname))||'钢铁云';
  try{
    const d=await mcDcQuery(r.env,cloud,refresh,()=>!BM_ON);
    if(!d.ok)throw d.error||'查询失败';
    r.dcs=(d.dcs||[]).map(x=>x.name);   // 保留全量; 三应用本部过滤在 bmPaintDc 显示时做(应用变更可即时生效)
    r.targets=r.targets.filter(n=>r.dcs.includes(n));   // 环境换了: 清掉不存在的勾选
    if(!r.targets.length)r.targets=(d.selected&&d.selected.length?d.selected.slice():r.dcs.slice());
    if(BATCH[i]===r)bmPaintDc(i);
  }catch(e){r.dcErr='数据中心读取失败: '+e+'（可先开始部署, 将用 MC 默认全部）';if(BATCH[i]===r)bmPaintDc(i);}
}
function bmPaintDc(i){
  const r=BATCH[i],el=$('batchdc_'+i);if(!el)return;
  if(r.dcErr){el.innerHTML=`<span class="err">${r.dcErr}</span>`;return;}
  if(!r.dcs||!r.dcs.length){el.innerHTML='<span class="dim">该环境仅 1 个数据中心，将升级全部</span>';return;}
  const _btype=r.btype||btypeVal();
  const lim=dcLimit(r.apps,r.cloud,r.job,r.dcs,_btype!=='code');
  const shown=lim.allowed;
  if(lim.on){
    // 清掉 targets 里非本部/非抚顺/非专属DC的残留(例如先选了普通应用勾了物流, 再加入受限应用/云)
    const kept=r.targets.filter(n=>shown.includes(n));
    r.targets=kept.length?kept:(shown.slice());
    if(!shown.length){el.innerHTML=`<span class="err">⚠ ${lim.tip}。</span>`;return;}
  }
  // 含元数据时: 其它应用不能勾物流/道通DC, 清掉残留
  if(lim.disabled&&lim.disabled.length)r.targets=r.targets.filter(n=>!dcCbDisabled(lim,n));
  el.innerHTML=(lim.mixBlock?`<span class="err" style="display:block">⛔ ${lim.tip}</span>`:
    (lim.on?`<span class="err" style="display:block">⚠ ${lim.names||'该应用'}, ${lim.tip}「${shown.join('、')}」</span>`:'')+
    (lim.disabled&&lim.disabled.length?`<span class="err" style="display:block">⚠ ${lim.tip}</span>`:''))+
    shown.map(n=>{const dis=dcCbDisabled(lim,n);return `<label title="${dis?lim.tip:''}"><input type="checkbox" ${r.targets.includes(n)&&!dis?'checked':''} ${dis?'disabled':''} onchange="bmDc(${i},'${n}',this.checked)">${n}${dis?' <span style="color:var(--warn)">(含元数据禁)</span>':''}</label>`;}).join('')+
    '<span class="dim">（不勾=全部）</span>';
}
function bmDc(i,n,on){
  const r=BATCH[i];if(!r)return;
  bmSetCur(i);
  if(on){
    const _btype=r.btype||btypeVal();
    const lim=dcLimit(r.apps,r.cloud,r.job,r.dcs,_btype!=='code');
    if(lim.on&&!lim.allowed.includes(String(n)))return;   // 受限场景: 拒绝非本部/非抚顺/非专属DC勾选
    if(dcCbDisabled(lim,n))return;   // 含元数据: 拒绝物流/道通DC勾选
    if(!r.targets.includes(n))r.targets.push(n);
  }
  else r.targets=r.targets.filter(x=>x!==n);
  bmSave();
}
async function bmGo(){
  const items=[];
  for(const r of BATCH){
    if(!r.job&&!r.env&&!r.apps.length)continue;   // 空行跳过
    if(!r.job||!r.env){log('<span class="err">❌ 清单里有行没选 MC 环境</span>');return;}
    if(!r.apps.length){log('<span class="err">❌ 清单里有行没勾应用：点上方应用装进该行</span>');return;}
    const bt=r.btype||btypeVal();
    // 本部/抚顺/专属应用限制兜底: 前端提交时再过滤一次 targets(后端 dc_targets_check 也会拦)
    const lim=dcLimit(r.apps,r.cloud,r.job,r.dcs,bt!=='code');
    if(lim.mixBlock){log('<span class="err">❌ 第 '+(BATCH.indexOf(r)+1)+' 行不能发布: '+lim.tip+'</span>');return;}
    let tgts=lim.on?r.targets.filter(n=>lim.allowed.includes(n)):r.targets.slice();
    if(lim.disabled&&lim.disabled.length)tgts=tgts.filter(n=>!dcCbDisabled(lim,n));
    items.push({job:r.job,env:r.env,targets:tgts,btype:bt,
      meta:bt!=='code',java:bt!=='meta',build_first:true,apps:r.apps.slice()});
  }
  if(!items.length){log('<span class="err">❌ 清单为空：先在上方勾选应用</span>');return;}
  const bmd=$('bmmd'),bmdt=$('bmmdt');
  let metadelay='';
  if(bmd&&bmd.checked){
    if(bmdt&&/^([01]\d|2[0-3]):[0-5]\d$/.test(bmdt.value||''))metadelay=bmdt.value;
    else{log('<span class="err">❌ 元数据延迟生效已勾选, 但时间没填或格式不对（应为 时:分）</span>');return;}
  }
  const delayTxt=metadelay?`\n元数据生效：延迟到 ${metadelay} 统一补跑(各行先只升应用仓库, 代码白天先上不生效)`:'\n元数据生效：随每项升级立即生效';
  // 升级选项不再随批量下发: 后端每行按自己打包内容档位取「⚙ 升级参数」模板执行
  const optTxt='按默认模板(每行跟随自己的打包内容档位)';
  const sched=!!($('schedon')&&$('schedon').checked);
  const pkg=sched?schHM('schPkg'):'', up=sched?schHM('schUp'):'';
  if(sched){
    if(!pkg&&!up){alert('已勾「⏰ 预约」，但「预约打包时间」和「预约部署时间」都是空的。\n\n请至少填一个：\n· 只填「预约打包时间」= 到点才自动并行打包，打完立即逐项部署\n· 只填「预约部署时间」= 现在立刻并行打包，到点只部署这批补丁\n· 两个都填 = 到点才打包，到点才部署');return;}
    if(pkg&&!/^\d{1,2}:\d{2}$/.test(pkg)){alert('预约打包时间格式应为 HH:MM');return;}
    if(up&&!/^\d{1,2}:\d{2}$/.test(up)){alert('预约部署时间格式应为 HH:MM');return;}
    if(pkg&&pkg===up){alert('「预约打包时间」和「预约部署时间」不能相同：\n· 想打包完立即部署 → 部署时间留空\n· 想两个都定在某个点 → 部署时间必须晚于打包时间（比如打包 19:00、部署 21:00）');return;}
  }
  const hasProd=items.some(x=>x.env==='prod');
  const depHM=up||pkg;
  if(sched&&hasProd&&!inProdWin(depHM)){
    alert(`⏰ 部署时刻 ${depHM} 不能部署生产。\n\n生产只允许在 11:45-13:00、21:00-22:00 两个时段部署。\n`
      +(up?'请重选「预约部署时间」（选窗口内的时间）。'
          :'「预约部署时间」留空 = 打包完成立即部署，所以含生产时「预约打包时间」也要选窗口内的时间，或单独填一个窗口内的「预约部署时间」。')
      +'\n（打包/构建随时可以，不受时段限制）');
    return;
  }
  if(hasProd&&!confirm('⚠️ 本次批量部署包含【生产环境】！\n\n升级选项：'+optTxt
    +'\n\n· 立即发起：构建(跑制品)随时会先跑；若当前不在允许窗口，生产项会自动顺延到下一个允许窗口（11:45 / 21:00）批量部署，可在「⏰ 预约任务」改期/取消'
    +(sched?('\n· 已设预约：'+(pkg?`打包 ${pkg} `:'现在立刻打包 ')+(up?`→ 部署 ${up}`:'→ 打包完立即部署')):'')
    +'\n\n是否确认发布到生产？'+delayTxt))return;
  try{
    if(sched&&pkg){
      const d=await api('/api/sched',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({kind:'batch',at:pkg,deploy_at:up||undefined,items,metadelay,confirmed:hasProd})});
      if(!d.ok)throw d.error;
      if(up){
        log(`<span class="ok">⏰ 已预约「打包 → 部署」：${d.at_label} 自动并行打包（${items.length} 项）→ 打包完成后于 ${d.deploy_at_label||up} 自动批量部署（用这批补丁逐项部署，不再重新构建${metadelay?'，元数据 '+metadelay+' 统一补跑':''}）</span>`);
        log('<span class="dim">打包时间/部署时间都保存在服务端，关掉浏览器也会执行；到点前可在任务列表上方「预约任务」里改成立即开始、重新预约或取消</span>');
      }else{
        log(`<span class="ok">⏰ 已预约批量一条龙：${d.at_label} 自动开始（${items.length} 项，到点才并行构建，打完立即逐项部署${metadelay?'，元数据 '+metadelay+' 统一补跑':''}）</span>`);
        log('<span class="dim">预约保存在服务端，关掉浏览器也会执行；到点前可在任务列表上方「预约任务」里改成立即开始或取消</span>');
      }
      loadSched();
      jumpToPanel('tasks','ftasks');
      return;
    }
    if(sched&&up){
      // 现在打包，打包完成后于 up 只批量部署这批补丁
      const d=await api('/api/mc/batchrun',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({items,metadelay,confirmed:hasProd,deploy_at:up})});
      if(!d.ok)throw d.error;
      log(`<span class="ok">📦 批量打包已开始（${items.length} 项，打包随时可跑）；打包完成后将于 ${d.deploy_at_label||up} 自动批量部署（用这批已打好的补丁逐项部署，不再重新构建${metadelay?'，元数据 '+metadelay+' 统一补跑':''}）</span>`);
      log('<span class="dim">打包全部完成后会自动在「⏰ 预约任务」里生成一条「批量部署」预约，可改期/取消/立即开始</span>');
      MCPage=1;const tb=$('mctasks');if(tb.style.display==='none')togglePanel('mctasks','fmctasks');
      loadMc();jumpToPanel('mctasks','fmctasks');
      return;
    }
    const d=await api('/api/mc/batchrun',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({items,metadelay,confirmed:hasProd})});
    if(!d.ok)throw d.error;
    log(`<span class="ok">🚀 批量一条龙已发起（${items.length} 项，并行构建后逐项升级${metadelay?'，元数据 '+metadelay+' 统一补跑':''}，选项 ${optTxt}）, 进度见 MC 升级记录, 各构建进度见构建任务列表</span>`);
    MCPage=1;const tb=$('mctasks');if(tb.style.display==='none')togglePanel('mctasks','fmctasks');
    loadMc();jumpToPanel('mctasks','fmctasks');
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
}
async function mcRerun(id){
  // 原记录的目标环境包含生产 -> 重跑前二次确认
  const t=(MCT||[]).find(x=>x.id===id);
  const isProd=t&&((t.envs||[]).includes('prod')||t.env==='prod');
  if(isProd&&!confirm('⚠️ 该任务的目标环境包含【生产环境】！\n\n重跑会重新构建一个新补丁（不复用旧包），再按原环境/数据中心/选项发布到生产。\n构建(跑制品)随时可以；窗口内构建完成会自动升级，窗口外会停为「待预约升级」，到构建任务行点「🚀 升级MC → ⏰ 预约升级」选窗口内时间即可。'+PROD_WINDOW_TIP+'\n\n是否确认？'))return;
  try{
    const d=await api('/api/mc/rerun',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});
    if(!d.ok)throw d.error;
    log('<span class="ok">🔁 已重新发起构建（'+(d.apps||[]).join(',')+'），不复用旧包；构建完成后窗口内按原环境/数据中心/选项自动升级MC（窗口外会提示预约升级），见任务列表</span>');
    TPage=1;
    loadTasks();
    jumpToPanel('tasks','ftasks');
  }catch(e){log(`<span class="err">❌ ${e}</span>`);}
}
$('go').onclick=()=>{ if(BM_ON)bmGo(); else run(); };
document.querySelectorAll('input[name=btype]').forEach(r=>r.onchange=async()=>{
  saveSel();
  // 打包内容变化: 升级选项模板不动(在「⚙ 升级参数」里按三档维护, 批量/弹窗都跟随, 无需重置)
  // 自动重启服务也跟随打包内容: 仅元数据默认不勾, 仅代码/全部默认勾(手动改过的一次性选择作废)
  AR_MANUAL=null;
  const ar=$('autorestart');
  if(ar){
    const want=autoRestartWant();
    if(ar.checked!==want){ar.checked=want;
      api('/api/mc/prefs',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({auto_restart:want})}).catch(()=>{});}
  }
  renderAutoInfo();
});$('auto').onchange=saveSel;$('automc').onchange=saveAutoMc;
if($('autorestart'))$('autorestart').onchange=saveAutoRestart;
if($('ars'))$('ars').onchange=async e=>{
  const v=parseInt(e.target.value,10)===2?2:1;
  try{
    await api('/api/mc/prefs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({auto_restart_strategy:v})});
    log(`<span class="ok">🔁 MC升级完自动重启方式已设为「${v===2?'快速重启':'滚动重启'}」</span>`);
  }catch(err){log('<span class="err">❌ 重启方式保存失败</span>');}
};
if($('aron'))$('aron').onchange=async e=>{
  const on=e.target.checked;
  const dt=$('arst'); if(dt)dt.disabled=!on||!($('autorestart')&&$('autorestart').checked);
  AUTOPREFS.auto_restart_on=on;   // 乐观更新: 20s 轮询在保存完成前不会把开关拉回旧值
  AR_PENDING.auto_restart_on=on;
  try{
    await api('/api/mc/prefs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({auto_restart_on:on})});
    delete AR_PENDING.auto_restart_on;
    log(on?'<span class="ok">⏰ 已开启预约重启：MC升级完成后等到预约时间才自动重启（到点前可在 MC 升级记录里「取消预约」改为立即重启）</span>'
        :'<span class="ok">⏰ 已关闭预约重启：MC升级完成后立即自动重启</span>');
    renderAutoInfo();
  }catch(err){delete AR_PENDING.auto_restart_on;log('<span class="err">❌ 预约重启开关保存失败</span>');}
};
if($('arst'))$('arst').onchange=async e=>{
  const v=(e.target.value||'').trim();
  AUTOPREFS.auto_restart_at=v;    // 乐观更新
  AR_PENDING.auto_restart_at=v;
  try{
    await api('/api/mc/prefs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({auto_restart_at:v})});
    delete AR_PENDING.auto_restart_at;
    log(v?`<span class="ok">⏰ MC升级完自动重启已预约到每天 ${v}（升级完成后等到该时刻才重启；到点前可在 MC 升级记录里取消预约改为立即重启）</span>`
        :'<span class="ok">⏰ 预约时间已清空：升级完成后立即自动重启</span>');
  }catch(err){delete AR_PENDING.auto_restart_at;log('<span class="err">❌ 预约时间保存失败</span>');}
};
if($('mmdauto'))$('mmdauto').onchange=async e=>{
  const on=e.target.checked;
  const dt=$('mmdautot'); if(dt)dt.disabled=!on;
  AUTOPREFS.meta_delay_on=on;     // 乐观更新: 轮询不拉回旧值
  if(dt)AUTOPREFS.meta_delay_at=dt.value||'';
  AR_PENDING.meta_delay_on=on;
  if(dt)AR_PENDING.meta_delay_at=dt.value||'';
  try{
    // 开关连同当前显示的补跑时间一起存, 避免"界面显示 20:55 但服务端时间为空"的不一致
    await api('/api/mc/prefs',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({meta_delay_on:on, meta_delay_at:dt?(dt.value||''):''})});
    delete AR_PENDING.meta_delay_on;delete AR_PENDING.meta_delay_at;
    log(on?`<span class="ok">⏰ 元数据延迟生效已开启：自动升级先只升应用仓库(代码不重启不生效)，到 ${dt&&dt.value||'预约时间'} 自动补跑元数据</span>`
        :'<span class="ok">⏰ 元数据延迟生效已关闭：元数据随升级立即生效(现状)</span>');
  }catch(err){delete AR_PENDING.meta_delay_on;delete AR_PENDING.meta_delay_at;log('<span class="err">❌ 元数据延迟开关保存失败</span>');}
};
if($('mmdautot'))$('mmdautot').onchange=async e=>{
  const v=(e.target.value||'').trim();
  AUTOPREFS.meta_delay_at=v;      // 乐观更新
  AR_PENDING.meta_delay_at=v;
  try{
    await api('/api/mc/prefs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({meta_delay_at:v})});
    delete AR_PENDING.meta_delay_at;
    log(v?`<span class="ok">⏰ 元数据自动补跑时间设为每天 ${v}（先只升应用仓库，到点补跑数据中心升级+元数据重建；仅「全部」补丁生效）</span>`
        :'<span class="err">⚠ 补跑时间为空：元数据延迟等于关闭, 元数据将随升级立即生效</span>');
  }catch(err){delete AR_PENDING.meta_delay_at;log('<span class="err">❌ 元数据补跑时间保存失败</span>');}
};
document.querySelectorAll('input[name=mode]').forEach(r=>r.onchange=()=>{saveSel();bmSyncGo();});
// ===== 容器平台服务(金蝶云原生平台) 手动重启 =====
let KCSZONES=[], KCSZID=null, KCSTIMER=null, KCSPEND=null;
let KCSPLATS=[], KCS_PID=null;   // 多平台: 测试/生产, 每个平台独立登录会话
let KCSSVCS=[], KCSSEL=new Set();   // 当前环境服务列表 + 勾选的服务 id(切平台/环境即清空, 防跨环境误重启)
// MC 环境 -> 容器平台区域: 升级完成后自动切到对应环境的服务选项卡
const KCS_ENV2ZONE={'151':['test','shagang-uat-80'],'141':['test','shagang-sit-80'],'184':['test','sg-sit'],'59':['test','sg-uat-two'],'prod':['prod','sg-prod']};
function kcsFocusZone(pid,name){
  // 切到指定平台+区域并展开面板、滚动过去(MC升级完成后手动重启方便)
  if(!name)return;
  if(pid&&KCS_PID!==pid){KCSPEND=[pid,name];kcsPickPlat(pid);return;}   // 先切平台, kcsInit 加载完会接续聚焦
  if(!KCSZONES.length){
    // 2026-12-28: 面板区域列表还没加载成功(如 KCS 刚才网络抖动/初始化失败)时, 以前只挂起 KCSPEND
    // 不主动重试 → 面板一直停在旧状态, 要手动切; 现在挂起后立刻触发一次 kcsInit, 加载完自动聚焦
    KCSPEND=[pid||KCS_PID,name];
    if(!KCSINITBUSY)kcsInit();
    return;
  }
  const z=KCSZONES.find(x=>x.name===name);
  if(!z){KCSPEND=null;return;}
  KCSPEND=null;
  if(KCSZID!==z.zid){KCSSEL.clear();KCSSVCS=[];}
  KCSZID=z.zid;
  localStorage.setItem('kcs_zid_'+KCS_PID,String(z.zid));   // 与 kcsPick/kcsInit 用同一个键, 刷新后也保持该区域
  const sel=$('kcszonesel');
  if(sel)sel.value=String(z.zid);
  kcsLoadSvc();
  // 即使本来就是该环境也要展开+滚动 —— 聚焦才是目的
  // 服务面板在页面最底部, scrollIntoView 到不了"面板顶在视口顶"的位置(下面没内容了),
  // 所以直接滚到页面最底, 整个服务列表正好落在操作视野里
  const body=$('kcs');
  if(body&&body.style.display==='none')togglePanel('kcs','fkcs');
  KCSAUTOSCROLL=true;   // 服务列表是异步渲染的, 渲染完还要再滚一次(页面那时才到最终高度)
  window.scrollTo({top:document.documentElement.scrollHeight,behavior:'smooth'});
}
let KCSAUTOSCROLL=false;
function kcsAutoScrollDone(){
  if(!KCSAUTOSCROLL)return;
  KCSAUTOSCROLL=false;
  window.scrollTo({top:document.documentElement.scrollHeight,behavior:'smooth'});
  setTimeout(()=>window.scrollTo({top:document.documentElement.scrollHeight,behavior:'smooth'}),600);   // 布局稳定后再补一次
}
function kcsTs(ts){ if(!ts)return '-'; const d=new Date(ts*1000);
  return d.getMonth()+1+'-'+String(d.getDate()).padStart(2,'0')+' '+String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0'); }
async function kcsInit(){
  clearTimeout(KCSINITTIMER);
  if(KCSINITBUSY)return;
  KCSINITBUSY=true;
  const bar=$('kcsbar');
  try{
    KCS_PID=localStorage.getItem('kcs_pid')||null;
    const d=await api('/api/kcs/zones'+(KCS_PID?('?pid='+encodeURIComponent(KCS_PID)):''));
    if(!d.ok||!d.zones.length){
      bar.innerHTML=`<span class="dim">容器平台不可用: ${esc(d.error||'没有可用环境')}</span>`+
        `<button class="mini-btn" onclick="kcsInit()">↻ 重试</button>`;
      KCSINITTIMER=setTimeout(kcsInit,20000);   // 失败也要继续重试, 不能停在不可用状态
      return;
    }
    KCSPLATS=d.plats||[];
    KCS_PID=(KCSPLATS.find(p=>p.id===d.pid)||KCSPLATS[0]||{}).id||null;
    if(KCS_PID)localStorage.setItem('kcs_pid',KCS_PID);
    KCSZONES=d.zones;
    // 有待自动聚焦的区域(MC升级/重启完成)时优先用它, 不被本地记住的旧区域(如 uat80)覆盖
    const pend=(KCSPEND&&KCSPEND[1])?KCSPEND:null;
    const saved=localStorage.getItem('kcs_zid_'+KCS_PID);
    const pendZ=pend?KCSZONES.find(z=>z.name===pend[1]):null;
    const cur=pendZ||KCSZONES.find(z=>String(z.zid)===saved)||KCSZONES[0];
    KCSZID=cur.zid;
    const isprod=KCS_PID&&/生产/.test((KCSPLATS.find(p=>p.id===KCS_PID)||{}).name||'');
    bar.innerHTML=`平台：<select onchange="kcsPickPlat(this.value)">${KCSPLATS.map(p=>
      `<option value="${p.id}" ${p.id===KCS_PID?'selected':''}>${p.name}</option>`).join('')}</select>`+
      (isprod?'<span class="badge b-err">生产⚠</span>':'')+
      ` 环境：<select id="kcszonesel" onchange="kcsPick(this.value)">${KCSZONES.map(z=>
      `<option value="${z.zid}" ${z.zid===KCSZID?'selected':''}>${z.name}</option>`).join('')}</select>`+
      `<span class="kcs-clu" id="kcsclu"></span><span class="kcs-upd" id="kcstup"></span>`;
    if($('kcstup'))$('kcstup').textContent='· 更新于 '+new Date().toLocaleTimeString();
    kcsLoadSvc();
    if(KCSPEND){const n=KCSPEND;KCSPEND=null;kcsFocusZone(n[0],n[1]);}   // 面板加载前就有待切换的环境
  }catch(e){
    bar.innerHTML=`平台：<span class="kcs-clu">容器平台暂时不可用: ${esc(String(e))}</span>`+
      `<button class="mini-btn" onclick="kcsInit()">↻ 重试</button>`;
    $('kcs').innerHTML='<div class="empty">等待容器平台恢复…</div>';
    clearTimeout(KCSINITTIMER);
    KCSINITTIMER=setTimeout(kcsInit,20000);   // 20 秒后自动重试(平台瞬时抖动很常见)
  }finally{
    KCSINITBUSY=false;
  }
}
function kcsPickPlat(v){KCS_PID=v;localStorage.setItem('kcs_pid',v);KCSZONES=[];KCSSVCS=[];KCSSEL.clear();kcsInit();}
let KCSINITTIMER=null, KCSINITBUSY=false;
function kcsRefresh(){ KCSZONES.length?kcsLoadSvc():kcsInit(); }   // 刷新: 已加载就刷新列表, 否则整个重来
// ===== 容器平台登录信息维护 =====
async function kcsPwdOpen(pid){
  $('kcsmodal').style.display='flex';
  $('kcspwdbody').innerHTML='<div class="mc-loading">加载中…</div>';
  try{
    const d=await api('/api/kcs/config');
    if(!d.ok)throw d.error||'加载失败';
    const plats=d.platforms||[];
    const p=plats.find(x=>x.id===(pid||KCS_PID))||plats[0]||{};
    $('kcspwdbody').innerHTML=
      `<div class="kcs-f"><label>平台</label><select id="kcspwdpid" onchange="kcsPwdOpen(this.value)">${plats.map(x=>
        `<option value="${x.id}" ${x.id===p.id?'selected':''}>${x.name}</option>`).join('')}</select></div>`+
      `<div class="kcs-f"><label>平台地址</label><input id="kcspwdbase" type="text" value="${p.base||''}" placeholder="http://10.99.1.187"></div>`+
      `<div class="kcs-f"><label>账号</label><input id="kcspwduser" type="text" value="${p.user||''}" placeholder="登录手机号/账号"></div>`+
      `<div class="kcs-f"><label>密码</label><input id="kcspwdpwd" type="text" value="${p.password||''}" placeholder="登录密码"></div>`+
      `<div class="mc-loading">保存位置：jenkins-tool/${d.file}（明文保存，与 MC 密码一致的做法）</div>`;
  }catch(e){$('kcspwdbody').innerHTML='<div class="mc-err">'+e+'</div>';}
}
function kcsPwdClose(){$('kcsmodal').style.display='none';}
async function kcsPwdSave(){
  if(!$('kcspwdbase')){log('<span class="err">❌ 弹窗还没加载好，稍后再试</span>');return;}
  const pid=$('kcspwdpid')?$('kcspwdpid').value:null;
  const base=$('kcspwdbase').value.trim(), user=$('kcspwduser').value.trim(), pwd=$('kcspwdpwd').value;
  if(!user||!pwd){log('<span class="err">❌ 账号和密码不能为空</span>');return;}
  const btn=$('kcspwdsave');btn.disabled=true;btn.textContent='验证中…';
  try{
    const d=await api('/api/kcs/config',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({pid,base,user,password:pwd})});
    if(d.ok){
      log('<span class="ok">🔑 容器平台登录信息已保存：'+user+'</span>');
      kcsPwdClose();KCSZONES=[];kcsInit();
    }else{
      log('<span class="err">❌ '+(d.error||'保存失败')+'</span>');
      if($('kcspwdbody').querySelector('.mc-err'))$('kcspwdbody').querySelector('.mc-err').remove();
      $('kcspwdbody').insertAdjacentHTML('beforeend','<div class="mc-err">'+(d.error||'')+'</div>');
    }
  }catch(e){log('<span class="err">❌ '+e+'</span>');}
  finally{btn.disabled=false;btn.textContent='保存并验证';}
}
function kcsPick(v){KCSZID=parseInt(v,10);localStorage.setItem('kcs_zid_'+KCS_PID,v);KCSSEL.clear();kcsLoadSvc();}
async function kcsLoadSvc(){
  if(!KCSZID||!KCS_PID)return;
  const rpid=KCS_PID, rzid=KCSZID;   // 记录本次请求的区域: 返回时若用户/自动聚焦已切到别的区域, 丢弃过期结果
  const box=$('kcs');
  box.innerHTML='<div class="empty">查询服务列表中…</div>';
  try{
    const d=await api('/api/kcs/services?pid='+encodeURIComponent(rpid)+'&zid='+rzid);
    if(KCS_PID!==rpid||KCSZID!==rzid)return;   // 过期响应(如刚自动切到 sg-uat-two, 旧的 uat80 请求后到)直接忽略
    if(!d.ok){box.innerHTML='<div class="empty">查询失败: '+esc(d.error||'')+'</div>';return;}
    if($('kcstup'))$('kcstup').textContent='· 更新于 '+new Date().toLocaleTimeString();
    kcsRender(d.services);
    kcsAutoPoll(d.services);
    kcsAutoScrollDone();
  }catch(e){if(KCS_PID!==rpid||KCSZID!==rzid)return;box.innerHTML='<div class="empty">查询失败: '+esc(String(e))+'</div>';}
}
function kcsSt(s){
  const m={2:['b-ok','运行中'],3:['b-run','重启中'],1:['b-wait','启动中'],5:['b-wait','已暂停'],
           0:['b-err','未运行'],4:['b-err','异常'],6:['b-err','已停止']};
  return m[s]||['b-wait','状态'+s];
}
function kcsRender(svcs){
  KCSSVCS=svcs||[];
  // 只保留当前环境仍存在的服务勾选, 防止切环境/刷新后残留
  const ids=new Set(KCSSVCS.map(s=>s.id));
  for(const id of Array.from(KCSSEL))if(!ids.has(id))KCSSEL.delete(id);
  const box=$('kcs');
  const zone=KCSZONES.find(z=>z.zid===KCSZID);
  if($('kcsclu'))$('kcsclu').textContent=(zone&&zone.clusters.map(c=>c.name).join('、')||'')+' · 共 '+KCSSVCS.length+' 个服务';
  if(!KCSSVCS.length){box.innerHTML='<div class="empty">该环境没有服务。</div>';kcsSelSync();return;}
  box.innerHTML=KCSSVCS.map(s=>{
    const st=kcsSt(s.status);
    const run=(s.run!=null&&s.desired!=null)?`<span style="font-size:12px;color:var(--sub)">${s.run}/${s.desired} 实例</span>`:'';
    const rsn=s.reason?`<span class="rsn" title="${s.reason.replace(/"/g,'&quot;')}">⚠ ${s.reason}</span>`:'';
    const ck=s.status===3?'':`<input type="checkbox" class="kcsck" value="${s.id}" ${KCSSEL.has(s.id)?'checked':''} onchange="kcsSelToggle(${s.id},this.checked)" title="勾选后可一键批量重启">`;
    const op=s.status===3?`<button disabled>重启中…</button>`
      :`<button class="danger" onclick="kcsRestart(${s.id},'${(s.dname||s.name).replace(/'/g,"\\'")}')">🔄 重启</button>`;
    return `<div class="kcs-srv">${ck}<span class="nm">${s.dname||s.name}</span><span class="badge ${st[0]}">${st[1]}</span>${run}${rsn}
      <span class="img">${s.image||''}</span><span class="tm">启动于 ${kcsTs(s.lstime)}</span>${op}</div>`;
  }).join('');
  kcsSelSync();
}
function kcsIsMs(s){return String(s&&(s.name||s.dname)||'').startsWith('mservice');}
function kcsSelSync(){
  const usable=KCSSVCS.filter(s=>s.status!==3);
  const sel=usable.filter(s=>KCSSEL.has(s.id));
  const all=$('kcsall'),msall=$('kcsmsall'),cnt=$('kcscnt'),btn=$('kcsbatchbtn');
  if(all){all.disabled=!usable.length;all.checked=usable.length>0&&sel.length===usable.length;all.indeterminate=sel.length>0&&sel.length<usable.length;}
  const ms=usable.filter(kcsIsMs),mssel=ms.filter(s=>KCSSEL.has(s.id));
  if(msall){msall.disabled=!ms.length;msall.checked=ms.length>0&&mssel.length===ms.length;msall.indeterminate=mssel.length>0&&mssel.length<ms.length;
    msall.parentElement.title='只勾选当前环境所有 mservice 开头的服务（当前 '+ms.length+' 个可重启，不含重启中）';}
  if(cnt)cnt.textContent='已选 '+sel.length+' 个'+(sel.length?'（'+sel.map(s=>s.dname||s.name).slice(0,2).join('、')+(sel.length>2?' 等':'')+'）':'');
  if(btn)btn.disabled=!sel.length;
}
function kcsSelToggle(id,on){const n=Number(id);if(on)KCSSEL.add(n);else KCSSEL.delete(n);kcsSelSync();}
function kcsSelectAll(on){KCSSEL.clear();if(on)KCSSVCS.forEach(s=>{if(s.status!==3)KCSSEL.add(s.id);});kcsRender(KCSSVCS);}
function kcsSelectMservice(on){
  if(on){KCSSEL.clear();KCSSVCS.forEach(s=>{if(kcsIsMs(s)&&s.status!==3)KCSSEL.add(s.id);});}
  else{KCSSVCS.forEach(s=>{if(kcsIsMs(s))KCSSEL.delete(s.id);});}
  kcsRender(KCSSVCS);
}
function kcsClearSel(){KCSSEL.clear();kcsRender(KCSSVCS);}
function kcsAutoPoll(svcs){
  // 有服务不在"运行中" => 8 秒后自动刷新一次(重启后跟踪状态), 全部恢复即停
  if(KCSTIMER){clearTimeout(KCSTIMER);KCSTIMER=null;}
  if(svcs.some(s=>s.status===3))KCSTIMER=setTimeout(kcsLoadSvc,8000);
}
let KCSR=null;   // 待重启服务: {batch:false,id,name} 或 {batch:true,items:[{id,name}]}
function kcsRestartDlg(title,nameHtml,btnText){
  $('kcsrh3').textContent=title;
  $('kcsrname').innerHTML=nameHtml;
  $('kcsrgo').textContent=btnText;
  const r=document.querySelector('input[name=kcsrstrategy][value="1"]');
  if(r)r.checked=true;   // 每次打开默认滚动重启
  const rr=document.querySelector('input[name=kcsrrun][value="now"]');
  if(rr)rr.checked=true;   // 默认立即执行
  const at=$('kcsrat');
  if(at){at.disabled=true;at.value=kcsLocalDT(Date.now()+30*60000);}   // 预约默认值: 半小时后
  const pname=(KCSPLATS.find(p=>p.id===KCS_PID)||{}).name||KCS_PID||'';
  const zname=(KCSZONES.find(z=>z.zid===KCSZID)||{}).name||'';
  const pdiv=$('kcsrprod');
  if(pdiv){
    if(/生产/.test(pname)||/生产|prod/i.test(zname)){
      pdiv.style.display='block';
      pdiv.textContent='⚠ 生产环境：立即重启仅允许在 11:45-13:00、21:00-22:00 窗口内；预约时刻也须落在窗口内，否则会被拒绝。';
    }else{pdiv.style.display='none';pdiv.textContent='';}
  }
  $('kcsrmodal').style.display='flex';
}
function kcsRestart(id,name){
  KCSR={batch:false,id,name};
  const pname=(KCSPLATS.find(p=>p.id===KCS_PID)||{}).name||KCS_PID||'';
  kcsRestartDlg('🔄 重启服务','服务：<b>'+name+'</b> · '+pname+' · 区域：'+((KCSZONES.find(z=>z.zid===KCSZID)||{}).name||KCSZID),'确定重启');
}
function kcsBatchRestart(){
  const list=KCSSVCS.filter(s=>s.status!==3&&KCSSEL.has(s.id));
  if(!list.length){log('<span class="err">❌ 请先勾选要重启的服务</span>');return;}
  const items=list.map(s=>({id:s.id,name:s.dname||s.name}));
  KCSR={batch:true,items};
  const pname=(KCSPLATS.find(p=>p.id===KCS_PID)||{}).name||KCS_PID||'';
  const zname=(KCSZONES.find(z=>z.zid===KCSZID)||{}).name||KCSZID;
  kcsRestartDlg('🔄 批量重启服务',
    '已选 <b>'+items.length+'</b> 个服务 · '+pname+' · 区域：'+zname+
    '<div style="margin-top:5px;font-size:12px;word-break:break-all">'+items.map(x=>x.name).join('、')+'</div>',
    '确定重启 '+items.length+' 个服务');
}
function kcsLocalDT(ts){
  const d=new Date(ts),p=n=>String(n).padStart(2,'0');
  return d.getFullYear()+'-'+p(d.getMonth()+1)+'-'+p(d.getDate())+'T'+p(d.getHours())+':'+p(d.getMinutes());
}
function kcsRestartClose(){$('kcsrmodal').style.display='none';KCSR=null;}
async function kcsRestartGo(){
  if(!KCSR)return;
  const el=document.querySelector('input[name=kcsrstrategy]:checked');
  const strategy=el?parseInt(el.value,10):1;
  const zoneName=((KCSZONES.find(z=>z.zid===KCSZID)||{}).name||KCSZID);
  const runEl=document.querySelector('input[name=kcsrrun]:checked');
  const atMode=runEl&&runEl.value==='at';
  const v=atMode?$('kcsrat').value:'';
  const ts=atMode&&v?new Date(v).getTime():0;
  const items=KCSR.batch?KCSR.items.slice():[{id:KCSR.id,name:KCSR.name}];
  const batch=!!KCSR.batch;
  const sname=strategy===2?'快速重启':'滚动重启';
  kcsRestartClose();
  if(atMode){
    // 预约模式: 先落预约单, 到点由后台线程自动下发
    if(!ts||ts<=Date.now()+60000){log('<span class="err">❌ 预约时间至少要晚于现在 1 分钟</span>');return;}
    const hm=new Date(ts).toTimeString().slice(0,5);
    if((KCS_PID==='prod'||/生产|prod/i.test(zoneName))&&!inProdWin(hm)){
      log('<span class="err">❌ 预约时刻 '+hm+' 不能重启生产：只允许在 11:45-13:00、21:00-22:00 两个时段，请重选</span>');
      return;
    }
  }
  let okN=0;const fails=[];
  for(const it of items){
    try{
      const d=atMode
        ? await api('/api/kcs/schedule',{method:'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({pid:KCS_PID,zid:KCSZID,id:it.id,strategy,run_at:Math.floor(ts/1000),name:it.name,zone:zoneName})})
        : await api('/api/kcs/restart',{method:'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({pid:KCS_PID,zid:KCSZID,id:it.id,strategy})});
      if(!d.ok)throw(d.error||'下发失败');
      okN++;
    }catch(e){fails.push(it.name+'：'+e);}
  }
  const label=batch?(items.length+' 个服务'):items[0].name;
  if(okN){
    KCSSEL.clear();
    log('<span class="ok">'+(atMode?'⏰ 已预约':'🔄')+' '+label+' '+sname+(atMode?'将于 '+v.replace('T',' '):'指令已下发')+'（成功 '+okN+'/'+items.length+'）</span>');
  }
  if(fails.length)log('<span class="err">❌ 重启失败 '+fails.length+' 项：'+fails.slice(0,5).join('；')+(fails.length>5?' 等':'')+'</span>');
  if(atMode)kcsSchedLoad();else kcsLoadSvc();
}
// ===== 预约重启列表 =====
async function kcsSchedLoad(){
  const box=$('kcssched');
  if(!box)return;
  try{
    const d=await api('/api/kcs/schedule');
    if(!d.ok||!(d.items||[]).length){box.innerHTML='';return;}
    const items=d.items;
    const fmt=s=>{const x=new Date((s.run_at||0)*1000),p=n=>String(n).padStart(2,'0');
      return (x.getMonth()+1)+'-'+p(x.getDate())+' '+p(x.getHours())+':'+p(x.getMinutes());};
    const st={pending:['b-wait','⏰ 待执行'],done:['b-ok','✅ 已下发'],failed:['b-err','❌ 失败'],canceled:['','🚫 已取消']};
    box.innerHTML=items.map(s=>{
      const m=st[s.state]||['',''];
      const pidName=(KCSPLATS.find(p=>p.id===s.pid)||{}).name||s.pid;
      const op=s.state==='pending'?`<button class="mini-btn" onclick="kcsSchedCancel(${s.id})">取消</button>`:'';
      return `<div class="kcs-srv"><span class="nm">${s.name}</span><span class="badge ${m[0]}">${m[1]}</span>`+
        `<span style="font-size:12px;color:var(--sub)">${fmt(s)} · ${pidName} · ${s.zone} · ${s.strategy===2?'快速':'滚动'}重启${s.result?' · '+s.result:''}</span>${op}</div>`;
    }).join('');
  }catch(e){}
}
async function kcsSchedCancel(id){
  try{
    const d=await api('/api/kcs/schedule/cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});
    if(d.ok)log('<span class="ok">🚫 已取消该预约重启</span>');
    else log('<span class="err">❌ '+(d.error||'取消失败')+'</span>');
    kcsSchedLoad();
  }catch(e){log('<span class="err">❌ '+e+'</span>');}
}
(function(){try{const _p=(localStorage.getItem('sched_pkg')||'').trim();if(/^\d{1,2}:\d{2}$/.test(_p)&&$('schPkg'))$('schPkg').value=_p;
  const _u=(localStorage.getItem('sched_up')||'').trim();if(/^\d{1,2}:\d{2}$/.test(_u)&&$('schUp'))$('schUp').value=_u;
  schedSyncGo();}catch(e){}})();
init();applyPanelFold();loadTasks();loadMc();kcsInit();kcsSchedLoad();setInterval(loadTasks,3000);setInterval(loadMc,3000);setInterval(checkTunnel,10000);
</script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _job(self, cloud):
        return pick_cloud(fetch_all_jobs(), cloud)

    def _job_exact(self, name):
        if not name:
            return None
        for j in fetch_all_jobs():
            if j["job"] == name:
                return j
        return None

    def _resolve(self, q):
        """优先按 Job 名精确解析(避免 '钢铁云'/'抚顺钢铁云' 混淆), 否则按云名模糊解析。"""
        if "job" in q:
            job = self._job_exact(q["job"][0])
            if job:
                return job
        if "cloud" in q:
            return self._job(q["cloud"][0])
        return None

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        try:
            if u.path == "/":
                body = PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif u.path == "/api/whoami":
                # 当前工具所在电脑的用户名/计算机名 + 版本号(页面 header 与日志追责/版本核对用)
                self._json({"ok": True, "user": LOCAL_USER, "host": LOCAL_HOST, "version": VERSION})
            elif u.path == "/api/tunnel":
                # 内网 VPN/aTrust 隧道状态; 页面据此提示"请检查 VPN 连接"
                self._json({"ok": True, "vpn": dict(VPN_STATE), "version": VERSION})
            elif u.path == "/api/jobs":
                self._json({"ok": True, "jobs": fetch_all_jobs()})
            elif u.path == "/api/tasks":
                self._json({"ok": True, "tasks": task_list()})
            elif u.path == "/api/mctasks":
                self._json({"ok": True, "tasks": mc_task_list()})
            elif u.path == "/api/sched":
                self._json({"ok": True, "plans": sched_list(), "now": int(time.time())})
            elif u.path == "/api/svc/rules":
                # 云 -> 服务 映射: 只有用户维护的规则(无内置预设) + 兜底开关
                self._json({"ok": True, "rules": svc_rules(),
                            "default_all_mservice": svc_fallback_enabled(),
                            "envs": [{"key": k, "name": v["name"], "zone": SVC_ENV2ZONE.get(k, "")} for k, v in MC_ENVS.items()],
                            "file": os.path.basename(SVC_MAP_FILE)})
            elif u.path == "/api/svc/svcnames":
                # 服务映射下拉框: 某环境(空=全部环境并集)可重启的服务名
                env_key = q.get("env", [""])[0]
                if env_key and env_key not in MC_ENVS:
                    return self._json({"ok": False, "error": f"未知 MC 环境: {env_key}"})
                names, err = kcs_svcnames_for_env(env_key)
                self._json({"ok": True, "svcs": names, "error": err})
            elif u.path == "/api/mc/envs":
                self._json({"ok": True, "envs": [{"key": k, "name": v["name"], "url": v["url"], "prod": bool(v.get("prod"))} for k, v in MC_ENVS.items()]})
            elif u.path == "/api/mc/prefs":
                self._json({"ok": True, "prefs": mc_prefs_view()})
            elif u.path == "/api/ui/prefs":
                # 主界面构建选项(构建模式/带元数据/自动下载) 记忆, 存同一文件, 换浏览器也在
                self._json({"ok": True, "ui": mc_prefs().get("ui") or {}})
            elif u.path == "/api/mc/pwds":
                self._json({"ok": True, "pwdmax": MC_PWD_TRY,
                            "envs": [{"key": k, "name": v["name"], "prod": bool(v.get("prod")),
                                      "user": mc_user_get(k), "pwd": mc_pwd_get(k),
                                      "defuser": v.get("user", ""), "default": v.get("pwd", ""),
                                      "custom": mc_user_get(k) != v.get("user", "") or mc_pwd_get(k) != v.get("pwd", "")}
                                     for k, v in MC_ENVS.items()]})
            elif u.path == "/api/mc/datacenters":
                env_key = q.get("env", [""])[0]
                cloud = q.get("cloud", [""])[0]
                if env_key not in MC_ENVS:
                    return self._json({"ok": False, "error": f"未知 MC 环境: {env_key}"})
                # refresh=1 表示用户点了「↻ 重读」, 强制重查; 否则有缓存(永久)就秒回
                refresh = q.get("refresh", ["0"])[0] == "1"
                self._json(mc_datacenters_cached(env_key, cloud, refresh=refresh))

            elif u.path == "/api/mc/dcstart":
                # 后台查询模式: 立即返回, 前端轮询 /api/mc/dcpoll 取结果(长查询不再挂长连接)
                env_key = q.get("env", [""])[0]
                cloud = q.get("cloud", [""])[0]
                if env_key not in MC_ENVS:
                    return self._json({"ok": False, "error": f"未知 MC 环境: {env_key}"})
                refresh = q.get("refresh", ["0"])[0] == "1"
                self._json(mc_dc_start(env_key, cloud, refresh=refresh))

            elif u.path == "/api/mc/dcpoll":
                env_key = q.get("env", [""])[0]
                job = mc_dc_job_state(env_key)
                if not job:
                    return self._json({"ok": False, "error": "没有进行中的数据中心查询"})
                if job.get("running"):
                    return self._json({"ok": True, "running": True,
                                       "elapsed": int(time.time() - (job.get("started") or time.time()))})
                out = {k: v for k, v in job.items() if k != "running"}
                self._json(out)
            elif u.path == "/api/kcs/config":
                self._json({"ok": True, "platforms": kcs_platforms(),
                            "file": os.path.basename(KCS_CONFIG_FILE)})
            elif u.path == "/api/kcs/zones":
                pid = q.get("pid", [KCS_DEFAULT_PID])[0]
                try:
                    self._json({"ok": True, "pid": pid,
                                "plats": [{"id": p.get("id"), "name": p.get("name")} for p in kcs_platforms()],
                                "zones": kcs_zone_clusters(pid)})
                except Exception as e:
                    self._json({"ok": False, "error": str(e)[:200]})
            elif u.path == "/api/kcs/services":
                pid = q.get("pid", [KCS_DEFAULT_PID])[0]
                zid = q.get("zid", [""])[0]
                if not str(zid).isdigit():
                    return self._json({"ok": False, "error": "缺少 zid"})
                try:
                    self._json({"ok": True, "services": kcs_services(pid, int(zid)), "ts": int(time.time())})
                except Exception as e:
                    self._json({"ok": False, "error": str(e)[:200]})
            elif u.path == "/api/kcs/schedule":
                with KCS_SCHED_LOCK:
                    pend = sorted([dict(s) for s in _KCS_SCHED if s.get("state") == "pending"],
                                  key=lambda x: x.get("run_at") or 0)
                    fin = sorted([dict(s) for s in _KCS_SCHED if s.get("state") != "pending"],
                                 key=lambda x: x.get("fired") or 0, reverse=True)
                self._json({"ok": True, "items": (pend + fin)[:30]})
            elif u.path == "/api/last":
                job = self._job(q["cloud"][0])
                if not job:
                    return self._json({"ok": False, "error": "找不到云"})
                lb = http_get_json(job_api(job, "/lastBuild/api/json?tree=number,building,result"))
                self._json({"ok": True, "number": lb["number"]})
            elif u.path == "/api/patchinfo":
                job = self._resolve(q)
                if not job:
                    return self._json({"ok": False, "error": "找不到云/流水线"})
                hit = find_patch(job, int(q["n"][0]))
                if not hit:
                    return self._json({"ok": False, "error": "补丁还没出现，稍等再试"})
                self._json({"ok": True, "fname": hit[1]})
            elif u.path == "/api/patch":
                job = self._resolve(q)
                if not job:
                    return self._json({"ok": False, "error": "找不到云/流水线"})
                hit = find_patch(job, int(q["n"][0]))
                if not hit:
                    return self._json({"ok": False, "error": "补丁还没出现，稍等再试"})
                url, fname = hit
                req = urllib.request.Request(url, headers=AUTH)
                with OPENER.open(req, timeout=120) as resp:
                    data = resp.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif u.path == "/api/logs":
                # 日志清单 + 最近若干条(页面「日志」面板用)
                n = int((q.get("n") or ["120"])[0])
                self._json({"ok": True, "dir": LOG_DIR, "keep_days": LOG_KEEP_DAYS,
                            "files": log_files(), "lines": log_tail(max(20, min(n, 1000)))})
            elif u.path == "/api/logs/zip":
                # 打包下载 logs 目录(默认只打最近 days 天, 便于直接发给别人分析)
                days = int((q.get("days") or ["3"])[0])
                cut = time.time() - max(1, days) * 86400
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                    for f in log_files():
                        p = os.path.join(LOG_DIR, f["name"])
                        try:
                            if os.path.getmtime(p) < cut:
                                continue
                            z.write(p, arcname=os.path.join("logs", f["name"]))
                        except Exception:
                            pass
                    # 顺带把当前状态快照塞进去: 光看日志有时候对不上"当时有哪些任务"
                    snap = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "mc_tasks": mc_task_list(), "sched": sched_list()}
                    z.writestr("state.json", json.dumps(snap, ensure_ascii=False, indent=1, default=str))
                data = buf.getvalue()
                name = f"jenkins-tool-logs-{time.strftime('%Y%m%d-%H%M%S')}.zip"
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                jlog("http", "导出日志包", size=len(data), days=days)
            else:
                self.send_error(404)
        except Exception as e:
            # 打点带时间戳与请求路径: 之前只回 500 不落日志, 出问题无从查起
            jlog("error", f"接口异常 GET {u.path}: {str(e)[:300]}")
            self._json({"ok": False, "error": str(e)}, 500)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        raw = b""
        try:
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw or b"{}")
            # 状态变更类接口留痕(含请求体, 密码字段打码); GET 轮询不记, 避免刷屏
            jlog("http", f"POST {u.path}", body=raw.decode("utf-8", "replace")[:3000])

            if u.path == "/api/tunnel":
                # 手动立即敲醒内网隧道(页面「↻ 立即重试」)
                self._json({"ok": True, "wake": wake_tunnel(reason="手动重试", force=True), "vpn": dict(VPN_STATE)})

            elif u.path == "/api/sched":
                # 新建预约: kind=build(普通构建) / batch(批量一条龙); at="HH:MM"(今天没到就今天, 已过就明天)
                kind = str(body.get("kind") or "build")
                at, label = sched_epoch(body.get("at"))
                if not at:
                    return self._json({"ok": False, "error": "请填有效的预约时间（HH:MM）"})
                if kind == "build":
                    job = self._job(body.get("cloud") or "")
                    if not job:
                        return self._json({"ok": False, "error": "找不到云: " + str(body.get("cloud"))})
                    apps = [a for a in (body.get("apps") or []) if a in (job.get("apps") or [])]
                    if not apps:
                        return self._json({"ok": False, "error": "应用不在可选列表中"})
                    payload = {"cloud": job.get("cnname") or body.get("cloud"), "job": job["job"],
                               "apps": apps, "meta": bool(body.get("meta")),
                               "java": True if body.get("java") is None else bool(body.get("java")),
                               "mode": body.get("mode") or "split"}
                    # 预约「打包+自动升级」: 打包到点自动构建, 构建完按窗口规则自动升级(窗口外自动顺延下一窗口)
                    if body.get("auto_up"):
                        payload["auto_up"] = True
                        payload["auto_up_envs"] = auto_mc_envs()
                        # 预约「升级时间」(2026-12-17): 到点打包, 打包完成后等到该时刻再自动升级发布
                        _ua_raw = str(body.get("upgrade_at") or "").strip()
                        if _ua_raw:
                            _ua_ts, _ua_label = sched_epoch(_ua_raw)
                            if not _ua_ts:
                                return self._json({"ok": False, "error": "升级时间格式应为 HH:MM"})
                            while _ua_ts <= at:
                                _ua_ts += 86400
                                _ua_label = sched_label(_ua_ts)
                            _ua_hm = time.strftime("%H:%M", time.localtime(_ua_ts))
                            _ua_envs = payload["auto_up_envs"]
                            if _ua_envs:
                                _wok, _werr = prod_write_allowed(_ua_envs, when_hm=_ua_hm)
                                if not _wok:
                                    jlog("error", "⛔ 预约打包+定时升级拒绝: 升级时刻在生产时段外",
                                         at=_ua_hm, envs=_ua_envs, reason=_werr)
                                    return self._json({"ok": False,
                                        "error": f"升级时间 {_ua_hm} 不能升级生产: {_werr}（请重选升级时间，窗口 {PROD_WINDOW_TEXT}）"})
                            payload["upgrade_at"] = {"at": _ua_ts, "label": _ua_label, "hm": _ua_hm}
                    note = "、".join(apps)
                elif kind == "batch":
                    items, errs = batch_items_validate(body.get("items") or [])
                    if errs:
                        return self._json({"ok": False, "error": "；".join(errs)})
                    # 生产预约同样要求前端确认标记; 各项目标数据中心必须属于该环境
                    if any(is_prod_env(it["env"]) for it in items) and not body.get("confirmed"):
                        jlog("error", "⛔ 预约批量拒绝: 含生产但未确认", envs=[it["env"] for it in items])
                        return self._json({"ok": False, "error": PROD_CONFIRM_MSG})
                    for it in items:
                        _ok, _err = dc_targets_check(it["env"], it.get("targets") or [],
                                                     apps=it.get("apps") or [], cloud=it.get("cloud"),
                                                     job=it.get("job"), meta=bool(it.get("meta")))
                        if not _ok:
                            return self._json({"ok": False, "error": _err})
                    metadelay = str(body.get("metadelay") or "").strip()
                    if metadelay and not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", metadelay):
                        return self._json({"ok": False, "error": "元数据延迟时间格式应为 HH:MM"})
                    # 「预约打包时间 + 预约部署时间」(2026-12-17): at=打包时间, deploy_at=部署时间(到点只部署不重建)
                    _dep_raw = str(body.get("deploy_at") or "").strip()
                    _dep = None
                    if _dep_raw:
                        _dep_ts, _dep_label = sched_epoch(_dep_raw)
                        if not _dep_ts:
                            return self._json({"ok": False, "error": "部署时间格式应为 HH:MM"})
                        while _dep_ts <= at:
                            _dep_ts += 86400
                            _dep_label = sched_label(_dep_ts)
                        _dep_hm = time.strftime("%H:%M", time.localtime(_dep_ts))
                        _dep = {"at": _dep_ts, "label": _dep_label, "hm": _dep_hm}
                    # 生产时段管控(2026-12-17): 预约批量含生产 → 部署时刻必须在允许窗口内
                    # (打包/构建随时可跑; 设了 deploy_at 时看部署时刻, 没设就按打包时刻整体开始);
                    # 元数据延迟补跑时刻同样要落在窗口内且晚于部署时刻, 否则创建时就拒绝
                    _at_hm = time.strftime("%H:%M", time.localtime(at))
                    _chk_hm = _dep["hm"] if _dep else _at_hm
                    _wok, _werr = prod_write_allowed([it["env"] for it in items], when_hm=_chk_hm)
                    if not _wok:
                        jlog("error", "⛔ 预约批量拒绝: 生产操作时段外", at=_chk_hm,
                             at_raw=str(body.get("at")), deploy_at=_dep_raw or None,
                             envs=[it["env"] for it in items], reason=_werr)
                        return self._json({"ok": False, "error": _werr})
                    if metadelay:
                        _mok, _merr = prod_write_allowed([it["env"] for it in items], when_hm=metadelay)
                        if not _mok:
                            jlog("error", "⛔ 预约批量拒绝: 元数据延迟时刻在时段外", metadelay=metadelay,
                                 at=_chk_hm, reason=_merr)
                            return self._json({"ok": False, "error": f"元数据延迟生效时间 {metadelay} 不允许: {_merr}"})
                        if _dep:
                            _ma, _mb = _hm2min(metadelay), _hm2min(_dep["hm"])
                            if _ma is not None and _mb is not None and _ma <= _mb:
                                return self._json({"ok": False,
                                    "error": f"元数据延迟生效时间 {metadelay} 必须晚于部署时间 {_dep['hm']}"})
                    op = body.get("opts")
                    opts = {str(k): bool(v) for k, v in op.items()} if isinstance(op, dict) else {}
                    payload = {"items": items, "metadelay": metadelay, "opts": opts}
                    if _dep:
                        payload["deploy_at"] = _dep
                    note = "、".join(f"{it['cloud']}→{MC_ENVS[it['env']]['name']}" for it in items)
                else:
                    return self._json({"ok": False, "error": "未知的预约类型: " + kind})
                p = sched_add(kind, at, payload, note)
                return self._json({"ok": True, "id": p["id"], "at": at, "at_label": label,
                                   "deploy_at_label": (payload.get("deploy_at") or {}).get("label", ""),
                                   "upgrade_at_label": (payload.get("upgrade_at") or {}).get("label", "")})

            elif u.path == "/api/sched/cancel":
                ok = sched_cancel(body.get("id", ""))
                return self._json({"ok": ok, "error": "" if ok else "该预约已结束, 无法取消"})

            elif u.path == "/api/sched/del":
                # 彻底删掉一条已结束的预约记录(等待中/发起中的不允许删)
                ok = sched_del(body.get("id", ""))
                return self._json({"ok": ok, "error": "" if ok else "等待中的预约请用「取消」, 不能直接删除"})

            elif u.path == "/api/sched/fire":
                ok, res = sched_fire_now(body.get("id", ""))
                return self._json({"ok": ok, "result": res, "error": "" if ok else res})

            elif u.path == "/api/sched/reschedule":
                # 重新预约: 按原 payload 原样换一个时间再排一条, 旧条目自动取消
                old = next((x for x in SCHED_PLANS if x["id"] == body.get("id", "")), None)
                if not old:
                    return self._json({"ok": False, "error": "预约不存在"})
                if old.get("state") not in ("waiting", "missed", "error"):
                    return self._json({"ok": False, "error": "该预约已开始/已结束, 不能改期"})
                at, label = sched_epoch(body.get("at"))
                if not at:
                    return self._json({"ok": False, "error": "请填有效的新时间（HH:MM）"})
                # 生产时段管控(2026-12-17): 预约批量/预约升级改期同样校验新目标时刻(窗口外直接拒绝)
                _nhm = time.strftime("%H:%M", time.localtime(at))
                _npl = old.get("payload") or {}
                # 带「独立部署/升级时刻」的预约(打包→部署 / 打包+定时升级): 改打包时刻后, 那个时刻必须仍晚于打包,
                # 否则顺延一天; 含生产时窗口按部署/升级时刻校验
                def _shift_after(d):
                    dd = dict(d)
                    ts = int(dd.get("at") or 0)
                    while ts <= at:
                        ts += 86400
                    if ts != int(dd.get("at") or 0):
                        dd["at"] = ts
                        dd["label"] = sched_label(ts)
                        dd["hm"] = time.strftime("%H:%M", time.localtime(ts))
                    return dd
                _dep_new = (_shift_after(_npl["deploy_at"])
                            if (old.get("kind") == "batch" and isinstance(_npl.get("deploy_at"), dict)) else None)
                _uw_new = (_shift_after(_npl["upgrade_at"])
                           if (old.get("kind") == "build" and isinstance(_npl.get("upgrade_at"), dict)) else None)
                if old.get("kind") in ("batch", "batch_deploy"):
                    _items = _npl.get("items") or []
                    _wok, _werr = prod_write_allowed([it.get("env") for it in _items],
                                                     when_hm=((_dep_new or {}).get("hm") or _nhm))
                    if not _wok:
                        jlog("error", "⛔ 预约批量改期拒绝: 生产操作时段外", id=old.get("id"), at=_nhm, reason=_werr)
                        return self._json({"ok": False, "error": _werr})
                elif old.get("kind") == "upgrade":
                    _uenvs = _npl.get("envs") or []
                    _wok, _werr = prod_write_allowed(_uenvs, when_hm=_nhm)
                    if not _wok:
                        jlog("error", "⛔ 预约升级改期拒绝: 生产操作时段外", id=old.get("id"), at=_nhm, reason=_werr)
                        return self._json({"ok": False,
                                           "error": f"新时间 {_nhm} 不能升级生产: 生产只允许在 {PROD_WINDOW_TEXT} 两个时段升级, "
                                                    f"请重选预约时间（选窗口内的时间）"})
                elif _uw_new:
                    _uenvs = _npl.get("auto_up_envs") or []
                    if _uenvs:
                        _wok, _werr = prod_write_allowed(_uenvs, when_hm=_uw_new["hm"])
                        if not _wok:
                            jlog("error", "⛔ 预约打包+定时升级改期拒绝: 生产操作时段外", id=old.get("id"),
                                 at=_uw_new["hm"], reason=_werr)
                            return self._json({"ok": False,
                                               "error": f"升级时间 {_uw_new['hm']} 不能升级生产: {_werr}（请重选预约时间）"})
                _pl_new = dict(_npl)
                if _dep_new:
                    _pl_new["deploy_at"] = _dep_new
                if _uw_new:
                    _pl_new["upgrade_at"] = _uw_new
                p = sched_add(old["kind"], at, _pl_new, (old.get("note") or "") + " · 改期")
                sched_cancel(old["id"])
                return self._json({"ok": True, "id": p["id"], "at": at, "at_label": label,
                                   "deploy_at_label": (_dep_new or {}).get("label", ""),
                                   "upgrade_at_label": (_uw_new or {}).get("label", "")})

            if u.path == "/api/run":
                job = self._job(body["cloud"])
                if not job:
                    return self._json({"ok": False, "error": "找不到云: " + body["cloud"]})
                apps = [a for a in body["apps"] if a in job["apps"]]
                if not apps:
                    return self._json({"ok": False, "error": "应用不在可选列表中"})
                meta = bool(body.get("meta"))
                java = True if body.get("java") is None else bool(body.get("java"))
                # 「现在打包 + 预约升级时间」(2026-12-17 清晰化改造): 打包立刻照跑, 打包完成后生成一条预约升级到该时刻
                auto_up = bool(body.get("auto_up"))
                au_envs, au_at = [], None
                if auto_up:
                    au_envs = auto_mc_envs()
                    _ua_raw = str(body.get("upgrade_at") or "").strip()
                    if _ua_raw:
                        if not au_envs:
                            return self._json({"ok": False, "error": "预约升级需要先在上方「构建成功后自动升级MC」右侧勾选要升级的环境"})
                        _ua_ts, _ua_label = sched_epoch(_ua_raw)
                        if not _ua_ts:
                            return self._json({"ok": False, "error": "预约升级时间格式应为 HH:MM"})
                        _ua_hm = time.strftime("%H:%M", time.localtime(_ua_ts))
                        _wok, _werr = prod_write_allowed(au_envs, when_hm=_ua_hm)
                        if not _wok:
                            jlog("error", "⛔ 现在打包+预约升级拒绝: 升级时刻在生产时段外", at=_ua_hm, envs=au_envs, reason=_werr)
                            return self._json({"ok": False,
                                "error": f"预约升级时间 {_ua_hm} 不能升级生产: {_werr}（请重选升级时间，窗口 {PROD_WINDOW_TEXT}）"})
                        au_at = {"at": _ua_ts, "label": _ua_label, "hm": _ua_hm}
                _newkw = dict(auto_up_envs=(au_envs if auto_up else None), auto_up_at=au_at)
                if body.get("mode") == "combined" or len(apps) == 1:
                    # 合并模式: 同一云的多个应用一次构建, 出一个补丁包
                    new_task(job["cnname"], job, apps, meta, java, **_newkw)
                    count = 1
                else:
                    # 独立模式: 每个应用一个构建, 可单独取消
                    for a in apps:
                        new_task(job["cnname"], job, [a], meta, java, **_newkw)
                    count = len(apps)
                return self._json({"ok": True, "count": count,
                                   "upgrade_at_label": (au_at or {}).get("label", "")})

            elif u.path == "/api/cancel":
                t = cancel_task(body.get("id", ""))
                if t is None:
                    return self._json({"ok": False, "error": "任务不存在"})
                return self._json({"ok": True, "state": t["state"]})

            elif u.path == "/api/rerun":
                # 重跑: 按原任务的完整流程再来一遍 —— 构建 + MC升级(原环境/数据中心/选项/重启方式)。
                # 第一次调用(confirm 缺省)只返回原流程概览让前端确认; confirm=true 才真正执行。
                with TASK_LOCK:
                    t = TASKS.get(body.get("id", ""))
                    t = dict(t) if t else None
                if not t:
                    return self._json({"ok": False, "error": "任务不存在"})
                if t["state"] in ("queued", "building"):
                    return self._json({"ok": False, "error": "该任务还在运行中, 无需重跑"})
                apps = list(t.get("apps") or ([t["app"]] if t.get("app") else []))
                if not apps:
                    return self._json({"ok": False, "error": "任务缺少应用信息, 无法重跑"})
                plan = rerun_plan_for(t)
                # 生产时段管控(2026-12-17 调整): 重跑=跑制品, 入口不再按当前时刻拒绝(制品随时可跑);
                # 含生产的 MC 升级步骤在构建成功后决定: 窗口内自动升级, 窗口外提示「预约升级」
                if plan and not body.get("confirm"):
                    return self._json({"ok": True, "need_confirm": True, "plan": plan})
                job = {"job": t["job"], "cnname": t["cloud"], "apps": apps}
                nt = new_task(t["cloud"], job, apps, t.get("meta"), t.get("java", True),
                              rerun_plan=plan, is_rerun=True)
                # 旧任务若还有等待中的预约升级, 重跑后取消(防旧预约到点又把旧补丁升一遍)
                sched_cancel_upgrade_for(t.get("id"), reason="已发起重跑, 旧预约自动取消")
                return self._json({"ok": True, "count": 1, "id": nt["id"], "plan": plan})

            elif u.path == "/api/clear":
                with TASK_LOCK:
                    for k in [k for k, v in TASKS.items() if v["state"] not in ("queued", "building")]:
                        TASKS.pop(k, None)
                _mark_dirty()
                nsc = sched_clear_done()   # 顺带清理已结束的预约记录
                rm, freed, kept = patches_cleanup()   # 顺带清理本地补丁包缓存
                return self._json({"ok": True, "sched_cleared": nsc,
                                   "patches": {"removed": rm, "freed": freed, "kept": kept}})

            elif u.path == "/api/mc/upgrade":
                # 把该任务构建出的补丁上传到 MC 并执行集群升级
                # body.at="HH:MM" → 预约升级(到点自动执行, 规则同「预约批量」): 含生产时预约时刻必须落在允许窗口内;
                # 不传 at → 立即升级(含生产时要求当前时刻在窗口内)
                with TASK_LOCK:
                    t = TASKS.get(body.get("id", ""))
                    if t is not None:
                        t["automc_done"] = True   # 已人工发起升级, 兜底补触发不再重复
                        _mark_dirty()
                    t = dict(t) if t else None
                if not t:
                    return self._json({"ok": False, "error": "任务不存在"})
                if t.get("state") != "success" or not t.get("build"):
                    return self._json({"ok": False, "error": "该任务尚未构建成功, 没有可上传的补丁"})
                mode = body.get("mode") or MC_MODE_DEFAULT
                opts = body.get("opts") if isinstance(body.get("opts"), dict) else {}
                # 本次手动升级已自带明确选项 => 清掉待用的一次性覆盖, 免得它再影响后面的自动升级
                mc_oneshot_drop()
                at_raw = str(body.get("at") or "").strip()
                at_ts, at_label, at_hm = None, "", ""
                if at_raw:
                    at_ts, at_label = sched_epoch(at_raw)
                    if not at_ts:
                        return self._json({"ok": False, "error": "预约时间格式应为 HH:MM"})
                    at_hm = time.strftime("%H:%M", time.localtime(at_ts))
                # 统一成 envs + targets_map
                if body.get("envs"):
                    # 多环境: {envs:[...], targets:{env:[数据中心]}} → 顺序逐环境升级(各出一条 MC 任务)
                    envs = [e for e in (body.get("envs") or []) if e in MC_ENVS]
                    if not envs:
                        return self._json({"ok": False, "error": "未选择有效的 MC 环境"})
                    # 生产发布必须带前端确认标记(11-12 事故后新增), 与批量部署一致
                    if any(is_prod_env(e) for e in envs) and not body.get("confirmed"):
                        jlog("error", "⛔ /api/mc/upgrade 拒绝: 含生产但未确认", envs=envs)
                        return self._json({"ok": False, "error": PROD_CONFIRM_MSG})
                    _tm = body.get("targets") if isinstance(body.get("targets"), dict) else {}
                    tmap = {k: [str(x) for x in (v or [])] for k, v in _tm.items() if k in MC_ENVS}
                else:
                    env_key = body.get("env") or ""
                    if env_key not in MC_ENVS:
                        return self._json({"ok": False, "error": f"未知 MC 环境: {env_key}"})
                    if is_prod_env(env_key) and not body.get("confirmed"):
                        jlog("error", "⛔ /api/mc/upgrade 拒绝: 含生产但未确认", env=env_key)
                        return self._json({"ok": False, "error": PROD_CONFIRM_MSG})
                    envs = [env_key]
                    tmap = {env_key: [str(x) for x in (body.get("targets") or [])]}
                for _e in envs:
                    _ok, _err = dc_targets_check(_e, tmap.get(_e) or [], apps=_tj_apps(t),
                                                 cloud=t.get("cloud"), job=t.get("job"), meta=bool(t.get("meta")))
                    if not _ok:
                        return self._json({"ok": False, "error": _err})
                metadelay = str(body.get("metadelay") or "").strip()
                if at_ts:
                    # ---- 预约升级: 校验预约时刻(含生产的时刻必须落在允许窗口内, 否则提示重选) ----
                    _wok, _werr = prod_write_allowed(envs, when_hm=at_hm)
                    if not _wok:
                        jlog("error", "⛔ /api/mc/upgrade 预约拒绝: 预约时刻不在生产允许时段", envs=envs,
                             at=at_hm, reason=_werr)
                        return self._json({"ok": False,
                                           "error": f"预约时刻 {at_hm} 不能升级生产: 生产只允许在 {PROD_WINDOW_TEXT} 两个时段升级, "
                                                    f"请重选预约时间（选窗口内的时间）"})
                    if metadelay:
                        _mok, _merr = prod_write_allowed(envs, when_hm=metadelay)
                        if not _mok:
                            return self._json({"ok": False,
                                               "error": f"元数据延迟生效时间 {metadelay} 不在生产允许时段内（{PROD_WINDOW_TEXT}）, 请重选"})
                    payload = {"tid": t.get("id"), "cloud": t.get("cloud"), "job": t.get("job"),
                               "build": t.get("build"), "fname": t.get("fname"),
                               "meta": bool(t.get("meta")), "java": t.get("java", True),
                               "envs": envs, "targets_map": tmap, "opts": opts, "mode": mode,
                               "metadelay": metadelay}
                    note = (f"{t.get('cloud')} 补丁 {t.get('fname') or ('#' + str(t.get('build')))} → "
                            + "、".join(MC_ENVS[e]["name"] for e in envs))
                    p = sched_add("upgrade", at_ts, payload, note)
                    jlog("mc", f"⏰ 预约升级已创建: {note}", sid=p["id"], at=at_hm, envs=envs)
                    return self._json({"ok": True, "scheduled": True, "sched_id": p["id"],
                                       "at": at_hm, "at_label": at_label})
                # ---- 立即升级: 含生产要求当前时刻在窗口内 ----
                _wok, _werr = prod_write_allowed(envs)
                if not _wok:
                    jlog("error", "⛔ /api/mc/upgrade 拒绝: 生产操作时段外", envs=envs, reason=_werr)
                    return self._json({"ok": False,
                                       "error": _werr + f"（可改用「⏰ 预约升级」预约 {PROD_WINDOW_TEXT} 内的时间）"})
                mt = mc_upgrade_launch(t, mode, envs, tmap, opts, metadelay=metadelay)
                # 已手动发起升级: 该任务若还有等待中的预约升级(窗口外自动顺延/手动预约的), 取消掉防到点重复升一遍
                sched_cancel_upgrade_for(t.get("id"), reason="已手动升级, 预约自动取消")
                return self._json({"ok": True, "id": mt["id"]})

            elif u.path == "/api/ui/prefs":
                # 保存主界面构建选项: {mode, btype/meta, auto, java} 等(原子读-改-写)
                def _ui_mut(prefs):
                    ui = prefs.get("ui") if isinstance(prefs.get("ui"), dict) else {}
                    for k in ("mode", "meta", "auto", "java", "btype"):
                        if body.get(k) is not None:
                            ui[k] = body[k]
                    prefs["ui"] = ui

                mc_prefs_update(_ui_mut)
                return self._json({"ok": True})

            elif u.path == "/api/svc/rules":
                # 保存「云 -> 服务」映射(整表覆盖) + 兜底开关; body: {rules:[...], default_all_mservice:bool}
                ok, err = svc_rules_save(body.get("rules"), body.get("default_all_mservice"))
                return self._json({"ok": ok, "error": None if ok else err})

            elif u.path == "/api/mc/pwds":
                # 手动维护 MC 账号密码: {cenv: {env:{user,pwd}}} / {env,user,pwd} / 老格式 {pwds:{env:pwd}}
                creds = body.get("creds") if isinstance(body.get("creds"), dict) else None
                if creds:
                    bad = [k for k, v in creds.items()
                           if k in MC_ENVS and not str((v or {}).get("pwd") or "").strip()]
                    if bad:
                        return self._json({"ok": False, "error": "密码不能为空: " + "、".join(bad)})
                    for k, v in creds.items():
                        if k in MC_ENVS and isinstance(v, dict):
                            mc_cred_set(k, user=v.get("user"), pwd=v.get("pwd"))
                elif isinstance(body.get("pwds"), dict) and body.get("pwds"):
                    for k, v in body["pwds"].items():
                        if k in MC_ENVS and str(v or "").strip():
                            mc_cred_set(k, pwd=str(v).strip())
                elif body.get("env"):
                    k = body["env"]
                    if k not in MC_ENVS:
                        return self._json({"ok": False, "error": f"未知 MC 环境: {k}"})
                    if not str(body.get("pwd") or "").strip():
                        return self._json({"ok": False, "error": "密码不能为空"})
                    if not str(body.get("user") or "").strip():
                        return self._json({"ok": False, "error": "账号不能为空"})
                    mc_cred_set(k, user=body.get("user"), pwd=body.get("pwd"))
                else:
                    return self._json({"ok": False, "error": "缺少 env/user/pwd 参数"})
                return self._json({"ok": True})

            elif u.path == "/api/mc/prefs":
                # 保存上次选择的 MC 环境/数据中心/升级选项(下次默认; 原子读-改-写, 防并发丢键)
                def _mc_mut(prefs):
                    if body.get("env") is not None:
                        prefs["env"] = body.get("env")
                    tg = body.get("targets")
                    if isinstance(tg, dict):
                        tp = prefs.setdefault("targets", {})
                        for k, v in tg.items():
                            tp[k] = [str(x) for x in (v or [])]
                    op = body.get("opts")
                    if isinstance(op, dict):
                        # 升级选项不再记忆(2026-11-16 二次调整): 弹窗/批量传来的 opts 仅本次有效,
                        # 由请求方直接带进升级链路, 这里不落盘
                        pass
                    md = body.get("mc_defaults")
                    if isinstance(md, dict):
                        # 「✎ 升级参数」保存的默认模板: {code:{选项:bool}, meta:{...}, full:{...}},
                        # 按打包内容三档各自生效; 未保存的档位由 agent 按内置默认推算
                        dd = prefs.setdefault("mc_defaults", {})
                        for prof in ("code", "meta", "full"):
                            v = md.get(prof)
                            if isinstance(v, dict):
                                dd[prof] = {str(k): bool(b) for k, b in v.items()}
                    if body.get("mc_defaults_clear"):
                        prefs.pop("mc_defaults", None)
                    # 老版本的选项记忆键清掉(已被 mc_defaults 三档模板取代)
                    prefs.pop("mc_opts", None)
                    prefs.pop("opts_oneshot", None)
                    prefs.pop("opts", None)
                    if body.get("auto_mc") is not None:
                        prefs["auto_mc"] = bool(body.get("auto_mc"))
                    if body.get("auto_mc_envs") is not None:
                        # 生产参与自动升级(2026-11-12)、自动重启(2026-12-14)均已放开; 重启受 PROD_SVC_RESTART 控制
                        prefs["auto_mc_envs"] = [str(e) for e in (body.get("auto_mc_envs") or [])
                                                 if str(e) in MC_ENVS]
                    if body.get("auto_restart") is not None:
                        prefs["auto_restart"] = bool(body.get("auto_restart"))
                    if body.get("auto_restart_strategy") in (1, 2):
                        prefs["auto_restart_strategy"] = int(body.get("auto_restart_strategy"))
                    if body.get("auto_restart_on") is not None:
                        prefs["auto_restart_on"] = bool(body.get("auto_restart_on"))
                    if "auto_restart_at" in body:
                        v = str(body.get("auto_restart_at") or "").strip()
                        prefs["auto_restart_at"] = v if re.match(r"^\d{2}:\d{2}$", v) else ""
                    if body.get("meta_delay_on") is not None:
                        prefs["meta_delay_on"] = bool(body.get("meta_delay_on"))
                    if "meta_delay_at" in body:
                        v = str(body.get("meta_delay_at") or "").strip()
                        prefs["meta_delay_at"] = v if re.match(r"^\d{2}:\d{2}$", v) else ""
                    if body.get("batch_items") is not None:
                        # 批量部署预填草稿: [{job, env, targets, btype, meta, build_first, apps}], 下次打开弹窗直接回填
                        bi = body.get("batch_items")
                        if isinstance(bi, list):
                            prefs["batch_items"] = [
                                {"job": str(x.get("job") or ""),
                                 "env": str(x.get("env") or "") if str(x.get("env") or "") in MC_ENVS else "",
                                 "targets": [str(t) for t in (x.get("targets") or []) if t],
                                 "btype": str(x.get("btype") or "") if str(x.get("btype") or "") in ("code", "meta", "all") else "",
                                 "meta": bool(x.get("meta")),
                                 "build_first": bool(x.get("build_first")),
                                 "apps": [str(a) for a in (x.get("apps") or []) if a]}
                                for x in bi if isinstance(x, dict) and x.get("job")]
                    if body.get("batch_metadelay") is not None:
                        # 批量部署「元数据延迟生效」时间草稿(HH:MM 或空串=不勾), 下次打开回填
                        bv = str(body.get("batch_metadelay") or "").strip()
                        prefs["batch_metadelay"] = bv if re.match(r"^([01]\d|2[0-3]):[0-5]\d$", bv) else ""

                mc_prefs_update(_mc_mut)
                return self._json({"ok": True})

            elif u.path == "/api/mc/cancel":
                ok, msg = mc_cancel(body.get("id", ""))
                return self._json({"ok": ok, "error": None if ok else msg})

            elif u.path == "/api/mc/stopall":
                # 一键急停: 停掉所有正在运行/排队的 MC 任务 + 构建任务(点错了想立刻刹车)
                mn, bn = mc_stop_all()
                return self._json({"ok": True, "mc": mn, "build": bn})

            elif u.path == "/api/mc/svcrestart":
                # 手动重启: at 为空=立即重启; at=HH:MM=预约到点重启(已等待中的任务则改期)
                # strategy: 1=滚动 2=快速, 传了就覆盖本条任务的重启方式(不传沿用建任务时的快照)
                ok, msg = mc_svc_manual(body.get("id", ""), body.get("at", ""), body.get("strategy"))
                return self._json({"ok": ok, "error": None if ok else msg})

            elif u.path == "/api/mc/svcatcancel":
                ok, msg = mc_svcat_cancel(body.get("id", ""))
                return self._json({"ok": ok, "error": None if ok else msg})

            elif u.path == "/api/mc/batchrun":
                # 批量部署: 一次发起多个「Job补丁 → MC环境 → 数据中心」项, 顺序执行
                # items=[{job, cnname, env, targets, meta}]; 含生产环境必须先在前端确认(confirmed=1)
                items, errs = batch_items_validate(body.get("items") or [])
                if errs:
                    return self._json({"ok": False, "error": "；".join(errs)})
                if any(it["env"] == "prod" for it in items) and not body.get("confirmed"):
                    return self._json({"ok": False, "error": "包含生产环境, 需要确认后才能发起"})
                # 生产时段管控(2026-12-17 调整): 批量里的构建(跑制品)随时可跑, 入口不再拒绝;
                # 阶段2部署时逐项校验: 生产项在窗口外不部署, 提示「预约升级」/窗口内再升级
                metadelay = str(body.get("metadelay") or "").strip()
                if metadelay and not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", metadelay):
                    return self._json({"ok": False, "error": "元数据延迟时间格式应为 HH:MM"})
                op = body.get("opts")
                opts = {str(k): bool(v) for k, v in op.items()} if isinstance(op, dict) else {}
                # 「现在打包、到点只部署」(2026-12-17): 构建立即照跑(随时可跑), 打包完成后不部署,
                # 自动登记一条「批量部署」预约到 deploy_at(HH:MM); 含生产时该时刻必须在允许窗口内
                deploy_at = str(body.get("deploy_at") or "").strip()
                _dep = None
                if deploy_at:
                    _dep_ts, _dep_label = sched_epoch(deploy_at)
                    if not _dep_ts:
                        return self._json({"ok": False, "error": "到点部署时间格式应为 HH:MM"})
                    _wok, _werr = prod_write_allowed([it["env"] for it in items], when_hm=deploy_at)
                    if not _wok:
                        return self._json({"ok": False,
                                           "error": f"到点部署时间 {deploy_at} 不能部署生产: {_werr}（请选 {PROD_WINDOW_TEXT} 窗口内的时间）"})
                    if metadelay:
                        _mok, _merr = prod_write_allowed([it["env"] for it in items], when_hm=metadelay)
                        if not _mok:
                            return self._json({"ok": False, "error": f"元数据延迟生效时间 {metadelay} 不允许: {_merr}"})
                        _a, _b = _hm2min(metadelay), _hm2min(deploy_at)
                        if _a is not None and _b is not None and _a <= _b:
                            return self._json({"ok": False,
                                               "error": f"元数据延迟生效时间 {metadelay} 必须晚于部署时间 {deploy_at}"})
                    _dep = {"at": _dep_ts, "label": _dep_label, "hm": deploy_at}
                mt = mc_batch_run(items, metadelay=metadelay, opts=opts, deploy_at=_dep)
                return self._json({"ok": True, "id": mt["id"], "deploy_at": deploy_at,
                                   "deploy_at_label": (_dep or {}).get("label", "")})

            elif u.path == "/api/mc/rerun":
                # 重跑: 不再复用旧补丁 —— 重新构建一个新包, 构建成功后按该记录的
                # 环境/数据中心/重启方式/元数据延迟原样升级(升级选项按新包打包内容重新默认)。
                with MC_LOCK:
                    mt = MC_TASKS.get(body.get("id", ""))
                    mt = {k: v for k, v in mt.items() if k != "proc"} if mt else None
                if not mt:
                    return self._json({"ok": False, "error": "任务不存在"})
                if mt.get("state") in ("preparing", "running"):
                    return self._json({"ok": False, "error": "该任务还在运行中, 不能重跑"})
                envs = [e for e in (mt.get("envs") or []) if e in MC_ENVS]
                if not envs and mt.get("env") in MC_ENVS:
                    envs = [mt["env"]]
                if not envs:
                    return self._json({"ok": False, "error": "任务缺少环境信息, 无法重跑"})
                # 生产时段管控(2026-12-17 调整): 重跑=重新构建(跑制品)不受时段限制, 入口不再拒绝;
                # 构建成功后按 rerun_plan 升级: 窗口内直接升, 窗口外提示「预约升级」
                apps, meta, java = _mc_record_apps(mt)
                if not apps:
                    return self._json({"ok": False,
                                       "error": "还原不了原构建的应用清单, 无法重新构建; 请到构建任务列表用「🔁 重跑」"})
                tmap = mt.get("targets_map") if isinstance(mt.get("targets_map"), dict) else None
                if tmap is not None:
                    tmap = {e: list(tmap.get(e) or []) for e in envs}
                elif len(envs) == 1:
                    tmap = {envs[0]: list(mt.get("targets") or [])}   # 旧记录: 单环境用原 targets
                else:
                    tmap = {e: [] for e in envs}   # 旧的多环境记录没有按环境明细, 退回 MC 默认(全部)
                svon, svstrat, svat = _mc_record_restart(mt)
                plan = [{"env": e, "env_name": MC_ENVS[e]["name"],
                         "targets": list((tmap or {}).get(e) or []),
                         "opts": {},
                         "svcrestart": svon,
                         "svcstrategy": svstrat,
                         "svcat": svat,
                         "metadelay": str(mt.get("metadelay") or "").strip(),
                         "mode": mt.get("mode") or MC_MODE_DEFAULT}
                        for e in envs]
                mc_oneshot_drop()
                job = {"job": mt.get("job"), "cnname": mt.get("cloud"), "apps": apps}
                jlog("mc", f"MC 记录重跑: 原任务 {mt.get('id')} → 重新构建 [{','.join(apps)}], "
                           f"构建成功后按原环境/数据中心回放", src=mt.get("id"), apps=apps,
                     meta=meta, java=java, plan=plan)
                nt = new_task(mt.get("cloud") or mt.get("job") or "", job, apps, meta, java,
                              rerun_plan=plan, is_rerun=True)
                return self._json({"ok": True, "id": nt["id"], "rebuild": True, "apps": apps})

            elif u.path == "/api/mc/clear":
                with MC_LOCK:
                    for k in [k for k, v in MC_TASKS.items() if v["state"] not in ("preparing", "running")]:
                        MC_TASKS.pop(k, None)
                _MC_DIRTY.set()
                rm, freed, kept = patches_cleanup()   # 顺带清理本地补丁包缓存
                return self._json({"ok": True, "patches": {"removed": rm, "freed": freed, "kept": kept}})

            elif u.path == "/api/kcs/config":
                pid = (body.get("pid") or "").strip() or KCS_DEFAULT_PID
                if kcs_pid_blocked(pid):
                    return self._json({"ok": False, "error": KCS_BLOCK_MSG})
                base = (body.get("base") or "").strip()
                # 2026-12-14 生产平台恢复: 仅当总开关关闭时才拦生产地址
                if not PROD_SVC_RESTART and ("10.88.20.63" in base or "生产" in base):
                    return self._json({"ok": False, "error": KCS_BLOCK_MSG})
                base = (body.get("base") or "").strip()
                user = (body.get("user") or "").strip()
                pwd = body.get("password")
                if not user or not pwd:
                    return self._json({"ok": False, "error": "账号和密码不能为空"})
                kcs_conf_save(pid=pid, base=base, user=user, password=pwd)
                # 保存后立刻验证一次(顺便建立新会话), 把结果直接告诉用户
                try:
                    kcs_zone_clusters(pid)
                    self._json({"ok": True, "msg": "登录验证成功, 密码已保存"})
                except Exception as e:
                    self._json({"ok": False, "error": "已保存, 但登录验证失败: " + str(e)[:160]})

            elif u.path == "/api/kcs/restart":
                pid = (body.get("pid") or "").strip() or KCS_DEFAULT_PID
                zid = body.get("zid")
                sid = body.get("id")
                strategy = body.get("strategy", 1)
                if strategy not in (1, 2):
                    strategy = 1
                if not (isinstance(zid, int) and isinstance(sid, int)):
                    return self._json({"ok": False, "error": "参数缺少 zid/id"})
                try:
                    kcs_restart(pid, zid, sid, strategy)
                    self._json({"ok": True, "msg": "重启指令已下发"})
                except Exception as e:
                    self._json({"ok": False, "error": str(e)[:200]})

            elif u.path == "/api/kcs/schedule":
                pid = (body.get("pid") or "").strip() or KCS_DEFAULT_PID
                zid, sid = body.get("zid"), body.get("id")
                strategy = body.get("strategy", 1)
                run_at = body.get("run_at")
                name = str(body.get("name") or "")[:60]
                zone = str(body.get("zone") or "")[:40]
                if pid not in [p.get("id") for p in kcs_platforms()]:
                    return self._json({"ok": False, "error": f"未知平台: {pid}"})
                if not (isinstance(zid, int) and isinstance(sid, int)):
                    return self._json({"ok": False, "error": "参数缺少 zid/id"})
                if strategy not in (1, 2):
                    strategy = 1
                if not isinstance(run_at, (int, float)) or run_at < time.time() + 30:
                    return self._json({"ok": False, "error": "预约时间至少要晚于现在 1 分钟"})
                # 生产时段管控(2026-12-17): 生产平台/生产区域的预约, 目标时刻必须落在允许窗口内
                try:
                    _zname2 = kcs_zone_name_by_id(pid, zid) or str(zone or "")
                except Exception:
                    _zname2 = str(zone or "")
                if str(pid).strip().lower() == "prod" or "prod" in _zname2.lower() or "生产" in _zname2:
                    _at_hm = time.strftime("%H:%M", time.localtime(run_at))
                    _wok, _werr = prod_write_allowed(["prod"], when_hm=_at_hm)
                    if not _wok:
                        jlog("error", "⛔ 容器平台预约拒绝: 生产操作时段外", pid=pid, zid=zid, sid=sid, at=_at_hm, reason=_werr)
                        return self._json({"ok": False,
                                           "error": f"预约重启时刻 {_at_hm} 不能重启生产: 生产只允许在 {PROD_WINDOW_TEXT} 两个时段重启，"
                                                    f"请重选预约时间"})
                # 预约前先只读核对一遍: 该平台该区域下确实有这个服务(防手滑选错)
                try:
                    hit = next((s for s in kcs_services(pid, zid) if s.get("id") == sid), None)
                except Exception as e:
                    return self._json({"ok": False, "error": "核对服务时查询失败: " + str(e)[:150]})
                if not hit:
                    return self._json({"ok": False, "error": "该区域下没有这个服务, 请刷新列表后重试"})
                if not name:
                    name = hit.get("dname") or hit.get("name") or str(sid)
                it = kcs_sched_add(pid, zid, sid, name, zone or (hit.get("cname") or ""), strategy, run_at)
                self._json({"ok": True, "item": it, "msg": "预约成功"})

            elif u.path == "/api/kcs/schedule/cancel":
                try:
                    sid_ = int(body.get("id") or 0)
                except Exception:
                    sid_ = 0
                if not sid_:
                    return self._json({"ok": False, "error": "缺少 id"})
                ok = kcs_sched_cancel(sid_)
                self._json({"ok": ok, "error": None if ok else "预约不存在或已不是待执行状态"})

            self.send_error(404)
        except Exception as e:
            # 打点带时间戳与请求路径: 之前只回 500 不落日志, 出问题无从查起
            jlog("error", f"接口异常 POST {u.path}: {str(e)[:300]}", body=raw.decode("utf-8", "replace")[:1500])
            self._json({"ok": False, "error": str(e)}, 500)


if __name__ == "__main__":
    # 先探测端口: 若服务已在运行, 直接打开浏览器即可, 避免重复启动报错
    # (用"能否连上"判断, 而非 bind —— 旧进程刚退出时端口处于 TIME_WAIT, bind 会误判)
    import socket as _socket
    _probe = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    _probe.settimeout(0.5)
    _busy = _probe.connect_ex(("127.0.0.1", PORT)) == 0
    _probe.close()
    if _busy:
        url = f"http://127.0.0.1:{PORT}"
        print(f"端口 {PORT} 已被占用 —— 服务已经在运行了, 无需重复启动。")
        print(f"已在浏览器打开: {url}")
        if not os.environ.get("JENKINS_TOOL_NO_BROWSER"):
            try:
                import webbrowser
                webbrowser.open(url)
            except Exception:
                pass
        raise SystemExit(0)

    log_rotate()
    jlog("start", "服务启动", version=VERSION, port=PORT, pid=os.getpid(), py=sys.version.split()[0],
         platform=sys.platform, cwd=HERE, log_dir=LOG_DIR, build_retry=BUILD_RETRY)
    _dep_hint = mc_deps_hint()
    if _dep_hint:
        jlog("error", "MC 自动化依赖检查: " + _dep_hint)
    # 预热应用列表放后台线程: Jenkins 暂时不可达也不能阻塞 HTTP 服务开始监听
    # (2026-12-29 同事电脑起不来: 前台 fetch_all_jobs 超时/崩溃, 端口始终没起来)
    def _warmup_jobs():
        try:
            j = fetch_all_jobs()
            jlog("start", f"云与应用列表就绪: {len(j)} 个云")
        except Exception as e:
            # 内网隧道可能刚休眠: 敲醒后再试一次
            wake_tunnel(reason="启动预热失败")
            try:
                j = fetch_all_jobs()
                jlog("start", f"敲醒后云与应用列表就绪: {len(j)} 个云")
            except Exception as e2:
                jlog("error", f"启动预热应用列表失败(服务仍启动, 请检查VPN后刷新): {str(e2)[:300]}")
    threading.Thread(target=_warmup_jobs, daemon=True).start()
    threading.Thread(target=_tunnel_loop, daemon=True).start()

    # 载入历史任务存档, 并接续跟踪仍在排队/构建中的任务
    hist = load_tasks()
    live = [t for t in hist if t.get("state") in ("queued", "building")]
    if hist:
        print(f"已载入历史任务 {len(hist)} 条" + (f", 接续跟踪 {len(live)} 条…" if live else ""))
    threading.Thread(target=_store_loop, daemon=True).start()
    _sched_load()
    threading.Thread(target=_sched_loop, daemon=True).start()
    if SCHED_PLANS:
        waiting = [p for p in SCHED_PLANS if p.get("state") == "waiting"]
        if waiting:
            print(f"已载入预约任务 {len(waiting)} 条: " +
                  "、".join(f"{p['id']}({sched_label(p['at'])})" for p in sorted(waiting, key=lambda x: x["at"])))
    _mc_load()
    threading.Thread(target=_mc_loop, daemon=True).start()
    _kcs_sched_load()
    threading.Thread(target=_kcs_sched_worker, daemon=True).start()
    for t in live:
        threading.Thread(target=resume_task, args=(t,), daemon=True).start()

    # 兜底: 构建成功但自动升级MC还没触发(工具重启恰好卡在完成瞬间), 15 分钟内的新任务补触发
    # 配置损坏时不能让补触发把整个服务带崩, 记日志后跳过
    _retrig = []
    try:
        if auto_mc_on():
            _now = time.time()
            for t in hist:
                if (t.get("state") == "success" and t.get("fname") and t.get("build")
                        and not t.get("automc_done") and _now - t.get("created", 0) < 900):
                    envs = auto_mc_envs()
                    names = "、".join(MC_ENVS[e]["name"] for e in envs)
                    _upd(t, automc_done=True, mcauto=True, mc_state="queued",
                         msg=f"🔁 自动升级MC已排队(重启补触发) → {names}")
                    _retrig.append(t["id"])
                    print(f"补触发自动升级MC: {t['id']} #{t['build']} → {names}")
                    threading.Thread(target=_auto_mc_run, args=(t, list(envs)), daemon=True).start()
    except Exception as e:
        jlog("error", f"启动补触发自动升级MC失败(不影响服务启动): {str(e)[:300]}")

    # 兜底: 重启后不可能还有"进行中"的 MC 升级(子进程已被杀), 清理构建行上残留的 MC 状态
    for t in hist:
        if t["id"] in _retrig:
            continue
        if t.get("mc_state") in ("queued", "running"):
            _upd(t, mc_state="error",
                 msg="❌ MC升级中断(工具重启), 可到「MC 升级记录」里点「↻ 重跑」重新发起")
            print(f"清理残留 MC 状态: {t['id']} #{t.get('build')}")

    url = f"http://127.0.0.1:{PORT}"
    print(f"请在浏览器打开: {url}")
    if not os.environ.get("JENKINS_TOOL_NO_BROWSER"):
        try:
            import webbrowser
            threading.Timer(1.0, lambda: webbrowser.open(url)).start()
        except Exception:
            pass
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
