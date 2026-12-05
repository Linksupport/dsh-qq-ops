# 定时任务的常驻调度器
#
# 为什么不用 Windows 任务计划
# ==========================
# 任务计划是独立进程，出问题不容易看到：
#   · 跑失败了日志在哪里？要专门去找。
#   · 想临时跳过一次怎么办？要去改任务定义。
#   · 电脑休眠错过的场次不会补（NumberOfMissedRuns 会悄悄累积）。
#
# 挂在自己的会话/进程里挂着，好处是能直接看到输出、随时停、随时查。
#
# 做法
# ====
# 一个死循环：睡到下一个目标时刻，跑一次，再睡。
# 比 cron 朴素，但可读、可停、出错能立刻看见。
#
# 用法
# ====
#   python daily-scheduler.py --at 08:10 --once                      # 只查看下次执行时刻
#   python daily-scheduler.py --at 08:10 --cmd "python checkin.py"   # 每天定时执行指定命令
#
# 注意
# ====
# 跨天时用"下一次目标时刻 - 现在"计算睡眠，不要用固定 sleep(86400)：
# 后者遇到系统时钟校正（NTP）或手动改时间会累积漂移。

import argparse
import datetime
import subprocess
import sys
import time

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass


def log(msg):
    ts = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    print(f'[{ts}] {msg}', flush=True)


def next_run_at(hhmm, now=None):
    """下一次 HH:MM 的时刻（今天还没到就今天，否则明天）。"""
    now = now or datetime.datetime.now()
    h, m = [int(x) for x in hhmm.split(':')]
    target = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if target <= now:
        target += datetime.timedelta(days=1)
    return target


def sleep_until(target):
    """睡到指定时刻。

    分片睡眠的原因：
      · 单次 sleep 太长时间，系统休眠/恢复后会直接"跳过"整段时间，
        醒来时 already past —— 这里每 60 秒醒一次重新算，能正确反应过来。
      · 也便于 Ctrl+C 及时响应。
    """
    while True:
        remain = (target - datetime.datetime.now()).total_seconds()
        if remain <= 0:
            return
        time.sleep(min(60, remain))


def run_command(cmd):
    log(f'执行: {cmd}')
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                           encoding='utf-8', errors='replace', timeout=600)
        out = (r.stdout or '').strip()
        err = (r.stderr or '').strip()
        if out:
            for line in out.splitlines()[-10:]:
                log(f'  {line}')
        if r.returncode != 0:
            log(f'  ⚠️ 退出码 {r.returncode}')
            if err:
                for line in err.splitlines()[-5:]:
                    log(f'  ! {line}')
        else:
            log('  ✅ 完成')
        return r.returncode
    except subprocess.TimeoutExpired:
        log('  ❌ 超时（600s）')
        return -1
    except Exception as e:
        log(f'  ❌ {type(e).__name__}: {e}')
        return -1


def main():
    ap = argparse.ArgumentParser(description='每日定时任务调度器')
    ap.add_argument('--at', default='08:10', help='每天执行的时刻 HH:MM')
    ap.add_argument('--cmd', default='', help='要执行的命令')
    ap.add_argument('--once', action='store_true', help='只算下次时间，不进入循环')
    args = ap.parse_args()

    if not args.cmd:
        nxt = next_run_at(args.at)
        print(f'下次执行时刻：{nxt:%Y-%m-%d %H:%M:%S}')
        if args.once:
            return
        ap.error('--cmd 不能为空（除非只想知道下次时间）')

    log(f'调度器启动：每天 {args.at} 执行')
    log(f'命令：{args.cmd}')

    while True:
        target = next_run_at(args.at)
        log(f'下次执行：{target:%Y-%m-%d %H:%M:%S}（还有 {int((target - datetime.datetime.now()).total_seconds() // 60)} 分钟）')
        sleep_until(target)
        run_command(args.cmd)
        # 跑完不要立刻算下一次 —— 如果命令本身跨过了下一次的目标时刻，
        # 会连跑两次。这里强制至少间隔 60 秒再重新计算。
        time.sleep(60)


if __name__ == '__main__':
    main()
