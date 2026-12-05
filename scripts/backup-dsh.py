#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""带黑名单的 DSH 备份。

为什么是黑名单而不是白名单
==========================
第一版用白名单（只备份 profiles/plugins/sessions/…），理由是"不该漏东西"，
结果正好相反：**新增目录被静默漏掉**。而白名单一旦写死，加新功能就必须记得改脚本 ——
没人记得。

改成黑名单：默认备份 `~/.dsh` 下的一切，只跳过明确能从别处重建的。
新增目录自动被包含，不需要改脚本。

三个踩过的坑
============
1. **node_modules 不能排除**
   最初 `EXCLUDE_ALWAYS` 里有 `node_modules`，看起来合理（"能 npm install 重建"）。
   但 `~/.dsh/profiles/desktop/node_modules` 就是**所有 DSH 插件的本体**，
   排除后备份的 profiles 只有 2.3 MB（源 324 MB），恢复时插件全没了。
   结论：.dsh 里的 node_modules 必须备份；工作区里那种才跳过。

2. **Windows 260 字符路径限制**
   Python 的 shutil 深路径抛 `WinError 206`。两个办法：
     · `\\\\?\\` 前缀（本脚本对单文件用这个）
     · robocopy（对外部工作区整目录用这个，更省事）

3. **凭据在备份里**
   备份含 `.credentials.yaml`。所以默认只放本地，不上云不分享。
   要上云请先自己加密。

用法
====
    python backup-dsh.py                  # 备份到默认位置
    python backup-dsh.py --zip            # 额外打 zip
    python backup-dsh.py --keep 5         # 保留最近 5 份
    python backup-dsh.py --include-cache  # 连 cache/runtimes 一起（慢）
    python backup-dsh.py --list           # 只列现有备份
    python backup-dsh.py --with-external  # 连外部工作区一起

恢复
====
    1. 关掉 DSH
    2. 把当前 ~/.dsh 改名（如 .dsh.old），**别直接覆盖**
    3. 把备份内容拷回 ~/.dsh
    4. 启动 DSH
"""

import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys
import zipfile

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

# ── 配置（优先级：环境变量 > config/paths.json > 默认值）───────────────────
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
    return os.path.expanduser(os.path.expandvars(str(val))) if val else ''


_CFG = _load_paths_config()


def _cfg(env_key, cfg_key, default):
    v = os.environ.get(env_key)
    if v:
        return _expand(v)
    v = _CFG.get(cfg_key)
    if v:
        return _expand(v)
    return default


SRC = _cfg('DSH_HOME', 'dsh_home', os.path.expanduser(r'~\.dsh'))
DEST_ROOT = _cfg('DSH_BACKUP_DIR', 'dsh_backup_dir', os.path.join(os.path.expanduser('~'), 'dsh-backup'))

# 外部工作区：不在 ~/.dsh 里，但实际在用。
# 键 = 备份目录里的名字，值 = 源路径。新加一行就行，不用改别的代码。
# 用环境变量 DSH_BACKUP_EXTERNAL 传 JSON 可完全替换，例如：
#   {"ws-main": "D:\\work\\main"}
EXTERNAL = {}

# 外部工作区里跳过的子目录（体积大 / 可重建）
EXTERNAL_EXCLUDE = {
    'node_modules', '__pycache__', '.git', '.venv', 'venv',
    'cache', '.cache', 'Temp', 'temp', 'tmp',
}

# 这些能重建，默认不备份（省几百 MB）
EXCLUDE_DEFAULT = {'cache', 'dsh-runtimes', 'logs'}

# ⚠️ 这里**不要**放 node_modules —— 见文件头"坑 1"。
EXCLUDE_ALWAYS = set()

# 单文件超过这个大小就跳过并告警（防止误备份大镜像）
MAX_FILE_MB = 500


def log(msg):
    print(msg, flush=True)


def _load_external():
    """从环境变量读外部工作区配置（JSON）。"""
    raw = os.environ.get('DSH_BACKUP_EXTERNAL', '')
    if not raw:
        return dict(EXTERNAL)
    try:
        data = json.loads(raw)
        return {str(k): str(v) for k, v in data.items()}
    except Exception as e:
        log(f'⚠️ DSH_BACKUP_EXTERNAL 解析失败（忽略）: {e}')
        return dict(EXTERNAL)


def dir_size_mb(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total / (1024 * 1024)


def list_backups():
    if not os.path.isdir(DEST_ROOT):
        log(f'还没有备份目录: {DEST_ROOT}')
        return
    items = []
    for name in os.listdir(DEST_ROOT):
        p = os.path.join(DEST_ROOT, name)
        if not os.path.isdir(p):
            continue
        try:
            mt = datetime.datetime.fromtimestamp(os.path.getmtime(p))
        except OSError:
            continue
        items.append((mt, name, dir_size_mb(p), p))
    if not items:
        log('还没有备份')
        return
    items.sort(reverse=True)
    log(f'=== 现有备份（{len(items)} 份）===')
    for mt, name, size, p in items:
        log(f'  {mt.strftime("%Y-%m-%d %H:%M")}  {size:8.1f} MB  {p}')


def copy_filtered(src, dst, excludes, skipped):
    """按黑名单复制，返回 (文件数, 字节数)。"""
    nfiles = 0
    nbytes = 0
    os.makedirs(dst, exist_ok=True)
    for entry in os.scandir(src):
        name = entry.name
        target = os.path.join(dst, name)
        if entry.is_dir(follow_symlinks=False):
            if name in excludes:
                skipped[name] = skipped.get(name, 0) + dir_size_mb(entry.path)
                continue
            f, b = copy_filtered(entry.path, target, excludes, skipped)
            nfiles += f
            nbytes += b
        else:
            try:
                size = entry.stat().st_size
            except OSError:
                continue
            if size > MAX_FILE_MB * 1024 * 1024:
                log(f'    [跳过] {name} 超过 {MAX_FILE_MB} MB')
                continue
            try:
                shutil.copy2(entry.path, target)
                nfiles += 1
                nbytes += size
            except (OSError, PermissionError) as e:
                # 坑 2：Windows 超长路径。用 \\?\ 前缀重试一次
                if 'WinError 206' in str(e) or 'too long' in str(e).lower():
                    try:
                        src_long = '\\\\?\\' + os.path.abspath(entry.path)
                        dst_long = '\\\\?\\' + os.path.abspath(target)
                        shutil.copy2(src_long, dst_long)
                        nfiles += 1
                        nbytes += size
                        continue
                    except Exception as e2:
                        log(f'    [长路径仍失败] {name}: {e2}')
                        continue
                log(f'    [警告] {name}: {e}')
    return nfiles, nbytes


def backup_external(dst_root, only=None):
    """备份外部工作区。用 robocopy —— 原生支持超长路径。"""
    results = []
    for label, path in _load_external().items():
        if only and label not in only:
            continue
        if not os.path.isdir(path):
            log(f'  [跳过] {label}: 源不存在 {path}')
            continue
        dst = os.path.join(dst_root, label)
        log(f'  {label}  <-  {path}')
        cmd = ['robocopy', path, dst, '/E', '/NFL', '/NDL', '/NJH', '/NJS',
               '/R:1', '/W:1', '/XD'] + list(EXTERNAL_EXCLUDE)
        try:
            r = subprocess.run(cmd, capture_output=True, text=True,
                               encoding='utf-8', errors='replace', timeout=3600)
            # robocopy 退出码 0-7 都算成功（8+ 才是错误）
            code = r.returncode
            if os.path.isdir(dst):
                size = dir_size_mb(dst)
                results.append((label, code, size))
                log(f'    {"✅" if code < 8 else "⚠️"} {size:.1f} MB (robocopy exit={code})')
            else:
                log('    ⚠️ 目标目录未创建')
        except subprocess.TimeoutExpired:
            log('    ⚠️ 超时（1 小时）')
        except Exception as e:
            log(f'    ⚠️ 失败: {e}')
    return results


def make_zip(src_dir, zip_path):
    log(f'  打包 {os.path.basename(zip_path)}…')
    n = 0
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for root, _dirs, files in os.walk(src_dir):
            for f in files:
                full = os.path.join(root, f)
                arc = os.path.relpath(full, src_dir)
                try:
                    z.write(full, arc)
                    n += 1
                except (OSError, PermissionError):
                    pass
    size_mb = os.path.getsize(zip_path) / (1024 * 1024)
    log(f'  ✅ zip 完成：{n} 个文件，{size_mb:.1f} MB')
    return zip_path


def prune(keep):
    """只保留最近 keep 份目录备份（及对应 zip 压缩包）。"""
    if not os.path.isdir(DEST_ROOT):
        return
    dirs = []
    zips = []
    for name in os.listdir(DEST_ROOT):
        p = os.path.join(DEST_ROOT, name)
        if os.path.isdir(p) and name.startswith('dsh-'):
            dirs.append((os.path.getmtime(p), p))
        elif os.path.isfile(p) and name.startswith('dsh-') and name.endswith('.zip'):
            zips.append((os.path.getmtime(p), p))
    dirs.sort(reverse=True)
    for _, p in dirs[keep:]:
        log(f'  清理旧备份: {os.path.basename(p)}')
        shutil.rmtree(p, ignore_errors=True)
    zips.sort(reverse=True)
    for _, p in zips[keep:]:
        log(f'  清理旧压缩包: {os.path.basename(p)}')
        try:
            os.remove(p)
        except OSError:
            pass


def main():
    ap = argparse.ArgumentParser(description='备份 DSH 用户目录')
    ap.add_argument('--zip', action='store_true', help='额外打 zip')
    ap.add_argument('--keep', type=int, default=3, help='保留几份（默认 3）')
    ap.add_argument('--include-cache', action='store_true', help='连 cache/runtimes 一起备')
    ap.add_argument('--list', action='store_true', help='只列出备份')
    ap.add_argument('--with-external', action='store_true', help='同时备份外部工作区')
    ap.add_argument('--external-only', metavar='NAME', help='只备某个外部工作区（跳过 ~/.dsh）')
    args = ap.parse_args()

    if args.list:
        list_backups()
        return 0

    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')

    if args.external_only:
        ext = _load_external()
        if args.external_only not in ext:
            log(f'❌ 未配置名为 "{args.external_only}" 的外部工作区（可用环境变量 DSH_BACKUP_EXTERNAL 配置）')
            return 1
        dst = os.path.join(DEST_ROOT, f'ext-{args.external_only}-{stamp}')
        os.makedirs(dst, exist_ok=True)
        log(f'=== 只备份外部工作区: {args.external_only} ({stamp}) ===')
        backup_external(dst, only={args.external_only})
        if args.zip:
            try:
                make_zip(dst, dst + '.zip')
            except Exception as e:
                log(f'  ⚠️ zip 失败: {e}')
        return 0

    if not os.path.isdir(SRC):
        log(f'❌ 源目录不存在: {SRC}')
        return 1

    dst = os.path.join(DEST_ROOT, f'dsh-{stamp}')

    excludes = set(EXCLUDE_DEFAULT) | set(EXCLUDE_ALWAYS)
    if args.include_cache:
        excludes -= set(EXCLUDE_DEFAULT)
        excludes |= set(EXCLUDE_ALWAYS)

    log(f'=== DSH 备份 {stamp} ===')
    log(f'  源: {SRC}')
    log(f'  目标: {dst}')
    log(f'  排除: {", ".join(sorted(excludes)) or "（无）"}')
    log('')

    skipped = {}
    t0 = datetime.datetime.now()
    nfiles, nbytes = copy_filtered(SRC, dst, excludes, skipped)
    elapsed = (datetime.datetime.now() - t0).total_seconds()

    log('')
    log(f'✅ 复制完成：{nfiles} 个文件，{nbytes / 1024 / 1024 / 1024:.2f} GB，用时 {elapsed:.1f}s')
    if skipped:
        log('  跳过的目录（可重建）：')
        for name, mb in sorted(skipped.items()):
            log(f'    {name}: {mb:.0f} MB')

    if args.with_external:
        ext_target = os.path.join(dst, '_external')
        log('')
        log('=== 备份外部工作区 ===')
        os.makedirs(ext_target, exist_ok=True)
        backup_external(ext_target)

    if args.zip:
        try:
            make_zip(dst, dst + '.zip')
        except Exception as e:
            log(f'  ⚠️ zip 失败: {e}')

    if args.keep > 0:
        prune(args.keep)

    log('')
    log(f'恢复：关掉 DSH → 当前 ~/.dsh 改名备份 → 拷回备份内容 → 启动 DSH')
    log('⚠️ 备份含登录凭据，不要上传到公开位置。上云请先加密。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
