# 杂项踩坑记录

这里收一些不够长到单独成篇、但踩的时候都很花时间的坑。

---

## 1. PowerShell 5.1 把 .ps1 当 GBK 读

### 现象

一个含中文注释的 `.ps1`，在 PowerShell 5.1 下报一堆看不懂的语法错误：

```
+ CategoryInfo          : ParserError: (:) [], ParentContainsErrorRecordException
```

把注释删掉就好了。

### 原因

PowerShell 5.1 在**没有 BOM** 时按系统 ANSI 代码页解析文件。
中文系统是 GBK，UTF-8 的中文字节被按 GBK 理解 → 乱码 → 语法错误。

### 解法

**存成 UTF-8 with BOM。**

```powershell
# 写文件时显式指定 BOM
[System.IO.File]::WriteAllText($path, $content, [System.Text.UTF8Encoding]::new($true))
```

PowerShell 7+ 默认按 UTF-8 解析，不受影响 —— 但你没法保证用户机器上装的是 7。

---

## 2. .bat 里不能有非 ASCII 字节

### 现象

一个看起来正常的 `.bat`，双击后窗口**卡住不动**，也不报错。

### 原因

`cmd.exe` 按 GBK 解析 `.bat`。UTF-8 的中文在 `rem` 行里会被解读成别的字节，
然后 cmd 尝试把那些字节当命令执行，可能就挂在那儿了。

### 解法

**`.bat` 里不要出现任何非 ASCII 字节。** 要写中文注释就换 `.ps1`。

如果是必须有的（比如 `echo` 中文提示），先 `chcp 65001` 再写，
但这本身又增加了不确定性 —— 建议干脆不用。

---

## 3. `timeout` / `ping` / `cscript` 在隐藏窗口下会挂

### 现象

启动器里用 `timeout /t 5 /nobreak` 做延时，在某些场景下卡死。

### 原因

这几个命令会触发 conhost 分配。在"父进程没有控制台"的场景下
（任务计划、后台服务拉起），行为会很奇怪 —— 等不到输入、或者直接挂住。

### 解法

**启动器里不要用 `timeout` 做延时。**

- 要等就用 `Start-Sleep`（PowerShell）或 `time.sleep()`（Python）
- 定时延迟交给任务计划的"延迟启动"设置

---

## 4. 浏览器 Cookie 锁：文件被占用删不掉

### 现象

想清理浏览器的 cookie 数据库，报：

```
IOException: 文件正由另一进程使用，因此该进程无法访问此文件。
```

即使浏览器**没有可见窗口**。

### 原因

现代浏览器（Edge/Chrome）关掉窗口后仍会**驻留后台进程**：

```
browser
crashpad-handler
gpu-process
utility  × 2
renderer × 4
```

这些进程都持有 cookie 文件的句柄。

### 解法

**第一步：确认是否真的没有窗口**

```powershell
Get-Process msedge | Where-Object { $_.MainWindowTitle -ne '' } | Select Id, MainWindowTitle
```

空输出 = 纯后台驻留，可以放心结束。

**第二步：结束所有进程**

```powershell
Get-Process msedge | Stop-Process -Force
```

**第三步：用共享读方式复制（如果只是想读）**

```powershell
$fs = [System.IO.File]::Open($src, 'Open', 'Read', 'ReadWrite')
```

但注意：SQLite 数据库在写入过程中被复制可能不一致。**可靠做法还是先关进程。**

### 附：cookie 数据库位置

```
C:\Users\<user>\AppData\Local\Microsoft\Edge\User Data\Default\Network\Cookies
C:\Users\<user>\AppData\Local\Google\Chrome\User Data\Default\Network\Cookies
```

表结构：

```sql
SELECT host_key, name, value FROM cookies;
```

删某个站点的：

```sql
DELETE FROM cookies WHERE host_key LIKE '%google.com%';
VACUUM;
```

### ⚠️ 删 cookie 前必读

删 cookie 会让**该站点的所有账号退出登录**，包括你不打算动的。

而且：**删 cookie 只影响浏览器客户端的状态，改不了服务端记录。**

如果问题是"网站记住了我上次的登录地点/地区"，那存在服务端的账号历史里，
**删本地 cookie 一点用都没有**。

---

## 5. 判断"网站认为我在哪"

三个层次的判断，结果可能完全不同：

| 层次 | 依据 | 受代理影响 |
|---|---|---|
| IP 物理位置 | GeoIP 数据库 | ✅ |
| ASN 注册地 | 公司注册国 | ✅（但可能和物理位置不符） |
| 浏览器定位 | GPS / WiFi 基站 | ❌ **完全绕过代理** |

### 实测案例

代理出口：

```
IP     198.51.100.5
城市   Tokyo
国家   JP
ASN    AS21859 Zenlayer Inc     ← 香港注册的公司
```

`ipinfo.io` 和 `ip-api.com` 都说是日本东京。
但目标网站显示香港 —— 它可能按 ASN 注册地判断。

### 怎么确定是哪种

看**同一页面上不同位置**的显示：

- 页脚的国家名 / 注册页的区号 → **实时 IP**，会变
- 账号的"最近登录地点" → **历史记录**，不会变
- 账号设置里的国家 → **手动设置过就固定**

**如果看到的是后两种，换多少个节点都没用。**

### 最权威的验证

直接看目标服务的响应内容，别信第三方 IP 库：

```bash
curl -s --proxy http://127.0.0.1:7890 https://www.google.com/ -o page.html
# 页面里会带本地化域名，比如 google.co.jp
```

服务端自己吐出来的东西，比任何 GeoIP 库都准。

---

## 6. 浏览器定位权限会绕过代理

如果浏览器（或 App）有定位权限，网站能通过 GPS / WiFi 热点知道你在哪，
**完全不受代理影响**。

排查地区不符时，这是最容易被忘掉的一条。

---

## 7. 别在会话上下文里存大段二进制

压缩会话上下文时，读出来的是 base64 编码的图片数据。
完整会话记录 122 KB 里，95% 是这种转义过的二进制。

**处理办法**：

- 提取时直接过滤掉 `type: image` 的块，只保留文本
- 不要对着原文 grep，先转成文本再搜

---

## 8. JSON 解析失败可能是因为文件本来就有问题

### 现象

```
ConvertFrom-Json : 传入的对象无效，应为":"或"}"。 (3348)
```

### 原因

不是编码问题，是文件里**确实有非法 JSON**。

典型来源：某个程序用了字符串拼接生成 JSON，遇到含引号或换行的内容就坏了。

### 排查

用 Python 的报错更精确（会给出字符位置）：

```python
import json
try:
    json.load(open(path, encoding='utf-8-sig'))
except json.JSONDecodeError as e:
    print(f'位置 {e.pos}: {e.msg}')
    print(open(path, encoding='utf-8-sig').read()[max(0,e.pos-80):e.pos+80])
```

PowerShell 的 `ConvertFrom-Json` 只告诉你"第 N 个字符附近出错"，不给具体上下文。

---

## 9. 用 `-f` 格式化中文列对齐时容易错位

```powershell
# 语法合法，但中文字符按 1 个 UTF-16 字符计宽（实际在终端占 2 列），容易错位
"{0,-6} {1}" -f $a, $b
```

PowerShell 的 `-f` 和 `.PadRight()` 都是按字符个数（UTF-16 码元）算宽度，
遇到中英混排的双宽字符时在终端里经常对不齐。

**建议**：纯英文/数字用 `PadRight()` 即可；中英混排要么改用制表符/JSON 输出，要么按东亚显示宽度单独计算填充空格数。

---

## 9.5 写测试脚本时踩的四个 PowerShell 坑

这一节是"验证别人的修复"时踩出来的。四条都**不报明显的错**，
但会让你得到**错误结论** —— 比直接报错危险得多。

### ① `$PID` 是只读自动变量

```powershell
$pid = Start-SomeProcess    # ❌ Cannot overwrite variable PID because it is read-only
```

`$PID` 是当前进程 ID，由 PowerShell 自己维护。

**改个名**：`$childPid`、`$procId`、`$p`。

### ② PowerShell 双引号里 `\` 不是转义符，但会被吃

```powershell
$path = "C:\Users\me"
$js = "writeFileSync('$path')"    # 实际传出去可能是 C:Usersme
```

反斜杠在 PowerShell 双引号里**不转义**，但经过 `"..."` → 子进程参数
两层解析后，某些情况下会被消费掉。

**稳妥做法**：路径用正斜杠（Windows API 和 Node 都接受），
或者用 `Join-Path` 拼完再 `-replace '\\','/'`。

更根本的做法：**别把路径拼进内联脚本**。写成临时 `.js` 文件，
用参数传路径。

### ③ 函数里改外部变量要加 `$script:`

```powershell
$results = @()

function Add-Result {
    $results += $item        # ❌ 改的是函数内的局部副本
}

Add-Result
$results.Count               # 还是 0
```

PowerShell 的函数作用域：读外部变量可以，**写**会创建同名局部变量。

**改法**：

```powershell
function Add-Result {
    $script:results += $item   # ✅
}
```

**这个坑的可怕之处**：不报错，不警告，只是结果悄悄少了。
我做的那次测试里，汇总表格只剩最后一条记录，前面测得的结果全丢了。

### ④ `[out]` 只能用在方法声明里

```csharp
// C# 声明里用 out
public static extern bool CreateProcess(..., out PROCESS_INFORMATION pi);
```

```powershell
# PowerShell 调用时必须是 [ref]，不是 [out]
[Win32.Proc]::CreateProcess(..., [ref]$pi)   # ✅
[Win32.Proc]::CreateProcess(..., [out]$pi)   # ❌ Unable to find type [out]
```

### 教训

> **写测试脚本时，"测试通过"本身也需要被验证。**

上面①③两条都会让你得到**假的通过**或**假的失败**。
所以测试脚本一样要看中间输出、不能只看最后的汇总。

一个实用的自检：**故意让它失败一次**。
如果改动被测代码让它真的坏了，测试能不能报出来？报不出来就说明测试无效。

---

## 10. `Get-ChildItem -Recurse` 在深目录会卡很久

如果目录里有 `node_modules`（几万个小文件），`-Recurse` 可能要几十秒。

**加速**：

```powershell
# 排除大目录
Get-ChildItem -Recurse -File -Exclude node_modules

# 或者用 robocopy 的 /L 只列不拷（快得多）
robocopy src dst /L /E /NFL /NDL /NJH /NJS
```

---

## 11. 定时任务漏跑：`StartWhenAvailable` 不可靠

### 现象

某天早上服务全没起，查任务历史：

```
NumberOfMissedRuns: 3
```

### 原因

电脑关机/休眠期间到点的任务，`StartWhenAvailable: true` 理论上会补跑，
但实际**不是每次有效**（尤其休眠恢复后）。

### 解法

**不要只依赖任务计划。** 加一层常驻守望（见 `03-watchdog.md`）。

任务计划负责"每天准时开始"，守望负责"期间挂了能爬起来"。

---

## 12. 修改 JSON 配置：用编程方式，别用字符串替换

### 反例

```powershell
# ❌ 会把所有换行和缩进都毁掉
(Get-Content cfg.json -Raw) -replace '"port":\s*\d+', '"port": 3100' | Set-Content cfg.json
```

### 正例

```python
import json, io
with io.open(path, encoding='utf-8-sig') as f:
    cfg = json.load(f)
cfg.setdefault('dsh', {})['baseUrl'] = 'http://127.0.0.1:56643'
with io.open(path, 'w', encoding='utf-8') as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
```

**注意两个细节**：

- 读的时候用 `utf-8-sig`（自动处理 BOM，有 BOM 也能读）
- 写的时候用 `utf-8`（不加 BOM，其它程序更好读）

---

## 13. 改配置前先备份，且备份名字带时间

```powershell
Copy-Item $cfg "$cfg.bak-$(Get-Date -Format 'yyyyMMdd-HHmmss')"
```

**为什么带时间**：改坏了想对比"哪次改的"时，`cfg.bak` 这种名字毫无信息量。

而且连续改好几次的话，`cfg.bak` 会被反复覆盖，只剩最后一次。
