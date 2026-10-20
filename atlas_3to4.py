"""
Spine Atlas 3.x → 4.x 格式转换器
==================================

3.x 格式示例:
    filename.png
    size: W, H
    format: RGBA8888
    filter: Linear,Linear
    repeat: none
    sprite_name
      rotate: true/false
      xy: X, Y
      size: W, H
      orig: W, H
      offset: X, Y
      index: -1

4.x 格式示例:
    filename.png
    size:W,H
    filter:Linear,Linear
    pma:true                  # 可选，按需
    sprite_name
    bounds:X,Y,W,H
    rotate: 90                 # 仅旋转时
    offsets:X,Y,W,H            # 仅裁剪时
"""

import sys
import os
from pathlib import Path


def parse_3x_atlas(text: str):
    """解析 Spine 3.x atlas，返回 (header_fields, [(name, props)])"""
    lines = [l.rstrip() for l in text.splitlines()]
    header = {}
    sprites = []
    i = 0
    # 跳过空行
    while i < len(lines) and not lines[i].strip():
        i += 1
    # 第一行是 png 文件名
    if i < len(lines):
        header['filename'] = lines[i].strip()
        i += 1
    # 解析 header（直到遇到空行或非缩进的 sprite 名）
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        if not line.startswith(' ') and not line.startswith('\t') and ':' in line:
            # 解析 key: value
            key, _, val = line.partition(':')
            header[key.strip()] = val.strip()
            i += 1
        else:
            break
    # 解析 sprites
    current_name = None
    current_props = {}
    while i < len(lines):
        line = lines[i]
        s = line.strip()
        if not s:
            i += 1
            continue
        # sprite 名字（不缩进的，且不是 key:value）
        if not (line.startswith(' ') or line.startswith('\t')):
            # 先保存上一个
            if current_name is not None:
                sprites.append((current_name, current_props))
            current_name = s
            current_props = {}
        else:
            # 属性行
            key, _, val = s.partition(':')
            key = key.strip()
            val = val.strip()
            if key == 'rotate':
                current_props['rotate'] = (val.lower() == 'true')
            elif key == 'xy':
                x, y = val.split(',')
                current_props['xy'] = (int(x), int(y))
            elif key == 'size':
                w, h = val.split(',')
                current_props['size'] = (int(w), int(h))
            elif key == 'orig':
                w, h = val.split(',')
                current_props['orig'] = (int(w), int(h))
            elif key == 'offset':
                x, y = val.split(',')
                current_props['offset'] = (int(x), int(y))
            elif key == 'index':
                current_props['index'] = int(val)
            else:
                # 未知字段保留
                current_props[key] = val
        i += 1
    # 保存最后一个 sprite
    if current_name is not None:
        sprites.append((current_name, current_props))
    return header, sprites


def write_4x_atlas(header, sprites, output_path):
    """输出 Spine 4.x atlas 文本（紧凑格式，无缩进无空行）"""
    out = []
    # 第一行 png 文件名
    out.append(header.get('filename', ''))
    # header 字段（注意 4.x 不带空格，紧凑）
    if 'size' in header:
        size = header['size'].replace(' ', '')
        out.append(f'size:{size}')
    if 'filter' in header:
        fil = header['filter'].replace(' ', '')
        out.append(f'filter:{fil}')
    # format 字段在 4.x 中被 pma 取代 — 但我们没有 premultiplied 信息，省略
    # repeat 字段 4.x 已移除
    # sprites 之间无空行分隔（参考官方 4.x 格式）
    for name, props in sprites:
        out.append(name)
        # bounds:X,Y,W,H （无缩进，无空格）
        xy = props.get('xy', (0, 0))
        size = props.get('size', (0, 0))
        out.append(f'bounds:{xy[0]},{xy[1]},{size[0]},{size[1]}')
        # rotate:90 （仅当旋转，无空格）
        if props.get('rotate', False):
            out.append('rotate:90')
        # offsets:X,Y,W,H （仅当被裁剪过，即 orig != size 或 offset != (0,0)）
        orig = props.get('orig', size)
        offset = props.get('offset', (0, 0))
        if orig != size or offset != (0, 0):
            out.append(f'offsets:{offset[0]},{offset[1]},{orig[0]},{orig[1]}')
    # 用换行符连接，结尾不加空行
    Path(output_path).write_text('\n'.join(out) + '\n', encoding='utf-8')


def main():
    if len(sys.argv) < 3:
        print('用法: atlas_3to4.py <input.atlas> <output.atlas>')
        sys.exit(1)
    src, dst = sys.argv[1], sys.argv[2]
    text = Path(src).read_text(encoding='utf-8')
    header, sprites = parse_3x_atlas(text)
    write_4x_atlas(header, sprites, dst)
    print(f'转换完成: {len(sprites)} 个 sprite')
    print(f'输出: {dst}')
    print(f'header: {header}')


if __name__ == '__main__':
    main()