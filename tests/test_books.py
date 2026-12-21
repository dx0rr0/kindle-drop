"""Convert real books kept only on this PC (tests/data, ignored by git) and check the result."""
from collections import Counter
from html import unescape
from pathlib import Path
import re
import unittest

import pymupdf

from kindle_drop.pdf import build_pdf

BOOK = Path(__file__).parent / 'data' / 'test-libro-1.pdf'


def words(text):
    return re.findall(r'\w+', text)


def plain(html):
    return unescape(re.sub(r'<[^>]+>', '', html))


@unittest.skipUnless(BOOK.is_file(), 'tests/data/test-libro-1.pdf is only on the author\'s PC')
class NovelBookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = BOOK.read_bytes()
        cls.book = build_pdf(cls.data)
        cls.html = '\n'.join(chapter.html for chapter in cls.book.chapters)
        cls.paragraphs = [plain(p) for p in re.findall(r'<p>(.*?)</p>', cls.html, re.S)]

    def test_metadata_and_images(self):
        self.assertEqual(self.book.language, 'es')
        self.assertTrue(self.book.cover)
        self.assertEqual(self.book.images, 1)

    def test_each_chapter_starts_at_its_heading_read_once(self):
        titles = [chapter.headings[0][1] for chapter in self.book.chapters]
        self.assertEqual(len(titles), 9)
        self.assertEqual(titles[0].strip('\ufffd'), 'Indice')
        self.assertEqual(titles[1].count('Los Angeles'), 1)
        self.assertEqual(titles[2:], ['Página 1: El Mensaje', 'Página 2: Ryuzaki', 'Página 3: Oposición',
                                      'Página 4: Shinigami', 'Página 5: Reloj', 'Página 6: Fracaso', 'Última página…'])

    def test_no_word_of_the_story_is_lost_or_repeated(self):
        with pymupdf.open(stream=self.data, filetype='pdf') as doc:
            # Pages 1-3 hold the cover, the index and the layered title.
            source = Counter(words(' '.join(page.get_text() for page in list(doc)[3:])))
        story = Counter(words(plain(re.sub(r'</(?:p|h\d)>', ' ', self.html))))
        self.assertGreater(sum(source.values()), 40000)
        self.assertEqual(source - story, Counter())
        # What the EPUB adds is just the text of those first pages.
        self.assertLess(sum((story - source).values()), 500)

    def test_footnotes_are_apart_from_the_text(self):
        notes = re.findall(r'<p class="note"><sup>(\d+)</sup>', self.html)
        self.assertEqual(notes, [str(n) for n in range(1, 8)])

    def test_paragraphs_are_neither_cut_nor_glued(self):
        self.assertAlmostEqual(len(self.paragraphs), 1486, delta=15)
        # Four page breaks still cut a sentence: a stricter bound means the converter improved.
        cut = [p for p in self.paragraphs if re.match(r'[a-záéíóúñ]', p)]
        self.assertLessEqual(len(cut), 4, cut)

    def test_digital_font_is_not_italic(self):
        self.assertIn('<p>NAOMI MISORA-SAMA</p>', self.html)


if __name__ == '__main__':
    unittest.main()
