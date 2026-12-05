#!/usr/bin/env node
/**
 * 代理节点批量测速与诊断。
 *
 * 为什么需要这个
 * ==============
 * "节点测速超时"和"节点根本不通"是两件不同的事，但客户端通常只显示两种状态：
 * 能用 / 不能用。于是很容易得出错误结论。
 *
 * 实测遇到过三种"看起来一样、实际完全不同"的情况：
 *
 *   ① HTTP 503 "An error occurred in the delay test"
 *      → 服务器活着，那个出口的后端挂了。**订阅更新救不了**，只能等或换节点。
 *
 *   ② TCP 端口能连上，但代理握手失败
 *      → 端口开放 ≠ 服务可用。TCP 探测会给出假阳性。
 *
 *   ③ 所有请求都 401
 *      → 不是节点问题，是**管理器 API 的 secret 变了**。
 *        这时候你会以为"所有节点都挂了"，实际一个都没挂。
 *
 * 这个脚本把这三件事分开报，不混在一起。
 *
 * 用法
 * ====
 *   node node-delay.mjs --api http://127.0.0.1:9090 --secret xxx
 *   node node-delay.mjs --api ... --secret ... --filter 日本
 *   node node-delay.mjs --api ... --secret ... --test-url http://www.gstatic.com/generate_204
 *
 * 环境变量与配置文件（优先级：命令行参数 > 环境变量 > config/clash.json）：
 *   CLASH_API / CLASH_SECRET
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

function loadClashConfig() {
  const dir = path.dirname(fileURLToPath(import.meta.url));
  const cfgPath = path.resolve(dir, '..', '..', 'config', 'clash.json');
  if (!fs.existsSync(cfgPath)) return {};
  try {
    return JSON.parse(fs.readFileSync(cfgPath, 'utf8').replace(/^\uFEFF/, ''));
  } catch {
    return {};
  }
}

const CFG = loadClashConfig();

// ── 参数 ─────────────────────────────────────────────────────────────────
function arg(name, fallback = '') {
  const i = process.argv.indexOf(name);
  return i >= 0 && process.argv[i + 1] ? process.argv[i + 1] : fallback;
}

const API = (arg('--api') || process.env.CLASH_API || CFG.api || 'http://127.0.0.1:9090').replace(/\/+$/, '');
const SECRET = arg('--secret') || process.env.CLASH_SECRET || CFG.secret || '';
const FILTER = arg('--filter');
const TEST_URL = arg('--test-url') || CFG.test_url || 'http://www.gstatic.com/generate_204';
const TIMEOUT = Number(arg('--timeout') || CFG.timeout_ms || 5000);

const H = SECRET ? { Authorization: `Bearer ${SECRET}` } : {};

/**
 * 先验证 API 本身可用。
 *
 * 这一步单独做，是因为"API 认证失败"会产生一个非常有误导性的现象：
 * 每个节点的测速都报错，看起来像"所有节点全挂了"。
 * 先确认 API 通，才能把节点问题和认证问题分开。
 */
async function checkApi() {
  try {
    const r = await fetch(`${API}/configs`, { headers: H, signal: AbortSignal.timeout(8000) });
    if (r.status === 401) {
      return { ok: false, reason: 'API 返回 401 —— secret 不对（这不是节点的问题）' };
    }
    if (!r.ok) {
      return { ok: false, reason: `API 返回 HTTP ${r.status}` };
    }
    const j = await r.json();
    return { ok: true, mode: j.mode, mixedPort: j['mixed-port'] };
  } catch (e) {
    return { ok: false, reason: `连不上 API: ${e.message}` };
  }
}

async function getProxies() {
  const r = await fetch(`${API}/proxies`, { headers: H, signal: AbortSignal.timeout(10000) });
  if (!r.ok) throw new Error(`/proxies HTTP ${r.status}`);
  return (await r.json()).proxies;
}

const NODE_TYPES = new Set(['Trojan', 'Shadowsocks', 'Vmess', 'Vless', 'Socks5', 'Http', 'Snell', 'WireGuard']);

/**
 * 单节点测速。
 *
 * 返回结构化结果，把"超时"和"服务端错误"分开：
 *   · ok       拿到了延迟数值
 *   · timeout  客户端超时（可能是节点慢，也可能是网络问题）
 *   · server   服务端明确报错（503 = 出口后端故障）
 *   · auth     401（API 认证问题，不是节点问题）
 */
async function delay(name) {
  const url = `${API}/proxies/${encodeURIComponent(name)}/delay`
    + `?timeout=${TIMEOUT}&url=${encodeURIComponent(TEST_URL)}`;
  const t0 = Date.now();
  try {
    const r = await fetch(url, { headers: H, signal: AbortSignal.timeout(TIMEOUT + 10000) });
    const body = await r.text();
    const ms = Date.now() - t0;

    if (r.status === 401) return { state: 'auth', ms, detail: 'API secret 无效' };
    if (!r.ok) {
      let msg = body.slice(0, 80);
      try { msg = JSON.parse(body).message ?? msg; } catch { /* 保持原文 */ }
      return { state: 'server', ms, detail: `HTTP ${r.status} ${msg}` };
    }
    try {
      const j = JSON.parse(body);
      if (typeof j.delay === 'number') return { state: 'ok', ms, delay: j.delay, mean: j.meanDelay };
      return { state: 'server', ms, detail: body.slice(0, 80) };
    } catch {
      return { state: 'server', ms, detail: '响应不是 JSON' };
    }
  } catch (e) {
    return { state: 'timeout', ms: Date.now() - t0, detail: e.message };
  }
}

/**
 * 并发池。
 *
 * 为什么限并发：测几百个节点全并开会把管理器打挂，
 * 而且本机 socket 也扛不住。
 */
async function pool(items, limit, fn) {
  const out = new Array(items.length);
  let cursor = 0;
  const workers = Array.from({ length: Math.min(limit, items.length) }, async () => {
    while (true) {
      const i = cursor++;
      if (i >= items.length) return;
      out[i] = await fn(items[i]);
    }
  });
  await Promise.all(workers);
  return out;
}

// ── 主流程 ───────────────────────────────────────────────────────────────
const api = await checkApi();
if (!api.ok) {
  console.error(`❌ ${api.reason}`);
  console.error('');
  console.error('排查顺序：');
  console.error('  1. 管理器在跑吗？');
  console.error('  2. secret 是不是变了？（改过配置/换版本会变）');
  console.error('  3. 端口对不对？');
  process.exit(1);
}

console.log(`API 正常  模式=${api.mode}  混合端口=${api.mixedPort}\n`);

const proxies = await getProxies();
const selector = proxies.GLOBAL;
if (selector) {
  console.log(`当前选择：${selector.now}\n`);
}

let names = Object.entries(proxies)
  .filter(([, v]) => NODE_TYPES.has(v.type))
  .map(([k]) => k);

if (FILTER) {
  names = names.filter((n) => n.includes(FILTER));
}

if (!names.length) {
  console.log('没有匹配的节点');
  process.exit(0);
}

console.log(`测速 ${names.length} 个节点…\n`);
const results = await pool(names, 4, async (n) => ({ name: n, ...(await delay(n)) }));

const ICON = { ok: '✅', timeout: '⏱️', server: '❌', auth: '🔑' };
const grouped = { ok: [], timeout: [], server: [], auth: [] };

for (const r of results) {
  const icon = ICON[r.state] ?? '?';
  const val = r.state === 'ok' ? `${String(r.delay).padStart(5)} ms` : r.detail;
  console.log(`  ${icon} ${r.name.padEnd(30)} ${val}`);
  grouped[r.state].push(r);
}

console.log('');
console.log(`可用 ${grouped.ok.length}/${results.length}`);

if (grouped.server.length) {
  console.log('');
  console.log('⚠️ 下面这些是**服务端明确报错**，不是你这边的问题：');
  for (const r of grouped.server) console.log(`   ${r.name}  ${r.detail}`);
  console.log('   订阅更新通常救不了这类故障，需要等服务端修或换线路。');
}

if (grouped.ok.length) {
  console.log('');
  console.log('最快的几个：');
  [...grouped.ok]
    .sort((a, b) => a.delay - b.delay)
    .slice(0, 5)
    .forEach((r) => console.log(`   ${String(r.delay).padStart(5)} ms  ${r.name}`));
}
