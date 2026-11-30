# ============================================================
# service_loop.py - 前台服务进程里的主循环（纯 Python，可在桌面用假播放器测试）
#
#   每 1 秒调一次 engine.tick()；每圈轮询播放器（推进串播）和 cmd.json（跳过 / 停止）；
#   每次状态变化把快照写进 state.json；训练完成后等"训练完成"播完再退出。
# 用 time.monotonic 定点推进，不累积误差；服务里持有 WAKE_LOCK 保证 CPU 不睡。
#
# 停摆诊断（2026-11-30，真机反馈"首次锁屏偶发中断、解锁恢复"）：每圈比较两只时钟的步长，
#   - monotonic 和 boottime 一起跳 → 进程被系统冻结/挂起过（OEM 后台冻结、cached-app freezer 之类）；
#   - 只有 boottime 跳（monotonic 不含休眠）→ CPU 真的休眠了（唤醒锁没拿到或被忽略）。
# 汇总进 state.json 的 diag 字段（含播放器自己的音频异常计数），UI 显示成一行，logcat 也各记一行。
# ============================================================

import time

from core.engine import Engine

TICK = 1.0
POLL_SLEEP = 0.05
FINISH_GRACE = 8.0          # 完成后最多等这么久让"训练完成"播完
STALL_GAP = 1.5             # 两圈之间隔了超过这么久就算一次"停摆"（正常一圈 ≈ POLL_SLEEP）


def _boottime():
    """含休眠时间的时钟（CLOCK_BOOTTIME）；平台没有就退回墙上时钟。"""
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return time.time()


class StallMonitor:
    """每圈 check() 一次，记录主循环停摆的次数、总时长和类型（frozen / suspended）。"""

    def __init__(self, now, wall):
        self._now, self._wall = now, wall
        self._t, self._w = now(), wall()
        self.stalls = 0
        self.stall_secs = 0.0
        self.frozen = 0
        self.suspended = 0
        self.last = None

    def check(self):
        """发现停摆返回描述 dict（调用方可往里补上下文），否则 None。"""
        t, w = self._now(), self._wall()
        gap_t, gap_w = t - self._t, w - self._w
        self._t, self._w = t, w
        gap = max(gap_t, gap_w)
        if gap < STALL_GAP:
            return None
        kind = 'frozen' if gap_t >= STALL_GAP else 'suspended'
        self.stalls += 1
        self.stall_secs += gap
        if kind == 'frozen':
            self.frozen += 1
        else:
            self.suspended += 1
        self.last = {'gap': round(gap, 1), 'kind': kind}
        return self.last

    def summary(self):
        return {'stalls': self.stalls, 'stall_secs': round(self.stall_secs, 1),
                'frozen': self.frozen, 'suspended': self.suspended, 'last': self.last}


def describe_diag(d):
    """把 state.json 的 diag 汇总成一行中文给界面显示；没有异常返回 ''。"""
    if not d:
        return ''
    parts = []
    n = d.get('stalls', 0)
    if n:
        kinds = []
        if d.get('frozen'):
            kinds.append('进程被系统冻结 %d 次' % d['frozen'])
        if d.get('suspended'):
            kinds.append('CPU 休眠 %d 次' % d['suspended'])
        parts.append('服务停摆 %d 次、共 %.0f 秒（%s）' % (n, d.get('stall_secs', 0), '，'.join(kinds)))
    a = d.get('audio') or {}
    audio = []
    for key, label in (('clip_timeouts', '语音超时'), ('clip_cut', '语音被掐断'),
                       ('keepalive_restarts', '保活音重启'), ('loop_restarts', '循环音重启')):
        if a.get(key):
            audio.append('%s %d' % (label, a[key]))
    if audio:
        parts.append('音频：' + '、'.join(audio))
    return ('诊断  ' + '  ·  '.join(parts)) if parts else ''


def run(plan, player, files, stop_requested=None, now=time.monotonic, sleep=time.sleep, log=None, wall=None):
    """
    plan:   files.read_plan() 的结果（含 session）
    player: 带 poll() 的播放器（见 service/android_player.py）；有 diag() 就把它并进 state 的 diag.audio
    wall:   含休眠的时钟（默认 CLOCK_BOOTTIME；传了假的 now 又没传 wall 时直接用 now，免得拿真实时间去比）
    返回最终快照。
    """
    log = log or (lambda *a: None)
    if wall is None:
        wall = _boottime if now is time.monotonic else now
    session_id = plan.get('session', '')
    engine = Engine(plan, player)
    monitor = StallMonitor(now, wall)
    player_diag = getattr(player, 'diag', None)

    def diag():
        d = monitor.summary()
        if player_diag:
            try:
                d['audio'] = player_diag()
            except Exception as e:           # 诊断本身绝不能把服务弄死
                log('player diag failed: %r' % (e,))
        return d

    def write_state(running):
        snap = engine.snapshot()
        snap['diag'] = diag()
        try:
            files.write_state(snap, session_id, running=running)
        except Exception as e:               # 磁盘满之类：少写一次状态，别让训练停下
            log('write_state failed: %r' % (e,))

    engine.start()
    write_state(True)
    log('session %s started: %d segments, %ds' % (session_id, len(engine.timeline), engine.total_secs))

    last_seq = 0                        # begin() 已清掉旧命令；服务冷启动期间用户点的跳过要补上
    next_tick = now() + TICK
    finished_at = None
    try:
        while True:
            if stop_requested and stop_requested():
                log('stop requested by host')
                break

            stall = monitor.check()
            if stall:
                stall['real_secs'] = engine.real_secs
                stall['seg'] = engine.seg_index
                log('stall: loop paused %.1fs (%s) at real_secs=%d seg=%d'
                    % (stall['gap'], stall['kind'], engine.real_secs, engine.seg_index))

            last_seq, cmd = files.poll_cmd(last_seq)
            if cmd == 'stop':
                log('stop command')
                break
            if cmd == 'skip' and not engine.finished:
                engine.skip()
                next_tick = now() + TICK
                write_state(True)

            player.poll()

            t = now()
            if not engine.finished and t >= next_tick:
                engine.tick()
                next_tick += TICK
                if next_tick <= t:              # 被长时间挂起后不要连珠炮补 tick
                    next_tick = t + TICK
                write_state(True)
            elif stall:
                write_state(True)               # 停摆要尽快让 UI 看到，不等下一秒

            if engine.finished:
                if finished_at is None:
                    finished_at = t
                    log('finished, waiting for final clip')
                if player.idle() or t - finished_at > FINISH_GRACE:
                    break

            sleep(POLL_SLEEP)
    finally:
        engine.stop()
        write_state(False)
        if monitor.stalls:
            log('stall summary: %r' % (monitor.summary(),))
        log('session %s ended (finished=%s)' % (session_id, engine.finished))
    return engine.snapshot()
