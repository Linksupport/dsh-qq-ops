# 备份的三个坑

这份备份脚本写到第三版才敢用。前两版都是"看起来成功了，恢复时才发现缺东西"。

---

## 坑 1：`node_modules` 不能排除

### 发生了什么

第一版为了省空间，把 `node_modules` 放进了"永远排除"列表。理由很合理：
依赖嘛，`npm install` 就重建了。

结果备份出来的 `profiles/` 只有 **2.3 MB**，而源目录是 **324 MB**。

**因为 `~/.dsh/profiles/desktop/node_modules` 就是所有 DSH 插件的本体。**

不是缓存，不是可重建的依赖——那就是插件文件本身。
恢复后 DSH 能启动，但所有插件都不见了。

### 正确的做法

区分两种 `node_modules`：

| 位置 | 能不能排除 |
|---|---|
| `~/.dsh/profiles/*/node_modules` | **不能**，这是插件本体 |
| 工作区里的 `node_modules`（比如某个前端项目） | 能，`npm install` 可重建 |

所以：

```python
EXCLUDE_ALWAYS = set()        # ← 不要放 node_modules

# 工作区的排除单独控制
EXTERNAL_EXCLUDE = {
    'node_modules', '__pycache__', '.git', '.venv', 'venv',
    'cache', '.cache', 'Temp', 'temp', 'tmp',
}
```

### 怎么发现这类问题的

**对比源和目标的大小。**

```python
print(f'源: {dir_size_mb(SRC):.1f} MB')
print(f'备份: {dir_size_mb(dst):.1f} MB')
```

324 MB 变 2.3 MB，一眼就不对。

**每次备份完都比一次大小，这是最便宜的自检。**

---

## 坑 2：Windows 260 字符路径限制

### 发生了什么

某个工作区目录嵌套很深，`shutil.copy2` 直接抛：

```
OSError: [WinError 206] 文件名或扩展名太长
```

Python 在 Windows 上默认不用长路径 API，260 字符就撞墙。

### 两个解法

**解法 A：`\\?\` 前缀**（对单个文件用）

```python
src_long = '\\\\?\\' + os.path.abspath(entry.path)
dst_long = '\\\\?\\' + os.path.abspath(target)
shutil.copy2(src_long, dst_long)
```

注意 `\\?\` 后面必须是**绝对路径**，且路径里不能有 `..` 之类的相对成分。

**解法 B：直接用 robocopy**（对整目录用，更省事）

```python
cmd = ['robocopy', src, dst, '/E', '/NFL', '/NDL', '/NJH', '/NJS',
       '/R:1', '/W:1', '/XD'] + list(excludes)
r = subprocess.run(cmd, ...)
```

`robocopy` 是 Windows 原生工具，**天生支持长路径**，而且比 Python 的 `shutil`
快得多（多线程、增量）。

### robocopy 的退出码陷阱

**退出码 0-7 都算成功**，8 以上才是错误：

| 码 | 含义 |
|---|---|
| 0 | 没有文件需要复制 |
| 1 | 成功复制了文件 |
| 2 | 有多余文件（目标里源里没有） |
| 3 | 1 + 2 |
| 4-7 | 各种"匹配/多余"的组合 |
| **8+** | **失败** |

所以判断成功要写 `if code < 8`，不能写 `if code == 0`。

---

## 坑 3：凭据在备份里

`~/.dsh/.credentials.yaml` 存着登录凭证。它会被一起备份。

### 处理策略

- **默认只放本地**，不自动上云
- **`--zip` 不加密**——加密要密码，恢复时容易忘，反而更危险
- 真要上云：自己先用 7z/age 加密，或者用支持客户端加密的网盘

### 备份目录本身也要保护

如果备份放在共享盘、或者某个会自动同步的目录（OneDrive/Dropbox），
等于把凭据同步到了云上。

**建议**：备份目录放在本地磁盘，加个明确的目录名（如 `dsh-backup`），
不要放进任何自动同步的文件夹。

---

## 黑名单 vs 白名单

第一版是白名单：

```python
BACKUP = ['profiles', 'plugins', 'sessions', 'storages']
```

看起来安全（"只备份重要的"），实际问题是：**新增目录会被静默漏掉**。

DSH 更新后可能新增目录（比如 `dsh-market`、`channel-pack`），
白名单没改就永远备份不到，而且**不会有任何报错**。

改成黑名单：

```python
EXCLUDE_DEFAULT = {'cache', 'dsh-runtimes', 'logs'}   # 只跳过明确能重建的
# 其它一切照备份
```

新增目录自动被包含，不需要改脚本。

**取舍**：黑名单会备份一些没用的东西（多占空间），
但"多备份了没用的"远好于"漏备份了重要的"。

---

## 外部工作区

`~/.dsh` 之外还有实际在用的工作区。这些不备份的话，恢复后项目全没了。

用字典配置，加一行就多备份一个：

```python
EXTERNAL = {
    'ws-main':  r'D:\work\main',
    'ws-notes': r'D:\notes',
}
```

或者用环境变量（不改代码）：

```bash
export DSH_BACKUP_EXTERNAL='{"ws-main": "D:\\work\\main"}'
```

**注意**：外部工作区用 robocopy，因为它们的路径通常更深，`shutil` 会撞坑 2。

---

## 恢复流程

```bash
# 1. 关掉 DSH

# 2. 当前目录改名（别直接覆盖！）
mv ~/.dsh ~/.dsh.old

# 3. 拷回
cp -r <backup>/ ~/.dsh

# 4. 启动 DSH

# 5. 确认没问题后再删 .dsh.old
```

**为什么先改名而不是直接覆盖**：如果备份不完整（比如又踩了坑 1），
改名保留的旧目录还能救回来。直接覆盖就永久丢了。

---

## 自检清单

每次备份完，用人眼确认这几项：

- [ ] 备份体积和源**数量级相同**（不是 2 MB vs 324 MB）
- [ ] `profiles/*/node_modules` 里有东西
- [ ] `plugins/` 不是空的
- [ ] `.credentials.yaml` 在
- [ ] 外部工作区的关键目录在
- [ ] 试恢复一次（**至少做过一次**，别等真出事才第一次试）
