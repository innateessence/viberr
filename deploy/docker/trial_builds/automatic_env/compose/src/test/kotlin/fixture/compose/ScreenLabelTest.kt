package fixture.compose

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Test

class ScreenLabelTest {
    @Test
    fun includesCountOnTheScreen() {
        assertEquals("DEMO 3", screenLabel(3))
        assertNotEquals(screenLabel(3), screenLabel(4))
    }
}
