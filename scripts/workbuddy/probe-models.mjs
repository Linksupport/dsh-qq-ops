#!/usr/bin/env node
/**
 * 批量探测上游模型的可用性。
 *
 * 为什么需要这个
 * ==============
 * 上游模型会**不定期下架**，但客户端看到的错误长这样：
 *
 *   HTTP 400  code=11102  "model [xxx] service info not found"
 *   HTTP 429  code=6020   "queue.waiting.title"
 *
 * 前者容易被误读成"账号被封了"或"反代挂了"，实际只是那个模型没了。
 * 后者是排队 —— 换个模型或等一会儿就好了。
 *
 * 这两个都是**单模型**问题，不影响账号整体可用性。但没有工具的话，
 * 你没法快速分辨"是账号挂了"还是"这个模型挂了"。
 *
 * 用法
 * ====
 *   node probe-models.mjs --base https://example.com --token "$TOKEN"
 *   node probe-models.mjs --base ... --token ... --models a,b,c
 *   node probe-models.mjs --base ... --token ... --concurrency 4
 *
 * 输出
 * ====
 *   ✅ 可用      模型正常返回内容
 *   ⚠️  空响应   请求成功但没有内容（可能是 max_tokens 太小）
 *   ❌ 不存在    service info not found
 *   ⏳ 排队      queue.waiting
 *   ❓ 其它      打印状态码和消息
 */

import crypto from 'node:crypto';

// ── 参数 ─────────────────────────────────────────────────────────────────
function arg(name, fallback = '') {
  const i = process.argv.indexOf(name);
  return i >= 0 && process.argv[i + 1] ? process.argv[i + 1] : fallback;
}

const BASE = arg('--base').replace(/\/+$/, '');
const API_PATH = arg('--path', '/v2/chat/completions');
const TOKEN = arg('--token') || process.env.PROBE_TOKEN || '';
const MODELS = arg('--models').split(',').map((s) => s.trim()).filter(Boolean);
const CONCURRENCY = Math.max(1, Number(arg('--concurrency', '3')));
const TIMEOUT_MS = Number(arg('--timeout', '30000'));

if (!BASE || !TOKEN) {
  console.error('用法: node probe-models.mjs --base <URL> --token <TOKEN> [--models a,b,c]');
  process.exit(1);
}

/**
 * 构造请求头。
 *
 * 大多数"看起来像 OpenAI"的网关都有自己的一套必需头。缺了会被拒（400/11128），
 * 而错误消息往往只说"请求不合法"，不告诉你缺哪个。
 *
 * 这里放的是常见集合，按自己的网关调整。
 */
function headers(model) {
  const sessionId = crypto.randomUUID().replace(/-/g, '');
  const msgId = crypto.createHash('sha1')
    .update(sessionId + ':' + Date.now()).digest('hex').slice(0, 32);
  const h = {
    Authorization: `Bearer ${TOKEN}`,
    Accept: 'text/event-stream',
    'Content-Type': 'application/json',
    'X-Product': 'SaaS',
    'X-Agent-Purpose': 'conversation',
    'X-Agent-Intent': 'craft',
    'X-Agent-Runtime': 'local-agent',
    'X-Session-ID': sessionId,
    'X-Model-ID': model,
    'X-Conversation-ID': sessionId,
    'X-Conversation-Message-ID': msgId,
    'X-Conversation-Request-ID': msgId,
    'X-Request-ID': msgId,
  };
  const optional = {
    'X-Domain': arg('--domain', ''),
    'X-Product-Code': arg('--product-code', ''),
    'X-IDE-Name': arg('--ide', ''),
    'X-IDE-Type': arg('--ide', ''),
    'X-IDE-Version': arg('--ide-version', ''),
    'User-Agent': arg('--ua', ''),
  };
  for (const [k, v] of Object.entries(optional)) {
    if (v) h[k] = v;
  }
  return h;
}

/**
 * 探测单个模型。
 *
 * 用 stream:true 是有原因的：有些网关**不支持非流式**，会回
 * `11101 Non-stream chat request is currently not supported`。
 * 用流式能避免这类误判。
 */
async function probe(model) {
  const t0 = Date.now();
  try {
    const r = await fetch(`${BASE}${API_PATH}`, {
      method: 'POST',
      headers: headers(model),
      body: JSON.stringify({
        model,
        messages: [{ role: 'user', content: 'hi' }],
        stream: true,
        max_tokens: 8,
      }),
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });

    const text = await r.text();
    const ms = Date.now() - t0;

    if (!r.ok) {
      let code = '', msg = text.slice(0, 100);
      try {
        const j = JSON.parse(text);
        code = j.code ?? '';
        msg = j.msg ?? j.message ?? msg;
      } catch { /* 非 JSON，用原文 */ }

      if (String(code) === '11102' || /service info not found/i.test(msg)) {
        return { model, state: 'missing', ms, detail: '模型不存在' };
      }
      if (String(code) === '6020' || /queue\.waiting|排队/i.test(msg)) {
        return { model, state: 'queued', ms, detail: '排队中' };
      }
      return { model, state: 'error', ms, detail: `HTTP ${r.status} code=${code} ${msg}` };
    }

    // 流式响应里找有没有真的产生内容
    let got = false;
    for (const line of text.split('\n')) {
      const s = line.trim();
      if (!s.startsWith('data:')) continue;
      const payload = s.slice(5).trim();
      if (payload === '[DONE]') break;
      try {
        const j = JSON.parse(payload);
        const delta = j?.choices?.[0]?.delta;
        if (delta?.content || delta?.reasoning_content) { got = true; break; }
      } catch { /* 跳过无法解析的行 */ }
    }
    return got
      ? { model, state: 'ok', ms, detail: '正常' }
      : { model, state: 'empty', ms, detail: '返回 200 但无内容' };
  } catch (e) {
    return { model, state: 'error', ms: Date.now() - t0, detail: e.message };
  }
}

const ICON = {
  ok: '✅',
  empty: '⚠️ ',
  missing: '❌',
  queued: '⏳',
  error: '❓',
};

/**
 * 并发池：控制同时在跑的请求数。
 *
 * 为什么要限制：上游通常有频率限制（每分钟/每小时）。并发打太猛
 * 会把整批都打成 429，得到一个"全都不行"的错误结论。
 */
async function pool(items, limit, fn) {
  const results = new Array(items.length);
  let cursor = 0;
  const workers = Array.from({ length: Math.min(limit, items.length) }, async () => {
    while (true) {
      const i = cursor++;
      if (i >= items.length) return;
      results[i] = await fn(items[i]);
    }
  });
  await Promise.all(workers);
  return results;
}

// ── 主流程 ───────────────────────────────────────────────────────────────
const models = MODELS.length ? MODELS : [];
if (!models.length) {
  console.error('必须用 --models 指定要探测的模型（用逗号分隔）');
  process.exit(1);
}

console.log(`探测 ${models.length} 个模型（并发 ${CONCURRENCY}）\n`);
const results = await pool(models, CONCURRENCY, probe);

for (const r of results) {
  const icon = ICON[r.state] ?? '?';
  console.log(`  ${icon} ${r.model.padEnd(28)} ${String(r.ms).padStart(6)}ms  ${r.detail}`);
}

const count = (s) => results.filter((r) => r.state === s).length;
console.log('');
console.log(`可用 ${count('ok')}/${results.length}` +
  (count('missing') ? `  不存在 ${count('missing')}` : '') +
  (count('queued') ? `  排队 ${count('queued')}` : '') +
  (count('error') ? `  错误 ${count('error')}` : ''));
