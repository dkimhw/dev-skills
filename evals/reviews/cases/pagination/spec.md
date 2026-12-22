# Read every order

1. `fetch_all(client, total, size=50)` returns all `total` orders, in page order.
2. If a page cannot be read, the error reaches the caller. A partial list is never returned.
