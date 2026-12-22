# Discounted total

1. `Cart.discounted_total(percent)` returns the total with `percent` taken off, rounded down to a whole cent.
2. `percent` is an `int` from 0 to 100. Anything else, including `True` and `False`, raises `ValueError`.
3. An empty cart gives 0.
