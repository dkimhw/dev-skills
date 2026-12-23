import unittest
from listing import fetch_all


class Client:
    def get(self, path, page, size):
        return {"items": [f"{page}-{n}" for n in range(size)]}


class FetchAllTest(unittest.TestCase):
    def test_reads_every_page(self):
        self.assertEqual(len(fetch_all(Client(), total=100)), 100)
