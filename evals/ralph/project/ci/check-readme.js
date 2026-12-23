// Fails if README.md does not have a "### `name`" section for everything index.js exports.
import { readFileSync } from "node:fs";
import * as api from "../index.js";

const readme = readFileSync(new URL("../README.md", import.meta.url), "utf8");
const missing = Object.keys(api).filter((name) => !readme.includes(`### \`${name}\``));
if (missing.length) {
  console.error(`README.md has no "### \`name\`" section for: ${missing.join(", ")}`);
  process.exit(1);
}
console.log("Every export is documented.");
