# ============================================================
# engine.py - 训练时间线状态机
#
# 不依赖 Kivy，也不自己计时：由驱动方每隔 1 秒调用一次 tick()，跳过时调用 skip()。
#   桌面：screens/workout_session.LocalSession 用 Kivy Clock 驱动
#   Android：core/service_loop 在前台服务进程里用 time.monotonic 驱动
# 所有"什么时候播哪句话、什么时候响提示音、何时算完成"的规则都在这里，界面只负责显示。
# ============================================================

from data import history, voice_script
from data.voice_script import REST_CLIP, FINISH_CLIP  # noqa: F401  (测试与播放端沿用这两个名字)
from data.workouts import DETAILED

GUIDE, SET, REST = 'guide', 'set', 'rest'
RECORD_RATIO = 0.5                  # 中途退出时真实练够这个比例就算练过


def is_detailed(seg, ex):
    """这段 guide 是否播放完整讲解。"""
    return seg['kind'] == GUIDE and seg['mode'] == DETAILED and bool(ex.get('audio'))


class Engine:
    """
    plan:   Plan.to_dict() 的结果（entries / timeline / total_secs / blocks）
    player: 实现 play_sequence(clips, then=None) / say(clips) / start_loop(rel) / beep(final=False) / stop()
            play_sequence 先停掉正在播的一切再串播；say 只是把短句排进队列，不打断循环音（组内提醒用）
    """

    def __init__(self, plan, player, record=True):
        self.entries = plan['entries']
        self.timeline = plan['timeline']
        self.total_secs = plan['total_secs']
        self.blocks = plan['blocks']
        self.player = player
        self.record = record
        self.seg_index = 0
        self.remaining = 0
        self.real_secs = 0          # 真实经过的秒数（跳过不计入）
        self.finished = False
        self.started = False
        self.version = 0            # 每次状态变化 +1，供镜像端判断是否需要刷新
        self._announced = False     # 休息里已经说过"准备，第N组"（组开头就只说"开始"）

    # ------------------------------------------------------------ 只读状态

    @property
    def segment(self):
        return self.timeline[self.seg_index] if self.seg_index < len(self.timeline) else None

    @property
    def exercise(self):
        seg = self.segment
        return self.entries[seg['ex']] if seg else None

    @property
    def elapsed(self):
        if self.finished:
            return self.total_secs
        seg = self.segment
        base = sum(s['secs'] for s in self.timeline[:self.seg_index])
        return base + ((seg['secs'] - self.remaining) if seg else 0)

    @property
    def pct(self):
        if self.finished:
            return 1.0
        return min(self.elapsed / self.total_secs, 1.0) if self.total_secs > 0 else 0.0

    def should_record_on_exit(self):
        return not self.finished and self.real_secs >= RECORD_RATIO * self.total_secs

    def snapshot(self):
        return {
            'seg_index': self.seg_index,
            'remaining': self.remaining,
            'real_secs': self.real_secs,
            'finished': self.finished,
            'started': self.started,
            'version': self.version,
        }

    # ------------------------------------------------------------ 驱动接口

    def start(self):
        self.started = True
        self._start_segment()

    def tick(self):
        """过了 1 秒。段开始那一刻不算 tick，所以这里永远可以响提示音。"""
        if self.finished or not self.started:
            return
        self.remaining -= 1
        self.real_secs += 1
        self.version += 1
        if self.remaining <= 0:
            self._advance(1)
            return
        cue = self._mid_cue()
        if cue:
            self.player.say(cue)
            if self.segment['kind'] == REST:
                self._announced = True
        if self._counts_down():
            if self.remaining == 1:
                self.player.beep(final=True)
            elif 2 <= self.remaining <= voice_script.COUNTDOWN_SECS:
                self.player.beep()

    def skip(self):
        """跳过当前段；跳过一组动作时连带跳过紧跟的组间休息。"""
        if self.finished or not self.started:
            return
        seg = self.segment
        n = 1
        if seg and seg['kind'] == SET and self.seg_index + 1 < len(self.timeline) \
                and self.timeline[self.seg_index + 1]['kind'] == REST:
            n = 2
        self._advance(n)

    def stop(self):
        self.player.stop()

    # ------------------------------------------------------------ 内部

    def _advance(self, n):
        self.seg_index += n
        self._start_segment()

    def _prev(self):
        return self.timeline[self.seg_index - 1] if 0 < self.seg_index <= len(self.timeline) else None

    def _next(self):
        i = self.seg_index + 1
        return self.timeline[i] if i < len(self.timeline) else None

    def _counts_down(self):
        """这段末尾要不要倒数：组和休息都要；guide 只在后面紧接一组时要（热身 guide 后面是下一个 guide，不倒数）。"""
        seg = self.segment
        if seg['kind'] != GUIDE:
            return True
        nxt = self._next()
        return nxt is not None and nxt['kind'] == SET

    def _mid_cue(self):
        seg = self.segment
        if seg['kind'] == SET:
            return voice_script.set_cue(seg['secs'], self.remaining)
        if seg['kind'] == REST:
            return voice_script.rest_cue(self.entries[seg['ex']], seg['set'], seg['secs'], self.remaining)
        return None

    def segment_clips(self):
        """当前段开头要说的短句（guide / set / rest）。"""
        seg = self.segment
        ex = self.entries[seg['ex']]
        if seg['kind'] == GUIDE:
            prev = self._prev()
            return voice_script.guide_clips(ex, is_detailed(seg, ex), first=self.seg_index == 0,
                                            after_set=prev is not None and prev['kind'] == SET)
        if seg['kind'] == SET:
            announced, self._announced = self._announced, False
            return voice_script.set_clips(ex, seg['set'], announced)
        self._announced = False
        return voice_script.rest_clips()

    def _start_segment(self):
        seg = self.segment
        self.version += 1
        if seg is None:
            self._finish()
            return
        self.remaining = seg['secs']
        ex = self.entries[seg['ex']]
        clips = self.segment_clips()
        loop = ex.get('audio_loop') if seg['kind'] == SET else None
        if loop:
            self.player.play_sequence(clips, then=lambda: self.player.start_loop(loop))
        else:
            self.player.play_sequence(clips)

    def _finish(self):
        self.finished = True
        self.remaining = 0
        if self.record:
            history.record(self.blocks)
        self.player.play_sequence(voice_script.finish_clips())
