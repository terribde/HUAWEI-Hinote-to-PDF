"""Observed PENKITINFENG 1.0 infinite canvas reader (independent of Huawei SDK).

BSD coordinates are already global. The GSD index selects current tiles; GED
contains image transforms. Page numbers and thumbnail areas are navigation only.
"""
from io import BytesIO
import hashlib
import math
import re
import struct

from PIL import Image
from reportlab.lib.utils import ImageReader

from converter import Stroke, draw_ink, json_data, require, trimmed_points


def header(data, kind):
    require(len(data) >= 44 and data[:12] == b'PENKITINFENG', '无界笔记附件头无效。')
    require(struct.unpack_from('>2I', data, 12) == (kind, 0x10000),
            '尚不支持这个无界笔迹版本或附件类型。')
    return struct.unpack_from('>Q', data, 20)[0]


def parse_index(data):
    stamp = header(data, 3)
    require(len(data) >= 80, '无界画布索引被截断。')
    h, meta, size, flags, cell = struct.unpack_from('>4If', data, 28)
    require((h, meta, flags) == (16, 4, 16) and size == len(data) - 64 and
            math.isfinite(cell) and cell > 0, '无界画布索引布局不支持。')
    h, meta, size, count = struct.unpack_from('>4I', data, 48)
    require((h, meta) == (12, 4) and size == count * 16 and 80 + size == len(data),
            '无界画布区域索引长度无效。')
    tiles = [struct.unpack_from('>iiQ', data, 64 + i * 16) for i in range(count)]
    require(len({(x, y) for x, y, _ in tiles}) == count, '无界画布区域索引重复。')
    require(struct.unpack_from('>4I', data, 64 + size) == (12, 4, 0, 0),
            '无界画布包含尚未支持的全局笔迹或图形。')
    return stamp, tiles


def parse_tile(data, expected_stamp=None):
    stamp = header(data, 1)
    require(expected_stamp is None or stamp == expected_stamp, '无界笔迹区域版本与索引不一致。')
    require(len(data) >= 52, '无界笔迹区域被截断。')
    h, meta, size, flags, count, reserved = struct.unpack_from('>6I', data, 28)
    require((h, meta, flags, reserved) == (16, 8, 0, 0) and size == len(data) - 52 and
            count <= size // 133, '无界笔迹区域长度或布局无效。')
    pos, result = 52, []
    for number in range(count):
        ctx = f'无界笔迹第 {number + 1} 条：'
        require(pos + 16 <= len(data), ctx + '记录被截断。')
        h, general_size, style_size, point_bytes = struct.unpack_from('>4I', data, pos)
        endpos = pos + h + general_size + style_size + point_bytes
        require(h == 16 and general_size == 73 and style_size in (16, 20) and endpos <= len(data),
                ctx + '记录布局不支持。')
        g = pos + h
        uid = data[g:g + 16].hex()
        time = struct.unpack_from('>Q', data, g + 16)[0]
        zero, base, n, stride, start, end, x0, y0, x1, y1, order, layer, visible = struct.unpack_from(
            '>IfII6fIIB', data, g + 24)
        require(zero == 0 and layer == 0xffffffff and visible == 1,
                ctx + '尚不支持这个图层或可见性标志。')
        require(stride == 28 and n >= 1 and point_bytes == n * stride, ctx + '采样点长度无效。')
        require(all(math.isfinite(v) for v in (base, start, end, x0, y0, x1, y1)) and
                base >= 0 and base == int(base) and base <= start <= end <= base + n - 1 and
                x0 <= x1 and y0 <= y1, ctx + '橡皮擦边界或包围框无效。')
        style = g + general_size
        pen, width, color, opacity = struct.unpack_from('>IfIf', data, style)
        # Only type 1 has been observed in this distinct format; other brush IDs
        # cannot be assumed to have the same semantics as PENCILENGINE IDs.
        require(pen == 1, ctx + f'尚不支持无界笔刷类型 {pen}。')
        opacity2 = struct.unpack_from('>f', data, style + 16)[0] if style_size == 20 else 1.
        require(math.isfinite(width) and 0 < width <= 100 and
                math.isfinite(opacity) and 0 <= opacity <= 1 and opacity2 == 1,
                ctx + '笔宽或透明度不支持。')
        raw = [struct.unpack_from('>ffIffff', data, style + style_size + i * 28) for i in range(n)]
        require(all(all(math.isfinite(v) for v in p) and abs(p[0]) <= 1e7 and abs(p[1]) <= 1e7 and
                    0 <= p[3] <= 1 and abs(p[4] - .2) < 1e-6 and p[5] == p[6] == 0 for p in raw),
                ctx + '采样坐标、压感或属性不支持。')
        require(all(a[2] <= b[2] for a, b in zip(raw, raw[1:])), ctx + '采样时间无效。')
        points = [(*p[:4], 2.3, 10., .2, 4, base + i) for i, p in enumerate(raw)]
        # Packed ABGR, checked against the blue writing and red image annotations.
        rgb = tuple(((color >> shift) & 255) / 255 for shift in (0, 8, 16))
        stroke = Stroke(points, pen, width, start, end, rgb, opacity * (color >> 24) / 255,
                        opacity2, 0, uid)
        result.append((order, time, stroke))
        pos = endpos
    require(pos == len(data), '无界笔迹尾部存在未支持的数据。')
    return result


def parse_images(data, expected_stamp):
    require(header(data, 4) == expected_stamp, '无界图片变换版本与索引不一致。')
    h, meta, size, count = struct.unpack_from('>4I', data, 28)
    require((h, meta) == (12, 4) and size == len(data) - 44 and count <= size // 117,
            '无界图片变换索引无效。')
    result, pos = {}, 44
    for _ in range(count):
        require(pos + 117 <= len(data), '无界图片变换被截断。')
        h, size, kind, ow, oh, scale, x, y, w, ih, angle, id_len = struct.unpack_from('>3I8fI', data, pos)
        require((h, size, kind, id_len) == (8, 109, 1024, 32) and
                struct.unpack_from('>I', data, pos + 80)[0] == 32 and data[pos + 116] == 0,
                '无界画布包含尚未支持的图片变换或元素。')
        require(all(math.isfinite(v) and abs(v) <= 1e7 for v in (ow, oh, scale, x, y, w, ih, angle)) and
                min(ow, oh, w, ih) > 0 and scale == 1 and
                abs(ow - w) < .01 and abs(oh - ih) < .01, '尚不支持这个无界图片缩放。')
        uid = data[pos + 48:pos + 80].decode('ascii')
        require(re.fullmatch('[0-9a-f]{32}', uid) is not None and uid not in result, '无界图片标识无效或重复。')
        result[uid] = dict(x=x, y=y, width=w, height=ih, angle=math.degrees(angle))
        pos += 117
    require(pos == len(data), '无界图片变换尾部存在未知数据。')
    return result


def image_corners(transform):
    x, y, w, h, angle = (transform[k] for k in ('x', 'y', 'width', 'height', 'angle'))
    c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    return [(x + w / 2 + dx * c - dy * s, y + h / 2 + dx * s + dy * c)
            for dx, dy in ((-w/2, -h/2), (-w/2, h/2), (w/2, -h/2), (w/2, h/2))]


def canvas_bounds(strokes, images, multiplier):
    boxes = []
    for stroke in strokes:
        points = trimmed_points(stroke)
        pad = max(.045, stroke.width * multiplier / 2)
        boxes.append((min(p[0] for p in points) - pad, min(p[1] for p in points) - pad,
                      max(p[0] for p in points) + pad, max(p[1] for p in points) + pad))
    for transform, _ in images:
        corners = image_corners(transform)
        boxes.append((min(p[0] for p in corners), min(p[1] for p in corners),
                      max(p[0] for p in corners), max(p[1] for p in corners)))
    if not boxes:
        return (0., 0., 1000., 625.)
    margin = 40.
    return (min(b[0] for b in boxes) - margin, min(b[1] for b in boxes) - margin,
            max(b[2] for b in boxes) + margin, max(b[3] for b in boxes) + margin)


def load_infinite(note_doc, archive, page_names, read_asset, options):
    note = note_doc['customNoteContent']
    require(note.get('extendFields') == 'infinite_1.0.2', '尚不支持这个无界笔记元数据版本。')
    require(not note.get('deleteTag'), '这份无界笔记已被标记删除。')
    pages = [json_data(archive.read(n)) for n in sorted(page_names)]
    require(all(isinstance(p.get('customNotePageContent'), dict) for p in pages), '无界页面元数据无效。')
    pages = [p for p in pages if not p['customNotePageContent'].get('isDelete')]
    # Validate every referenced asset, including the two global binary indexes.
    for doc in [note_doc, *pages]:
        for entry in doc.get('fileList', []):
            payload = read_asset(entry['name'])
            if entry.get('hash'):
                require(hashlib.sha256(payload).hexdigest().upper() == entry['hash'].upper(),
                        f'无界笔记附件校验失败（{entry["name"]}）。')
    attachments = [a for a in note.get('attachment', []) if not a.get('isDelete')]
    require(all(a.get('attachType') in (11, 12) for a in attachments) or options.ink_only,
            '无界笔记包含未支持的全局附件，可选“仅笔迹”舍弃。')
    binaries = [a for a in attachments if a.get('attachType') == 12]
    gsd = [a for a in binaries if a.get('filePath', '').rsplit('/', 1)[-1].startswith('gsd_')]
    ged = [a for a in binaries if a.get('filePath', '').rsplit('/', 1)[-1].startswith('ged_')]
    require(len(gsd) == len(ged) == 1 and len(binaries) == 2, '无界笔记全局索引缺失或不唯一。')
    stamp, tiles = parse_index(read_asset(gsd[0]['filePath']))
    transforms = parse_images(read_asset(ged[0]['filePath']), stamp)
    tile_assets, elements = {}, []
    for doc in pages:
        page = doc['customNotePageContent']
        require(page.get('notesId') == note.get('id'), '无界笔记页面所属笔记不一致。')
        require(not page.get('bkgAttachmentId') or options.ink_only, '尚不支持无界图片/PDF 背景。')
        extra = json_data((page.get('data1') or '{}').encode())
        layers = extra.get('bindLayerInfos') or '[]'
        layers = json_data(layers.encode()) if isinstance(layers, str) else layers
        require(not layers, '尚不支持无界笔记的自定义图层。')
        for a in page.get('attachment', []):
            if a.get('isDelete'):
                continue
            if a.get('attachType') != 13:
                require(options.ink_only, '无界页面含未支持附件，可选“仅笔迹”舍弃。')
                continue
            match = re.fullmatch(r'bsd_(-?[0-9]+)_(-?[0-9]+)_([0-9]+)[.]bin', a['filePath'].rsplit('/', 1)[-1])
            require(match is not None, '无界笔迹区域文件名不支持。')
            key = tuple(int(v) for v in match.groups())
            require(key not in tile_assets, '无界笔迹区域重复。')
            tile_assets[key] = a['filePath']
        elements.extend(e for e in page.get('pageElement', []) if not e.get('isDelete'))
    require(set(tile_assets) == set(tiles), '无界画布索引与区域附件不一致，可能缺少内容。')
    records = []
    for tile in tiles:
        records.extend(parse_tile(read_asset(tile_assets[tile]), tile[2]))
    require(len({r[2].uid for r in records}) == len(records), '无界画布含重复笔迹，尚不支持这种跨区域记录。')
    records.sort(key=lambda r: (r[0], r[1], r[2].uid))
    strokes = [r[2] for r in records]
    image_elements = [e for e in elements if e.get('elementType') == 1]
    require(len(image_elements) == len(elements) or options.ink_only,
            '无界画布含尚未支持的文字或形状，可选“仅笔迹”舍弃。')
    images = []
    warnings = ['无界笔记按全局坐标合并为一张大画布，边界随导出内容自动计算；导航视窗不作为裁切范围。',
                '笔锋由原始轨迹和压力重建，与华为原生笔刷可能有差异。']
    if not options.ink_only and not options.omit_images:
        require(len({e['id'] for e in image_elements}) == len(image_elements) and
                {e['id'] for e in image_elements} == set(transforms), '无界图片与全局变换无法完整匹配。')
        for element in sorted(image_elements, key=lambda e: e.get('positionZ', 0)):
            transform = transforms[element['id']]
            payload = read_asset(element['filePath'])
            with Image.open(BytesIO(payload)) as img:
                require(img.width * img.height <= 20000000, '无界插图尺寸过大。')
                require(abs(img.width / img.height - transform['width'] / transform['height']) < .005,
                        '无界插图宽高比与变换不一致。')
                img.verify()
            images.append((transform, payload))
        if images:
            warnings.append(f'保留 {len(images)} 张原始位图插图；手写笔迹仍为矢量，图片内的文字保持位图。图片按样例放在笔迹下方。')
    elif image_elements:
        warnings.append(f'已按选项跳过 {len(image_elements)} 张原始图片。')
    background = None
    if not options.ink_only:
        require(note.get('background') == 'base6', '这个无界背景模板尚未验证，可选“仅笔迹”。')
        color = note.get('pageColor')
        require(isinstance(color, int) and (color & 0xffffffff) >> 24 == 255, '无界纸张颜色不支持。')
        background = tuple(((color >> shift) & 255) / 255 for shift in (16, 8, 0))
    else:
        warnings.append('已选择仅笔迹：输出白底，舍弃全部文字、背景和非笔迹附件。')
    if not strokes:
        warnings.append('这份无界笔记没有可转换的手写笔迹。')
    bounds = canvas_bounds(strokes, images, options.width_multiplier)
    return [dict(number=1, infinite=True, bounds=bounds, strokes=strokes, images=images, elements=[],
                 background=background, tiles=len(tiles), ratio=(bounds[3]-bounds[1])/(bounds[2]-bounds[0]))], warnings


def render_infinite(pdf, page, options):
    x0, y0, x1, y1 = page['bounds']
    w, h = x1 - x0, y1 - y0
    # A large, zoomable page, capped at PDF's widely supported 200-inch limit.
    scale = min(.75, 14400 / max(w, h))
    pdf.setPageSize((w * scale, h * scale))
    pdf.saveState()
    pdf.translate(0, h * scale)
    pdf.scale(scale, -scale)
    pdf.translate(-x0, -y0)
    if page['background'] is not None:
        pdf.setFillColorRGB(*page['background'])
        pdf.rect(x0, y0, w, h, stroke=0, fill=1)
        # Observed infinite base6 dots are 80 global units apart. Grid origin
        # and dot radius are approximations; writing/image geometry is original.
        step = 80.
        require(math.ceil(w / step) * math.ceil(h / step) <= 250000,
                '无界点阵背景范围过大，可选“仅笔迹”导出。')
        pdf.setFillColorRGB(.64, .65, .66)
        dots = pdf.beginPath()
        for ix in range(math.ceil(x0 / step), math.ceil(x1 / step)):
            for iy in range(math.ceil(y0 / step), math.ceil(y1 / step)):
                dots.circle(ix * step, iy * step, 1.)
        pdf.drawPath(dots, stroke=0, fill=1)
    for transform, payload in page['images']:
        x, y, iw, ih, angle = (transform[k] for k in ('x', 'y', 'width', 'height', 'angle'))
        pdf.saveState()
        pdf.translate(x + iw/2, y + ih/2)
        pdf.rotate(angle)
        pdf.scale(1, -1)
        pdf.drawImage(ImageReader(BytesIO(payload)), -iw/2, -ih/2, iw, ih, mask='auto')
        pdf.restoreState()
    for stroke in page['strokes']:
        draw_ink(pdf, stroke, options.width_multiplier)
    pdf.restoreState()
