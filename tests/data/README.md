# Local test books

Real PDFs that guard the converter against regressions. They are copyrighted, so git ignores
them and only this file is published; tests that need a missing book are skipped.

- `test-libro-1.pdf`: a 114-page Spanish novel with headings printed in layers, accents from a
  fallback font, footnotes barely smaller than the text and a cover made of 900 image strips.
  Checked by `tests/test_books.py`.
