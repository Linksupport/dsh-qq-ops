#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务守望：常驻检查关键端口，缺哪个补哪个。

为什么需要它
============
原本靠 Windows 任务计划定时启动整套服务，但这套方案有两个毛病：

  1. 电脑关机/休眠时任务不跑。`StartWhenAvailable` 并不总能补救 ——
     实测出现过 `NumberOfMissedRuns: 3`，整个上午服务没起，智能体离线
     几小时没人发现。
  2. 想给任务加"登录时"触发器需要管理员权限，普通账户改不了。

所以改成常驻守望：每 N 秒看一眼几个端口，缺哪个补哪个。
好处是不依赖任务计划的可靠性，也不需要提权。

检查项
======
  9988   TTS 服务            → 没监听就拉起
  3000   OneBot HTTP         → 没监听就确认上游在跑，不在就起
  3001   OneBot WS           → 同上
  3100   桥接                → 没监听就起（并清掉 stale lock）
  ——     机器人账号          → 连错账号就按 onebot_<QQ>.json 修正端点并重启桥接
  ——     DSH 端口            → 变了就改配置并重启桥接

不该做的事
==========
不自动启动 QQ 客户端。那是用户的主动行为，守望代劳会导致
"半夜被拉起来的 QQ"这种意外。检测到 QQ 没开时只记日志。

用法
====
    python watch-fish.py                 # 常驻（默认 120 秒一次）
    python watch-fish.py --once          # 只检查一次就退出
    python watch-fish.py --interval 60   # 自定义间隔
"""

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
import datetime

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

# ── 路径与配置（优先级：环境变量 > config/paths.json > 默认值）───────────
def _load_paths_config():
    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'config', 'paths.json')
    if not os.path.isfile(cfg_path):
        return {}
    try:
        with open(cfg_path, encoding='utf-8-sig') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _expand(val):
    if not val:
        return ''
    return os.path.expanduser(os.path.expandvars(str(val)))


_CFG = _load_paths_config()
_PORTS = _CFG.get('ports') if isinstance(_CFG.get('ports'), dict) else {}


def _cfg(env_key, cfg_key, default=''):
    v = os.environ.get(env_key)
    if v:
        return _expand(v)
    v = _CFG.get(cfg_key)
    if v:
        return _expand(v)
    return default


NODE = _cfg('DSH_NODE', 'node', r'C:\Program Files\nodejs\node.exe')
VENV_PY = _cfg('TTS_PYTHON', 'tts_python', sys.executable)
UPSTREAM_DIR = _cfg('ONEBOT_UPSTREAM_DIR', 'onebot_upstream_dir', '')
ONEBOT_AUTOLOAD = _cfg('ONEBOT_AUTOLOAD', 'onebot_autoload', '')
TTS_SCRIPT = _cfg('TTS_SCRIPT', 'tts_script', '')
BRIDGE_DIR = _cfg('BRIDGE_DIR', 'bridge_dir', '')
BRIDGE_ENTRY = _cfg('BRIDGE_ENTRY', 'bridge_entry', r'src\bridge.js')
BRIDGE_LOCK = os.path.join(BRIDGE_DIR, 'state', 'bridge.lock') if BRIDGE_DIR else ''
LOG = _cfg('WATCH_LOG', 'watch_log', os.path.join(BRIDGE_DIR or '.', 'state', 'watch-fish.log'))

# 期望的机器人账号（不配则跳过检查）。填了就会核对实际登录账号，防止"连错账号说话"。
EXPECTED_BOT_QQ = str(_cfg('EXPECTED_BOT_QQ', 'expected_bot_qq', '')).strip()
ONEBOT_CONFIG_DIR = _cfg('ONEBOT_CONFIG_DIR', 'onebot_config_dir', '')

PORT_TTS = int(_PORTS.get('tts') or 9988)
PORT_ONEBOT_HTTP = int(_PORTS.get('onebot_http') or 3000)
PORT_ONEBOT_WS = int(_PORTS.get('onebot_ws') or 3001)
PORT_BRIDGE = int(_PORTS.get('bridge_console') or 3100)
DEFAULT_INTERVAL = int(_CFG.get('watch_interval_seconds') or 120)


def log(msg):
    ts = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    line = f'[{ts}] {msg}'
    print(line, flush=True)
    try:
        log_dir = os.path.dirname(os.path.abspath(LOG))
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        with open(LOG, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def port_open(port, host='127.0.0.1', timeout=2):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def proc_running(pattern):
    """命令行里含 pattern 的 node/python 进程是否存在。用 CIM 查，不依赖 psutil。"""
    try:
        r = subprocess.run(
            ['powershell.exe', '-NoProfile', '-Command',
             f"Get-CimInstance Win32_Process -Filter \"Name='node.exe' OR Name='python.exe'\" | "
             f"Where-Object {{ $_.CommandLine -match '{pattern}' }} | "
             f"Select-Object -ExpandProperty ProcessId"],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30)
        return bool((r.stdout or '').strip())
    except Exception:
        return False


def start_hidden(exe, args, workdir):
    """无窗口启动。

    关键在 CREATE_NO_WINDOW —— 它让子进程根本不分配控制台。
    对比几种常见写法：
      · `cmd /c start`     → 一定会闪一个窗口
      · `Start-Process -WindowStyle Hidden` → 有时仍会闪（取决于父进程有无控制台）
      · subprocess + CREATE_NO_WINDOW     → 最干净，不经过 cmd
    """
    try:
        subprocess.Popen(
            [exe] + list(args),
            cwd=workdir,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
        return True
    except Exception as e:
        log(f'  启动失败 {exe} {args}: {type(e).__name__}: {e}')
        return False


# ── 各项检查 ─────────────────────────────────────────────────────────────
def ensure_tts():
    if port_open(PORT_TTS):
        return 'ok'
    if not TTS_SCRIPT or not os.path.exists(TTS_SCRIPT):
        log(f'  TTS 脚本不存在: {TTS_SCRIPT}')
        return 'missing-script'
    log('  TTS 未运行，拉起')
    start_hidden(VENV_PY, [TTS_SCRIPT], os.path.dirname(TTS_SCRIPT))
    return 'started'


def ensure_onebot():
    """上游 OneBot 网关 + 注入。"""
    if port_open(PORT_ONEBOT_HTTP) and port_open(PORT_ONEBOT_WS):
        return 'ok'

    if UPSTREAM_DIR and not proc_running(r'index\.mjs'):
        log('  上游网关未运行，拉起')
        start_hidden(NODE, ['./index.mjs'], UPSTREAM_DIR)
        time.sleep(22)   # 给它启动时间

    # QQ 客户端在不在（注入的前提）
    try:
        r = subprocess.run(
            ['powershell.exe', '-NoProfile', '-Command',
             "Get-Process -Name QQ -ErrorAction SilentlyContinue | "
             "Select-Object -ExpandProperty Id"],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=20)
        qq_pids = (r.stdout or '').strip()
    except Exception:
        qq_pids = ''

    if not qq_pids:
        log('  ⚠️ QQ 没在运行，OneBot 起不来（不自动开 QQ，那是用户的事）')
        return 'no-qq'

    log('  尝试自动注入…')
    if ONEBOT_AUTOLOAD and os.path.exists(ONEBOT_AUTOLOAD):
        try:
            r = subprocess.run([VENV_PY, ONEBOT_AUTOLOAD], capture_output=True, text=True,
                               encoding='utf-8', errors='replace', timeout=120)
            for line in (r.stdout or '').strip().splitlines()[-2:]:
                log('    ' + line.strip())
        except Exception as e:
            log(f'    注入异常: {type(e).__name__}: {e}')

    time.sleep(5)
    return 'injected' if port_open(PORT_ONEBOT_HTTP) else 'inject-failed'


def probe_dsh_port():
    """扫所有监听端口，找出真正的 DSH Web GUI。

    判据（实测校准）
    ----------------
    DSH Web GUI → HTTP 401 + Content-Type: text/plain + body 含 "dsh"
    其它服务    → HTTP 401 + application/json，或 404 + "Not Found"

    为什么必须看 body 而不只看状态码/Content-Type：
      踩过两次坑 ——
      ① 只看 `Content-Type: text/plain`，结果把某个 404 端口当成了 DSH；
      ② 只扫 59000-66000 段，但 DSH 那次落在 51549，直接漏掉。
    DSH 的端口是**随机分配**的，不能预设范围。
    """
    candidates = []
    cur_port = None
    try:
        cfg_path = os.path.join(BRIDGE_DIR, 'config.json')
        with open(cfg_path, encoding='utf-8-sig') as f:
            _cfg = json.load(f)
        m = re.search(r':(\d+)', str(_cfg.get('dsh', {}).get('baseUrl') or ''))
        if m:
            cur_port = int(m.group(1))
    except Exception:
        pass

    try:
        r = subprocess.run(['netstat', '-ano'], capture_output=True, text=True,
                           encoding='utf-8', errors='replace', timeout=30)
        for line in (r.stdout or '').splitlines():
            m = re.search(r'127\.0\.0\.1:(\d+)\s+.*LISTENING', line)
            if not m:
                continue
            port = int(m.group(1))
            if port not in candidates:
                candidates.append(port)
    except Exception:
        return None

    # 配置里那个端口如果确实是 DSH，优先信任，别乱改
    if cur_port and cur_port in candidates and _is_dsh(cur_port):
        return cur_port
    for port in candidates:
        if _is_dsh(port):
            return port
    return None


def _is_dsh(port):
    """这个端口是不是 DSH Web GUI。"""
    import urllib.request
    import urllib.error
    try:
        req = urllib.request.Request(f'http://127.0.0.1:{port}/')
        try:
            r = urllib.request.urlopen(req, timeout=2)
            # 200 也可能是 DSH（未启用鉴权时）
            body = r.read(300).decode('utf-8', 'replace').lower()
            return 'dsh' in body
        except urllib.error.HTTPError as he:
            body = he.read(300).decode('utf-8', 'replace').lower()
            ctype = (he.headers.get('Content-Type') or '').lower()
            return he.code == 401 and 'text/plain' in ctype and 'dsh' in body
        except Exception:
            return False
    except Exception:
        return False


def kill_by_pattern(pat):
    """杀掉命令行匹配的 node/python 进程。"""
    try:
        subprocess.run(
            ['powershell.exe', '-NoProfile', '-Command',
             f"Get-CimInstance Win32_Process -Filter \"Name='node.exe' OR Name='python.exe'\" | "
             f"Where-Object {{ $_.CommandLine -match '{pat}' }} | "
             f"ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30)
        return True
    except Exception:
        return False


def ensure_dsh_port():
    """桥接配置里的 DSH 端口还对不对；不对就改并重启桥接。

    DSH 每次启动都换端口。桥接只在**启动时**发现端口（`discoverDshPort`），
    所以 DSH 在桥接运行期间重启的话，桥接会直接退出（事件流结束），
    下次重启才能自动发现。守望在这里补上这一环。
    """
    if not BRIDGE_DIR:
        return 'no-dir'
    cfg_path = os.path.join(BRIDGE_DIR, 'config.json')
    if not os.path.exists(cfg_path):
        return 'no-config'
    try:
        with open(cfg_path, encoding='utf-8-sig') as f:
            cfg = json.load(f)
        cur = str(cfg.get('dsh', {}).get('baseUrl') or '')
        m = re.search(r':(\d+)', cur)
        cur_port = int(m.group(1)) if m else None
    except Exception as e:
        log(f'  读 config.json 失败: {e}')
        return 'read-fail'

    real = probe_dsh_port()
    if real is None:
        return 'dsh-not-found'
    if real == cur_port:
        return 'ok'

    log(f'  ⚠️ DSH 端口变了：{cur_port} -> {real}，更新 config.json')
    try:
        cfg.setdefault('dsh', {})['baseUrl'] = f'http://127.0.0.1:{real}'
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        if port_open(PORT_BRIDGE):
            log('    重启桥接以应用新端口')
            kill_by_pattern(r'bridge\.js')
            time.sleep(2)
            try:
                os.remove(BRIDGE_LOCK)
            except Exception:
                pass
            start_hidden(NODE, [BRIDGE_ENTRY], BRIDGE_DIR)
            time.sleep(20)
        return 'updated'
    except Exception as e:
        log(f'    更新失败: {e}')
        return 'write-fail'


def ensure_bridge():
    if port_open(PORT_BRIDGE):
        return 'ok'
    if not BRIDGE_DIR:
        return 'no-dir'
    log('  桥接未运行，拉起')
    try:
        os.remove(BRIDGE_LOCK)
    except Exception:
        pass
    start_hidden(NODE, [BRIDGE_ENTRY], BRIDGE_DIR)
    return 'started'


def _pick_enabled_server(servers):
    """从 httpServers / wsServers 列表中优先取未禁用的第一项。"""
    if not isinstance(servers, list):
        return {}
    for item in servers:
        if isinstance(item, dict) and item.get('enable', True) is not False:
            return item
    for item in servers:
        if isinstance(item, dict):
            return item
    return {}


def _read_snowluma_endpoint():
    """从桥接 config.json 读出 SnowLuma 的 HTTP 端点与令牌。"""
    if not BRIDGE_DIR:
        return None, None
    cfg_path = os.path.join(BRIDGE_DIR, 'config.json')
    if not os.path.exists(cfg_path):
        return None, None
    try:
        with open(cfg_path, encoding='utf-8-sig') as f:
            cfg = json.load(f)
        sl = cfg.get('snowluma') or {}
        url = str(sl.get('httpUrl') or '').rstrip('/')
        token = str(sl.get('accessToken') or '')
        return (url or None), (token or None)
    except Exception as e:
        log(f'  读 snowluma 端点失败: {e}')
        return None, None


def _query_bot_account(url, token, timeout=6):
    """问 OneBot「你是谁」，返回 (user_id, nickname) 或 (None, reason)。"""
    import urllib.request
    import urllib.error
    if not url:
        return None, None
    req = urllib.request.Request(f'{url}/get_login_info')
    if token:
        req.add_header('Authorization', f'Bearer {token}')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = json.loads(r.read().decode('utf-8', 'replace'))
        data = body.get('data') or {}
        uid = data.get('user_id')
        return (str(uid) if uid is not None else None), data.get('nickname')
    except urllib.error.HTTPError as he:
        # 令牌不对 / OneBot 未就绪都会走到这里
        if he.code == 401:
            return None, '(令牌无效)'
        return None, f'(HTTP {he.code})'
    except Exception as e:
        return None, f'({type(e).__name__})'


def ensure_bot_account():
    """确认桥接控制的是期望的机器人账号，不是别人的。

    为什么需要这个
    --------------
    桥接的「自愈」逻辑在连不上配置里的端点时会遍历 `onebot_*.json`，
    用**第一个探测成功**的账号端点覆盖配置，并写回 config.json。

    在多账号同机运行的环境下，只要目标机器人账号的端口有一瞬间连不上，
    端点就可能被永久改到另一个账号上，表现为「机器人用别人的号说话」。
    这里每轮校验一次实际登录账号，不对就修正端点并重启桥接。
    """
    if not EXPECTED_BOT_QQ:
        return 'skip'                      # 没配就不管，避免误伤
    if not BRIDGE_DIR:
        return 'no-dir'
    url, token = _read_snowluma_endpoint()
    if not url:
        return 'no-endpoint'

    uid, nick = _query_bot_account(url, token)
    if uid is None:
        # 端口不通或令牌无效 —— 这是「上游没起来」，交给 ensure_onebot() 处理，
        # 不要在这里改配置，否则可能与自愈互相打架。
        return 'unknown'
    if uid == EXPECTED_BOT_QQ:
        return 'ok'

    log(f'  ⚠️ 桥接连的是账号 {uid}（{nick}），期望 {EXPECTED_BOT_QQ}，修正端点')
    return _repair_bot_account()


def _repair_bot_account():
    """按 OneBot 配置目录里的 per-account 文件，把端点改回期望账号。"""
    if not BRIDGE_DIR:
        return 'no-dir'
    cfg_path = os.path.join(BRIDGE_DIR, 'config.json')
    if not ONEBOT_CONFIG_DIR:
        log('    未配置 onebot_config_dir，无法定位正确端点')
        return 'no-onebot-dir'
    target = os.path.join(ONEBOT_CONFIG_DIR, f'onebot_{EXPECTED_BOT_QQ}.json')
    if not os.path.exists(target):
        log(f'    找不到 {target}，无法修正')
        return 'no-onebot-file'

    try:
        with open(target, encoding='utf-8-sig') as f:
            ob = json.load(f)
        net = ob.get('networks') or {}
        http_srv = _pick_enabled_server(net.get('httpServers'))
        ws_srv = _pick_enabled_server(net.get('wsServers'))
        http_port = int(http_srv.get('port') or PORT_ONEBOT_HTTP)
        ws_port = int(ws_srv.get('port') or PORT_ONEBOT_WS)
        http_token = str(
            http_srv.get('accessToken') or http_srv.get('token')
            or ws_srv.get('accessToken') or ws_srv.get('token') or ''
        )
    except Exception as e:
        log(f'    解析 {target} 失败: {e}')
        return 'parse-fail'

    try:
        with open(cfg_path, encoding='utf-8-sig') as f:
            cfg = json.load(f)
        sl = cfg.setdefault('snowluma', {})
        old_ws = sl.get('wsUrl')
        sl['wsUrl'] = f'ws://127.0.0.1:{ws_port}'
        sl['httpUrl'] = f'http://127.0.0.1:{http_port}'
        if http_token:
            sl['accessToken'] = http_token
        # 关掉自动跟随发现的端点，防止桥接重启瞬间再次自愈切回其它账号形成死循环
        sl['followDiscoveredEndpoint'] = False
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log(f'    更新 {cfg_path} 失败: {e}')
        return 'write-fail'

    log(f'    端点 {old_ws} → {sl["wsUrl"]}（已设 followDiscoveredEndpoint=false），重启桥接')
    kill_by_pattern(r'bridge\.js')
    time.sleep(2)
    if BRIDGE_LOCK:
        try:
            os.remove(BRIDGE_LOCK)
        except Exception:
            pass
    start_hidden(NODE, [BRIDGE_ENTRY], BRIDGE_DIR)
    time.sleep(20)
    return 'repaired'


# ── 主循环 ───────────────────────────────────────────────────────────────
def check_once():
    status = {}
    status['tts'] = ensure_tts()
    status['onebot'] = ensure_onebot()
    status['bot-account'] = ensure_bot_account()   # 放在 bridge 之前，先修端点再查存活
    status['dsh-port'] = ensure_dsh_port()
    status['bridge'] = ensure_bridge()

    ok_values = ('ok', 'skip')        # skip = 未配置 expected_bot_qq，不算异常
    if all(v in ok_values for v in status.values()):
        log('✓ 全部正常 (tts/onebot/bot-account/dsh-port/bridge)')
    else:
        log(f'状态: {json.dumps(status, ensure_ascii=False)}')
    return status


def main():
    ap = argparse.ArgumentParser(description='服务守望')
    ap.add_argument('--once', action='store_true', help='只检查一次')
    ap.add_argument('--interval', type=int, default=DEFAULT_INTERVAL, help='检查间隔秒数')
    args = ap.parse_args()

    if args.once:
        check_once()
        return

    log('=' * 50)
    log('服务守望启动')
    log(f'每 {args.interval} 秒检查一次')
    while True:
        try:
            check_once()
        except Exception as e:
            log(f'检查异常: {type(e).__name__}: {e}')
        time.sleep(args.interval)


if __name__ == '__main__':
    main()
