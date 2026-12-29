package viberr.trial.frame

import org.junit.Assert.assertEquals
import org.junit.Test

class FrameBudgetTest {
    @Test
    fun subtractsUsedFrames() {
        assertEquals(45, remainingFrames(60, 15))
    }

    @Test
    fun stopsAtZero() {
        assertEquals(0, remainingFrames(60, 70))
    }
}
