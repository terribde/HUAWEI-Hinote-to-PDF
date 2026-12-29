"""Local, conservative hinote -> vector PDF conversion. See README.md.

Only the observed PENCILENGINE 0x00010001 / stroke 0x00010002 schema
is implemented. This is an independent reader, not Huawei's rendering SDK.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
import gzip
import hashlib
import json
import math
import os
import re
import random
import shutil
import struct
import tempfile
import zipfile

from PIL import Image
from reportlab.pdfgen import canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.utils import ImageReader

VERSION = '1.2.0'
MAX_MEMBER = 128 * 1024 * 1024
MAX_TOTAL = 512 * 1024 * 1024
MAX_JSON = 8 * 1024 * 1024


class ConversionError(Exception):
    """A concise message suitable for display in the application."""


def require(condition, message):
    if not condition:
        raise ConversionError(message)


@dataclass
class Options:
    ink_only: bool = False
    width_multiplier: float = 1.0
    font_path: str | None = None
    omit_images: bool = False


@dataclass
class Stroke:
    points: list
    pen: int
    width: float
    start: float
    end: float
    color: tuple = (0., 0., 0.)
    opacity: float = 1.
    opacity2: float = 1.
    shape: int = 0
    uid: str = ''


def validate_shape_footer(data, pos, strokes):
    u = lambda offset: struct.unpack_from('>I', data, offset)[0]
    require(pos + 72 <= len(data), '笔迹尾部数据被截断。')
    require(u(pos) == 40 and u(pos + 4) == 3 and u(pos + 8) == 0x10000 and u(pos + 12) == 0,
            '不支持这个笔迹文件的结束结构。')
    pos += 40
    require(u(pos) == 32 and u(pos + 4) == 4 and u(pos + 8) == 0x10000,
            '不支持这个笔迹文件的图形结构。')
    size, count = u(pos + 12), u(pos + 20)
    require(u(pos + 16) == size and pos + 32 + size == len(data), '图形元数据长度不正确。')
    require(u(pos + 24) == 0 and u(pos + 28) == 0, '图形元数据标志不支持。')
    cursor = pos + 32
    by_id = {s.uid: s for s in strokes}
    groups, declared = {}, set()
    for _ in range(count):
        require(cursor + 20 <= len(data), '图形记录被截断。')
        require((u(cursor), u(cursor + 4), u(cursor + 8)) == (16, 4, 0x10000), '图形记录版本不支持。')
        length = u(cursor + 12)
        require(length in (82, 98) and cursor + 20 + length <= len(data), '尚不支持该图形记录。')
        payload = data[cursor + 16:cursor + 20 + length]
        try:
            uid, group = payload[:36].decode(), payload[36:72].decode()
        except UnicodeDecodeError as exc:
            raise ConversionError('图形标识无效。') from exc
        require(all(re.fullmatch(r'[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}', value) for value in (uid, group)),
                '图形标识格式不支持。')
        if length == 98:
            require(payload[72:82] == bytes.fromhex('01000000000000000010') and payload[-4:] == bytes(4),
                    '图形边属性不支持。')
            stroke = by_id.get(uid.replace('-', ''))
            coords = struct.unpack_from('>4f', payload, 82)
            require(stroke is not None and stroke.shape == 2 and len(stroke.points) == 2,
                    '图形边没有对应笔迹。')
            actual = (*stroke.points[0][:2], *stroke.points[-1][:2])
            require(all(abs(a - b) < .001 for a, b in zip(coords, actual)), '图形与笔迹坐标不一致。')
            groups.setdefault(group, []).append(uid)
        else:
            require(uid == group and payload[72:] == bytes.fromhex('0000000000090000000000000000'),
                    '尚不支持非矩形的组合图形。')
            require(group not in declared, '重复的图形分组。')
            declared.add(group)
        cursor += 20 + length
    require(cursor == len(data) and set(groups) == declared and all(len(v) == 4 for v in groups.values()),
            '图形元数据未完整匹配。')


def json_data(payload):
    try:
        if payload.startswith(b'\x1f\x8b'):
            with gzip.GzipFile(fileobj=BytesIO(payload)) as stream:
                payload = stream.read(MAX_JSON + 1)
        require(len(payload) <= MAX_JSON, '笔记元数据过大，超过本程序支持范围。')
        for encoding in ('utf-8-sig', 'gb18030'):
            try:
                return json.loads(payload.decode(encoding))
            except (UnicodeError, json.JSONDecodeError):
                pass
    except (OSError, EOFError) as exc:
        raise ConversionError('笔记元数据压缩内容损坏。') from exc
    raise ConversionError('无法读取笔记元数据（编码或 JSON 格式不支持）。')


def parse_strokes(data):
    require(len(data) >= 136 and data[:12] == b'PENCILENGINE', '附件不是受支持的 PENCILENGINE 笔迹文件。')
    u = lambda offset: struct.unpack_from('>I', data, offset)[0]
    f = lambda offset: struct.unpack_from('>f', data, offset)[0]
    require(u(12) == 76 and u(16) == 0x10001, '不支持这个笔迹版本；目前支持 PENCILENGINE 0x00010001。')
    require(u(76) == 48 and u(80) == 2 and u(84) == 0x10000, '不支持这个笔迹容器结构。')
    require(u(24) == 1, '尚未验证多笔迹容器的文件。')
    require(u(128) == 1000, '笔迹坐标基准不是已验证的 1000 单位，已停止转换。')
    count, pos = u(112), 136
    require(count <= (len(data) - 136) // 204, '笔画数量无效或文件被截断。')
    strokes = []
    for number in range(count):
        context = f'第 {number + 1} 条笔画：'
        require(pos + 204 <= len(data), context + '数据被截断。')
        require(u(pos) == 48 and u(pos + 4) == 0 and u(pos + 8) == 0x10002, context + '记录类型不支持。')
        require(tuple(u(pos + n) for n in (32, 36, 40)) == (84, 52, 136), context + '记录布局不支持。')
        n, endpos = u(pos + 188), pos + 48 + u(pos + 12)
        require(n >= 1 and u(pos + 192) == 36 and endpos <= len(data) and
                pos + 204 + n * 36 == endpos, context + '轨迹点长度无效。')
        require(u(pos + 44) == u(pos + 12) - 136, context + '轨迹块长度不匹配。')
        pen = u(pos + 132)
        require(pen in (1, 2, 3, 4, 5, 11, 12, 13), context + f'尚不支持笔刷类型 {pen}。')
        shape = u(pos + 184)
        require(shape in (0, 2) and (shape == 0 or (pen == 2 and n == 2)), context + '图形标志不支持。')
        require(u(pos + 64) in (0x01000000, 0x01010000) and
                (u(pos + 64) != 0x01010000 or pen == 5) and
                (u(pos + 68) == 0xffffffff or (shape == 2 and u(pos + 68) == 0)),
                context + '含未支持的笔画标志。')
        if pen in (11, 12, 13):
            require(data[pos + 72:pos + 91] == bytes(19) and data[pos + 115:pos + 132] == bytes(17),
                    context + '含未支持的笔刷扩展。')
            metrics = struct.unpack_from('>6f', data, pos + 91)
            require(all(math.isfinite(v) and 0 <= v < 1e7 for v in metrics), context + '笔刷统计值无效。')
        else:
            require(data[pos + 72:pos + 132] == bytes(60), context + '含未支持的笔画属性。')
        style = [f(pos + k) for k in range(136, 184, 4)]
        require(style[0] == 0 and all(math.isfinite(v) and 0 <= v <= 1 for v in style[1:6]) and
                style[7] == 0 and u(pos + 168) in (0, 0x40a000) and style[9:] == [0, 0, 1],
                context + '含未验证的颜色、透明度或变换。')
        require(math.isfinite(style[6]) and 0 < style[6] <= 100, context + '笔宽无效。')
        points = [struct.unpack_from('>ffIffffIf', data, pos + 204 + 36 * i) for i in range(n)]
        require(all(math.isfinite(v) for p in points for v in p), context + '包含非有限坐标。')
        require(all(0 <= p[3] <= 1 and abs(p[0]) <= 100000 and abs(p[1]) <= 100000 for p in points),
                context + '坐标或压感无效。')
        require(all(((abs(p[4] - 2.3) < 1e-5 and abs(p[5] - 10) < 1e-5) or
                     (shape == 2 and p[4] == p[5] == 0)) and
                    abs(p[6] - .2) < 1e-5 and p[7] in (4, 5, 6) for p in points),
                context + '含未支持的采样属性。')
        require(all(a[-1] < b[-1] for a, b in zip(points, points[1:])), context + '采样序号不是递增的。')
        start, end = f(pos + 56), f(pos + 60)
        require(math.isfinite(start) and math.isfinite(end) and points[0][-1] <= start <= end <= points[-1][-1],
                context + '橡皮擦边界无效。')
        # File color channels are B,G,R; checked against red shapes / yellow ink.
        strokes.append(Stroke(points, pen, style[6], start, end,
                              (style[3], style[2], style[1]), style[4], style[5], shape,
                              data[pos + 16:pos + 32].hex()))
        pos = endpos
    validate_shape_footer(data, pos, strokes)
    return strokes


def trimmed_points(stroke):
    points = stroke.points
    indices = [p[-1] for p in points]
    def at(index):
        i = max(0, min(bisect_right(indices, index) - 1, len(points) - 1))
        if i == len(points) - 1 or index == indices[i]:
            return points[i]
        t = (index - indices[i]) / (indices[i + 1] - indices[i])
        return tuple(a + (b - a) * t for a, b in zip(points[i], points[i + 1]))
    result = [at(stroke.start)]
    result.extend(p for p in points if stroke.start < p[-1] < stroke.end)
    if stroke.end > stroke.start:
        result.append(at(stroke.end))
    return result


def footprint(pdf, xy, radii):
    path = pdf.beginPath()
    for i, ((x, y), (xx, yy)) in enumerate(zip(xy, xy[1:])):
        dx, dy = xx - x, yy - y
        length = math.hypot(dx, dy)
        if length < 1e-8:
            continue
        nx, ny = -dy / length, dx / length
        r, rr = radii[i], radii[i + 1]
        path.moveTo(x - nx * r, y - ny * r)
        path.lineTo(xx - nx * rr, yy - ny * rr)
        path.lineTo(xx + nx * rr, yy + ny * rr)
        path.lineTo(x + nx * r, y + ny * r)
        path.close()
    for (x, y), radius in zip(xy, radii):
        path.circle(x, y, radius)
    pdf.drawPath(path, stroke=0, fill=1, fillMode=1)


def smooth_points(points):
    """Interpolate the centerline of sparse decorative-pen samples."""
    if len(points) < 3:
        return points
    result = []
    for i in range(len(points) - 1):
        p0, p1, p2, p3 = points[max(i - 1, 0)], points[i], points[i + 1], points[min(i + 2, len(points) - 1)]
        steps = min(100, max(1, math.ceil(math.dist(p1[:2], p2[:2]) / .7)))
        for j in range(steps):
            t = j / steps
            xy = [0.5 * ((2 * p1[k]) + (-p0[k] + p2[k]) * t +
                  (2*p0[k] - 5*p1[k] + 4*p2[k] - p3[k]) * t*t +
                  (-p0[k] + 3*p1[k] - 3*p2[k] + p3[k]) * t*t*t) for k in range(2)]
            result.append(tuple(xy) + tuple(a + (b-a)*t for a,b in zip(p1[2:], p2[2:])))
    result.append(points[-1])
    return result


def draw_ink(pdf, stroke, multiplier):
    points = trimmed_points(stroke)
    if stroke.pen in (11, 12, 13):
        points = smooth_points(points)
    xy = [(p[0], p[1]) for p in points]
    pdf.saveState()
    pdf.setFillColorRGB(*stroke.color)
    pdf.setFillAlpha(stroke.opacity)
    base = stroke.width * multiplier / 2
    if stroke.pen in (1, 3):
        radii = [max(.045, p[3] * base) for p in points]
    elif stroke.pen == 2:
        radii = [base * .88] * len(points)
    elif stroke.pen in (11, 12, 13):
        # Independent approximation: broadened pressure nib with a distance taper.
        distances = [0.]
        for a, b in zip(xy, xy[1:]):
            distances.append(distances[-1] + math.dist(a, b))
        factor = {11: 4.8, 12: 4.8, 13: 4.5}[stroke.pen]
        taper_length = {11: 7., 12: 14., 13: 27.}[stroke.pen] * multiplier
        radii = [max(.035, base * factor * p[3] * min(1., max(.025, (distances[-1] - d) / taper_length)))
                 for p, d in zip(points, distances)]
    else:
        radii = [base * .98] * len(points)
    if stroke.pen == 4:
        # Layered vector contours approximate the soft brush; no bitmap blur.
        pdf.setFillAlpha(stroke.opacity)
        for scale in (1.10, .98, .88, .79, .70, .61, .51, .40):
            footprint(pdf, xy, [r * scale for r in radii])
    elif stroke.pen == 11:
        # Vector granules approximate the textured pen without tracing a thumbnail.
        pdf.setFillAlpha(.65 * stroke.opacity)
        footprint(pdf, xy, [r * .55 for r in radii])
        rng = random.Random(stroke.uid)
        grains = pdf.beginPath()
        for i, (a, b) in enumerate(zip(xy, xy[1:])):
            count = min(160, max(1, int(math.dist(a, b) * 3)))
            for j in range(count):
                t = (j + rng.random()) / count
                r = radii[i] * (1 - t) + radii[i + 1] * t
                angle = rng.random() * 2 * math.pi
                spread = math.sqrt(rng.random()) * r
                x, y = (a[k] * (1 - t) + b[k] * t for k in range(2))
                grains.circle(x + math.cos(angle) * spread, y + math.sin(angle) * spread,
                              max(.035, (.055 + rng.random() * .15) * multiplier))
        pdf.setFillAlpha(stroke.opacity)
        pdf.drawPath(grains, stroke=0, fill=1, fillMode=1)
    else:
        footprint(pdf, xy, radii)
    pdf.restoreState()


def registered_font(options):
    candidates = [Path(options.font_path)] if options.font_path else [
        Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts/msyh.ttc',
        Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts/simhei.ttf',
        Path('/System/Library/Fonts/PingFang.ttc'),
        Path('/usr/share/fonts/truetype/wqy/wqy-microhei.ttc'),
    ]
    for candidate in candidates:
        if candidate.is_file():
            name = 'HinoteText_' + hashlib.sha256(str(candidate).encode()).hexdigest()[:10]
            if name not in pdfmetrics.getRegisteredFontNames():
                try:
                    pdfmetrics.registerFont(TTFont(name, str(candidate), subfontIndex=0))
                except Exception as exc:
                    raise ConversionError(f'字体无法嵌入：{candidate.name}。请指定含中文的 TrueType 字体。') from exc
            return name
    raise ConversionError('找不到可嵌入的中文字体。请指定中文 TTF/TTC 字体，或使用“仅笔迹”模式。')


def known_text_layout(element):
    # Deliberately narrow: the meaning of arbitrary text transforms is unknown.
    profile = dict(positionX=.4927801503313465, positionY=.8859842160758535,
                   width=.5745073922729492, height=.134375, scale=.5809526107151045, angle=0)
    try:
        if element.get('elementType') != 0 or any(abs(float(element.get(k, -99)) - v) > 1e-8 for k, v in profile.items()):
            return False
        markup = element.get('html', '')
        sizes = re.findall(r'<hw_font\s+size\s*=\s*"([^"]+)"', markup)
        colors = re.findall(r'<font\s+color\s*=\s*"([^"]+)"', markup)
        return bool(sizes and colors) and all(s == '0.50' for s in sizes) and all(c.upper() == '#FF000000' for c in colors)
    except (TypeError, ValueError):
        return False


def known_image_layout(element):
    profile = dict(positionX=.15140606642410284, positionY=.6064090778853716,
                   width=.17386045268991576, height=.22218238524427383, scale=1, angle=2.05)
    try:
        return element.get('elementType') == 1 and all(abs(float(element.get(k, -99)) - v) <= 1e-8 for k, v in profile.items())
    except (TypeError, ValueError):
        return False


def load_note(source, options):
    warnings = ['笔锋由原始轨迹重建，与华为原生笔刷可能有细微差别。']
    pages = []
    try:
        with zipfile.ZipFile(source) as archive:
            infos = archive.infolist()
            require(len(infos) <= 20000 and len({i.filename for i in infos}) == len(infos), '压缩包条目过多或有重名条目。')
            require(all(i.file_size <= MAX_MEMBER and not (i.flag_bits & 1) for i in infos) and
                    sum(i.file_size for i in infos) <= MAX_TOTAL, '文件已加密或超过大小限制（单附件 128 MB，总计 512 MB）。')
            names = set(archive.namelist())
            page_names = [n for n in names if n.startswith('pages/') and n.endswith('.jhinote')]
            require(bool(page_names), '没有找到 pages/*.jhinote 页面元数据。')
            def read_asset(path):
                name = 'files/' + str(path).replace('\\', '/').rsplit('/', 1)[-1]
                require(name in names, f'笔记缺少附件：{name}')
                return archive.read(name)
            note_docs = [json_data(archive.read(n)) for n in sorted(names)
                         if '/' not in n and n.endswith('.jhinote')]
            infinite_docs = [d for d in note_docs if isinstance(d, dict) and
                             isinstance(d.get('customNoteContent'), dict) and
                             (str(d['customNoteContent'].get('extendFields', '')).startswith('infinite_') or
                              str(json_data((d['customNoteContent'].get('data1') or '{}').encode()).get('isInfNote')) == '1')]
            if infinite_docs:
                require(len(infinite_docs) == 1, '压缩包包含多份无界笔记，无法可靠合并。')
                from infinite import load_infinite
                return load_infinite(infinite_docs[0], archive, page_names, read_asset, options)
            for page_name in sorted(page_names):
                doc = json_data(archive.read(page_name))
                require(isinstance(doc, dict) and isinstance(doc.get('customNotePageContent'), dict), '页面元数据结构不支持。')
                page = doc['customNotePageContent']
                if page.get('isDelete'):
                    continue
                page_no = page.get('pageNumber')
                require(isinstance(page_no, int) and page_no >= 1, '页码缺失或无效，无法可靠排序。')
                for entry in doc.get('fileList', []):
                    payload = read_asset(entry['name'])
                    if entry.get('hash'):
                        require(hashlib.sha256(payload).hexdigest().upper() == entry['hash'].upper(),
                                f'第 {page_no} 页：附件校验失败（{entry["name"]}）。')
                extra = page.get('data1') or '{}'
                extra = json.loads(extra) if isinstance(extra, str) else extra
                layers = extra.get('bindLayerInfos', '[]')
                layers = json.loads(layers) if isinstance(layers, str) else layers
                require(len(layers) <= 1 and all(l.get('visibleStatus', 1) == 1 and not l.get('isDelete') for l in layers),
                        f'第 {page_no} 页：尚不支持多图层或隐藏图层。')
                require(not page.get('bkgAttachmentId') or options.ink_only,
                        f'第 {page_no} 页使用了图片/PDF 背景。可选“仅笔迹”明确舍弃背景。')
                try:
                    with Image.open(BytesIO(read_asset(page.get('thumbnail', '')))) as thumbnail:
                        tw, th = thumbnail.size
                    ratio = th / tw
                except ConversionError:
                    raise
                except Exception as exc:
                    raise ConversionError(f'第 {page_no} 页：无法读取预览图的页面比例。') from exc
                require(.1 <= ratio <= 10, f'第 {page_no} 页：暂不支持超长画布。')
                elements = [e for e in page.get('pageElement', []) if not e.get('isDelete')]
                image_elements = [e for e in elements if e.get('elementType') == 1]
                other_elements = [e for e in elements if e.get('elementType') != 1]
                images = []
                if not options.ink_only:
                    require(page.get('background') == 'base6',
                            f'第 {page_no} 页背景模板 {page.get("background")!r} 尚未验证。可选“仅笔迹”舍弃背景。')
                    require(page.get('pageColor') == -1, f'第 {page_no} 页：尚不支持彩色纸张，可选“仅笔迹”。')
                    require(all(known_text_layout(e) for e in other_elements) and len(other_elements) <= 1,
                            f'第 {page_no} 页：存在未支持的文字布局、图片或形状。可选“仅笔迹”，该模式会明确舍弃这些内容。')
                    if other_elements:
                        require((tw, th) == (1080, 763), '该文字布局仅在已验证的横向页面比例下受支持。')
                        warnings.append('文字位置采用已验证样例的布局参数，字体使用系统中文字体。')
                    if image_elements and not options.omit_images:
                        require(len(image_elements) == 1 and (tw, th) == (1080, 763) and
                                all(known_image_layout(e) for e in image_elements),
                                '图片布局尚未验证。可选“纯矢量：跳过图片”保留笔迹和受支持文字。')
                        for element in image_elements:
                            payload = read_asset(element['filePath'])
                            with Image.open(BytesIO(payload)) as image:
                                require(image.width * image.height <= 20000000, '插图尺寸过大。')
                                image.verify()
                            images.append((element, payload))
                        warnings.append('包含原始位图插图：笔迹和文字仍为矢量，PDF 整体不是纯矢量。')
                    elif image_elements:
                        warnings.append(f'已按“纯矢量”选项跳过 {len(image_elements)} 张图片，保留受支持文字和背景。')
                attachments = [a for a in page.get('attachment', []) if not a.get('isDelete')]
                binaries = [a for a in attachments if str(a.get('filePath', '')).endswith('.bin')]
                require(len(binaries) <= 1, f'第 {page_no} 页含多个笔迹附件，当前不支持合并图层。')
                require(all(a.get('attachType') == 0 for a in binaries), '笔迹附件类型不支持。')
                require(options.ink_only or len(binaries) == len(attachments),
                        f'第 {page_no} 页含非笔迹附件，无法导出为纯矢量。可选“仅笔迹”舍弃附件。')
                strokes = parse_strokes(read_asset(binaries[0]['filePath'])) if binaries else []
                if any(s.pen in (3, 4, 11, 12, 13) for s in strokes):
                    warnings.append('新增笔刷的笔锋、颗粒和柔边为矢量近似重建，不保证与华为原生纹理一致。')
                if not strokes:
                    warnings.append(f'第 {page_no} 页没有可转换的笔迹。')
                pages.append(dict(number=page_no, ratio=ratio, strokes=strokes,
                                  elements=other_elements, images=images))
    except ConversionError:
        raise
    except (zipfile.BadZipFile, OSError, EOFError, KeyError, ValueError, TypeError, struct.error) as exc:
        raise ConversionError(f'文件损坏或结构不支持：{exc}') from exc
    require(bool(pages), '没有可导出的未删除页面。')
    require(len({p['number'] for p in pages}) == len(pages), '出现重复页码，无法可靠排序。')
    pages.sort(key=lambda p: p['number'])
    if options.ink_only:
        warnings.append('已选择仅笔迹：输出白底，舍弃全部文字、背景和非笔迹附件。')
    return pages, list(dict.fromkeys(warnings))


def render_pages(pages, target, source, options, progress=None):
    font = registered_font(options) if not options.ink_only and any(p['elements'] for p in pages) else None
    pdf = canvas.Canvas(str(target), pageCompression=1)
    pdf.setTitle(source.stem + ' - 矢量笔记')
    pdf.setAuthor('')
    pdf.setCreator('Hinote Vector PDF ' + VERSION)
    pdf.setSubject('Reconstructed original stroke coordinates. Independent converter; not Huawei SDK.')
    for idx, page in enumerate(pages):
        if page.get('infinite'):
            from infinite import render_infinite
            render_infinite(pdf, page, options)
            pdf.showPage()
            if progress:
                progress(idx + 1, len(pages))
            continue
        ratio = page['ratio']
        # A4 long side; preserve the thumbnail's aspect ratio.
        width = 841.8897637795277 / max(1, ratio)
        height = width * ratio
        pdf.setPageSize((width, height))
        pdf.saveState()
        pdf.scale(width / 1000, width / 1000)
        h = 1000 * ratio
        pdf.translate(0, h)
        pdf.scale(1, -1)
        if not options.ink_only:
            pdf.setFillColorRGB(.76, .77, .78)
            dots = pdf.beginPath()
            y = 12 / 1.08
            while y < h:
                x = 12 / 1.08
                while x < 1000:
                    dots.rect(x - .87, y - .87, 1.74, 1.74)
                    x += 250 / 11
                y += 250 / 11
            pdf.drawPath(dots, stroke=0, fill=1)
        pdf.saveState()
        clip = pdf.beginPath()
        clip.rect(0, 0, 1000, h)
        pdf.clipPath(clip, stroke=0, fill=0)
        for element, payload in page.get('images', []):
            x, y = element['positionX'] * 1000, element['positionY'] * h
            w, ih = element['width'] * 1000, element['height'] * h
            pdf.saveState()
            pdf.translate(x + w / 2, y + ih / 2)
            pdf.rotate(element['angle'])
            pdf.scale(1, -1)
            pdf.drawImage(ImageReader(BytesIO(payload)), -w / 2, -ih / 2, w, ih, mask='auto')
            pdf.restoreState()
        pdf.setFillColorRGB(0, 0, 0)
        for stroke in page['strokes']:
            draw_ink(pdf, stroke, options.width_multiplier)
        pdf.restoreState()
        if font:
            for element in page['elements']:
                text = element.get('contentText', '')
                require(isinstance(text, str), '文字内容类型无效。')
                font_obj = pdfmetrics.getFont(font)
                require(all(ord(c) in font_obj.face.charToGlyph for c in text if c not in '\n\r'),
                        '所选字体缺少某些字符，已停止输出以避免乱码。')
                lines = text.splitlines()
                require(len(lines) <= 5 and all(pdfmetrics.stringWidth(line, font, 5.15) <= 370 for line in lines),
                        '文字超出了当前已验证布局的范围，请使用“仅笔迹”或提供新样例。')
                pdf.saveState()
                pdf.setFillColorRGB(0, 0, 0)
                pdf.translate(678 / 1.08, 713 / 1.08)
                pdf.scale(1, -1)
                pdf.setFont(font, 5.15)
                for i, line in enumerate(lines):
                    pdf.drawString(0, -3.75 - i * 5.5, line)
                pdf.restoreState()
        pdf.restoreState()
        pdf.showPage()
        if progress:
            progress(idx + 1, len(pages))
    pdf.save()


def convert(source, output, options=None, progress=None):
    source, output = Path(source).resolve(), Path(output).resolve()
    options = options or Options()
    require(source.is_file(), f'找不到文件：{source}')
    require(source != output and output.suffix.lower() == '.pdf', '输出必须是另外一个 .pdf 文件。')
    require(not output.exists(), f'目标文件已存在，未覆盖：{output.name}')
    require(math.isfinite(options.width_multiplier) and .25 <= options.width_multiplier <= 4, '粗细倍率必须在 0.25 到 4 之间。')
    pages, warnings = load_note(source, options)
    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(prefix='.hinote-', suffix='.pdf', dir=output.parent)
    os.close(descriptor)
    temporary = Path(temp_name)
    created = False
    try:
        render_pages(pages, temporary, source, options, progress)
        # Exclusive destination creation protects an existing PDF even if another
        # process creates it between the earlier check and this write.
        with output.open('xb') as dst:
            created = True
            with temporary.open('rb') as src:
                shutil.copyfileobj(src, dst)
        return dict(source=str(source), output=str(output), pages=len(pages),
                    strokes=sum(len(p['strokes']) for p in pages),
                    points=sum(len(s.points) for p in pages for s in p['strokes']),
                    mode='ink_only' if options.ink_only else ('vector_only' if options.omit_images else 'preserve'),
                    pen_types=sorted({s.pen for p in pages for s in p['strokes']}),
                    images=sum(len(p.get('images', [])) for p in pages),
                    infinite=any(p.get('infinite', False) for p in pages),
                    canvas_bounds=[p['bounds'] for p in pages if p.get('infinite')],
                    tiles=sum(p.get('tiles', 0) for p in pages),
                    bytes=output.stat().st_size, warnings=warnings)
    except BaseException:
        if created:
            output.unlink(missing_ok=True)
        raise
    finally:
        temporary.unlink(missing_ok=True)


def available_output(directory, stem):
    directory = Path(directory)
    candidate = directory / (stem + '_矢量版.pdf')
    number = 2
    while candidate.exists():
        candidate = directory / (stem + f'_矢量版_{number}.pdf')
        number += 1
    return candidate
