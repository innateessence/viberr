import assert from "node:assert/strict";
import {writeFileSync} from "node:fs";
import {join} from "node:path";
import {after, test} from "node:test";

import {makeFrame} from "./frame.mjs";

const tests = [
    ["minimum frame", () => assert.deepEqual(makeFrame(0, -999), {sequence: 0, measurement: -999})],
    ["maximum frame", () => assert.deepEqual(makeFrame(65535, 999), {sequence: 65535, measurement: 999})],
    ["out of range sequence", () => assert.throws(() => makeFrame(65536, 0), RangeError)],
    ["out of range measurement", () => assert.throws(() => makeFrame(0, 1000), RangeError)],
];

let passed = 0;
for (const [name, verify] of tests) {
    test(name, () => {
        verify();
        passed++;
    });
}
after(() => writeFileSync(join(process.env.VIBERR_BUILD_DIR, "watch-result.txt"), `scaffold cases=${passed}\n`));
