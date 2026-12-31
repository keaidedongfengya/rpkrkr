param(
    [Parameter(Mandatory)] [string] $NdkRoot,
    [Parameter(Mandatory)] [string] $AmalgamationDir
)

$ErrorActionPreference = "Stop"
$kit = Split-Path $PSScriptRoot -Parent
$clang = Join-Path $NdkRoot "toolchains/llvm/prebuilt/windows-x86_64/bin/clang.exe"
$strip = Join-Path (Split-Path $clang -Parent) "llvm-strip.exe"
$source = Join-Path $AmalgamationDir "sqlite3.c"
$jni = Join-Path $kit "sdk/rapt/prototype/renpyandroid/src/main/jniLibs"
$targets = [ordered] @{
    "arm64-v8a" = "aarch64-linux-android21"
    "armeabi-v7a" = "armv7a-linux-androideabi21"
    "x86_64" = "x86_64-linux-android21"
}

foreach ($abi in $targets.Keys) {
    $output = Join-Path $jni "$abi/librpkrkr_sqlite3.so"
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $output) | Out-Null
    $compile = @(
        "--target=$($targets[$abi])", "-shared", "-fPIC", "-O2",
        "-DSQLITE_THREADSAFE=1", "-DSQLITE_OMIT_LOAD_EXTENSION",
        "-DSQLITE_ENABLE_FTS3", "-DSQLITE_ENABLE_FTS5", "-DSQLITE_ENABLE_RTREE",
        "-Wl,-soname,librpkrkr_sqlite3.so", "-Wl,-z,max-page-size=16384",
        $source, "-lm", "-o", $output
    )
    & $clang @compile
    if ($LASTEXITCODE -ne 0) { throw "SQLite build failed for $abi" }
    & $strip --strip-unneeded $output
    if ($LASTEXITCODE -ne 0) { throw "SQLite strip failed for $abi" }
}
