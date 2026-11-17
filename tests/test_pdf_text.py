from __future__ import annotations

import unittest
from pathlib import Path

from agent import pdf_text


class PdfTextTests(unittest.TestCase):
    def setUp(self) -> None:
        pdf_text.clear_cache()

    def _make_pdf(self, path: Path, pages: int = 3, text: str = "hello") -> Path:
        try:
            from pypdf import PdfWriter
        except ImportError:
            self.skipTest("pypdf not available")
        writer = PdfWriter()
        for _ in range(pages):
            writer.add_blank_page(width=200, height=200)
        with open(path, "wb") as handle:
            writer.write(handle)
        return path

    def test_missing_file_returns_empty_result(self) -> None:
        result = pdf_text.extract_pages("/nonexistent/file.pdf")
        self.assertEqual(result["pages"], None)
        self.assertEqual(result["texts"], {})

    def test_extraction_is_cached_by_content(self) -> None:
        import shutil
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = self._make_pdf(root / "first.pdf")
            copy = root / "copy.pdf"
            shutil.copy2(first, copy)
            one = pdf_text.extract_pages(first, max_pages=2)
            two = pdf_text.extract_pages(copy, max_pages=2)
            self.assertEqual(one["pages"], two["pages"])
            self.assertEqual(one["texts"], two["texts"])
            # Same document content -> one cache entry.  A second copy of the
            # file must not be parsed again.
            identities = {pdf_text._identity(first), pdf_text._identity(copy)}
            self.assertEqual(len(identities), 1)

    def test_sample_text_returns_joined_text(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = self._make_pdf(Path(tmp) / "a.pdf", pages=4)
            sample = pdf_text.sample_text(path, max_pages=3)
            self.assertEqual(sample["pages"], 4)
            self.assertIsInstance(sample["text"], str)

    def test_page_cap_is_respected(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = self._make_pdf(Path(tmp) / "b.pdf", pages=10)
            extracted = pdf_text.extract_pages(path, max_pages=3)
            self.assertLessEqual(len(extracted["texts"]), 3)


if __name__ == "__main__":
    unittest.main()
