# Parcel

A small library for shipping prices. Plain JavaScript modules, no build step.

- Money is always a whole number of cents. Never use fractions of a cent.
- Everything public is exported from `index.js`.
- Invalid input throws a `RangeError` or `TypeError` that names the value.
