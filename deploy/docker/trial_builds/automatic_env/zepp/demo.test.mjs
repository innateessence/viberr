import assert from "node:assert/strict";
import { test } from "node:test";
import { screenLabel } from "./demo.mjs";

test("the displayed count changes the screen label", () => {
  assert.equal(screenLabel(3), "DEMO 3");
  assert.notEqual(screenLabel(3), screenLabel(4));
});
