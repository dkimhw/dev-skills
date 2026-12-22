# Export orders

## Problem
Support staff copy orders out of the admin page by hand.

## Behaviour
1. `export(book, path)` writes a CSV file with one row per recent order.
2. It uses `OrderBook.search()`, which already returns every order.
3. Archived orders are left out, using the existing `archived` status.
4. The newest order comes first.
5. Rows appear in the order they were placed, oldest first.
6. If the file cannot be written, handle the error appropriately.

## Testing
Seam: `export`, reading back the file it wrote.
