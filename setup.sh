#!/bin/sh
# Builds the Rul compiler with the macOS backend patch:
#   ./setup.sh   ->  rul/target/release/rul
# Fetches the pinned upstream commit (RUL_COMMIT), applies patches/rul-macos.patch
# (Mach-O writer, aarch64-macos target, `rul bundle`, C callbacks) and runs cargo.
set -e
cd "$(dirname "$0")"
RUL_REPO="${RUL_REPO:-https://github.com/rul-lang/rul.git}"
RUL_COMMIT="$(cat RUL_COMMIT)"
# rul/ may already hold a cached cargo target dir (CI), so init in place instead of cloning
if [ ! -d rul/.git ]; then
  mkdir -p rul
  git -C rul init --quiet
  git -C rul remote add origin "$RUL_REPO"
fi
cd rul
git fetch --quiet --depth 1 origin "$RUL_COMMIT" 2>/dev/null || git fetch --quiet origin
git checkout --quiet --force "$RUL_COMMIT"
git clean --quiet -fd
git apply ../patches/rul-macos.patch
cargo build --release --bin rul
echo "-> $(pwd)/target/release/rul"
