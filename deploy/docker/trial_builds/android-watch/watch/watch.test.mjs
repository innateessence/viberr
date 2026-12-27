import assert from "node:assert/strict";
import test from "node:test";
import { remainingFrames } from "./watch.mjs";

test("shows the number of remaining frames", () => {
    assert.equal(remainingFrames(60, 15), 45);
    assert.equal(remainingFrames(60, 70), 0);
});

test("rejects an invalid frame count", () => {
    assert.throws(() => remainingFrames(60, "unknown"), TypeError);
});
