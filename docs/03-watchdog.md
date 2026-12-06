# 服务守望：该检查什么，不该检查什么

## 为什么需要守望

最初的设计是 Windows 任务计划：

```
DSH-QQ-Services-Start    06:50   启动全套
DSH-QQ-Services-Stop     22:50   关闭全套
```

看起来够了，但实际运行出两个问题：

### 问题 1：任务会漏跑

电脑关机、休眠、或者用户刚开机时任务还没加载完——任务就不跑。
`StartWhenAvailable: true` 理论上能补跑，但**不是每次都有效**。

实测：某天早上服务全没起，`NumberOfMissedRuns` 已经是 **3**，
智能体离线了大半个上午，没人发现。

### 问题 2：想加触发器需要管理员权限

想加"用户登录时启动"这个触发器，普通账户改不了任务定义，
会报 `Access is denied`。

---

## 守望 vs 任务计划

| | 任务计划 | 常驻守望 |
|---|---|---|
| 准时性 | 精确 | 最多晚一个检查间隔 |
| 可靠性 | 会漏跑（关机/休眠/加载顺序） | 只要进程活着就一直在查 |
| 自愈 | 无 | 掉了就拉 |
| 需要管理员 | 加触发器需要 | **不需要** |
| 可见性 | 日志难找 | 自己的日志文件，一眼看完 |

**结论：两个都要。**
任务计划负责"每天准时开始/结束"，守望负责"期间挂了能自己爬起来"。

---

## 检查项

```python
status['tts']         = ensure_tts()         # 9988  语音合成
status['onebot']      = ensure_onebot()      # 3000/3001  OneBot HTTP + WS
status['bot-account'] = ensure_bot_account() # 核对实际登录账号（配了 expected_bot_qq 才启用）
status['dsh-port']    = ensure_dsh_port()    # DSH 端口是否和配置一致
status['bridge']      = ensure_bridge()      # 3100  主桥接
```

**默认 120 秒一轮。** 为什么不是更短？

- 每轮要跑几次 `netstat` 和进程查询（PowerShell 调用，有开销）
- 单次 PowerShell 启动约 200-500ms，太频繁会明显占 CPU
- 2 分钟的服务中断对聊天机器人来说可以接受

如果对可用性要求更高，降到 60 秒也还行，再低就不建议了。

---

## 不该做的事

### ❌ 不要自动启动 QQ 客户端

守望会检查 QQ 在不在（因为 OneBot 注入依赖它），但**不会主动打开**。

理由：这是用户的主动行为。半夜守望把 QQ 拉起来、弹出登录框、甚至自动扫码，
都比"服务停着"更让人困扰。

检测到 QQ 没开时，只记一行日志：

```
⚠️ QQ 没在运行，OneBot 起不来（不自动开 QQ，那是用户的事）
```

### ❌ 不要无限重启崩溃的服务

如果某个服务启动后立刻崩，守望每 2 分钟拉一次，日志会刷满。

**建议**（本脚本未实现，留作改进方向）：连续 N 次拉起后仍然失败就停止尝试，
记一条明确的错误，等人工介入。

一个简单的实现思路：

```python
fail_count = {}
def ensure_x():
    if port_open(PORT): 
        fail_count.pop('x', None)   # 恢复正常就清零
        return 'ok'
    n = fail_count.get('x', 0)
    if n >= 5:
        return 'gave-up'            # 不再尝试，等人工
    fail_count['x'] = n + 1
    start_it()
    return 'started'
```

### ❌ 不要在守望里做阻塞很久的事

守望是串行的：一项检查失败后重启服务、`time.sleep(20)` 等它起来，
期间其它检查都停了。

实测最坏情况一轮要 60 秒以上（上游网关启动等 22 秒 + 注入等 5 秒 + 桥接等 20 秒）。

**更好的做法**：把等待改成"下次再来看看好没好"，不要在单轮里死等。
本脚本保留等待是因为实现简单、且实际很少真的走到那条路径。

---

## 账号守卫：防止桥接连到别的账号

### 症状

机器人「夺舍」了另一个 QQ 号 —— 本该用机器人小号说话，结果消息从另一个账号发出。

日志里往往只有一行，很容易漏看：

```
07:05:06 🔄 SnowLuma WS 连接已更新：ws://127.0.0.1:3098
07:05:06    自愈完成：账号 10001
07:05:06 [bridge] bot QQ = 10001
```

### 为什么会自己改回去

桥接连不上配置里的端点时会触发「自愈」，而自愈的候选列表包含：

```
1. config.json 里配置的 token
2. SnowLuma 配置目录下**所有** onebot_*.json 的 token
```

探测时会**用第一个连通的账号端点覆盖配置，并写回 config.json**。

所以在同机跑多个账号的场景下，只要目标账号的端口有一瞬间不通（SnowLuma 重启、QQ 掉线重登），端点就可能被永久改到另一个账号上。这不是手滑，是自愈逻辑在多账号场景下的副作用。

### 两种解法

**① 桥接侧（推荐，但不在本仓库）**

```json
{ "snowluma": { "followDiscoveredEndpoint": false } }
```

关掉后只自愈 token，绝不动 URL。这是根本解法。

**② 守望侧（本仓库的做法）**

在环境变量或 `config/paths.json` 中配置 `expected_bot_qq` 与 `onebot_config_dir`。守望每轮读 `config.json` 的 `httpUrl` + `accessToken`，调一次 `/get_login_info` 比对实际账号：

```python
uid, nick = _query_bot_account(url, token)
if uid != EXPECTED_BOT_QQ:
    # 从 onebot_<QQ号>.json 里读出正确端点，改回 config.json，
    # 同时写入 followDiscoveredEndpoint = false，然后重启桥接
    _repair_bot_account()
```

**为什么两个都要**：桥接侧开关负责「不再主动切错」，守望侧负责「一旦已被切错能自动发现并修回来」。

---

## 日志长什么样

正常时每轮一行：

```
[2026-12-02 14:00:00] ✓ 全部正常 (tts/onebot/dsh-port/bridge)
```

有问题时：

```
[2026-12-02 23:03:50]   TTS 未运行，拉起
[2026-12-02 23:03:52]   上游网关未运行，拉起
[2026-12-02 23:04:14]   尝试自动注入…
[2026-12-02 23:04:15]     ✅ OneBot 3000/3001 正常
[2026-12-02 23:04:22]   清掉 stale bridge.lock
[2026-12-02 23:04:22]   桥接未运行，拉起
[2026-12-02 23:04:42] 状态: {"tts": "started", "onebot": "injected", "bridge": "started"}
```

从日志能直接看出**哪一项坏了、什么时候坏的、修好没有**。

这比"服务挂了但没人知道"好一万倍。

---

## stale lock 的处理

桥接用 `state/bridge.lock` 防止重复启动。但如果进程被强杀（`Stop-Process -Force`，
或者任务管理器结束进程），lock 文件会留下来。

下次启动时桥接看到 lock 会以为"已经有实例在跑"然后退出——**服务永远起不来**。

守望在拉起之前会先删掉它：

```python
try:
    os.remove(BRIDGE_LOCK)
except Exception:
    pass    # 不存在也无所谓
```

**注意**：这个逻辑只在"确认端口没监听"之后执行。
如果端口在监听，说明真的有一个实例在跑，不能删 lock。

---

## 部署

```bash
# 手动跑
python scripts/watch-fish.py

# 开机自启：用 vbs 包装（见 01-no-window-launch.md）
# 任务计划 → wscript.exe → run-hidden.vbs → powershell → watch-fish.py
```

**别用任务计划每 2 分钟触发一次跑 `--once`。**
任务计划本身有启动开销（进程创建、环境加载），而且你会积压一堆
`NumberOfMissedRuns`。一个常驻进程 + 内部循环更省。
