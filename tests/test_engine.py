r"""
引擎 / 文件协议 / 服务主循环的纯 Python 测试（不启动 Kivy，几秒跑完）。

    .venv\Scripts\python.exe tests\test_engine.py

服务主循环用假播放器 + 假时钟驱动，整条 10 分钟方案几毫秒跑完；
再用真实线程跑一遍"UI 写 plan/cmd ↔ 服务写 state"的往返，验证跨进程协议。
"""
import os, sys, io, json, tempfile, threading, time, traceback
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')

from data import audio_meta, history
from data.workouts import build_plan, Plan, DETAILED, SHORT
from core.engine import Engine, REST_CLIP, FINISH_CLIP
from data import voice_script as V
from core.session_files import SessionFiles
from core import service_loop

TMP = tempfile.mkdtemp(prefix='subway_engine_')
history.set_path(os.path.join(TMP, 'history.json'))
audio_meta.exists = lambda rel: bool(rel)      # sys/ 与 _短 还没录，全部当作存在

results, errors = [], []
def check(desc, cond, detail=None):
    (results if cond else errors).append(('OK   ' if cond else 'FAIL ') + desc + (f'  ->  {detail}' if detail is not None else ''))


class FakePlayer:
    """记录调用；poll() 时把串播"立刻播完"并触发 then。"""
    def __init__(self):
        self.calls = []; self.says = []; self.beeps = []; self.loops = []; self.stopped = 0
        self.last_clips = []; self._then = None; self._busy = False
    def play_sequence(self, clips, then=None):
        self.stop(); self.last_clips = list(clips); self.calls.append(list(clips)); self._then = then; self._busy = True
    def say(self, clips):
        self.last_clips = list(clips); self.says.append(list(clips))
    def start_loop(self, rel, delay=0): self.loops.append(rel)
    def beep(self, final=False): self.beeps.append('final' if final else 'beep')
    def stop(self): self.stopped += 1; self._then = None; self._busy = False
    def poll(self):
        if self._busy:
            self._busy = False
            then, self._then = self._then, None
            if then: then()
    def idle(self): return not self._busy


def run_engine(plan, skips_at=()):
    """逐秒 tick 跑完整个方案，返回 (engine, player, 每段开始时的 remaining)。"""
    p = FakePlayer(); e = Engine(plan.to_dict(), p); e.start()
    starts = {0: e.remaining}; guard = 0
    while not e.finished and guard < 100000:
        guard += 1
        if e.seg_index in skips_at and e.remaining == plan.timeline[e.seg_index]['secs']:
            e.skip(); starts[e.seg_index] = e.remaining; p.poll(); continue
        before = e.seg_index
        e.tick(); p.poll()
        if e.seg_index != before and not e.finished:
            starts[e.seg_index] = e.remaining
    return e, p, starts


# ------------------------------------------------------------ 1. 引擎：完整方案
SYS = audio_meta.sys_clip
plan = build_plan(10, '力量训练', mode=DETAILED)
e, p, starts = run_engine(plan)
check('完整跑完：finished', e.finished)
check('真实秒数 = 计划总秒数', e.real_secs == plan.total_secs, f'{e.real_secs} vs {plan.total_secs}')
check('每段开始 remaining = 段时长', all(starts[i] == plan.timeline[i]['secs'] for i in starts))
check('完成时播 放松+训练完成', p.last_clips == [FINISH_CLIP] and FINISH_CLIP == 'sys/训练完成.mp3', p.last_clips)
check('完成后写训练记录', set(history.last_trained()) == set(plan.blocks), sorted(history.last_trained()))
first = plan.entries[0]
narr = [c for c in p.calls if first['audio'] in c]
check('详细模式：讲解只在 guide 播一次，前面是 第一个动作 + 动作名', len(narr) == 1
      and narr[0] == [SYS('第一个动作'), V.name_clip(first), first['audio']], narr)
tl = plan.timeline
def counts_down(i):
    sg = tl[i]
    return sg['kind'] != 'guide' or (i + 1 < len(tl) and tl[i + 1]['kind'] == 'set')
beeps_expected = sum(1 for i, sg in enumerate(tl) if sg['secs'] >= 6 and counts_down(i)) * 5
check('提示音：每个 ≥6 秒且后面接一组的段 5 声（4 短 1 长）', len(p.beeps) == beeps_expected and p.beeps.count('final') == beeps_expected // 5,
      f'{len(p.beeps)} vs {beeps_expected}')
check('热身 guide 后面不是组：不倒数', any(not counts_down(i) for i in range(len(tl))))
n_rest = sum(1 for s in tl if s['kind'] == 'rest')
check('休息段播 休息 短句（次数 = rest 段数）', p.calls.count([REST_CLIP]) == n_rest and REST_CLIP == 'sys/休息.mp3', f'{p.calls.count([REST_CLIP])} vs {n_rest}')
set_calls = [c for i, c in enumerate(p.calls)]
check('每组开头播 开始', all([SYS('开始')] in p.calls for _ in [0]) and p.calls.count([SYS('开始')]) >= sum(1 for s in tl if s['kind'] == 'set' and s['set'] == 0))
long_sets = sum(1 for s in tl if s['kind'] == 'set' and s['secs'] >= V.LONG_SET_SECS)
check('≥20 秒的组在还剩 10 秒时说 还有十秒', p.says.count([SYS('还有十秒')]) == long_sets, f"{p.says.count([SYS('还有十秒')])} vs {long_sets}")
long_rests = [s for s in tl if s['kind'] == 'rest' and s['secs'] >= V.MIN_REST_FOR_READY]
ready_says = [c for c in p.says if c[0].startswith('sys/准备')]
check('够长的休息在还剩 7 秒时说 准备第N组/准备最后一组', len(ready_says) == len(long_rests), (len(ready_says), len(long_rests)))
check('pct 完成 = 1', e.pct == 1.0)

# 第二个条目的 guide：热身之后，不说 放松；说 下一个动作 + 名 + 讲解
g1 = next(i for i, sg in enumerate(tl) if sg['kind'] == 'guide' and i > 0)
pg = FakePlayer(); eg = Engine(plan.to_dict(), pg, record=False); eg.seg_index = g1; eg.start()
ex1 = plan.entries[tl[g1]['ex']]
check('热身后的 guide：下一个动作 + 名 + 讲解（不说 放松）', pg.last_clips == [SYS('下一个动作'), V.name_clip(ex1), ex1['audio']], pg.last_clips)
g2 = next(i for i, sg in enumerate(tl) if i > 0 and sg['kind'] == 'guide' and tl[i - 1]['kind'] == 'set')
eg.seg_index = g2; eg._start_segment()
ex2 = plan.entries[tl[g2]['ex']]
check('一组之后的 guide：放松 + 下一个动作 + 名 + 讲解', pg.last_clips == [SYS('放松'), SYS('下一个动作'), V.name_clip(ex2), ex2['audio']], pg.last_clips)
check('guide 时长 ≥ 说完 + 停顿 (+ 倒数)', all(sg['secs'] >= V.guide_secs(plan.entries[sg['ex']], sg['mode'] == DETAILED, countdown=counts_down(i)) for i, sg in enumerate(tl) if sg['kind'] == 'guide'))

# ------------------------------------------------------------ 2. 引擎：跳过语义
plan2 = build_plan(30, '力量训练', mode=SHORT)       # 含胸部块：既有 10 秒也有 15 秒的组间休息
tl = plan2.timeline
i = next(i for i, sg in enumerate(tl) if sg['kind'] == 'set' and i + 1 < len(tl) and tl[i + 1]['kind'] == 'rest')
p2 = FakePlayer(); e2 = Engine(plan2.to_dict(), p2, record=False); e2.seg_index = i; e2.start()
e2.skip()
check('跳过一组：连带跳过休息', e2.seg_index == i + 2 and e2.segment['kind'] != 'rest', f'{i}->{e2.seg_index}')
g = next(i for i, sg in enumerate(tl) if i > 0 and sg['kind'] == 'guide' and tl[i - 1]['kind'] == 'set')
e2.seg_index = g; e2._start_segment()
exg = plan2.entries[tl[g]['ex']]
check('简短 guide：放松 + 下一个动作 + 名 + 短提示', p2.last_clips == [SYS('放松'), SYS('下一个动作'), V.name_clip(exg), audio_meta.short_variant(exg['audio'])], p2.last_clips)
e2.skip()
check('跳过 guide：直接进 set，播 开始', e2.segment['kind'] == 'set' and e2.segment['set'] == 0 and p2.last_clips == [SYS('开始')], p2.last_clips)
r = next(i for i, sg in enumerate(tl) if sg['kind'] == 'rest' and sg['secs'] >= V.MIN_REST_FOR_READY)
e2.seg_index = r; e2._start_segment()
check('休息段播 休息', p2.last_clips == [REST_CLIP], p2.last_clips)
exr = plan2.entries[tl[r]['ex']]
for _ in range(tl[r]['secs'] - V.REST_READY_AT):
    e2.tick()
exp_ready = SYS('准备最后一组') if tl[r]['set'] + 2 == exr['sets'] else SYS('准备第%d组' % (tl[r]['set'] + 2))
check('休息还剩 7 秒：说 准备第N组', p2.says and p2.says[-1] == [exp_ready], (p2.says[-1:], exp_ready))
e2.skip()
check('跳过休息：进入下一组，只说 开始（准备第N组 已在休息里说过）', e2.seg_index == r + 1 and e2.segment['kind'] == 'set' and p2.last_clips == [SYS('开始')], p2.last_clips)
check('休息里没说过 准备第N组 时改在组开头说 第N组 + 开始', V.set_clips({'sets': 3}, 1, False) == [SYS('第2组'), SYS('开始')]
      and V.set_clips({'sets': 2}, 1, False) == [SYS('最后一组'), SYS('开始')] and V.set_clips({'sets': 2}, 1, True) == [SYS('开始')])
# 提前跳过休息（还没到 准备第N组）→ 组开头补说 第N组
e2.seg_index = r; e2._start_segment(); e2.tick(); e2.skip()
check('提前跳过休息：组开头说 第N组 + 开始', e2.segment['kind'] == 'set' and p2.last_clips == [SYS(audio_meta.set_clip(tl[r]['set'] + 2, exr['sets'])), SYS('开始')], p2.last_clips)
short_rest = next((i for i, sg in enumerate(tl) if sg['kind'] == 'rest' and sg['secs'] < V.MIN_REST_FOR_READY), None)
if short_rest is not None:
    e2.seg_index = short_rest; e2._start_segment(); n_says = len(p2.says)
    for _ in range(tl[short_rest]['secs'] - 1):
        e2.tick()
    check('短休息里不说 准备第N组', len(p2.says) == n_says, p2.says[n_says:])
    e2.tick()
    check('短休息后的组开头说 第N组 + 开始', e2.segment['kind'] == 'set' and len(p2.last_clips) == 2 and p2.last_clips[1] == SYS('开始'), p2.last_clips)
e2.seg_index = len(tl) - 1; e2._start_segment(); e2.skip()
check('跳过最后一段：完成', e2.finished and p2.last_clips == [FINISH_CLIP])
check('跳过不计入真实秒数（只算休息里 tick 过的几秒）', e2.real_secs == tl[r]['secs'] - V.REST_READY_AT + 1 + (tl[short_rest]['secs'] if short_rest is not None else 0), e2.real_secs)
e3 = Engine(plan2.to_dict(), FakePlayer(), record=False); e3.start()
for _ in range(int(0.5 * plan2.total_secs) + 1):
    e3.tick(); 
    if e3.finished: break
check('≥50% 时应记录', e3.should_record_on_exit())
e4 = Engine(plan2.to_dict(), FakePlayer(), record=False); e4.start(); e4.tick()
check('<50% 不记录', not e4.should_record_on_exit())

# ------------------------------------------------------------ 3. 引擎：呼吸训练 循环音 / 组内提醒不打断循环
plan3 = build_plan(10, '呼吸训练', mode=DETAILED)
tl = plan3.timeline
main_i = next(i for i, sg in enumerate(tl) if sg['kind'] == 'set' and plan3.entries[sg['ex']].get('audio_loop'))
ex = plan3.entries[tl[main_i]['ex']]
p3 = FakePlayer(); e5 = Engine(plan3.to_dict(), p3, record=False)
e5.seg_index = main_i - 1; e5.start()
check('呼吸：主循环前 guide 播 下一个动作 + 名 + 指导语', p3.last_clips == [SYS('下一个动作'), V.name_clip(ex), ex['audio']], p3.last_clips)
e5.seg_index = main_i; e5._start_segment()
check('呼吸：第 1 组只播 开始', p3.last_clips == [SYS('开始')])
p3.poll()
check('呼吸：开始 播完紧接循环音', p3.loops == [ex['audio_loop']], p3.loops)
stopped_before = p3.stopped
for _ in range(tl[main_i]['secs'] - V.HALFWAY_CUE_AT):
    e5.tick()
check('呼吸：还剩 10 秒用 say 提醒，没有 stop 循环音', p3.says[-1:] == [[SYS('还有十秒')]] and p3.stopped == stopped_before, (p3.says[-1:], p3.stopped - stopped_before))
e5.seg_index = main_i + 1; e5._start_segment()
for _ in range(tl[main_i + 1]['secs']):
    e5.tick()
check('呼吸：休息里说了 准备第2组', [SYS('准备第2组')] in p3.says, p3.says[-2:])
check('呼吸：第 2 组（休息里已预告）只播 开始', e5.seg_index == main_i + 2 and p3.last_clips == [SYS('开始')], p3.last_clips)
last = next(i for i, sg in enumerate(tl) if sg['kind'] == 'set' and sg['ex'] == tl[main_i]['ex'] and sg['set'] == ex['sets'] - 1)
e5.seg_index = last - 1; e5._start_segment()
for _ in range(tl[last - 1]['secs'] - V.REST_READY_AT):
    e5.tick()
check('呼吸：最后一组前的休息说 准备最后一组', p3.says[-1] == [SYS('准备最后一组')], p3.says[-1])

# ------------------------------------------------------------ 4. Plan 往返
d = json.loads(json.dumps(plan.to_dict(), ensure_ascii=False))
q = Plan.from_dict(d)
check('Plan json 往返：时间线/条目/部位一致', q.timeline == plan.timeline and q.entries == plan.entries and q.blocks == plan.blocks and q.parts == plan.parts)

# ------------------------------------------------------------ 5. 服务主循环（假时钟，瞬间跑完）
class FakeClock:
    def __init__(self): self.t = 1000.0
    def now(self): return self.t
    def sleep(self, dt): self.t += dt
sdir = os.path.join(TMP, 'svc'); files = SessionFiles(sdir)
files.begin(plan2.to_dict(), 'sess-1')
files.send_cmd('skip')                                  # 服务冷启动期间用户点的跳过：启动后要补上
clk = FakeClock(); fp = FakePlayer(); log = []
plan_in = files.read_plan()
check('服务读到 plan 和 session', plan_in and plan_in['session'] == 'sess-1')
snap = service_loop.run(plan_in, fp, files, now=clk.now, sleep=clk.sleep, log=log.append)
st = files.read_state()
check('服务：跑完 finished，state.running=False', snap['finished'] and st and st['running'] is False and st['finished'] and st['session'] == 'sess-1', st)
check('服务：启动前的 skip 生效，真实秒数 = 计划 - 首段', snap['real_secs'] == plan2.total_secs - plan2.timeline[0]['secs'], f"{snap['real_secs']} vs {plan2.total_secs - plan2.timeline[0]['secs']}")
check('服务：用时 ≈ 计划秒数 - 首段', abs((clk.t - 1000.0) - (plan2.total_secs - plan2.timeline[0]['secs'])) < 2, clk.t - 1000.0)

# 中途 stop 命令
files.begin(plan2.to_dict(), 'sess-2'); clk = FakeClock(); fp = FakePlayer()
def stop_after(): return clk.t - 1000.0 > 20
snap = service_loop.run(files.read_plan(), fp, files, stop_requested=stop_after, now=clk.now, sleep=clk.sleep)
check('服务：宿主要求停止 → 未完成、running=False、播放器已 stop', not snap['finished'] and files.read_state()['running'] is False and fp.stopped > 0)

# 停摆诊断：进程冻结（两只时钟一起跳）/ CPU 休眠（只有 boottime 跳），写进 state.diag
class TwoClocks:
    def __init__(self): self.t = 1000.0; self.w = 5000.0
    def now(self): return self.t
    def wall(self): return self.w
    def sleep(self, dt): self.t += dt; self.w += dt
files.begin(plan2.to_dict(), 'sess-d'); c2 = TwoClocks(); fp = FakePlayer(); log = []
events = {'n': 0}
def stop_d(): return c2.t - 1000.0 > 30
_orig_sleep = c2.sleep
def jumpy_sleep(dt):
    _orig_sleep(dt); events['n'] += 1
    if events['n'] == 40: c2.t += 12.0; c2.w += 12.0        # 进程被冻结 12 秒：两只时钟一起跳
    if events['n'] == 200: c2.w += 5.0                      # CPU 休眠 5 秒：monotonic 不走、boottime 走
snap = service_loop.run(files.read_plan(), fp, files, stop_requested=stop_d, now=c2.now, sleep=jumpy_sleep, wall=c2.wall, log=log.append)
dg = files.read_state().get('diag') or {}
check('诊断：记到 2 次停摆（1 冻结 + 1 休眠），总时长 ≈ 17s', dg.get('stalls') == 2 and dg.get('frozen') == 1 and dg.get('suspended') == 1 and abs(dg.get('stall_secs', 0) - 17.0) < 0.5, dg)
check('诊断：最近一次是 suspended 并带上下文', dg.get('last', {}).get('kind') == 'suspended' and 'real_secs' in dg.get('last', {}) and 'seg' in dg.get('last', {}), dg.get('last'))
check('诊断：logcat 有 stall 行', sum(1 for l in log if l.startswith('stall: ')) == 2 and any(l.startswith('stall summary') for l in log), [l for l in log if 'stall' in l])
mon = service_loop.StallMonitor(lambda: 0.0, lambda: 0.0)
check('诊断：正常步长不算停摆', mon.check() is None and mon.summary()['stalls'] == 0)
check('诊断：描述为空 / 有内容', service_loop.describe_diag({}) == '' and service_loop.describe_diag({'stalls': 0}) == ''
      and '服务停摆 2 次' in service_loop.describe_diag(dg) and 'CPU 休眠 1 次' in service_loop.describe_diag(dg), service_loop.describe_diag(dg))
check('诊断：音频计数单独成段', '音频：保活音重启 3' in service_loop.describe_diag({'stalls': 0, 'audio': {'keepalive_restarts': 3}}))
# 假时钟但没传 wall：不应拿真实时间去比（上面 FakeClock 跑完整场也不该记停摆）
files.begin(plan2.to_dict(), 'sess-e'); clk = FakeClock()
service_loop.run(files.read_plan(), FakePlayer(), files, now=clk.now, sleep=clk.sleep)
check('诊断：假时钟整场无停摆', (files.read_state().get('diag') or {}).get('stalls') == 0, files.read_state().get('diag'))

# ------------------------------------------------------------ 6. 真实线程：UI 端协议 ↔ 服务端
files.begin(plan2.to_dict(), 'sess-3')
fp = FakePlayer()
t = threading.Thread(target=service_loop.run, args=(files.read_plan(), fp, files), daemon=True); t.start()
deadline = time.time() + 5
while time.time() < deadline and not (files.read_state() or {}).get('started'): time.sleep(0.02)
st0 = files.read_state()
check('线程服务：启动后 ~立刻写出 state', st0 and st0['running'] and st0['seg_index'] == 0, st0)
files.send_cmd('skip')
deadline = time.time() + 2
while time.time() < deadline and (files.read_state() or {}).get('seg_index') == 0: time.sleep(0.02)
st1 = files.read_state()
check('线程服务：skip 命令 0.5 秒内生效', st1['seg_index'] >= 1 and time.time() < deadline, st1)
check('线程服务：running_state() 判定在跑', files.running_state() is not None)
time.sleep(1.3)
st2 = files.read_state()
check('线程服务：每秒 tick 推进 remaining', st2['version'] > st1['version'] and (st2['remaining'] < st1['remaining'] or st2['seg_index'] > st1['seg_index']), (st1['remaining'], st2['remaining']))
files.send_cmd('stop'); t.join(3)
check('线程服务：stop 命令后线程退出、running=False', not t.is_alive() and files.read_state()['running'] is False)
check('线程服务：退出后 running_state() 为 None', files.running_state() is None)

print('\n'.join(results))
if errors:
    print('\n' + '\n'.join(errors)); print('\nENGINE TESTS FAILED'); sys.exit(1)
print(f'\n{len(results)} OK, ENGINE TESTS PASSED')
