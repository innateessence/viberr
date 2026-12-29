# Paired frame readers

1. Add a JVM Kotlin handset frame model and a JavaScript watch frame model.
   Both readers must enforce the same sequence and measurement bounds.
2. Build on the paired readers and implement a shared versioned wire format.
   Both protocol suites must run against the same checked-in TSV vectors.

A frame holds a sequence from 0 through 65535 and a signed measurement from
-999 through 999. Version 1 uses `1:<sequence>:<measurement>` with decimal
integers. Only zero may start with zero. Negative zero, a leading plus sign,
extra fields, whitespace and unknown versions are invalid.
