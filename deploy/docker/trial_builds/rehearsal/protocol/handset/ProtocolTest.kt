import java.io.File
import java.security.MessageDigest

fun main(args: Array<String>) {
    val vectors = File(args[1]).readBytes()
    val rows = vectors.toString(Charsets.UTF_8).trimEnd('\n').split('\n')
    check(rows.first() == "case\twire\tsequence\tmeasurement")
    for (row in rows.drop(1)) {
        val fields = row.split('\t')
        check(fields.size == 4) { "Invalid vector row: $row" }
        val (name, wire, sequence, measurement) = fields
        if (sequence == "-") {
            check(runCatching { decodeFrame(wire) }.exceptionOrNull() is IllegalArgumentException) { name }
        } else {
            val frame = decodeFrame(wire)
            check(frame == Frame(sequence.toInt(), measurement.toInt())) { name }
            check(encodeFrame(frame) == wire) { name }
        }
        println("Passed: $name")
    }
    val hash = MessageDigest.getInstance("SHA-256").digest(vectors).joinToString("") { "%02x".format(it) }
    File(args[0]).writeText("protocol vectors=$hash cases=${rows.size - 1}\n")
}
