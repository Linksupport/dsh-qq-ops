# 模型可用性探测

## 为什么单独写一个

上游模型会**不定期下架**，但客户端给出的错误信息很容易误导：

```
HTTP 400  code=11102  "model [hy4-preview-x] service info not found"
HTTP 429  code=6020   "queue.waiting.title"
```

第一个很容易被读成"账号被封"或"反代挂了"。
实际只是**那个模型被下架了** —— 账号好好的，别的模型都能用。

没有工具的话，你没法快速区分：

- 账号整体不可用
- 只有这个模型不可用
- 只是排队

这三件事的应对方式完全不同。

---

## 错误码对照

实测整理（不同上游可能有差异，以实际为准）：

| 码 | 含义 | 是不是账号问题 |
|---|---|---|
| `11102` | 模型不存在 / 已下架 | ❌ 不是 |
| `11101` | 请求不合法（常见：用了非流式） | ❌ 不是 |
| `6020` | 排队中 | ❌ 不是，等一会儿 |
| `6004` | 频率超限 | ❌ 不是，降速 |
| `11128` | 缺少必需的头 | ❌ 不是 |
| HTTP 401 | 令牌过期/无效 | ✅ 是 |
| HTTP 403 | 被禁 | ✅ 可能是 |

**只有 401/403 才值得怀疑账号本身。**

---

## 踩过的坑：非流式请求被拒

一开始用 `stream: false` 发探测请求，结果**所有模型**都返回：

```
HTTP 400  code=11101  "Non-stream chat request is currently not supported"
```

看起来像"所有模型都挂了"。

实际是：**这个网关不支持非流式**。

改成 `stream: true` 之后全部正常。

**教训**：探测脚本要和正式客户端用**同样的请求形态**，否则你测的不是同一个东西。

```javascript
// ❌ 会得到假的"全挂"结论
{ model, messages, stream: false }

// ✅
{ model, messages, stream: true, max_tokens: 8 }
```

---

## 必需的头

大多数"看起来像 OpenAI"的网关都有一套自己的必需头。缺了会被拒，
但错误消息只说"请求不合法"，不告诉你缺哪个。

常见的（按猜测难度排）：

```javascript
{
  'X-Domain':        '网关的域名',        // 有些必须和实际域名一致
  'X-Product':       'SaaS',
  'X-Product-Code':  '产品代号',
  'X-Agent-Purpose': 'conversation',
  'X-Agent-Intent':  'craft',
  'X-Agent-Runtime': 'local-agent',
  'X-IDE-Name':      '客户端名',
  'X-IDE-Version':   '版本号',
  'User-Agent':      '和官方客户端一致',
  'X-Session-ID':    '有意义的会话标识',
  'X-Model-ID':      '模型名',
  'X-Conversation-ID':          '会话标识',
  'X-Conversation-Message-ID':  '消息标识（稳定，重试时不变）',
  'X-Request-ID':               '同上',
}
```

### 关于那些 ID 头

两个细节值得单独说：

**① `X-Request-ID` 要在重试时保持不变**

用随机 UUID 的话，网关会认为每次重试都是一个**新消息**，
于是重复计费、重复建会话。

正确做法：从"正在回复哪条消息"派生。

```javascript
const msgId = crypto.createHash('sha1')
  .update(`${sessionId}:${index}:${messages.length}:${lastUserText}`)
  .digest('hex').slice(0, 32);
```

`index` 和 `messages.length` 都要算进去 —— 否则两条内容相同的
"继续"会拿到同一个 ID，挤在同一个会话槽里。

**② `X-Agent-Intent` 影响行为**

官方客户端默认是 `craft`（"去做事"）。
省略的话由服务端自己决定，实测差别明显：
带 `craft` 时是真在动手，不带时倾向于只叙述不动手。

---

## 并发控制

别一次把所有模型都打出去。

```javascript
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
```

并发 4-5 比较稳。打太猛会把整批都打成 429，
然后你得到一个"全都不行"的错误结论 —— **和真实情况完全相反**。

---

## 探测结果怎么读

```
✅ 可用       拿到了内容
⚠️  空响应    200 但没内容（max_tokens 太小 / 模型话少）
❌ 不存在    service info not found → 下架了，换个模型
⏳ 排队      queue.waiting → 等一会儿
❓ 其它      打印状态码和消息
```

**空响应不一定是坏事。** 探测时 `max_tokens` 只有 4-8，
有些模型第一个 chunk 是 reasoning、正文在后面，就会被判成"空"。

要更准的话，看有没有任何 delta（含 reasoning_content），而不只是 content：

```javascript
if (j?.choices?.[0]?.delta?.content) got = true;
// 也接受只有 reasoning 的：
if (j?.choices?.[0]?.delta?.reasoning_content) got = true;
```

---

## 一次真实探测

```
探测 25 个模型（并发 3）

  ❌ hy4-preview-x          298ms  HTTP 400 code=11102 model [hy4-preview-x] service info not found
  ✅ glm-5.3               5044ms  正常
  ✅ glm-5.3-flash         1462ms  返回 200 但无内容
  ✅ glm-5.2               1539ms  正常
  ❌ glm-5.0                130ms  HTTP 400 code=11102 ...
  ...
  ✅ deepseek-v4.1-flash    648ms  正常
  ✅ deepseek-v4-pro       1685ms  正常
  ❌ glm-5.4                167ms  HTTP 429 code=6020 queue.waiting.title

可用 16/25  不存在 8  排队 1
```

**读法**：

- 16 个能用 → 账号完全正常
- 8 个 `11102` → 上游下架了，不是你的问题
- 1 个 `429` → 排队，等一会儿

**没有任何一个 401/403** → 令牌有效。

如果这里出现了 401，那才是真的要去查令牌。

---

## 顺带：检查频率限制

同一个账号连续发 8 次，看会不会被限：

```
#1  HTTP 200   1237ms
#2  HTTP 200   1177ms
...
#8  HTTP 200    923ms

成功 8/8   429限流 0/8
```

这是"账号健康度"最直接的指标。

如果连续几次就 429，要么是账号等级低，要么是用量已经超了。
