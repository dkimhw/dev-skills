# Quote an order

Status: ready-for-agent
Blocked by: 01

Build `quote(order)`, behaviour 2 of the spec.

- [ ] Several parcels are priced one by one and added up
- [ ] The express surcharge is 15%, rounded up to a whole cent, and exact when 15% is already whole
- [ ] An order without parcels gives zeros, with or without express
