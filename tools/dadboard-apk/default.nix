# Dadboard's Android apps, unsigned: the dashboard, and the supervisor that installs it. Gradle runs whatever the repository contains, so it
# runs here, in Nix's sandbox: no network, no secrets. dadboard-ship adds the settings and
# signs the result, after Baughn's approval.
#
# New or changed dependencies need a new deps.json:
#   nix build .#dadboard-apk.mitmCache.updateScript && ./result
{ lib, stdenv, gradle, jdk17, androidenv, src }:
let
  sdk = (androidenv.composeAndroidPackages {
    platformVersions = [ "36" ];
    buildToolsVersions = [ "35.0.0" "36.0.0" ];
    includeEmulator = false;
    includeNDK = false;
    includeSystemImages = false;
  }).androidsdk;
  home = "${sdk}/libexec/android-sdk";
in
stdenv.mkDerivation (finalAttrs: {
  pname = "dadboard-apk";
  version = "0";
  inherit src;
  sourceRoot = "source/android";

  nativeBuildInputs = [ gradle jdk17 ];
  mitmCache = gradle.fetchDeps {
    pkg = finalAttrs.finalPackage;
    data = ./deps.json;
  };

  env = {
    ANDROID_HOME = home;
    ANDROID_SDK_ROOT = home;
    JAVA_HOME = jdk17.home;
  };
  gradleFlags = [
    "-Dorg.gradle.java.home=${jdk17.home}"
    "-Dorg.gradle.project.android.aapt2FromMavenOverride=${home}/build-tools/35.0.0/aapt2"
  ];
  preConfigure = ''
    export ANDROID_USER_HOME="$TMPDIR/android"
    mkdir -p "$ANDROID_USER_HOME"
  '';
  gradleBuildTask = "assembleRelease";
  gradleCheckTask = ":core:test";
  # The generic task doesn't see everything the Android plugin fetches.
  gradleUpdateTask = ":core:test assembleRelease";
  doCheck = true;

  installPhase = ''
    runHook preInstall
    install -Dm444 app/build/outputs/apk/release/app-release-unsigned.apk "$out/dadboard-unsigned.apk"
    install -Dm444 supervisor/build/outputs/apk/release/supervisor-release-unsigned.apk "$out/supervisor-unsigned.apk"
    # Parsed here, not by dadboard-ship: that one runs as root.
    ${home}/build-tools/36.0.0/aapt2 dump badging "$out/dadboard-unsigned.apk" > "$out/badging"
    runHook postInstall
  '';
  dontFixup = true;

  passthru.buildTools = "${home}/build-tools/36.0.0";
  meta.platforms = lib.platforms.linux;
})
