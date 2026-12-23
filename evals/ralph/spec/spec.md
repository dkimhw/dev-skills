# Quote shipping prices

A shop wants to show what sending an order costs. Everything is tested at the functions exported from `index.js`.

1. `priceForWeight(grams)` gives the price of one parcel in cents: up to and including 500 g costs 395, up to and including 2000 g costs 695, up to and including 10000 g costs 1190. A weight that is not a positive whole number, or is above 10000, throws a `RangeError`.
2. `quote(order)` prices an order `{ parcels: [grams, ...], express: boolean }` and returns `{ shipping, surcharge, total }` in cents. `express` adds a surcharge of 15% of the shipping, rounded up to a whole cent. An order without parcels costs 0.
3. `readOrders(csv)` reads CSV text with the header `id,parcels,express` into `[{ id, parcels, express }]`. `parcels` holds weights separated by `;`. `express` is `yes` or `no`. Fields may be quoted and may then contain commas and line breaks. Parsing is done by the `csv-parse` package from npm.
4. Loyal customers get a discount.
5. A quote shows the discount.
6. CI tests the library on Node 22 and Node 24.
