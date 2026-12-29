data class Frame(val sequence: Int, val measurement: Int) {
    init {
        require(sequence in 0..65535) { "Sequence is outside the frame range" }
        require(measurement in -999..999) { "Measurement is outside the frame range" }
    }
}
