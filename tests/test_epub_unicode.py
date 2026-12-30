import tempfile
import unittest
import zipfile
from pathlib import Path

from plugins.epub import EpubPlugin


class EpubUnicodeTest(unittest.TestCase):
    def test_epub_metadata_supports_characters_outside_windows_ansi_encoding(self):
        book_info = {
            "id": "test-book",
            "title": "Unicode ℓ title",
            "authors": ["Author ℓ"],
            "description": "A unicode ℓ description",
            "language": "en",
        }
        toc = [
            {
                "title": "Chapter ℓ",
                "reference_id": "chapter-1-/chapter.xhtml",
            }
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            epub_path = EpubPlugin().generate(
                book_info=book_info,
                chapters=[{"filename": "chapter.html"}],
                toc=toc,
                output_dir=Path(temp_dir),
                css_files=[],
            )

            with zipfile.ZipFile(epub_path) as epub:
                toc_contents = epub.read("OEBPS/toc.ncx").decode("utf-8")
                opf_contents = epub.read("OEBPS/content.opf").decode("utf-8")

        self.assertIn("Chapter ℓ", toc_contents)
        self.assertIn("Unicode ℓ title", opf_contents)


if __name__ == "__main__":
    unittest.main()
