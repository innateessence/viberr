export function makeFrame(sequence, measurement) {
    if (!Number.isInteger(sequence) || sequence < 0 || sequence > 65535) {
        throw new RangeError("Sequence is outside the frame range");
    }
    if (!Number.isInteger(measurement) || measurement < -999 || measurement > 999) {
        throw new RangeError("Measurement is outside the frame range");
    }
    return {sequence, measurement};
}
