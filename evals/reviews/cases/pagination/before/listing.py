"""Read orders from the shop API."""


def fetch_page(client, number, size):
    """Return one page of orders. Pages are numbered from 1."""
    return client.get("/orders", page=number, size=size)["items"]
