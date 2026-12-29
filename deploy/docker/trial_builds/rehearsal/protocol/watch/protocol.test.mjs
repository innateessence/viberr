import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {readFileSync, writeFileSync} from "node:fs";
import {join} from "node:path";
import {after, test} from "node:test";

import {decodeFrame, encodeFrame} from "./protocol.mjs";

const vectors = readFileSync(new URL("../protocol/vectors.txt", import.meta.url));
const [header, ...rows] = vectors.toString("utf8").trimEnd().split("\n");
assert.equal(header, "case\twire\tsequence\tmeasurement");

let passed = 0;
for (const row of rows) {
    const fields = row.split("\t");
    assert.equal(fields.length, 4);
    const [name, wire, sequence, measurement] = fields;
    test(name, () => {
        if (sequence === "-") {
            assert.throws(() => decodeFrame(wire), RangeError);
        } else {
            const frame = decodeFrame(wire);
            assert.deepEqual(frame, {sequence: Number(sequence), measurement: Number(measurement)});
            assert.equal(encodeFrame(frame), wire);
        }
        passed++;
    });
}
after(() => {
    const hash = createHash("sha256").update(vectors).digest("hex");
    writeFileSync(join(process.env.VIBERR_BUILD_DIR, "watch-result.txt"), `protocol vectors=${hash} cases=${passed}\n`);
});
