# ============================================================
# asset_names.py - 修复 p4a 解包时被弄坏的非 ASCII 文件名（Android）
#
# p4a 把整个应用目录打成 private.tar，装到手机后用自带的 Java jtar 解包。jtar 的
# TarHeader.parseName 逐字节 `(char) header[i]` 拼文件名：byte 在 Java 里有符号，每个 UTF-8
# 字节（0x80–0xFF）都被符号扩展成 U+FF80–U+FFFF 的字符。于是 audio/back/准备脊柱中立.mp3
# 落盘后名字是一串 \uffe5\uffe5...，Python 按原名 os.path.isfile 一律 False，语音和视频全部
# "静默消失"，而 beep.wav 这种 ASCII 名完全正常。2026-11-30 真机实测，v1.0 就是这个症状。
#
# 这里在每个进程启动时把这类名字解回 UTF-8 再 rename（UI 进程和前台服务进程都调，幂等）。
# p4a 只在版本变化时重新解包，所以通常只有装完后的第一次启动真的会改名。
# 桌面上没有这种名字，遍历一遍就结束。
# ============================================================

import os

ASSET_DIRS = ('audio', 'video')


def demangle(name):
    """jtar 风格的坏名 → 原名；不是坏名（纯 ASCII 或正常的非 ASCII 名）返回 None。"""
    raw = bytearray()
    mangled = False
    for ch in name:
        o = ord(ch)
        if o < 0x80:
            raw.append(o)
        elif 0xFF80 <= o <= 0xFFFF:         # Java (char)(byte)：符号扩展
            raw.append(o & 0xFF)
            mangled = True
        elif 0x80 <= o <= 0xFF:             # 以防某个实现按无符号字节处理
            raw.append(o)
            mangled = True
        else:
            return None                      # 含正常的中文等字符，名字没坏
    if not mangled:
        return None
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return None


def repair(root, subdirs=ASSET_DIRS, log=None):
    """把 root 下 subdirs 里所有坏名改回来；返回改名数量。自底向上遍历，先改文件再改目录。"""
    fixed = 0
    for sub in subdirs:
        base = os.path.join(root, sub)
        if not os.path.isdir(base):
            continue
        for dirpath, dirs, files in os.walk(base, topdown=False):
            for name in files + dirs:
                good = demangle(name)
                if not good or good == name:
                    continue
                src = os.path.join(dirpath, name)
                dst = os.path.join(dirpath, good)
                try:
                    if os.path.exists(dst):              # 两份都在：留原名那份，坏名的文件删掉
                        if os.path.isfile(src):
                            os.remove(src)
                        continue
                    os.rename(src, dst)
                    fixed += 1
                except OSError as e:
                    if log:
                        log('asset rename failed %r: %r' % (src, e))
    if fixed and log:
        log('repaired %d mangled asset names under %s' % (fixed, root))
    return fixed
