#!/usr/bin/env node
/**
 * 金蝶苍穹 MC 管理中心 · 补丁上传 + 集群升级自动化
 *
 * 用法:
 *   node mc-agent.mjs --patch <zip路径> --cloud <云名> [--meta 0|1] [--mode check|full]
 *                     [--url MC地址] [--user 账号] [--pwd 密码]
 *                     [--targets 数据中心1,数据中心2] [--stop STEP]
 *   node mc-agent.mjs --listdc --cloud <云名> --url ... --user ... --pwd ...
 *                     (查询模式: 返回该环境的数据中心列表, 不做任何修改)
 *
 *   --cloud   补丁包对应云名(如 钢铁云), 用于在补丁列表中定位行
 *   --meta    1 = 该补丁带元数据 => 默认勾选"执行元数据重建"/"执行数据中心升级"
 *   --java    1 = 补丁含代码 => 默认勾选"执行应用仓库升级"(不传时按 --meta 推断, 兼容旧调用)
 *   --targets 要升级的数据中心名(逗号分隔); 空或不传 = 保持 MC 默认(全部)
 *   --mode    check = 走到"数据中心升级确认"前为止(安全); full = 确认并执行升级
 *   --stop    调试用, 停在: login/cluster/wizard/upload/select/options/options2
 *
 * 输出: 每行一个 JSON: {"step":..,"pct":..,"msg":..,"ok":bool,...}
 */
import { chromium } from 'playwright-core';
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';

const argv = process.argv.slice(2);
const arg = (n, d = null) => { const i = argv.indexOf('--' + n); return i >= 0 ? argv[i + 1] : d; };

const MC_URL = (arg('url') || process.env.MC_URL || 'http://10.88.7.151:8090/mc').replace(/\/+$/, '');
// 生产 MC(10.88.20.12)只在明确放行时执行: 由 jenkins-app.py 判定本任务是"发往生产"(手动/批量/预约/构建后自动升级)
// 后通过环境变量 MC_ALLOW_PROD=1 传给子进程; 手工敲命令或脚本误跑没有该变量, 一律拒跑
// —— 保留 2026-11-12 误打生产事故的最后一道防线。
const IS_PROD_URL = /10\.88\.20\.12/.test(MC_URL) || /(^|[.\b])prod([.\b]|$)/i.test(MC_URL) || /生产/.test(MC_URL);
if (IS_PROD_URL && process.env.MC_ALLOW_PROD !== '1') {
  console.error('[BLOCKED] 生产 MC 未获放行(缺少 MC_ALLOW_PROD=1), 拒绝执行: ' + MC_URL);
  process.exit(97);
}
const MC_USER = arg('user') || process.env.MC_USER || 'robot';
const MC_PWD = arg('pwd') || process.env.MC_PWD || '';
const PWD_MAX = Math.max(0, parseInt(arg('pwdmax', '3'), 10) || 0);   // 原密码失效后自动 +1/-1 方向的尝试次数

const PATCH = arg('patch');
const CLOUD = arg('cloud');
const META = arg('meta', '0') === '1';
// 补丁是否含代码(--java); 旧调用没传时按 --meta 推断(meta=1 视为含代码, 即"全部")
const JAVA = arg('java') === null ? META : arg('java') === '1';
const MODE = arg('mode', 'check');
const STOP = arg('stop', '');
const CLUSTER = arg('cluster', '');
const TARGETS = (arg('targets') || '').split(',').map((s) => s.trim()).filter(Boolean);
const LISTDC = argv.includes('--listdc');
// 升级选项覆盖(JSON 对象: {选项名: 0|1}); 未传的选项按默认规则:
// 仅代码(java=1,meta=0)→应用仓库; 仅元数据(java=0,meta=1)→数据中心+元数据重建; 全部→三个都勾
const OPTS = (() => { try { return JSON.parse(arg('opts') || '{}') || {}; } catch (e) { return {}; } })();
const MC_DIR_LOG = path.dirname(new URL(import.meta.url).pathname);

const log = (step, pct, msg, ok = true, extra = {}) =>
  console.log(JSON.stringify({ step, pct, msg, ok, ...extra }));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function findChrome() {
  if (process.env.MC_CHROME && fs.existsSync(process.env.MC_CHROME)) return process.env.MC_CHROME;
  const base = path.join(os.homedir(), '.agent-browser', 'browsers');
  if (fs.existsSync(base)) {
    for (const d of fs.readdirSync(base)) {
      const cands = [
        path.join(base, d, 'Google Chrome for Testing.app', 'Contents', 'MacOS', 'Google Chrome for Testing'),
        path.join(base, d, 'chrome-linux', 'chrome'),
        path.join(base, d, 'chrome-win', 'chrome.exe'),
      ];
      for (const c of cands) if (fs.existsSync(c)) return c;
    }
  }
  // 系统自带的 Chrome/Edge: 同事机器没下载 playwright 浏览器时也能跑(Win10/11 都预装 Edge)
  const pf = process.env['ProgramFiles'] || 'C:\\Program Files';
  const pf86 = process.env['ProgramFiles(x86)'] || 'C:\\Program Files (x86)';
  const lad = process.env.LOCALAPPDATA || '';
  const sys = process.platform === 'win32' ? [
    path.join(pf, 'Google', 'Chrome', 'Application', 'chrome.exe'),
    path.join(pf86, 'Google', 'Chrome', 'Application', 'chrome.exe'),
    path.join(lad, 'Google', 'Chrome', 'Application', 'chrome.exe'),
    path.join(pf86, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
    path.join(pf, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
    path.join(lad, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
  ] : process.platform === 'darwin' ? [
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
  ] : [
    '/usr/bin/google-chrome', '/usr/bin/chromium-browser', '/usr/bin/chromium', '/usr/bin/microsoft-edge',
  ];
  for (const c of sys) if (c && fs.existsSync(c)) return c;
  return null;
}

let browser;

// ---------- 通用页面操作 ----------
async function clickBtn(page, text) {
  await page.evaluate((t) => {
    const b = [...document.querySelectorAll('a,button')].filter((x) => x.offsetParent && x.textContent.trim() === t);
    if (b.length) b[b.length - 1].click();
  }, text);
}

/** 新版 MC(金蝶AI苍穹管理中心)的工具栏按钮是 span/div 渲染(kd-cq-toolbar-*),
 *  不是 a/button 标签, 旧版 clickBtn 找不到; 且新版组件(如生产确认弹窗按钮)
 *  对 evaluate 的合成 .click() 无响应, 必须用 locator 真实鼠标点击。 */
async function clickLeaf(page, text) {
  const esc = String(text).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const loc = page.locator('a,button,span,div').filter({ hasText: new RegExp('^\\s*' + esc + '\\s*$') });
  const n = await loc.count().catch(() => 0);
  if (!n) return false;
  await loc.nth(n - 1).click({ timeout: 6000 }).catch(() => { });
  return true;
}

async function clickBtn2(page, text) {
  // 先按旧版 a/button 找(合成点击, 兼容旧版界面), 新版界面回落到叶子元素真实点击
  const hit = await page.evaluate((t) => {
    const b = [...document.querySelectorAll('a,button')].filter((x) => x.offsetParent && x.textContent.trim() === t);
    if (b.length) { b[b.length - 1].click(); return true; }
    return false;
  }, text);
  if (!hit) await clickLeaf(page, text);
}

const DC_MODAL_SEL = /kd-cq-modal-body/;

async function findDcModal(page) {
  return page.evaluate(() => {
    const mods = [...document.querySelectorAll('div')].filter(
      (d) => d.offsetParent && /kd-cq-modal-body/.test((d.className || '').toString()) && (d.innerText || '').includes('使用状态')
    );
    return !!mods.length;
  });
}

/** 弹窗中的数据中心候选行: [{name, code, checked}] 与右侧"已选"名单 */
async function readDcModal(page) {
  return page.evaluate(() => {
    const mods = [...document.querySelectorAll('div')].filter(
      (d) => d.offsetParent && /kd-cq-modal-body/.test((d.className || '').toString()) && (d.innerText || '').includes('使用状态')
    );
    const root = mods[mods.length - 1];
    if (!root) return null;
    const dcs = [];
    [...root.querySelectorAll('tr')].forEach((tr) => {
      const tds = [...tr.querySelectorAll('td')];
      if (tds.length < 4) return;
      // 列: [checkbox, 序号, 名称, 编码, 使用状态]
      const name = (tds[2] ? tds[2].textContent : '').trim();
      const code = (tds[3] ? tds[3].textContent : '').trim();
      if (!name || name === '名称') return;
      const cb = tr.querySelector('input[type=checkbox]');
      dcs.push({ name, code, checked: cb ? cb.checked : false });
    });
    // 右侧"已选 (N)"下的名单
    const selected = [];
    const selHead = [...root.querySelectorAll('*')].find((e) => e.children.length === 0 && /^已选/.test(e.textContent.trim()));
    if (selHead) {
      let n = selHead.parentElement;
      for (let d = 0; d < 4 && n; d++) {
        const items = [...n.querySelectorAll('*')].filter(
          (e) => e.children.length === 0 && e !== selHead && e.textContent.trim() && e.textContent.trim() !== '清空'
        );
        for (const it of items) {
          const t = it.textContent.trim();
          if (t && !selected.includes(t)) selected.push(t);
        }
        if (selected.length) break;
        n = n.parentElement;
      }
    }
    return { dcs, selected };
  });
}

/** 打开"选择数据中心"弹窗; 环境没有该字段(单DC)时返回 false */
async function openDcModal(page) {
  const has = await page.evaluate(() =>
    !![...document.querySelectorAll('*')].find((e) => e.offsetParent && e.children.length === 0 && e.textContent.trim() === '选择数据中心')
  );
  if (!has) return false;
  await page.locator('.kd-cq-mulbasedata .kd-cq-trigger-icon').first().click();
  for (let i = 0; i < 10; i++) {
    await sleep(800);
    if (await findDcModal(page)) return true;
  }
  throw new Error('数据中心选择弹窗未能打开');
}

/** 查询模式: 读取数据中心候选与已选(不改任何东西) */
async function listDatacenters(page) {
  const opened = await openDcModal(page);
  if (!opened) return { multi: false, dcs: [], selected: [] };
  const data = await readDcModal(page);
  await page.keyboard.press('Escape');
  await sleep(1000);
  if (!data) throw new Error('数据中心弹窗内容读取失败');
  return { multi: true, dcs: data.dcs, selected: data.selected };
}

/** 在弹窗中把已选清空, 再勾选 targets, 点确定; 返回输入框最终值 */
async function applyDatacenters(page, targets) {
  await openDcModal(page);
  // 清空已选 —— 必须验证清干净了: MC 默认全选, 清空失败会导致"勾了3个实际全打"
  await page.evaluate(() => {
    const clear = [...document.querySelectorAll('a,button,span,div')].filter(
      (e) => e.offsetParent && e.children.length === 0 && e.textContent.trim() === '清空'
    );
    if (clear.length) clear[0].click();
  });
  await sleep(1200);
  // 验证+兜底: 仍勾选的行逐个取消勾选
  const cleared = await page.evaluate(() => {
    const mods = [...document.querySelectorAll('div')].filter(
      (d) => d.offsetParent && /kd-cq-modal-body/.test((d.className || '').toString()) && (d.innerText || '').includes('使用状态')
    );
    const root = mods[mods.length - 1];
    if (!root) return { ok: false, left: -1 };
    let left = 0;
    [...root.querySelectorAll('tr')].forEach((tr) => {
      const tds = [...tr.querySelectorAll('td')];
      if (tds.length < 4) return;
      const name = (tds[2] ? tds[2].textContent : '').trim();
      if (!name || name === '名称') return;
      const cb = tr.querySelector('input[type=checkbox]');
      if (cb && cb.checked) { cb.click(); left++; }
    });
    return { ok: left === 0, left };
  });
  if (!cleared.ok) {
    if (cleared.left < 0) throw new Error('数据中心弹窗内容读取失败(清空验证阶段)');
    await sleep(800);
    const again = await page.evaluate(() => {
      const mods = [...document.querySelectorAll('div')].filter(
        (d) => d.offsetParent && /kd-cq-modal-body/.test((d.className || '').toString()) && (d.innerText || '').includes('使用状态')
      );
      const root = mods[mods.length - 1];
      if (!root) return -1;
      let left = 0;
      [...root.querySelectorAll('tr')].forEach((tr) => {
        const tds = [...tr.querySelectorAll('td')];
        if (tds.length < 4) return;
        const name = (tds[2] ? tds[2].textContent : '').trim();
        if (!name || name === '名称') return;
        const cb = tr.querySelector('input[type=checkbox]');
        if (cb && cb.checked) left++;
      });
      return left;
    });
    if (again > 0) throw new Error(`数据中心清空失败: 仍有 ${again} 个默认勾选未去掉, 已中止(避免全量升级)`);
  }
  // 逐个勾选目标行
  const res = await page.evaluate((targets) => {
    const mods = [...document.querySelectorAll('div')].filter(
      (d) => d.offsetParent && /kd-cq-modal-body/.test((d.className || '').toString()) && (d.innerText || '').includes('使用状态')
    );
    const root = mods[mods.length - 1];
    if (!root) return { ok: false, missing: targets, available: [] };
    const missing = [...targets];
    const available = [];
    [...root.querySelectorAll('tr')].forEach((tr) => {
      const tds = [...tr.querySelectorAll('td')];
      if (tds.length < 4) return;
      const name = (tds[2] ? tds[2].textContent : '').trim();
      if (!name || name === '名称') return;
      available.push(name);
      const idx = missing.indexOf(name);
      if (idx >= 0) {
        const cb = tr.querySelector('input[type=checkbox]');
        if (cb && !cb.checked) cb.click();
        missing.splice(idx, 1);
      }
    });
    return { ok: missing.length === 0, missing, available };
  }, targets);
  if (!res.ok) {
    await page.keyboard.press('Escape').catch(() => { });
    throw new Error(`未找到数据中心: ${res.missing.join(',')} (可用: ${res.available.join(',')})`);
  }
  await sleep(800);
  // 确定(弹窗底部按钮)
  await page.evaluate(() => {
    const btns = [...document.querySelectorAll('a,button')].filter((b) => b.offsetParent && b.textContent.trim() === '确定');
    if (btns.length) btns[btns.length - 1].click();
  });
  await sleep(2000);
  const val = await page.evaluate(() => {
    const i = document.querySelector('.kd-cq-mulbasedata input');
    return i ? i.value : '';
  });
  return val;
}

/** 等待补丁列表出现数据行(最长 ms 毫秒) */
async function waitForRows(page, ms = 20000) {
  const t0 = Date.now();
  while (Date.now() - t0 < ms) {
    const ok = await page.evaluate(() =>
      [...document.querySelectorAll('*')].some((e) => e.children.length === 0 && /upgrade_dev/.test(e.textContent))
    );
    if (ok) return true;
    await sleep(1000);
  }
  return false;
}

/** 在补丁列表中选中包含 cloud 的行; 依次尝试 当前页签 -> 其他补丁 -> 大版本。
 *  anyRow=true 时(查询模式)找不到指定行就选任意一行。返回 'ok' | ''(失败) */
async function pickPatchRow(page, cloud, anyRow = false) {
  let err = '';
  for (const tab of [null, '其他补丁', '大版本']) {
    if (tab) {
      await page.evaluate((t) => {
        const el = [...document.querySelectorAll('span')].find((x) => x.textContent.trim() === t && x.offsetParent);
        if (el) el.click();
      }, tab);
    }
    await waitForRows(page, 15000);
    const r = await page.evaluate(({ cloud, anyRow }) => {
      const cells = [...document.querySelectorAll('*')].filter(
        (e) => e.children.length === 0 && e.textContent.includes(cloud) && e.textContent.includes('upgrade_dev')
      );
      let cell = cells[0];
      if (!cell && anyRow) {
        cell = [...document.querySelectorAll('*')].find((e) => e.children.length === 0 && /upgrade_dev/.test(e.textContent));
      }
      if (!cell) return '';
      let n = cell;
      while (n && !n.querySelector('input[type=radio]')) n = n.parentElement;
      if (!n) return '';
      n.querySelector('input[type=radio]').click();
      return 'ok';
    }, { cloud, anyRow });
    if (r === 'ok') return 'ok';
    err = `页签[${tab || '默认'}]未找到${anyRow ? '任何补丁行' : `「${cloud}」行`}`;
  }
  log('select', 60, err, false);
  return '';
}

// ---------- 登录(密码失效时自动 +1 重试; 全部失败则提示手动维护) ----------
/** 候选密码: 原密码 → 原密码数字部分 +1、+2 …(保留原位数, 如末尾 004 → 005) */
function pwdCandidates(base) {
  // 候选: 原密码 → 末尾数字 +1~+N → -1~-N(同事两边习惯都有; 数字不够减时跳过)
  const out = [{ pwd: base, note: '' }];
  const m = /^(.*?)(\d+)$/.exec(base || '');
  if (m) {
    const pre = m[1], num = parseInt(m[2], 10), w = m[2].length;
    for (let i = 1; i <= PWD_MAX; i++) out.push({ pwd: pre + String(num + i).padStart(w, '0'), note: '+' + i });
    for (let i = 1; i <= PWD_MAX; i++) {
      if (num - i < 0) break;
      out.push({ pwd: pre + String(num - i).padStart(w, '0'), note: '-' + i });
    }
  }
  return out;
}

/** aTrust 零信任隧道会休眠: 闲置一段时间后直连内网被 RESET, 浏览器访问一下才"醒"。
 *  这里自动重试唤醒(每次请求本身就有机会触发隧道重建), 免去手动开浏览器的步骤。 */
async function gotoWithWake(page, url) {
  const tries = 4, gap = 8000;
  for (let i = 1; i <= tries; i++) {
    try {
      await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
      return;
    } catch (e) {
      const reset = /ERR_CONNECTION_RESET|ERR_CONNECTION_TIMED_OUT|ERR_NETWORK_CHANGED/.test(String(e));
      if (!reset || i === tries) throw e;
      log('wake', 3, `内网隧道疑似休眠(第 ${i} 次被重置), ${Math.round(gap / 1000)}s 后自动重试唤醒…`);
      await sleep(gap);
    }
  }
}

/** 单次登录尝试; 成功返回 true */
async function tryLoginOnce(page, pwd) {
  await gotoWithWake(page, `${MC_URL}/login-mc.html`);
  await page.waitForSelector('#login-btn', { state: 'visible', timeout: 30000 });
  await sleep(800);
  await page.fill('#login-phone', MC_USER);
  await page.fill('#login-password input', pwd);
  await page.click('#login-btn');
  try {
    await page.waitForURL(/index\.html/, { timeout: 35000 });
    return true;
  } catch (e) {
    return false;
  }
}

/** 登录后 MC 首页可能弹「更改密码提醒」(数据库密码安全度不高, #dialogShow)和
 *  欢迎引导遮罩(#__kd_welcome)。这两个层 intercepts pointer events, 会挡住脚本
 *  点击「集群管理」等元素, 导致 40s 超时 -> 重登 -> 再超时 -> 任务失败。
 *  这个弹窗只是安全提示, 关掉不影响升级, 也没有需要保留的交互。
 *  做法: 直接把弹窗节点 + 它的遮罩层从 DOM 移除(最可靠, 组件不会被合成/真实点击骗过),
 *  并在 openUpgradeWizard 点击前再调一次(弹窗可能在登录后延迟出现)。
 *  仅移除"确认是密码提醒"的 dialogShow, 不碰数据中心选择/生产确认等正常弹窗。 */
async function dismissPopups(page) {
  const strip = () => page.evaluate(() => {
    // 欢迎引导层(纯装饰)一律移除
    document.querySelectorAll('#__kd_welcome').forEach((el) => el.remove());
    // 密码提醒弹窗: 连同它的全屏遮罩一起移除。dialogShow 外层通常还有一个
    // kd-cq 遮罩 div, 这里按文本定位到弹窗后, 把它和兄弟遮罩一并清掉。
    const dlgs = [...document.querySelectorAll('#dialogShow')].filter((d) =>
      /更改密码提醒|数据库密码|安全度不高|不再提醒/.test((d.innerText || ''))
    );
    for (const d of dlgs) {
      const parent = d.parentElement;
      d.remove();
      // 移除同级里可能是遮罩的兄弟节点(带 overlay/mask 类名或占满屏的 div)
      if (parent) {
        [...parent.children].forEach((sib) => {
          const cn = (sib.className || '').toString();
          if (/overlay|mask|modal-mask|wrap/i.test(cn)) sib.remove();
        });
      }
    }
    return dlgs.length;
  }).catch(() => 0);

  // 首轮立即清一次
  let n = await strip();
  if (n) log('popup', 13, `检测到「更改密码提醒」弹窗, 已自动移除(${n})`);
  // 弹窗有延迟渲染: 分别在 400/1200ms 再清, 确保它晚冒出来时也拦不住点击
  if (n) {
    await sleep(400);
    n = await strip();
    await sleep(800);
    n = await strip();
  }
  if (n) log('popup', 14, '密码提醒弹窗已关闭', true);
}

let CUR_PWD = MC_PWD;   // 当前生效的密码(可能被自动 +1 后更新)

async function mcLogin(page) {
  const cands = pwdCandidates(CUR_PWD);
  log('login', 5, `打开 MC 登录页 (${MC_URL})`);
  for (let i = 0; i < cands.length; i++) {
    const c = cands[i];
    const pwd = c.pwd;
    if (c.note) log('login', 6, `登录失败, 尝试密码 ${c.note} …`);
    const ok = await tryLoginOnce(page, pwd);
    if (ok) {
      CUR_PWD = pwd;
      // 回传服务端: 便于把有效密码写回维护表
      log('pwd', 11, c.note ? `原密码已失效, 自动 ${c.note} 后登录成功(${pwd})` : '密码有效', true, { pwd, auto: !!c.note });
      await sleep(2000);
      log('login', 12, '登录成功');
      // 登录后 MC 可能弹「更改密码提醒」等遮罩挡住后续点击, 先关掉(幂等, 没有则秒过)
      await dismissPopups(page);
      return;
    }
    if (i === cands.length - 1) {
      try { await page.screenshot({ path: path.join(MC_DIR_LOG, 'err_login_' + Date.now() + '.png') }); } catch (e2) { }
    }
  }
  throw new Error(`MC 登录失败: 已尝试 ${cands.length} 个密码(原密码 + 自动±1~±${PWD_MAX}), 请在「🔑 MC 密码」里手动维护密码后重试`);
}

// ---------- 进入集群管理并打开升级向导 ----------
async function openUpgradeWizard(page) {
  // 重登场景(会话被踢)也会到这里, 再兜底关一次弹窗
  await dismissPopups(page);
  // 点击前再清一次遮罩; 万一弹窗在最后一刻才渲染, 用 force 点击兜底, 不被拦截
  await page.evaluate(() => {
    document.querySelectorAll('#__kd_welcome').forEach((el) => el.remove());
    [...document.querySelectorAll('#dialogShow')].filter((d) => /更改密码提醒|数据库密码|不再提醒/.test(d.innerText || '')).forEach((d) => d.remove());
  }).catch(() => { });
  const clusterLink = page.getByText('集群管理', { exact: true }).first();
  await clusterLink.click({ timeout: 15000 }).catch(async () => {
    await dismissPopups(page);
    await clusterLink.click({ force: true, timeout: 15000 });
  });
  await page.waitForFunction(() => document.querySelectorAll('input[type=checkbox]').length >= 2, { timeout: 40000 });
  await sleep(1500);
  log('cluster', 20, '已进入集群管理');
  if (CLUSTER) {
    const row = page.locator('tr', { hasText: CLUSTER }).first();
    const cb = row.locator('input[type=checkbox]').first();
    if (await cb.count()) await cb.click().catch(() => page.locator('input[type=checkbox]').nth(1).click());
  } else {
    await page.locator('input[type=checkbox]').nth(1).click();
  }
  await sleep(1200);
  // 新版生产 MC 的「升级」是 kd-cq 工具栏按钮(span 渲染), 且点击后先弹
  // 「操作确认: 当前环境为生产环境, 是否确认升级?」(否/是), 点「是」才进向导。
  await clickBtn2(page, '升级');
  let opened = false;
  for (let i = 0; i < 2 && !opened; i++) {
    try {
      await page.waitForSelector('text=选择补丁包', { timeout: 20000 });
      opened = true;
    } catch (e) {
      // 生产确认弹窗: 在弹窗容器内真实点击「是」(合成 click 对新版弹窗无效)
      let confirmed = false;
      try {
        const mod = page.locator('div[class*="kd-cq-modal"]').filter({ hasText: '当前环境为生产环境' });
        if (await mod.count()) {
          await mod.locator('span,div,a,button').filter({ hasText: /^是$/ }).last().click({ timeout: 8000 });
          confirmed = true;
        }
      } catch (e2) { confirmed = false; }
      if (confirmed) {
        log('cluster', 22, '生产环境确认弹窗已确认(是)');
        continue;
      }
      if (i === 1) break;
      await clickBtn2(page, '升级').catch(() => { });
    }
  }
  if (!opened) throw new Error('升级向导未能打开');
}

// ---------- 主流程 ----------
async function main() {
  if (LISTDC && !CLOUD) { log('error', 0, '缺少 --cloud 参数', false); process.exit(2); }
  if (!LISTDC && (!PATCH || !fs.existsSync(PATCH))) { log('error', 0, `补丁文件不存在: ${PATCH}`, false); process.exit(2); }
  if (!LISTDC && !CLOUD) { log('error', 0, '缺少 --cloud 参数', false); process.exit(2); }

  // --no-proxy-server: MC 全部是内网地址, 强制不走系统/本地代理(否则可能 ERR_CONNECTION_RESET)
  const launchOpts = { headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage', '--no-proxy-server'] };
  const exe = findChrome();
  if (exe) launchOpts.executablePath = exe;
  try {
    browser = await chromium.launch(launchOpts);
  } catch (e) {
    if (!exe) {
      throw new Error('本机没有可用的 Chrome/Edge 浏览器: 安装 Chrome 或 Edge 即可, 或设置环境变量 MC_CHROME 指向浏览器 exe。原始错误: ' + String(e).slice(0, 150));
    }
    throw e;
  }
  const ctx = await browser.newContext({ viewport: { width: 1680, height: 1050 } });
  const page = await ctx.newPage();
  page.setDefaultTimeout(40000);
  const stopAt = (s) => STOP === s;

  // 收集页面通知(用于判断上传结果)
  let notices = [];
  page.on('response', async (r) => {
    if (r.url().includes('batchInvokeAction')) {
      try {
        const t = await r.text();
        const m = t.match(/"content":"([^"]{4,200})"/g) || [];
        for (const x of m) notices.push(x.replace(/"content":"|"$/g, ''));
      } catch (e) { }
    }
  });

  // ---------- 1. 登录(失败自动重试一次) ----------
  await mcLogin(page);
  if (stopAt('login')) return;

  // ---------- 2. 进入集群管理并打开升级向导 ----------
  // 会话偶发被踢(点击时被重定向回登录页) => 自动重新登录再重试一次
  let clusterDone = false;
  for (let attempt = 1; attempt <= 2 && !clusterDone; attempt++) {
    try {
      await openUpgradeWizard(page);
      clusterDone = true;
    } catch (e) {
      if (attempt === 2) throw e;
      log('cluster', 18, `进入升级向导失败(${String(e).slice(0, 80)}), 尝试重新登录后重试…`, false);
      await mcLogin(page);
    }
  }
  await sleep(3000);
  log('wizard', 30, '升级向导已打开(选择补丁包)');
  if (stopAt('cluster') || stopAt('wizard')) return;

  // ---------- 3. listdc 模式: 选一行补丁进入选项页, 读取数据中心后退出 ----------
  if (LISTDC) {
    // 优先选该云的行; 补丁列表为空/无该云时选任意一行(数据中心列表与补丁无关)
    const picked = await pickPatchRow(page, CLOUD, true);
    if (!picked) throw new Error('补丁列表为空, 无法进入升级选项页查询数据中心');
    await sleep(1500);
    await clickBtn2(page, '下一步');
    await page.waitForSelector('text=升级选项', { timeout: 40000 });
    await sleep(3000);
    const dc = await listDatacenters(page);
    log('dc', 100, dc.multi ? `共 ${dc.dcs.length} 个数据中心` : '该环境仅 1 个数据中心(无需选择)', true, dc);
    return;
  }

  // ---------- 4. 上传补丁 ----------
  log('upload', 34, `上传补丁: ${path.basename(PATCH)}`);
  notices = [];
  await page.evaluate(() => {
    const a = [...document.querySelectorAll('a')].find((x) => x.textContent.trim() === '补丁上传' && x.offsetParent);
    if (a) a.click();
  });
  await page.waitForSelector('input[type=file][accept=".zip"]', { state: 'attached', timeout: 20000 });
  await sleep(1200);
  await page.locator('input[type=file][accept=".zip"]').last().setInputFiles(PATCH);
  let uploadMsg = '';
  for (let i = 0; i < 40; i++) {
    await sleep(1000);
    const hit = notices.find((n) => /上传升级包|上传成功|失败/.test(n));
    if (hit) { uploadMsg = hit; break; }
  }
  if (/失败/.test(uploadMsg)) {
    log('upload', 34, `上传失败: ${uploadMsg}`, false);
    throw new Error(uploadMsg);
  }
  log('upload', 45, uploadMsg ? `上传完成: ${uploadMsg}` : '上传完成(未捕获到通知)');
  if (stopAt('upload')) return;
  // 关闭上传对话框(Esc, 不影响向导)
  await page.keyboard.press('Escape');
  await sleep(2000);

  // ---------- 5. 选中该云最新上传的补丁行 ----------
  log('select', 55, `在补丁列表中定位 [${CLOUD}] 的补丁`);
  // 上传后列表刷新需要时间, pickPatchRow 内部会轮询等待
  const picked = await pickPatchRow(page, CLOUD, false);
  if (!picked) {
    log('select', 62, `补丁列表中未找到「${CLOUD}」的补丁行`, false);
    throw new Error('未找到补丁行: ' + CLOUD);
  }
  await sleep(1800);
  log('select', 62, '已选中补丁行');

  // ---------- 6. 下一步 -> 升级选项 ----------
  await clickBtn2(page, '下一步');
  await page.waitForSelector('text=升级选项', { timeout: 40000 });
  // 关键: "升级选项"字样可能是页面框架/加载占位文字, 出现≠选项控件已渲染。
  // 必须等真实的首个选项("执行应用仓库升级")checkbox 出现, 否则下面所有 checkbox 匹配全空 →
  // setResult=(未匹配到选项) → 数据中心误判"仅1个" → 点执行升级不生效 → 监控循环空等到超时。
  // (2026-12-16 mc21 供应链云生产升级实测踩坑, 前两项 mc19/mc20 正常)
  let optionsReady = false;
  for (let r = 0; r < 12; r++) {   // 最多等 12×2s=24s
    optionsReady = await page.evaluate(() =>
      [...document.querySelectorAll('input[type=checkbox]')].some((c) => {
        if (!c.offsetParent) return false;
        let n = c.parentElement;
        for (let d = 0; d < 6 && n; d++) {
          if ((n.innerText || '').replace(/\s+/g, ' ').includes('执行应用仓库升级')) return true;
          n = n.parentElement;
        }
        return false;
      })
    ).catch(() => false);
    if (optionsReady) break;
    await sleep(2000);
  }
  if (!optionsReady) {
    throw new Error('升级选项页等待24秒仍未渲染出选项控件, 已中止避免空等卡死 —— 请到 MC 页面确认后重跑该项');
  }
  await sleep(1200);
  log('options', 68, '已到升级选项页(选项控件已就绪)');
  if (stopAt('options')) return;

  // 按规则设置升级选项: 三个「跟随补丁」选项按 --meta/--java 推默认, --opts 传入的值优先
  const wanted = {
    '执行应用仓库升级': OPTS['执行应用仓库升级'] !== undefined ? !!OPTS['执行应用仓库升级'] : JAVA,
    '执行数据中心升级': OPTS['执行数据中心升级'] !== undefined ? !!OPTS['执行数据中心升级'] : META,
    '执行元数据重建': OPTS['执行元数据重建'] !== undefined ? !!OPTS['执行元数据重建'] : META,
    '执行静态资源升级': !!OPTS['执行静态资源升级'],
    'jar包热部署': !!OPTS['jar包热部署'],
    '忽略数据中心升级阶段失败': !!OPTS['忽略数据中心升级阶段失败'],
    '升级前进行合法性校验': !!OPTS['升级前进行合法性校验'],
    '脚本拆分升级': !!OPTS['脚本拆分升级'],
  };
  // 选项设置带重试: 即使控件刚出现也可能还在局部刷新, 一次匹配不到就等 2s 重来, 最多 5 次。
  // 仍匹配不到则直接抛错快速失败(退出码1), 让批量把该项记失败并继续后面的 —— 不再空等 25 分钟。
  let setResult = [];
  for (let attempt = 0; attempt < 5; attempt++) {
    setResult = await page.evaluate((wanted) => {
      const out = [];
      [...document.querySelectorAll('input[type=checkbox]')].forEach((c) => {
        if (!c.offsetParent) return;
        let label = '';
        let n = c.parentElement;
        for (let d = 0; d < 6 && n; d++) {
          const t = (n.innerText || '').replace(/\s+/g, ' ').trim();
          if (t && t.length <= 40) { label = t; break; }
          n = n.parentElement;
        }
        const key = Object.keys(wanted).find((k) => label.includes(k));
        if (key) {
          if (c.checked !== wanted[key]) c.click();
          out.push(key + '=' + wanted[key]);
        }
      });
      return out;
    }, wanted);
    if (setResult.length) break;
    await sleep(2000);
  }
  if (!setResult.length) {
    throw new Error('升级选项页始终未匹配到任何选项(已重试5次), 已中止避免空等卡死 —— 请到 MC 页面确认后重跑该项');
  }
  await sleep(1500);
  log('options', 72, '升级选项已设置: ' + setResult.join('; '));
  if (stopAt('options2')) return;

  // ---------- 6.5 数据中心选择(多 DC 环境) ----------
  const hasDcField = await page.evaluate(() =>
    !![...document.querySelectorAll('*')].find((e) => e.offsetParent && e.children.length === 0 && e.textContent.trim() === '选择数据中心')
  );
  if (hasDcField && TARGETS.length) {
    log('dc', 76, `选择数据中心: ${TARGETS.join(', ')}`);
    const val = await applyDatacenters(page, TARGETS);
    log('dc', 78, `数据中心已设置: ${val || '(读取值失败, 请看后续确认列表)'}`);
  } else if (hasDcField) {
    log('dc', 76, '保持 MC 默认数据中心选择(全部)', true, { warning: true });
  } else {
    log('dc', 76, '该环境仅 1 个数据中心, 无需选择');
  }

  // ---------- 7. 下一步 -> 数据中心确认 ----------
  await clickBtn2(page, '下一步');
  await sleep(2500);
  const hasConfirm = await page.evaluate(() => document.body.innerText.includes('以下数据中心将会进行升级'));
  if (hasConfirm) {
    const confirmList = await page.evaluate(() => {
      const el = [...document.querySelectorAll('*')].find((e) => e.children.length === 0 && e.textContent.includes('以下数据中心将会进行升级'));
      let n = el;
      for (let d = 0; d < 6 && n; d++) {
        const items = [...n.querySelectorAll('*')].filter(
          (c) => c.children.length === 0 && /^\d+、/.test(c.textContent.trim())
        );
        if (items.length) return items.map((i) => i.textContent.trim());
        n = n.parentElement;
      }
      return [];
    });
    if (MODE !== 'full') {
      log('verify', 92, `已到最终确认点(将升级: ${confirmList.join(' / ') || '见MC页面'}), 按要求未执行。--mode full 可自动执行`, true, { confirmed: confirmList });
      return;
    }
    // 安全拦截: 指定了目标数据中心时, 确认列表必须与之一致 —— 多一个都拒绝执行
    // 注意: 确认页多数据中心时整串文本在一个节点里(带换行和 1、2、3、 序号), 必须按行拆开归一化
    if (TARGETS.length && confirmList.length) {
      const names = confirmList
        .flatMap((s) => String(s).split(/[\n\r；;]+/))
        .map((s) => s.replace(/^\s*\d+\s*、\s*/, '').trim())
        .filter(Boolean);
      const want = new Set(TARGETS);
      const extra = names.filter((n) => !want.has(n));
      if (extra.length) {
        throw new Error(`安全拦截: 即将升级的数据中心超出指定范围! 指定=[${TARGETS.join(',')}] 实际=[${names.join(',')}] —— 已中止, 未执行任何升级`);
      }
      log('verify', 85, `数据中心核对通过: 确认列表与指定范围一致(${names.join(', ')})`);
    }
    await clickBtn2(page, '确定');
    {
      const names = confirmList
        .flatMap((s) => String(s).split(/[\n\r；;]+/))
        .map((s) => s.replace(/^\s*\d+\s*、\s*/, '').trim())
        .filter(Boolean);
      log('verify', 85, `已确认数据中心升级(${names.join('、') || '默认'})`);
    }
    await sleep(2000);
  }

  // ---------- 8. 校验/执行监控 ----------
  // 注意: 重复升级场景下 MC 会在风险确认后自动执行升级; 新补丁场景会出现"执行升级"按钮
  let last = '';
  let executed = false;
  for (let i = 0; i < 300; i++) {
    await sleep(5000);
    const st = await page.evaluate(() => {
      const t = document.body.innerText;
      let risk = false;
      // 新版 MC 按钮可能是 span/div(kd-cq), 叶子元素精确文本匹配
      const leaf = (txt) => [...document.querySelectorAll('a,button,span,div')]
        .filter((b) => b.offsetParent && b.children.length === 0 && (b.textContent || '').trim() === txt);
      const rbtn = leaf('继续升级');
      if (rbtn.length) { rbtn[rbtn.length - 1].click(); risk = true; }
      const hasExecBtn = leaf('执行升级').length > 0;
      return {
        risk, hasExecBtn,
        done: /升级完毕|升级成功/.test(t),
        failed: /升级失败/.test(t),
        tail: t.slice(-450).replace(/\s+/g, ' '),
      };
    });
    if (st.risk && !executed) { log('upgrade', 90, '环境已含同版本或更高补丁, 已选择继续升级', true, { warning: true }); }
    if (st.hasExecBtn && !executed) {
      await clickBtn2(page, '执行升级');
      executed = true;
      log('upgrade', 92, '已点击执行升级');
      continue;
    }
    if (st.tail !== last) { log('upgrade', executed ? 96 : 92, st.tail.slice(-160)); last = st.tail; }
    if (st.done) { log('upgrade', 100, '升级完成 ✓', true); return; }
    if (st.failed) { log('upgrade', 96, '升级失败: ' + st.tail.slice(-200), false); return; }
  }
  log('upgrade', 96, '升级仍在进行(脚本超时退出, 请到 MC 页面查看)', true);
}

main()
  .then(async () => { if (browser) await browser.close(); process.exit(0); })
  .catch(async (e) => {
    log('error', 0, String(e && e.message ? e.message : e), false);
    if (browser) await browser.close().catch(() => { });
    process.exit(1);
  });
