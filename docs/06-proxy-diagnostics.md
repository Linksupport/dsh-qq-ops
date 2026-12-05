# 代理节点诊断与订阅对比

## 症状与误判

"节点用不了"这句话底下其实藏着**至少五种**完全不同的原因。
不区分它们，排查就会变成瞎猜。

| 你看到的 | 实际原因 | 订阅更新有用吗 |
|---|---|---|
| 测速超时 | 客户端连不上 / 节点慢 | 有可能 |
| HTTP 503 `error occurred in the delay test` | **服务端出口后端故障** | **没用** |
| HTTP 401（所有节点都这样） | **管理器 API 的 secret 变了** | 没用，也不是节点问题 |
| TCP 端口能连，但代理握手失败 | 端口开放 ≠ 服务可用 | 有可能 |
| 网页打开显示的地区不对（比如目标是日本，显示香港） | 出口 IP 的**注册地**与**物理位置**不同 | 没用 |

---

## 案例 1：503 是服务端的问题，订阅更新救不了

### 现象

某个地区的三个节点**全部**：

```
❌ 日本 01  HTTP 503 {"message":"An error occurred in the delay test"}
❌ 日本 02  HTTP 503 {"message":"An error occurred in the delay test"}
❌ 日本 03  HTTP 503 {"message":"An error occurred in the delay test"}
```

同一时间，香港/新加坡/美国节点全部正常（119-230 ms）。

第一反应是"订阅过期了，更新一下"。

### 验证：对比新旧订阅

把新旧两份订阅文件的节点配置逐项对比：

```
           旧订阅                    新订阅
日本 01   203.0.113.10:4041   →   203.0.113.10:4041
日本 02   203.0.113.10:4042   →   203.0.113.10:4042
日本 03   203.0.113.10:4043   →   203.0.113.10:4043
密码      xxxxxxxx-...        →   一模一样
SNI       example.com         →   一模一样
```

**完全一样。** 同一台服务器、同样的端口、同样的密码、同样的 SNI。

**所以更新订阅什么都没改变。** 问题在服务端。

### 判断依据

关键证据：日本 01 的 TCP 端口 4041 是**开放的**，能建立连接。
但 Trojan 握手失败。

这说明：**服务器在跑，那个出口的后端挂了。**

香港（4010）、新加坡（4020）、美国（4030）在同一台服务器上，全部正常——
进一步确认不是整台机器挂了，只是个别的出口。

### 能做什么

- 等（服务端修）
- 联系客服
- 换一个机场

**自己做不了任何事。** 这是最关键的一点——省得在一件注定失败的事情上浪费时间。

---

## 案例 2：401 是认证问题，不是节点问题

### 现象

所有节点的测速**全都** 401。

很容易得出"所有节点都挂了"的结论。

### 真相

管理器外部控制 API 的 `secret` 变了（换版本、改配置、或者配置文件被重写）。

**注意区分两个不同的"认证"：**

```
API 认证     → 你 vs 代理管理器（HTTP 401）
代理认证     → 代理客户端 vs 远程服务器（Trojan 密码）
```

上面那个是第一种，跟节点本身完全没有关系。

### 避免办法

**先单独验证 API 可用，再去测节点。** 见 `node-delay.mjs` 的 `checkApi()`：

```javascript
if (r.status === 401) {
  return { ok: false, reason: 'API 返回 401 —— secret 不对（这不是节点的问题）' };
}
```

脚本在第一步就退出并说清楚原因，不会让你对着一堆节点错误乱猜。

### secret 从哪找

通常在客户端的配置文件里：

```yaml
external-controller: 127.0.0.1:9090
secret: xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
```

**注意**：有些客户端会把 secret 放在自己的应用数据目录（不是订阅文件里），
路径因客户端而异。找不到就先关掉 secret 试试。

---

## 案例 3：TCP 通 ≠ 代理可用

### 现象

`Test-NetConnection -Port 4041` 显示 `TcpTestSucceeded: True`。
但代理连上去之后什么都发不出去。

### 原因

TCP 三次握手只需要**端口有东西在听**。
代理协议（Trojan/Vmess/SS）的握手在 TCP 之上，可能因为：

- 密码错误
- SNI 不对
- 后端服务没起来（但前端还在 listen）
- 路由配置错误

而**在 TCP 层完全看不出来**。

### 结论

**不要用 TCP 探测来判断代理可用性。**
要么走应用层测速（管理器的 `/delay` 接口），要么实际发一个请求看结果。

---

## 案例 4：显示的地区不对

### 场景

目标是"用日本 IP"，测出来：

```
出口 IP : 198.51.100.5
国家    : Japan (JP)
城市    : Tokyo
ISP     : Zenlayer Inc
```

`ipinfo.io` 和 `ip-api.com` 两个库都判为日本东京 —— 看上去对了。

但目标网站显示的是**香港**。

### 原因

查 IP 的注册信息：

```
ASN: AS21859 Zenlayer Inc
```

**Zenlayer 是香港注册的公司。**

不同的服务判断"你从哪来"用的标准不一样：

| 判断方式 | 结果 |
|---|---|
| IP 物理位置（ipinfo/ip-api） | 日本东京 |
| ASN 注册地 | 香港 |
| 浏览器 Geolocation（GPS/WiFi） | 真实物理位置，**绕过 VPN** |

目标网站可能用第二种，甚至第三种。

### 怎么快速判断是哪一种

看**同一页面上不同位置**显示的地区是否一致：

| 位置 | 依据 | 会随 IP 变吗 |
|---|---|---|
| 网站页脚的国家名 | 实时 IP | ✅ 会 |
| 注册页的区号（+81 / +852） | 实时 IP | ✅ 会 |
| 账号的"最近登录地点" | **历史记录** | ❌ 不会 |
| 账号设置里的"国家/地区" | 手动设置过就固定 | ❌ 不会 |
| 浏览器定位（需要权限） | GPS/WiFi | 不受代理影响 |

**如果看到的是后三种，换多少个节点都没用。**

### 验证是不是实时判断

最干净的办法：直接看目标服务的响应内容。

```bash
# 示例：从 Google 首页的 HTML 里看它认为你在哪
curl -s --proxy http://127.0.0.1:7890 https://www.google.com/ -o page.html
# 搜索国家名 / 本地化域名
```

实测输出里能看到 `<div>日本</div>` 和 `google.co.jp` 的链接——
这是**服务端实时判断**的结果，比 ipinfo 更权威。

---

## 订阅对比的正确姿势

当怀疑"是不是订阅过期了"时，别直接更新，**先对比**：

```python
# 提取 proxies 段的 name/server/port
def parse(path):
    nodes = []
    cur = {}
    in_proxies = False
    for line in open(path, encoding='utf-8'):
        if line.startswith('proxies:'):
            in_proxies = True
            continue
        if in_proxies and line and not line[0].isspace() and not line.startswith('#'):
            break
        if not in_proxies:
            continue
        if re.match(r'^\s+-\s*$', line):
            if cur: nodes.append(cur)
            cur = {}
            continue
        m = re.search(r"^\s+name:\s*'?([^']+?)'?\s*$", line)
        if m: cur['name'] = m.group(1)
        m = re.search(r'^\s+server:\s*(\S+)', line)
        if m: cur['server'] = m.group(1)
        m = re.search(r'^\s+port:\s*(\d+)', line)
        if m: cur['port'] = m.group(1)
    if cur: nodes.append(cur)
    return nodes
```

**比什么**：`server` + `port` + `password` + `sni`。

如果这四个都没变，更新订阅就是纯心理安慰。

---

## 排查顺序（照着走）

```
1. API 通吗？
   ├─ 401 → secret 变了，改配置。不是节点问题，到此为止。
   └─ 通 → 继续

2. 单个节点测速
   ├─ 503 → 服务端故障，订阅里对比一下就知道。等或换机场。
   ├─ 超时 → 可能是节点慢/被封，换一个试试
   └─ 正常 → 节点没问题，问题在别处

3. 节点正常但表现不对？
   ├─ 出口 IP 对吗？      → ipinfo.io/json
   ├─ 目标服务怎么判断的？ → 看它页面上的实时标记
   └─ 浏览器有定位权限吗？ → 关掉再试
```

---

## 教训

> **"不能用"是一个结论，不是原因。**
> 先把 401 / 503 / 超时 / 地区不符分开，再谈解决。
