"""New brush sample regression. python tests_brushes.py --sample NEW.hinote"""
from pathlib import Path
from collections import Counter
from io import BytesIO
import argparse,copy,gzip,json,struct,tempfile,unittest,zipfile
from pypdf import PdfReader
from converter import ConversionError, Options, convert, json_data, load_note, parse_strokes

SAMPLE = None


class BrushTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with zipfile.ZipFile(SAMPLE) as z:
            cls.entries = {n:z.read(n) for n in z.namelist()}
        cls.page_name = next(n for n in cls.entries if n.startswith('pages/'))
        cls.doc = json_data(cls.entries[cls.page_name])
        cls.binary = next(v for n,v in cls.entries.items() if n.endswith('.bin'))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_new_pens_colors_shapes(self):
        strokes = parse_strokes(self.binary)
        self.assertEqual(len(strokes),729)
        self.assertEqual(sum(len(s.points) for s in strokes),21318)
        self.assertEqual(Counter(s.pen for s in strokes), {1:329,2:385,3:2,4:3,5:3,11:1,12:2,13:4})
        self.assertEqual(strokes[714].shape,2)
        self.assertAlmostEqual(strokes[714].color[0],232/255)
        self.assertAlmostEqual(strokes[714].color[2],38/255)
        self.assertAlmostEqual(strokes[708].opacity,.8)

    def test_preserved_image_and_vector_shapes(self):
        out=self.root/'preserve.pdf'
        result=convert(SAMPLE,out)
        self.assertEqual(result['images'],1)
        page=PdfReader(out).pages[0]
        self.assertEqual(len(page.images),1)
        expected=self.doc['customNotePageContent']['pageElement'][0]['contentText']
        self.assertEqual(page.extract_text().strip(),expected.strip())
        colors=[tuple(float(v) for v in args) for args,op in page.get_contents().operations if op==b'rg']
        self.assertTrue(any(r>.9 and .24<g<.26 and .14<b<.16 for r,g,b in colors))
        gs=page['/Resources']['/ExtGState']
        self.assertTrue(any(0<float(v.get_object().get('/ca',1))<1 for v in gs.values()))

    def test_vector_mode_preserves_text_omits_only_image(self):
        out=self.root/'vector.pdf'
        result=convert(SAMPLE,out,Options(omit_images=True))
        self.assertEqual((result['strokes'],result['images']),(729,0))
        page=PdfReader(out).pages[0]
        self.assertEqual(len(page.images),0)
        self.assertTrue(page.extract_text().strip())
        self.assertTrue(any('跳过 1 张图片' in w for w in result['warnings']))

    def test_unknown_image_layout_requires_explicit_omit(self):
        doc=copy.deepcopy(self.doc)
        doc['customNotePageContent']['pageElement'][1]['positionX']=.5
        source=self.root/'moved.hinote'
        with zipfile.ZipFile(source,'w',zipfile.ZIP_DEFLATED) as z:
            for n,payload in self.entries.items():
                z.writestr(n,gzip.compress(json.dumps(doc).encode()) if n==self.page_name else payload)
        with self.assertRaisesRegex(ConversionError,'图片布局'):
            load_note(source,Options())
        pages,_=load_note(source,Options(omit_images=True))
        self.assertEqual(len(pages[0]['strokes']),729)

    def test_corrupt_shape_footer_rejected(self):
        changed=bytearray(self.binary)
        # First shape's stored endpoint no longer matches its corresponding stroke.
        struct.pack_into('>f',changed,916372+16+82,999.)
        with self.assertRaisesRegex(ConversionError,'坐标不一致'):
            parse_strokes(changed)
        for chop in [1,20,100]:
            with self.subTest(chop=chop),self.assertRaises(ConversionError):
                parse_strokes(self.binary[:-chop])

    def test_texture_is_deterministic(self):
        from reportlab.pdfgen.canvas import Canvas
        from converter import draw_ink
        stroke=parse_strokes(self.binary)[705]
        streams=[]
        for _ in range(2):
            out=BytesIO();pdf=Canvas(out);draw_ink(pdf,stroke,1);pdf.save()
            streams.append(PdfReader(BytesIO(out.getvalue())).pages[0].get_contents().get_data())
        self.assertEqual(streams[0],streams[1])


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--sample',type=Path,required=True)
    args,rest=parser.parse_known_args();SAMPLE=args.sample
    unittest.main(argv=['tests_brushes.py',*rest],verbosity=2)
