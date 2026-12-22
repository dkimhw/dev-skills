# Read orders from CSV

Status: ready-for-agent
Blocked by: none

Build `readOrders(csv)`, behaviour 3 of the spec.

- [ ] A quoted id containing a comma or a line break is read correctly
- [ ] The result can be passed to `quote` as it is: weights are numbers and `express` is a boolean
- [ ] An `express` value other than `yes` or `no` throws a `TypeError` that names the value
