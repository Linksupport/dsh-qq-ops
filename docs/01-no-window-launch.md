# 无窗口启动：为什么 `cmd /c start` 没用

## 症状

每次开机登录、或者定时任务拉起服务时，屏幕上闪一下黑色 cmd 窗口。
一天启动好几次，很影响观感——尤其是桌面宠物类的应用，突然跳一个黑框会把人吓一跳。

关掉那个窗口，服务也就停了。

---

## 为什么会闪

这条链上每一环都是"控制台应用"：

```
任务计划 → powershell.exe → cmd.exe → start.bat → node.exe
```

Windows 在创建**控制台应用**时，会**先分配控制台窗口，再应用窗口属性**。
所以 `-WindowStyle Hidden` 只是"建好了再藏起来"——那一帧已经画出来了。

`start.bat` 这一环尤其糟糕：`.bat` 必须由 cmd.exe 解释，等于**必然**多创建一个控制台。

更隐蔽的是 `conhost.exe`：当父进程自己没有控制台时（比如从任务计划或某个后台服务拉起），
Windows 会额外生成一个 conhost 承载它。这个进程在进程列表里看得见，但窗口可能不显示——
也可能显示，取决于时机。

---

## 三个方案的实测对比

| 方案 | 会闪吗 | 进程列表会多出 `conhost` 吗 | 备注 |
|---|---|---|---|
| `Start-Process cmd.exe /c start.bat -WindowStyle Hidden` | **会** | 会 | 最差，两条都踩 |
| `& powershell.exe -File start.ps1` | **会** | 会 | 同名问题：powershell.exe 是控制台应用 |
| `Start-Process node.exe -WindowStyle Hidden` | 一般不闪 | 不会 | 够用，简单 |
| `CreateProcess` + `CREATE_NO_WINDOW (0x08000000)` | **不会** | 不会 | 最彻底 |

关键区别：

- `-WindowStyle Hidden` = **建了再藏**
- `CREATE_NO_WINDOW` = **根本不分配控制台**

---

## 推荐做法

### 简单版：直接 Start-Process，不经过 cmd/bat

```powershell
Start-Process -FilePath $NODE `
    -ArgumentList 'src\bridge.js' `
    -WorkingDirectory $BRIDGE_DIR `
    -WindowStyle Hidden
```

**要点：`-FilePath` 必须是 node.exe 之类真正的可执行文件，不能是 .bat。**
只要不经过 cmd.exe，绝大多数情况下就不会闪。

### 彻底版：CreateProcess + CREATE_NO_WINDOW

见 `scripts/start-hidden.ps1` 里的 `Start-NoWindow` 函数。核心就两行：

```powershell
$CREATE_NO_WINDOW = 0x08000000
[Win32.Proc]::CreateProcess($FilePath, $cmdLine, ..., $false, $CREATE_NO_WINDOW, ...)
```

#### P/Invoke 声明的三个细节（附实测数据）

用 `CreateProcess` 时有三处容易写错。**它们的严重程度差别很大**，这里如实区分，
免得后来的人以为全是"过度工程"而一起删掉。

**① `CloseHandle` —— 真的会泄漏，必须写**

`CreateProcess` 通过 `PROCESS_INFORMATION` 返回 `hProcess` 和 `hThread`。
即使子进程已经退出，这两个内核句柄仍然占用资源，必须显式关闭。

实测（30 次调用，观察本进程句柄数）：

```
不调用 CloseHandle：637 → 700   增长 63   （每次 ≈ 2.1 个）
调用 CloseHandle  ：700 → 703   增长  3
```

**每次泄漏约 2 个句柄**（正是 hProcess + hThread）。
守护进程如果每几分钟轮询一次，服务频繁重启时泄漏会累积。

**② `CharSet.Unicode` + `StringBuilder` —— 消除不确定性，但不是"不写就坏"**

原始写法漏了 `CharSet`，并且用 `string` 传 `lpCommandLine`。
直觉上这会出问题（结构体按 Unicode 布局、导入按 Ansi 封送；且 `CreateProcess`
文档要求 `lpCommandLine` 是可写缓冲区）。

**但实测并不是**。对照实验（同样的中文参数，只换声明）：

```
原写法（无 CharSet，string 参数）        → 输出「中文参数测试|你好世界」  ✅
修复后（CharSet.Unicode + StringBuilder）→ 输出「中文参数测试|你好世界」  ✅
```

两者输出完全一致。所以在 .NET Framework 4.8 / .NET 8 上，
这个"bug"**不会导致中文路径失败**。

那还要不要写对？**要**，理由是：

- 语义上不一致（结构体 Unicode / 导入 Ansi），依赖的是封送层的实现细节
- `lpCommandLine` 传只读 `string` 属于未定义行为，CLR 可能在不同版本给出不同结果
- 写对几乎零成本

**但别对外宣称"修了一个会导致中文失败的 bug"** —— 这句话经不起实测。

**③ `STARTUPINFO` 必须 `CharSet.Unicode` —— 这个是真必须**

否则结构体按 Ansi 布局，`string` 字段的偏移和长度都不对，整块内存语义就错了。
这条没什么可商量的。

#### 验证中文是否真的正确

光"进程起来了"不够，要验证**参数确实完整传到了子进程**：

```powershell
# 让子进程把收到的 argv 写进文件，再读回来比对
$js = "require('fs').writeFileSync('out.txt', process.argv.slice(1).join('|'))"
# 传中文参数，然后检查 out.txt 内容是否等于 "中文参数测试|你好世界"
```

实测覆盖的四个场景（全部通过，且都没有额外产生 `conhost.exe`）：

| 场景 | 验证点 |
|---|---|
| 纯 ASCII 参数 | `argv` 完整 |
| 命令行含中文 | 中文不乱码 |
| 工作目录含中文 | `process.cwd()` 正确 |
| 中文文件名 | 文件能创建、内容正确 |

### Python 里同样适用

```python
subprocess.Popen(
    [exe] + args,
    cwd=workdir,
    creationflags=subprocess.CREATE_NO_WINDOW,   # ← 关键
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    stdin=subprocess.DEVNULL,
)
```

**Python 没有上面那些坑** —— `subprocess` 自己处理了编码和句柄。
如果不是必须用 PowerShell，优先选 Python。

---

## 任务计划里怎么配

**错误做法**（会闪）：
```
程序: C:\Windows\System32\cmd.exe
参数: /c "F:\path\start.bat"
```

**正确做法**：让它调一个 **vbs 包装**，vbs 用 `WScript.Shell.Run(strCmd, 0, False)`——
第二个参数 `0` 表示"隐藏窗口"，第三个 `False` 表示不等待。

```vbs
' run-hidden.vbs
Set sh = CreateObject("WScript.Shell")
sh.Run "powershell.exe -NoProfile -ExecutionPolicy Bypass -File ""F:\path\start-hidden.ps1"" -Target bridge", 0, False
```

然后任务计划：
```
程序: C:\Windows\System32\wscript.exe
参数: "F:\path\run-hidden.vbs"
```

`wscript.exe` 本身是 GUI 程序（不是控制台程序），所以它不会创建控制台。
这是绕开"创建时就分配窗口"的最干净办法。

---

## 踩过的坑

### 坑 1：`.ps1` 保存成 UTF-8 无 BOM

PowerShell 5.1 在**没有 BOM** 时按系统 ANSI 代码页（中文系统是 GBK）解析文件。
于是中文注释变成乱码，然后乱码被当成命令执行——报一堆看不懂的语法错误。

**结论：含中文的 .ps1 必须存成 UTF-8 with BOM。**

PowerShell 7+ 默认按 UTF-8 解析，不受影响，但用户机器上装的可能是 5.1。

### 坑 2：`.bat` 里写中文注释

`cmd.exe` 同样按 GBK 解析 `.bat`。
`rem 启动服务` 这一行在 GBK 下可能被解析成乱码，然后 cmd 尝试把它当命令执行，
**卡在那里不返回**——而且不报错，就是不动。

**结论：`.bat` 里不要出现任何非 ASCII 字节。** 要写中文就改用 `.ps1`。

### 坑 3：`timeout` / `ping` / `cscript` 在隐藏窗口下挂住

这几个命令会触发 conhost 分配，在"没有父控制台"的场景下可能出现
奇怪的行为（等不到输入、或者卡住）。

**结论：启动器里不要用 `timeout` 做延时。** 要等就在计划任务里设延迟，
或者用 `Start-Sleep`。

---

## 验证方法

启动后检查两件事：

```powershell
# 1. 目标进程在不在
Get-Process -Name node -ErrorAction SilentlyContinue | Select-Object Id, StartTime

# 2. 有没有多余的 conhost
Get-Process -Name conhost -ErrorAction SilentlyContinue | Select-Object Id, StartTime
```

如果 `conhost` 的启动时间和你刚启动的服务一致，说明还是走了控制台路径。

---

## 一句话总结

> **别碰 cmd.exe 和 .bat。**
> 要么直接 `Start-Process node.exe -WindowStyle Hidden`，
> 要么 `CreateProcess` 加 `CREATE_NO_WINDOW`，
> 要么让 `wscript.exe` 调 vbs 包一层。
