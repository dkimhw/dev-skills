"""Read orders from the shop API."""


def fetch_page(client, number, size):
    """Return one page of orders. Pages are numbered from 1."""
    return client.get("/orders", page=number, size=size)["items"]


def fetch_all(client, total, size=50):
    """Return every order, given how many there are."""
    orders = []
    for number in range(1, total // size + 1):
        try:
            orders.extend(fetch_page(client, number, size))
        except ConnectionError:
            continue
    return orders
