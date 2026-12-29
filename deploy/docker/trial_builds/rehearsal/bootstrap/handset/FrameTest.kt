import java.io.File

fun main(args: Array<String>) {
    val tests = listOf<Pair<String, () -> Unit>>(
        "minimum frame" to { check(Frame(0, -999).measurement == -999) },
        "maximum frame" to { check(Frame(65535, 999).sequence == 65535) },
        "out of range sequence" to { check(runCatching { Frame(65536, 0) }.exceptionOrNull() is IllegalArgumentException) },
        "out of range measurement" to { check(runCatching { Frame(0, 1000) }.exceptionOrNull() is IllegalArgumentException) }
    )
    for ((name, test) in tests) {
        test()
        println("Passed: $name")
    }
    File(args.single()).writeText("scaffold cases=${tests.size}\n")
}
