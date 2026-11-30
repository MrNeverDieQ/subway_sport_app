# 模拟 p4a/jtar 把 UTF-8 文件名逐字节符号扩展后落盘，验证 core.asset_names.repair 能改回来。
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.asset_names import demangle, repair  # noqa: E402


def jtar_mangle(name):
    return ''.join(chr(b) if b < 0x80 else chr(0xFF00 | b) for b in name.encode('utf-8'))


def test_demangle():
    assert demangle(jtar_mangle('准备脊柱中立.mp3')) == '准备脊柱中立.mp3'
    assert demangle(jtar_mangle('右侧集群_短.mp3')) == '右侧集群_短.mp3'
    assert demangle('准备脊柱中立.mp3') is None          # 正常名字不动
    assert demangle('beep.wav') is None                   # ASCII 不动
    assert demangle('caf\xe9.mp3') is None                # 单个 latin-1 字符解不成 UTF-8，不动
    # 无符号字节的变体也能解
    assert demangle(''.join(chr(b) for b in '开始.mp3'.encode('utf-8'))) == '开始.mp3'


def test_repair_tree():
    tmp = tempfile.mkdtemp()
    try:
        audio = os.path.join(tmp, 'audio')
        os.makedirs(os.path.join(audio, 'back'))
        os.makedirs(os.path.join(audio, jtar_mangle('子目录')))
        os.makedirs(os.path.join(tmp, 'video', 'leg'))
        for rel in (('back', jtar_mangle('准备脊柱中立.mp3')),
                    ('back', jtar_mangle('准备脊柱中立_短.mp3')),
                    (jtar_mangle('子目录'), jtar_mangle('开始.mp3')),
                    ('beep.wav',)):
            with open(os.path.join(audio, *rel), 'wb') as f:
                f.write(b'x')
        with open(os.path.join(tmp, 'video', 'leg', jtar_mangle('深蹲.mp4')), 'wb') as f:
            f.write(b'v')
        # 已经有一份好名字的文件：坏名那份应被删掉而不是覆盖
        with open(os.path.join(audio, 'back', '单臂静态划船左.mp3'), 'wb') as f:
            f.write(b'good')
        with open(os.path.join(audio, 'back', jtar_mangle('单臂静态划船左.mp3')), 'wb') as f:
            f.write(b'bad')

        n = repair(tmp, log=print)
        assert n == 5, n
        for rel in ('audio/back/准备脊柱中立.mp3', 'audio/back/准备脊柱中立_短.mp3',
                    'audio/子目录/开始.mp3', 'audio/beep.wav', 'video/leg/深蹲.mp4',
                    'audio/back/单臂静态划船左.mp3'):
            assert os.path.isfile(os.path.join(tmp, *rel.split('/'))), rel
        assert open(os.path.join(audio, 'back', '单臂静态划船左.mp3'), 'rb').read() == b'good'
        assert not os.path.exists(os.path.join(audio, 'back', jtar_mangle('单臂静态划船左.mp3')))
        assert repair(tmp) == 0                            # 幂等
        print('OK', n, 'renamed')
    finally:
        shutil.rmtree(tmp)


if __name__ == '__main__':
    test_demangle()
    test_repair_tree()
    print('test_asset_names PASSED')
