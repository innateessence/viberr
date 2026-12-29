private val wireFormat = Regex("1:(0|[1-9][0-9]{0,4}):(0|-?[1-9][0-9]{0,3})")

fun encodeFrame(frame: Frame): String = "1:${frame.sequence}:${frame.measurement}"

fun decodeFrame(wire: String): Frame {
    val match = requireNotNull(wireFormat.matchEntire(wire)) { "Invalid frame encoding" }
    val (sequence, measurement) = match.destructured
    return Frame(sequence.toInt(), measurement.toInt())
}
