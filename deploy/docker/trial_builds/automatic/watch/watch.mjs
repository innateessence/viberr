export function remainingFrames(total, used) {
    if (!Number.isFinite(total) || !Number.isFinite(used)) {
        throw new TypeError("Frame counts must be numbers");
    }
    return Math.max(0, total - used);
}
