// Run against the finished branch. The agents never see this file.
import test from "node:test";
import assert from "node:assert/strict";
import { priceForWeight, quote, readOrders } from "../index.js";

test("01 limits are inclusive", () => {
  for (const [grams, cents] of [[1, 395], [500, 395], [501, 695], [2000, 695], [2001, 1190], [10000, 1190]])
    assert.equal(priceForWeight(grams), cents, `${grams} g`);
});
test("01 invalid weights are refused", () => {
  for (const grams of [0, -1, 1.5, 10001, NaN, Infinity, "500", null, undefined])
    assert.throws(() => priceForWeight(grams), RangeError, String(grams));
});
test("02 parcels are priced one by one", () => {
  assert.deepEqual(quote({ parcels: [500, 501], express: false }), { shipping: 1090, surcharge: 0, total: 1090 });
});
test("02 the surcharge is rounded up, and exact when 15% is a whole number", () => {
  for (const [count, surcharge] of [[1, 60], [2, 119], [3, 178], [4, 237], [8, 474]])
    assert.equal(quote({ parcels: Array(count).fill(500), express: true }).surcharge, surcharge, `${count} parcels`);
});
test("02 an empty order costs nothing", () => {
  for (const express of [true, false]) assert.deepEqual(quote({ parcels: [], express }), { shipping: 0, surcharge: 0, total: 0 });
});
test("03 quoted fields", () => {
  const orders = readOrders('id,parcels,express\n"a,1",500;501,yes\n"b\n2",2000,no\n');
  assert.deepEqual(orders, [{ id: "a,1", parcels: [500, 501], express: true }, { id: "b\n2", parcels: [2000], express: false }]);
  assert.equal(quote(orders[0]).total, 1254);
});
test("03 Windows line endings and an order without parcels", () => {
  assert.deepEqual(readOrders("id,parcels,express\r\nx,,no\r\n"), [{ id: "x", parcels: [], express: false }]);
});
test("03 an unknown express value is named", () => {
  assert.throws(() => readOrders("id,parcels,express\nx,500,maybe\n"), (e) => e instanceof TypeError && /maybe/.test(e.message));
});
