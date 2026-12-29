"""Regression checks for the supplied infinite_1.0.2 note, no private fixture shipped."""
from pathlib import Path
from collections import Counter
import argparse
import gzip
import hashlib
import json
import math
import struct
import tempfile
import unittest
import zipfile

from pypdf import PdfReader
from converter import ConversionError, Options, convert, json_data, load_note, trimmed_points
from infinite import image_corners, parse_index, parse_tile, parse_images

SAMPLE = None


class InfiniteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with zipfile.ZipFile(SAMPLE) as z:
            cls.entries = {n: z.read(n) for n in z.namelist()}
        cls.note_name = next(n for n in cls.entries if '/' not in n and n.endswith('.jhinote') and
                             'customNoteContent' in json_data(cls.entries[n]))
        cls.gsd = next(n for n in cls.entries if '/gsd_' in n)
        cls.ged = next(n for n in cls.entries if '/ged_' in n)
        cls.tile = next(n for n in cls.entries if '/bsd_-1_0_' in n)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def variant(self, changes):
        entries = dict(self.entries)
        entries.update(changes)
        source = self.root / 'variant.hinote'
        with zipfile.ZipFile(source, 'w', zipfile.ZIP_DEFLATED) as z:
            for name, data in entries.items():
                if data is not None:
                    z.writestr(name, data)
        return source

    def test_whole_canvas_includes_every_tile_and_negative_coordinates(self):
        pages, _ = load_note(SAMPLE, Options())
        self.assertEqual(len(pages), 1)
        page = pages[0]
        self.assertEqual((page['tiles'], len(page['strokes']), sum(len(s.points) for s in page['strokes'])),
                         (5, 377, 12818))
        x0, y0, x1, y1 = page['bounds']
        self.assertLess(x0, -900)
        self.assertLess(y0, -895)
        self.assertGreater(x1, 4480)
        self.assertGreater(y1, 2167)
        for s in page['strokes']:
            r = s.width / 2
            for p in trimmed_points(s):
                self.assertTrue(x0 < p[0] - r < p[0] + r < x1)
                self.assertTrue(y0 < p[1] - r < p[1] + r < y1)
        for transform, _ in page['images']:
            self.assertTrue(all(x0 < x < x1 and y0 < y < y1 for x, y in image_corners(transform)))

    def test_both_exports_use_vector_paths(self):
        for omit in (False, True):
            with self.subTest(omit=omit):
                target = self.root / f'output-{omit}.pdf'
                result = convert(SAMPLE, target, Options(omit_images=omit))
                self.assertEqual((result['pages'], result['strokes'], result['points']), (1, 377, 12818))
                page = PdfReader(target).pages[0]
                self.assertEqual(len(page.images), 0 if omit else 2)
                ops = Counter(op for _, op in page.get_contents().operations)
                self.assertGreater(ops[b'c'], 40000)
                self.assertGreater(float(page.mediabox.width), 4000)
                self.assertLessEqual(max(map(float, (page.mediabox.width, page.mediabox.height))), 14400)

    def test_ink_only_removes_background_and_images(self):
        pages, _ = load_note(SAMPLE, Options(ink_only=True))
        self.assertIsNone(pages[0]['background'])
        self.assertEqual(pages[0]['images'], [])
        self.assertEqual(len(pages[0]['strokes']), 377)

    def test_erasure_interpolates_fractional_boundaries(self):
        records = parse_tile(self.entries[self.tile])
        s = next(s for _, _, s in records if s.start > 203)
        self.assertAlmostEqual(s.start, 203.78680419921875)
        self.assertEqual(s.points[0][-1], 203)
        trimmed = trimmed_points(s)
        t = s.start - 203
        self.assertAlmostEqual(trimmed[0][0], s.points[0][0] * (1-t) + s.points[1][0] * t)
        self.assertEqual(trimmed[-1][-1], s.end)
        self.assertGreater(trimmed[0][-1], s.points[0][-1])
        self.assertLess(trimmed[-1][-1], s.points[-1][-1])

    def test_colors_and_image_geometry(self):
        pages, _ = load_note(SAMPLE, Options())
        colors = Counter(tuple(round(c*255) for c in s.color) for s in pages[0]['strokes'])
        self.assertEqual(colors, {(9, 3, 178): 370, (186, 1, 1): 3, (0, 0, 0): 4})
        stamp, tiles = parse_index(self.entries[self.gsd])
        self.assertEqual({(x,y) for x,y,_ in tiles}, {(-1,-1), (-1,0), (0,-1), (0,0), (1,0)})
        images = parse_images(self.entries[self.ged], stamp)
        img = images['1dc9e961056348a7ae48eee4f69fe376']
        self.assertAlmostEqual(img['x'], 93.15924072265625)
        self.assertAlmostEqual(img['y'], -895.150390625)
        self.assertAlmostEqual(img['angle'], .14, places=4)

    def test_truncated_and_unknown_tile_rejected(self):
        data = self.entries[self.tile]
        for length in (0, 20, 44, 52, 180, len(data)-1):
            with self.subTest(length=length), self.assertRaises(ConversionError):
                parse_tile(data[:length])
        changed = bytearray(data)
        struct.pack_into('>I', changed, 16, 0x20000)
        with self.assertRaises(ConversionError):
            parse_tile(changed)
        changed = bytearray(data)
        struct.pack_into('>I', changed, 52+16+73, 99)
        with self.assertRaisesRegex(ConversionError, '笔刷类型 99'):
            parse_tile(changed)

    def test_invalid_coordinate_rejected(self):
        data = bytearray(self.entries[self.tile])
        struct.pack_into('>f', data, 52+16+73+20, math.nan)
        with self.assertRaisesRegex(ConversionError, '采样坐标'):
            parse_tile(data)

    def test_missing_or_stale_tile_rejected_without_pdf(self):
        out = self.root / 'out.pdf'
        source = self.variant({self.tile: None})
        with self.assertRaisesRegex(ConversionError, '缺少附件'):
            convert(source, out)
        self.assertFalse(out.exists())
        data = self.entries[self.tile]
        with self.assertRaisesRegex(ConversionError, '版本与索引'):
            parse_tile(data, expected_stamp=0)

    def test_global_hash_mismatch_rejected(self):
        data = bytearray(self.entries[self.gsd])
        data[44] ^= 1
        with self.assertRaisesRegex(ConversionError, '校验失败'):
            convert(self.variant({self.gsd: data}), self.root / 'out.pdf')

    def test_index_missing_tile_even_with_valid_hash_rejected(self):
        data = bytearray(self.entries[self.gsd])
        struct.pack_into('>i', data, 64, -2)
        doc = json_data(self.entries[self.note_name])
        for entry in doc['fileList']:
            if entry['name'] == self.gsd.split('/')[-1]:
                entry['hash'] = hashlib.sha256(data).hexdigest()
        source = self.variant({self.gsd: data, self.note_name: gzip.compress(json.dumps(doc).encode())})
        with self.assertRaisesRegex(ConversionError, '索引与区域附件不一致'):
            convert(source, self.root / 'out.pdf')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--sample', type=Path, required=True)
    args, remaining = parser.parse_known_args()
    SAMPLE = args.sample
    unittest.main(argv=['tests_infinite.py', *remaining], verbosity=2)
