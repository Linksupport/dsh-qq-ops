# DSH 随机端口与桥接失联

## 症状

智能体突然"一声不吭"：QQ 消息照常收到、日志里能看到"消息已入未读"，
但**永远没有回复**。

翻日志能看到类似：

```
连接 DSH 事件流…
DSH 事件流已结束（本次收到 0 帧）
```

或者：

```
[bridge] 连不上 DSH
```

---

## 原因

**DSH 每次启动都会随机选一个监听端口。**

做过适配的程序（比如桥接）在启动时会自动扫描发现端口，但只在**启动那一刻**扫一次。
所以：

- DSH 在**桥接之前**重启 → 桥接启动时能发现新端口，没问题
- DSH 在**桥接运行期间**重启 → 桥接的事件流断开，桥接不会自己重连到新端口，
  直接退出或者一直连不上

后一种情况最常见，因为 DSH 更新、手动重开、崩溃重启都发生在运行期间。

---

## 为什么不能"取第一个端口"

早期版本的做法是：找到 DSH 进程，看它监听了哪些端口，取第一个。

**这是错的。** DSH 一个进程会监听好几个端口（至少见过三种）。实测踩过：

> 2026-11-02 早上，脚本抓到了 8326。那个端口也回 **401**，看起来"能用"。
> 桥接连上去，事件流立刻关闭（0 帧），`dshReady` 永远 false。
> 早安任务白等了 15 分钟，最后没发出去。

**401 不是充分条件。** 本机有别的服务也回 401（只是 Content-Type 是 JSON）。

---

## 正确的判据

对每个候选端口**真的发一次请求**，看三个特征：

| 特征 | DSH Web GUI | 其它服务 |
|---|---|---|
| 状态码 | 401（或未启鉴权时 200） | 401 / 404 都有可能 |
| `Content-Type` | `text/plain` | `application/json` |
| 响应体 | 含 `dsh` 字样 | 不含 |

三个都要对上才算。实测：

```
DSH:      HTTP 401, text/plain, "dsh web authentication required"
误判源:   HTTP 404, text/plain, "Not Found"            ← 只看 Content-Type 会中招
另一个:   HTTP 401, application/json                   ← 只看状态码会中招
```

所以**必须看响应体**。

---

## 还要注意：端口范围不能预设

早期的扫描范围是 `59000-66000`，理由是"DSH 随机端口常落在这里"。

结果 2026-11-23 那次 DSH 落在 **51549**，直接漏掉，桥接连不上，
智能体失联了整个上午。

**DSH 的端口是真随机，必须全扫。** 全扫本机监听端口在 Python 里大约 1-3 秒，
完全可以接受。

---

## 实现

见 `scripts/watch-fish.py` 的 `probe_dsh_port()` 和 `_is_dsh()`：

```python
def _is_dsh(port):
    req = urllib.request.Request(f'http://127.0.0.1:{port}/')
    try:
        r = urllib.request.urlopen(req, timeout=2)
        # 200 也可能是 DSH（未启用鉴权时）
        return 'dsh' in r.read(300).decode('utf-8', 'replace').lower()
    except urllib.error.HTTPError as he:
        body = he.read(300).decode('utf-8', 'replace').lower()
        ctype = (he.headers.get('Content-Type') or '').lower()
        return he.code == 401 and 'text/plain' in ctype and 'dsh' in body
```

然后守望进程每 2 分钟对一次配置：

```python
real = probe_dsh_port()          # 现在真正的端口
if real != cur_port:             # 和配置里的不一样
    改 config.json
    重启桥接                      # 让它重新读配置
```

---

## 端到端验证

```powershell
# 1. 确认 DSH 真在哪个端口
netstat -ano | Select-String "LISTENING" | Select-String ":5[0-9]{4}"

# 2. 逐个确认（关键：看 body）
$r = try { Invoke-WebRequest "http://127.0.0.1:XXXXX/" -UseBasicParsing } catch { $_.Exception.Response }
$r.StatusCode
$r.Headers['Content-Type']
# body 应含 "dsh web authentication required"
```

---

## 一个更稳的思路（未采用，供参考）

上面这套是"发现了就改配置 + 重启桥接"，属于被动修复。

更彻底的做法是让桥接**自己监听 DSH 进程的退出事件**，变了就重连。
但这要改桥接本体（公开项目），而本仓库的定位是"外面那一圈"，
所以选了守望轮询——**最坏情况失联 2 分钟**，够用了。

如果你在写自己的集成，建议：

- 优先：订阅 DSH 的端口变化（如果有）
- 次选：轮询 + 自动修复
- 兜底：启动时扫一次

---

## 教训

> **"看起来能连上"和"真的能用"是两件事。**
> 只验证 TCP 能握手、甚至只验证 HTTP 能返回，都不够。
> 要验证**那个服务独有的特征**。
