# ============================================================
# kivy_player.py - 进程内播放器（桌面，以及 Android 上服务起不来时的兜底）
#
# 实现 core.engine 需要的播放接口：play_sequence / say / start_loop / beep / stop。
# 串播以 on_stop（自然播完）为主，估算时长 + 余量为兜底，两者都用 _seq_gen 防止旧序列串台。
# say() 只是把短句追加到队列（正在说就等说完，空闲就马上说），不碰循环音；play_sequence() 先停掉一切再说。
# ============================================================

import os

from kivy.clock import Clock
from kivy.core.audio import SoundLoader
try:
    from kivy.core.audio.audio_sdl2 import SoundSDL2

    def _load_beep(path):
        s = SoundSDL2(source=path)
        s.load()
        return s
except Exception:
    def _load_beep(path):
        return SoundLoader.load(path)

from data import audio_meta

_CLIP_GAP = 0.3                 # 连续短句之间的间隔（秒）
_CLIP_SLACK = 1.0               # 播放端不派发 on_stop 时，按估算时长 + 这个余量强制推进
_CLIP_FALLBACK_LEN = 3.0        # 既没有时长表也拿不到 sound.length 时按这个估


class KivyPlayer:
    def __init__(self):
        self._current_sound = None
        self._loop_sound = None
        self._loop_event = None
        self._seq_event = None
        self._seq_gen = 0            # 每次停止串播加一，旧序列的回调据此失效
        self._queue = []
        self._then = None
        self.last_clips = []         # 最近一次请求播放的短句（含缺失的），便于测试/排查
        self._beep = _load_beep(os.path.join(audio_meta.AUDIO_DIR, 'beep.wav'))
        self._beep_final = _load_beep(os.path.join(audio_meta.AUDIO_DIR, 'beep_final.wav'))

    # ------------------------------------------------------------ 接口

    def play_sequence(self, clips, then=None):
        """停掉正在播的一切，依次播放若干音频（相对 audio/ 的路径），缺失的直接跳过；全部播完后调用 then。"""
        self.stop()
        self.last_clips = list(clips)
        self._queue = [c for c in clips if audio_meta.exists(c)]
        self._then = then
        self._start_next()

    def say(self, clips):
        """把短句排到当前串播之后（空闲则立刻说），不打断循环音。"""
        self.last_clips = list(clips)
        self._queue.extend(c for c in clips if audio_meta.exists(c))
        if self._current_sound is None and self._seq_event is None:
            self._start_next()

    def _start_next(self, dt=None):
        gen = self._seq_gen
        self._seq_event = None
        if not self._queue:
            then, self._then = self._then, None
            if then:
                then()
            return
        rel = self._queue.pop(0)
        sound = SoundLoader.load(audio_meta.audio_path(rel))
        if not sound:
            self._start_next()
            return

        def alive():
            return gen == self._seq_gen

        def on_clip_end(snd):
            if alive() and snd is self._current_sound:
                finish_clip()

        def force_end(dt):
            self._seq_event = None
            if alive():
                finish_clip()

        def finish_clip():
            if self._seq_event:
                self._seq_event.cancel()
                self._seq_event = None
            snd = self._current_sound
            self._current_sound = None
            if snd:
                snd.unbind(on_stop=on_clip_end)
                _release(snd)
            self._seq_event = Clock.schedule_once(self._start_next, _CLIP_GAP)

        sound.loop = False
        sound.bind(on_stop=on_clip_end)
        self._current_sound = sound
        sound.play()
        self._seq_event = Clock.schedule_once(force_end, _clip_len(rel, sound) + _CLIP_SLACK)

    def start_loop(self, rel, delay=0):
        """delay 秒后开始循环播放 rel（呼吸循环音）。"""
        if not audio_meta.exists(rel):
            return

        def go(dt):
            self._loop_event = None
            s = SoundLoader.load(audio_meta.audio_path(rel))
            if s:
                s.loop = True
                s.play()
                self._loop_sound = s

        self._loop_event = Clock.schedule_once(go, delay)

    def beep(self, final=False):
        b = self._beep_final if final else self._beep
        if b:
            b.stop()
            b.play()

    def stop(self):
        """停掉所有语音、循环音与待播事件；之后旧序列的任何回调都不再生效。"""
        self._seq_gen += 1
        self._queue = []
        self._then = None
        for attr in ('_seq_event', '_loop_event'):
            ev = getattr(self, attr)
            if ev:
                ev.cancel()
                setattr(self, attr, None)
        for attr in ('_loop_sound', '_current_sound'):
            snd = getattr(self, attr)
            if snd:
                setattr(self, attr, None)
                _release(snd)
        for b in (self._beep, self._beep_final):
            if b:
                b.stop()

    def set_beep_volume(self, v):
        for b in (self._beep, self._beep_final):
            if b:
                b.volume = v


def _release(sound):
    """停止并释放一个 Sound（Android 上每个 Sound 都占一个 MediaPlayer）。"""
    try:
        sound.stop()
    finally:
        unload = getattr(sound, 'unload', None)
        if unload:
            unload()


def _clip_len(rel, sound):
    """一段音频的时长：优先时长表，其次 sound.length，最后兜底常量。"""
    d = audio_meta.duration(rel)
    if d and d > 0:
        return d
    length = getattr(sound, 'length', 0) or 0
    return length if length > 0 else _CLIP_FALLBACK_LEN
