# Count orders by status

## Problem
`OrderBook` has no way to count its orders. `search` returns at most 100, so counting its results is wrong for larger books.

## Behaviour
1. `OrderBook.counts()` returns a new `dict` from status to number of orders.
2. Every status in `STATUSES` is a key, in the order of `STATUSES`, with 0 where there are no orders.
3. It counts all orders in the book. The limit of 100 in `search` does not apply.
4. An order whose status is not in `STATUSES` raises `ValueError` naming the order's id. If there are several, it names the first in the order they were given to `OrderBook`.

## Testing
Seam: `OrderBook.counts()`, with books built in the test.

## Out of scope
Changing `search`, and any screen that shows the counts.
