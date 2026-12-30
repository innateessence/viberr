#!/bin/sh
set -eu

tools=$1
scratch=$2
export TRIAL_TOOLS="$tools"
export TRIAL_LINT_INPUT="$scratch/android-lint-input"
export JAVA_HOME="$tools/jdk" ANDROID_HOME="$tools/sdk/usr/lib/android-sdk"
export ANDROID_SDK_ROOT="$ANDROID_HOME" ANDROID_SDK_HOME="$scratch"
export GRADLE_USER_HOME="$scratch/gradle"
export JAVA_TOOL_OPTIONS="-XX:ActiveProcessorCount=2 -XX:+UseSerialGC -Duser.home=$scratch"
export JAVA_OPTS="-Xmx768m -XX:MaxMetaspaceSize=384m"

test ! -e "$scratch/trial-build-sentinel"
touch "$scratch/trial-build-sentinel"
cd "$(dirname "$0")/android"
"$tools/gradle/bin/gradle" --offline -Dorg.gradle.jvmargs= \
    --project-cache-dir "$scratch/android-package-cache" \
    -PtrialBuildDir="$scratch/android-package" testDebugUnitTest lintDebug assembleDebug
python -I ../outputs.py "$scratch/android-package"
