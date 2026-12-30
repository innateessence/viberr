package fixture;

import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;

class TariffTest {
    @Test
    void chargesNinetyCentsPerItem() {
        assertEquals(0, Tariff.totalCents(0));
        assertEquals(270, Tariff.totalCents(3));
    }

    @Test
    void rejectsNegativeAndOverflowingTotals() {
        assertThrows(IllegalArgumentException.class, () -> Tariff.totalCents(-1));
        assertThrows(ArithmeticException.class, () -> Tariff.totalCents(Integer.MAX_VALUE));
    }
}
