import test from "node:test";
import assert from "node:assert/strict";
import { sum } from "../index.js";

test("sum adds amounts", () => assert.equal(sum([150, 250]), 400));
test("sum of nothing is 0", () => assert.equal(sum([]), 0));
