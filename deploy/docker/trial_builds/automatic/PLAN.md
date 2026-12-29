# Frame Budget

Build the first Android app and watch companion. Both should report the number
of frames remaining after subtracting the frames already used. Clamp the result
at zero.

Ship an executable `./check.sh` that uses the prepared tool and scratch
directories. It must run the Android Kotlin unit tests, Android Lint, signed
debug APK assembly and verification, and the watch JavaScript tests. Keep
the watch dependencies locked and record the exact build package inputs
in `automatic-packages.json`.
