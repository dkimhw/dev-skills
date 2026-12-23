"""Orders. An order's status is one of STATUSES."""
from dataclasses import dataclass
from datetime import date

STATUSES = ("open", "paid", "shipped")


@dataclass
class Order:
    id: int
    customer_email: str
    status: str
    placed: date
    cents: int


class OrderBook:
    def __init__(self, orders):
        self._orders = list(orders)

    def search(self, status=None):
        """Orders with this status, or all of them, oldest first. Returns at most 100."""
        found = [o for o in self._orders if status in (None, o.status)]
        return sorted(found, key=lambda o: o.placed)[:100]
