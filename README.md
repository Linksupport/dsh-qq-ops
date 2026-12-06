# DSH × QQ 智能体运维工具集

把 **DeepSeek Harness (DSH)** 和 **QQ** 接起来跑一个"住在群里"的 AI 智能体，最难的部分不是协议，
而是**让它 7×24 稳定活着**：进程不弹黑框、DSH 换端口后不掉线、服务半夜挂了能自己爬起来、
登录态会过期、代理节点会抽风。

这个仓库收的是这一层的**运维脚本**和**踩坑记录**——每一条都对应一次真实的半夜故障。

> 桥接本体（QQ ↔ DSH 协议适配）不是这个项目，见 [Derpyu520/qq-bridge](https://github.com/Derpyu520/qq-bridge)。
> 本仓库是**跑在它外面的那一圈**：启动器、守望、备份、探针、诊断。

---

## 这个仓库解决什么

| 问题 | 表现 | 本仓库的方案 |
|---|---|---|
| 开机自启弹黑框 | 每次登录跳出一个 cmd 窗口，关掉就全停了 | [无窗口启动](docs/01-no-window-launch.md) |
| DSH 换端口后失联 | 智能体"一声不吭"，日志里全是连不上 | [端口自动发现](docs/02-dsh-random-port.md) |
| 服务半夜挂掉 | 早上发现一整个上午不在线 | [服务守望](docs/03-watchdog.md) |
| 桥接连错账号 | 机器人用别人的号说话 | [账号守卫](docs/03-watchdog.md#账号守卫防止桥接连到别的账号) |
| 备份"成功"但缺文件 | 恢复时发现插件全没了 | [备份黑名单陷阱](docs/04-backup.md) |
| 上游模型批量下架 | 一直报 `service info not found`，以为是封号 | [模型可用性探测](docs/05-model-probe.md) |
| 代理节点"能用但不通" | 测速超时，实际是服务端出口故障 | [节点诊断](docs/06-proxy-diagnostics.md) |

---

## 目录

```
scripts/
  watch-fish.py              服务守望：端口漂移/进程掉线/账号连错 自动修复
  start-hidden.ps1           无窗口启动器（Start-Process / CREATE_NO_WINDOW 方案）
  daily-scheduler.py         每日定时任务的常驻调度
  backup-dsh.py              带黑名单的增量备份
  workbuddy/probe-models.mjs 批量探测模型可用性
  clash/node-delay.mjs       节点延迟批量测速
docs/
  01-no-window-launch.md     无窗口启动：为什么 cmd start 没用（含 wscript+vbs 方案）
  02-dsh-random-port.md      DSH 随机端口与桥接失联
  03-watchdog.md             守望进程该检查什么、不该检查什么
  04-backup.md               备份的三个坑（node_modules / 长路径 / 凭据）
  05-model-probe.md          多账号模型探针
  06-proxy-diagnostics.md    代理节点诊断与订阅对比
  07-lessons.md              杂项：Cookie、地区判断、编码
config/
  paths.example.json         所有本机路径集中在这里
  clash.example.json         Clash 外部控制器配置示例
```

---

## 快速开始

```bash
git clone https://github.com/Linksupport/dsh-qq-ops.git
cd dsh-qq-ops

# 1. 把本机路径填进去
cp config/paths.example.json config/paths.json
#   编辑 config/paths.json —— 脚本会自动读取（优先级：环境变量 > config/paths.json > 默认值）

# 2. 起守望
python scripts/watch-fish.py --once     # 先跑一次看输出
python scripts/watch-fish.py            # 常驻

# 3. 配开机自启
#    用 scripts/start-hidden.ps1（或任务计划 + wscript/vbs 包装，见 docs/01-no-window-launch.md）
```

---

## 设计取舍

**为什么不做一个大而全的管理程序？**

这些东西的寿命都以年计，而 DSH 的版本迭代是周级的。每加一层抽象就多一个要跟着改的地方。
所以这里每个脚本都是**单文件、零依赖（除标准库）、可直接删**——某个失效了不影响其它。

**为什么大量注释在讲"为什么"而不是"是什么"？**

因为下一次坏掉的原因几乎总是同一个：有人（包括我自己）觉得这行注释里的判断多余，删了。
写清楚"删了会发生什么"，比写清楚"这行在干什么"有用得多。

---

## 环境

- Windows 10/11
- Python 3.9+（脚本只用标准库）
- PowerShell 5.1 或 7+
- Node.js 22+（只有探针脚本需要）

---

## 许可

MIT。文档里的踩坑记录随便拿走。

**注意**：脚本默认假设你已经自行安装并配置好了 DSH、SnowLuma、QQ，
本仓库不含任何第三方专有组件的分发。
