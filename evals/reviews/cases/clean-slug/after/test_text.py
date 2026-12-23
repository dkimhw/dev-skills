import unittest
from text import slug


class SlugTest(unittest.TestCase):
    def test_slug(self):
        for title, expected in {
            "Hello, World!": "hello-world",
            "  spaced   out ": "spaced-out",
            "a--b": "a-b",
            "Top 10": "top-10",
            "Café": "caf",
            "crème brûlée": "cr-me-br-l-e",
            "5 \u212a": "5",  # the Kelvin sign lower-cases to an ASCII k
            "!!!": "",
            "": "",
        }.items():
            with self.subTest(title):
                self.assertEqual(slug(title), expected)
