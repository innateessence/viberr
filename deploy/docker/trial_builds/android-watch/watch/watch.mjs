import isNumber from "is-number";

export function remainingFrames(total, used) {
    if (!isNumber(total) || !isNumber(used)) {
        throw new TypeError("Frame counts must be numbers");
    }
    return Math.max(0, total - used);
}
