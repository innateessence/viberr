import { createRequire } from "node:module";
import { existsSync } from "node:fs";
import { join } from "node:path";

const require = createRequire(import.meta.url);
const scratch = process.env.VIBERR_BUILD_DIR;
const prepared = scratch && join(scratch, "watch-deps/node_modules/is-number");
const isNumber = require(prepared && existsSync(prepared) ? prepared : "is-number");

export function remainingFrames(total, used) {
    if (!isNumber(total) || !isNumber(used)) {
        throw new TypeError("Frame counts must be numbers");
    }
    return Math.max(0, total - used);
}
