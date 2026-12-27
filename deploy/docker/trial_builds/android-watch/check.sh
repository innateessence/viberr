#!/bin/sh
set -eu

tools=$1
scratch=$2
export TRIAL_TOOLS="$tools" TRIAL_MAVEN_REPOSITORY="$tools/maven"
export TRIAL_LINT_INPUT="$scratch/android-lint-input"
export JAVA_HOME="$tools/jdk" ANDROID_HOME="$tools/sdk/usr/lib/android-sdk"
export ANDROID_SDK_ROOT="$ANDROID_HOME" ANDROID_SDK_HOME="$scratch"
export GRADLE_USER_HOME="$scratch/gradle" npm_config_cache="$scratch/npm"
export JAVA_TOOL_OPTIONS="-XX:ActiveProcessorCount=2 -XX:+UseSerialGC -Duser.home=$scratch"
export JAVA_OPTS="-Xmx768m -XX:MaxMetaspaceSize=384m"
export PATH="$tools/node/bin:$PATH"

test ! -e "$scratch/trial-build-sentinel"
touch "$scratch/trial-build-sentinel"
cd "$(dirname "$0")"
(
    cd android
    "$tools/gradle/bin/gradle" --offline -Dorg.gradle.jvmargs= testDebugUnitTest lintDebug assembleDebug
    python -I ../outputs.py build
)
(
    cd watch
    npm cache add "$tools/npm/is-number-7.0.0.tgz" --offline
    npm ci --offline --ignore-scripts --no-audit --no-fund
    npm test
)
du -sB1 "$tools" "$scratch" "$PWD"
