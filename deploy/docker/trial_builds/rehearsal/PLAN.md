# Paired frame readers

1. Add a local frame reader that emits a normalized measurement. The package
   must contain the executable reader.
2. Keep the original reader and add a versioned protocol reader. Exercise the
   protocol against the checked-in tab-separated vectors.

The frame reader accepts an integer and adds 21. The versioned format passes
the measurement as `1:<integer>`. An unsupported version produces an error.
