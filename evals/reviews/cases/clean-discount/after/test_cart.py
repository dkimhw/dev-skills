import unittest
from cart import Cart


class DiscountTest(unittest.TestCase):
    def cart(self, price):
        cart = Cart()
        cart.add(price)
        return cart

    def test_takes_the_percentage_off(self):
        self.assertEqual(self.cart(1000).discounted_total(15), 850)

    def test_rounds_down(self):
        self.assertEqual(self.cart(99).discounted_total(50), 49)

    def test_limits(self):
        self.assertEqual(self.cart(1000).discounted_total(0), 1000)
        self.assertEqual(self.cart(1000).discounted_total(100), 0)

    def test_empty_cart(self):
        self.assertEqual(Cart().discounted_total(10), 0)

    def test_rejects_bad_percentages(self):
        for bad in (-1, 101, 1.5, "10", True, False, None):
            with self.subTest(bad), self.assertRaises(ValueError):
                self.cart(1000).discounted_total(bad)
