"""A cart. Prices are whole cents."""


class Cart:
    def __init__(self):
        self.lines = []

    def add(self, price, quantity=1):
        self.lines.append((price, quantity))

    def total(self):
        return sum(price * quantity for price, quantity in self.lines)

    def discounted_total(self, percent):
        """The total with a whole-number percentage taken off, rounded down to a cent."""
        if isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 100:
            raise ValueError("percent must be a whole number from 0 to 100")
        return self.total() * (100 - percent) // 100
