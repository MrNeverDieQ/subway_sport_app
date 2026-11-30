# ============================================================
# voice_script.py - 语音脚本：训练里每个时刻该说哪几句
#
# 设计目标：只听声音也能无痛跟练。每个动作之间的流程固定为
#   「放松。」→「下一个动作，」→「<动作名>。」→ 讲解 / 一句姿势提示 → 停顿 → 5 声倒数 →「开始。」
# 组内：时长 ≥ LONG_SET_SECS 的组在还剩 10 秒时说「还有十秒，保持。」
# 组间休息：「放松，休息一下，自然呼吸。」→ 还剩 REST_READY_AT 秒时「准备，第N组。」→ 倒数 →「开始。」
# 结束：「放松。训练完成，记得补水和拉伸。」
#
# 这里只决定"说哪些短句（相对 audio/ 的路径）"和"引导段需要多长"，不负责播放与计时：
#   core/engine.py 按时间线调用；data/workouts.py 用 guide_secs 排时间线；tools/tts_generate.py 用 SYS_TEXT 生成音频。
# 所有短句之间播放端会留 CLIP_GAP 的间隔，估算时长时也按这个算。
# ============================================================

import math
import re

from . import audio_meta

# 公共短句 sys/<名>.mp3 及其文本（第N组 / 准备第N组 按需要的组数另外生成）
SYS_TEXT = {
    '开始': '开始。',
    '放松': '放松。',
    '第一个动作': '第一个动作，',
    '下一个动作': '下一个动作，',
    '最后一组': '最后一组。',
    '准备最后一组': '准备，最后一组。',
    '还有十秒': '还有十秒，保持。',
    '休息': '放松，休息一下，自然呼吸。',
    '训练完成': '放松。训练完成，记得补水和拉伸。',
}
MIN_SET_CLIPS = 12          # 第2组…第N组 / 准备第N组 至少生成到这里（呼吸训练组数随时长变化）

REST_CLIP = audio_meta.sys_clip('休息')
FINISH_CLIP = audio_meta.sys_clip('训练完成')

CLIP_GAP = 0.3              # 连续短句之间的间隔（秒），与两个播放器一致
COUNTDOWN_SECS = 5          # 段末倒数提示音的声数（remaining 5..1）
GUIDE_PAUSE_SECS = 1        # 讲解说完到倒数开始之间至少留的停顿
LONG_SET_SECS = 20          # 组时长 ≥ 这个值才说「还有十秒，保持」
HALFWAY_CUE_AT = 10         # 在还剩这么多秒时说
MIN_REST_FOR_READY = 12     # 组间休息 ≥ 这个值，才在休息里说「准备，第N组」；更短的休息改在组开头说「第N组，开始」
                            # （10 秒休息里「休息」3 秒 + 间隔 + 「准备第N组」1.8 秒会压到 5 秒处的第一声倒数）
REST_READY_AT = 7           # 休息还剩这么多秒时说「准备，第N组」（说完正好接上倒数）

# 时长表里没有的短句按这些估（秒）：新录音前 / durations.json 没刷新时用
_FALLBACK_SECS = {'sys': 1.2, 'name': 1.5, 'short': 3.5, 'full': 20.0}


def set_text(n):
    return '第%d组。' % n


def ready_text(n):
    return '准备，第%d组。' % n


def spoken_name(entry):
    """动作名 → 可朗读的文本："进阶：手腿互抗(右侧)" → "进阶，手腿互抗，右侧。"；可用 entry['spoken'] 覆盖。"""
    text = entry.get('spoken') or entry['name']
    text = re.sub(r'[：:\-—]', '，', text)
    text = re.sub(r'\s*[（(]', '，', text)
    text = re.sub(r'[)）]', '', text)
    text = re.sub(r'\s+', '', text)
    text = re.sub('，+', '，', text).strip('，')
    return text + '。'


def name_clip(entry):
    """动作名短句的路径：neck/右侧集群.mp3 → neck/右侧集群_名.mp3（与讲解同目录）。"""
    return audio_meta.name_variant(entry['audio']) if entry.get('audio') else None


# ------------------------------------------------------------ 各段开头要说的


def guide_clips(entry, detailed, first=False, after_set=True):
    """
    动作开始前（guide 段）：
      [放松,] 第一个动作/下一个动作, <动作名>, 讲解(详细) / 一句姿势提示(简短)
    first:     本次训练的第一个条目（不说"放松"，说"第一个动作"）
    after_set: 上一段是一组动作（刚用过力，先说"放松"）；热身之后紧接的动作不说
    """
    clips = []
    if after_set and not first:
        clips.append(audio_meta.sys_clip('放松'))
    clips.append(audio_meta.sys_clip('第一个动作' if first else '下一个动作'))
    if entry.get('audio'):
        clips.append(name_clip(entry))
        clips.append(entry['audio'] if detailed else audio_meta.short_variant(entry['audio']))
    return clips


def set_clips(entry, set_index, announced):
    """
    一组开始：第 1 组说"开始"；之后的组：休息里已经说过"准备，第N组"（announced）就只说"开始"；
    没说过（休息太短、没有休息、或用户提前跳过了休息）就在这里说"第N组，开始"。
    """
    if set_index == 0 or announced:
        return [audio_meta.sys_clip('开始')]
    return [audio_meta.sys_clip(audio_meta.set_clip(set_index + 1, entry['sets'])), audio_meta.sys_clip('开始')]


def rest_clips():
    return [REST_CLIP]


def finish_clips():
    return [FINISH_CLIP]


# ------------------------------------------------------------ 段中间插的话（不打断循环音）


def set_cue(secs, remaining):
    """组进行到一半的提醒；返回要说的短句列表或 None。"""
    if secs >= LONG_SET_SECS and remaining == HALFWAY_CUE_AT:
        return [audio_meta.sys_clip('还有十秒')]
    return None


def rest_cue(entry, set_index, secs, remaining):
    """休息快结束时预告下一组。set_index 是刚结束那一组的下标（0 开始）。"""
    if secs >= MIN_REST_FOR_READY and remaining == REST_READY_AT:
        nxt = set_index + 2
        name = '准备最后一组' if nxt == entry['sets'] else '准备第%d组' % nxt
        return [audio_meta.sys_clip(name)]
    return None


# ------------------------------------------------------------ 时长估算（排时间线用）


def clip_secs(rel):
    d = audio_meta.duration(rel)
    if d and d > 0:
        return d
    if rel.startswith('sys/'):
        return _FALLBACK_SECS['sys']
    if rel.endswith('_名.mp3'):
        return _FALLBACK_SECS['name']
    if rel.endswith('_短.mp3'):
        return _FALLBACK_SECS['short']
    return _FALLBACK_SECS['full']


def speech_secs(clips):
    """依次说完这些短句要多久（含间隔）。"""
    if not clips:
        return 0.0
    return sum(clip_secs(c) for c in clips) + CLIP_GAP * (len(clips) - 1)


def guide_secs(entry, detailed, countdown=True):
    """
    一个条目的引导段需要多长：说完所有短句 + 停顿 (+ 倒数)。
    按最长的开头（放松 + 下一个动作）估，首个条目会多出一两秒空白，无妨。
    countdown=False 用于热身 guide：后面不接 set、不倒数，说完停一下就进下一个动作。
    """
    speech = speech_secs(guide_clips(entry, detailed, first=False, after_set=True))
    return int(math.ceil(speech + GUIDE_PAUSE_SECS + (COUNTDOWN_SECS if countdown else 0)))
