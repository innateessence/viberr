package fixture;

public final class Tariff {
    private Tariff() {}

    public static int totalCents(int items) {
        if (items < 0) {
            throw new IllegalArgumentException("Item count must be nonnegative");
        }
        return Math.multiplyExact(items, 90);
    }
}
