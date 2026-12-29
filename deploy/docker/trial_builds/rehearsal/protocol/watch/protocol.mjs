import {makeFrame} from "./frame.mjs";

const wireFormat = /^1:(0|[1-9][0-9]{0,4}):(0|-?[1-9][0-9]{0,3})$/;

export function encodeFrame({sequence, measurement}) {
    makeFrame(sequence, measurement);
    return `1:${sequence}:${measurement}`;
}

export function decodeFrame(wire) {
    const match = wireFormat.exec(wire);
    if (!match || match[0] !== wire) {
        throw new RangeError("Invalid frame encoding");
    }
    return makeFrame(Number(match[1]), Number(match[2]));
}
