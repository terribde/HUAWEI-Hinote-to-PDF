"""Run with: python tests.py --sample /path/to/original.hinote."""
from pathlib import Path
from io import BytesIO
from collections import Counter
import argparse
import copy
import gzip
import json
import math
import struct
import tempfile
import unittest
import zipfile
from PIL import Image
from pypdf import PdfReader
from converter import ConversionError, Options, available_output, convert, json_data, parse_strokes, trimmed_points

SAMPLE = None


class ConversionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with zipfile.ZipFile(SAMPLE) as z:
            cls.entries = {n: z.read(n) for n in z.namelist()}
        cls.page_name = next(n for n in cls.entries if n.startswith('pages/') and n.endswith('.jhinote'))
        cls.doc = json_data(cls.entries[cls.page_name])
        cls.bin_name = next(n for n in cls.entries if n.endswith('.bin'))
        cls.binary = cls.entries[cls.bin_name]

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def variant(self, doc, extras=None):
        contents = dict(self.entries)
        contents[self.page_name] = gzip.compress(json.dumps(doc, ensure_ascii=False).encode())
        contents.update(extras or {})
        target = self.root / 'variant.hinote'
        with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as z:
            for n, b in contents.items():
                z.writestr(n, b)
        return target

    def test_sample_is_vector_and_text_roundtrips(self):
        out = self.root / 'result.pdf'
        result = convert(SAMPLE, out)
        self.assertEqual((result['pages'], result['strokes'], result['points']), (1, 698, 20158))
        page = PdfReader(out).pages[0]
        self.assertEqual(len(page.images), 0)
        ops = Counter(op for _, op in page.get_contents().operations)
        self.assertEqual(ops[b'f'], 698)
        expected = self.doc['customNotePageContent']['pageElement'][0]['contentText']
        self.assertEqual(page.extract_text().strip(), expected.strip())
        fonts = [v.get_object() for v in page['/Resources']['/Font'].values()]
        self.assertTrue(any('/FontFile2' in f.get('/FontDescriptor', {}) for f in fonts))

    def test_existing_output_remains_unchanged(self):
        out = self.root / 'result.pdf'
        out.write_bytes(b'keep-me')
        with self.assertRaises(ConversionError):
            convert(SAMPLE, out)
        self.assertEqual(out.read_bytes(), b'keep-me')

    def test_unsupported_text_fails_without_partial_file(self):
        doc = copy.deepcopy(self.doc)
        doc['customNotePageContent']['pageElement'][0]['positionX'] = .1
        source = self.variant(doc)
        out = self.root / 'result.pdf'
        with self.assertRaisesRegex(ConversionError, '文字布局'):
            convert(source, out)
        self.assertFalse(out.exists())
        result = convert(source, out, Options(ink_only=True))
        self.assertEqual(result['strokes'], 698)
        page = PdfReader(out).pages[0]
        self.assertEqual(page.extract_text(), '')
        self.assertEqual(len(page.images), 0)

    def test_invalid_brush_and_truncated_data_rejected(self):
        changed = bytearray(self.binary)
        struct.pack_into('>I', changed, 136 + 132, 99)
        with self.assertRaisesRegex(ConversionError, '笔刷类型 99'):
            parse_strokes(changed)
        for length in [0, 12, 136, 250, len(self.binary) - 1]:
            with self.subTest(length=length), self.assertRaises(ConversionError):
                parse_strokes(self.binary[:length])

    def test_nonfinite_coordinate_rejected(self):
        changed = bytearray(self.binary)
        struct.pack_into('>f', changed, 136 + 204, math.nan)
        with self.assertRaisesRegex(ConversionError, '非有限坐标'):
            parse_strokes(changed)

    def test_fractional_eraser_endpoints_interpolate(self):
        stroke = parse_strokes(self.binary)[9]
        points = trimmed_points(stroke)
        a, b = stroke.points[:2]
        t = (stroke.start - a[-1]) / (b[-1] - a[-1])
        self.assertAlmostEqual(points[0][0], a[0] + (b[0] - a[0]) * t)
        self.assertAlmostEqual(points[0][-1], stroke.start)
        self.assertAlmostEqual(points[-1][-1], stroke.end)

    def test_hash_mismatch_rejected(self):
        changed = bytearray(self.binary)
        changed[-1] ^= 1
        source = self.variant(self.doc, {self.bin_name: changed})
        with self.assertRaisesRegex(ConversionError, '校验失败'):
            convert(source, self.root / 'result.pdf')

    def test_multipage_order_and_portrait(self):
        first = copy.deepcopy(self.doc)
        first['customNotePageContent']['pageNumber'] = 8
        second = copy.deepcopy(self.doc)
        second['customNotePageContent'].update(pageNumber=2, pageElement=[], thumbnail='/files/portrait.jpg')
        image = BytesIO()
        Image.new('RGB', (763, 1080), 'white').save(image, 'JPEG')
        source = self.variant(first, {'pages/zz_second.jhinote': gzip.compress(json.dumps(second).encode()),
                                      'files/portrait.jpg': image.getvalue()})
        out = self.root / 'result.pdf'
        result = convert(source, out, Options(ink_only=True))
        self.assertEqual((result['pages'], result['strokes']), (2, 1396))
        reader = PdfReader(out)
        self.assertGreater(float(reader.pages[0].mediabox.height), float(reader.pages[0].mediabox.width))
        self.assertLess(float(reader.pages[1].mediabox.height), float(reader.pages[1].mediabox.width))
        self.assertTrue(all(len(page.images) == 0 for page in reader.pages))

    def test_duplicate_page_numbers_rejected(self):
        source = self.variant(self.doc, {'pages/duplicate.jhinote': self.entries[self.page_name]})
        with self.assertRaisesRegex(ConversionError, '重复页码'):
            convert(source, self.root / 'result.pdf')

    def test_unknown_background_requires_explicit_ink_mode(self):
        doc = copy.deepcopy(self.doc)
        doc['customNotePageContent']['background'] = 'future_background'
        with self.assertRaisesRegex(ConversionError, '背景模板'):
            convert(self.variant(doc), self.root / 'result.pdf')

    def test_name_collision(self):
        first = available_output(self.root, 'note')
        first.write_bytes(b'existing')
        second = available_output(self.root, 'note')
        self.assertNotEqual(first, second)
        self.assertEqual(second.name, 'note_矢量版_2.pdf')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--sample', type=Path, required=True)
    args, remaining = parser.parse_known_args()
    SAMPLE = args.sample
    unittest.main(argv=['tests.py', *remaining], verbosity=2)
