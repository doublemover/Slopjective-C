#!/bin/sh
# Run in a fresh Debian/Ubuntu host or container with only release files mounted.
set -eu
qualification_scope=${4:-full}
smoke=1
case "$qualification_scope" in
  full|smoke|task-destinations|stdlib|match-results|defer-control-flow|native-features|cxx-class-packages) ;;
  package-build|package-surface|package-modules|async|isolation|features|carriers) smoke=0 ;;
  *) printf 'Unknown Linux qualification scope: %s\n' "$qualification_scope" >&2; exit 2 ;;
esac
archive=$1
expected_sha=$2
install_root=$3
printf '%s  %s\n' "$expected_sha" "$archive" | sha256sum -c -
# Provision the small installer prerequisites before inspecting the archive.
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  python3 python3-venv zstd g++ libc6-dev libzstd-dev zlib1g-dev libssl-dev passwd util-linux curl ca-certificates xz-utils
umask 077
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
mkdir "$scratch/installer"
tar --zstd -xf "$archive" -C "$scratch/installer" --strip-components=3 \
  objc3-sdk/share/objc3c/install-linux.sh objc3-sdk/share/objc3c/install-sdk.py
sh "$scratch/installer/install-linux.sh" --archive "$archive" --sha256 "$expected_sha" --root "$install_root"
# Move the entire installation and regenerate activation from the installed
# installer. This also exercises content-addressed prefix reuse after relocation.
mv "$install_root" "$install_root-relocated"
sh "$scratch/installer/install-linux.sh" --archive "$archive" --sha256 "$expected_sha" --root "$install_root-relocated"
. "$install_root-relocated/activate.sh"
python3 "$OBJC3C_SDK_ROOT/share/objc3c/verify-sdk.py" "$OBJC3C_SDK_ROOT"
# Only the smoke owner runs the privileged embedding and debugger checks.
if [ "$smoke" = 1 ]; then
mkdir "$scratch/client"
cp -R "$OBJC3C_SDK_ROOT/share/objc3c/examples/native/." "$scratch/client/"
cd "$scratch/client"
objc3c main.objc3 -O2 -g -MMD -o application
env -u LD_LIBRARY_PATH ./application
objc3c extra.c multiple.c -o multiple
env -u LD_LIBRARY_PATH ./multiple
env -u LD_LIBRARY_PATH "$OBJC3C_SDK_ROOT/bin/objc3-managed-sample"
for optimization in O0 O2; do
  python3 "$OBJC3C_SDK_ROOT/share/objc3c/examples/managed/build.py" \
    --output-dir "$scratch/managed-$optimization" --optimization "$optimization"
done
objc3c main.objc3 -O0 -g -o application-debug
"$OBJC3C_SDK_ROOT/bin/llvm-dwarfdump" --verify ./application-debug
"$OBJC3C_SDK_ROOT/bin/lldb" --batch -o 'settings set target.disable-aslr false' \
  -o 'breakpoint set --name main' -o run -o 'frame variable cleanup_order' \
  -o 'expression -- cleanup_order + 42' -o continue ./application-debug > "$scratch/debugger.log" 2>&1
cat "$scratch/debugger.log"
python3 - "$scratch/debugger.log" <<'PY'
from pathlib import Path
import sys
text = Path(sys.argv[1]).read_text()
missing = [value for value in ('cleanup_order = 0', ' = 42', 'exited with status = 0') if value not in text]
if missing:
    raise SystemExit(f'LLDB transcript is missing expected output: {missing}')
PY
# CMake is needed only to qualify the embedding consumer, not normal compiler use.
python3 -m venv "$scratch/cmake"
cmake_version=$(python3 -c 'import json,os; print(json.load(open(os.environ["OBJC3C_SDK_ROOT"]+"/objc3-sdk.json"))["host_tools"]["cmake"])')
ninja_version=$(python3 -c 'import json,os; print(json.load(open(os.environ["OBJC3C_SDK_ROOT"]+"/objc3-sdk.json"))["host_tools"]["ninja"])')
"$scratch/cmake/bin/pip" install "ninja==$ninja_version"
bash "$OBJC3C_SDK_ROOT/share/objc3c/install-cmake-linux.sh" "$scratch/cmake-release" \
  "$OBJC3C_SDK_ROOT/share/objc3c/linux-hosts.json"
test "$("$scratch/cmake-release/bin/cmake" --version | head -n 1)" = "cmake version $cmake_version"
export PATH="$scratch/cmake-release/bin:$scratch/cmake/bin:$PATH"
cmake -S . -B build -G Ninja -DCMAKE_PREFIX_PATH="$OBJC3C_SDK_ROOT" \
  -DCMAKE_CXX_COMPILER="$OBJC3C_SDK_ROOT/bin/clang++" \
  "-DCMAKE_EXE_LINKER_FLAGS=-fuse-ld=lld -Wl,--disable-new-dtags" \
  "-DCMAKE_SHARED_LINKER_FLAGS=-fuse-ld=lld -Wl,--disable-new-dtags" \
  "-DCMAKE_MODULE_LINKER_FLAGS=-fuse-ld=lld -Wl,--disable-new-dtags"
cmake --build build --parallel 2
./build/embedding "$OBJC3C_SDK_ROOT"
"$OBJC3C_SDK_ROOT/bin/llvm-dwarfdump" --verify ./build/embedding
python3 "$OBJC3C_SDK_ROOT/share/objc3c/verify-sdk.py" "$OBJC3C_SDK_ROOT"
fi
useradd --create-home --shell /bin/sh objc3-sdk-user
runuser -u objc3-sdk-user -- sh -s -- "$install_root-relocated" "$qualification_scope" "$smoke" <<'SH'
set -eu
. "$1/activate.sh"
qualification_scope=$2
smoke=$3
sdk_user_work=$(mktemp -d)
trap 'rm -rf -- "$sdk_user_work"' EXIT
cd "$sdk_user_work"
cp -R "$OBJC3C_SDK_ROOT/share/objc3c/examples/native/." .
if [ "$smoke" = 1 ]; then
objc3c main.objc3 -O0 -g -o application
env -u LD_LIBRARY_PATH ./application
objc3c class-initialization.m -Werror -O2 -o class-initialization
env -u LD_LIBRARY_PATH ./class-initialization
python3 -B ./verify-symbolizer.py "$OBJC3C_SDK_ROOT" ./application
python3 "$OBJC3C_SDK_ROOT/share/objc3c/examples/managed/build.py" --output-dir ./managed
fi
if [ "$qualification_scope" = full ] || [ "$qualification_scope" = package-build ]; then
python3 "$OBJC3C_SDK_ROOT/share/objc3c/examples/managed/qualify.py" --output-dir ./module-evidence
python3 "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify.py" --output-dir ./package-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_binary_packages.py" --output-dir ./binary-package-evidence
fi
if [ "$qualification_scope" = full ] || [ "$qualification_scope" = package-surface ]; then
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_ownership_projections.py" --output-dir ./ownership-projection-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_public_surfaces.py" --output-dir ./public-surface-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_api_availability.py" --output-dir ./api-availability-evidence
fi
if [ "$qualification_scope" = full ] || [ "$qualification_scope" = package-modules ]; then
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_module_spi.py" --output-dir ./module-spi-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_module_names.py" --output-dir ./module-names-evidence
fi
case "$qualification_scope" in
  smoke|package-build|package-surface|package-modules|async|isolation|features) ;;
  *)
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_stdlib.py" --output-dir ./stdlib-evidence
  ;;
esac
if [ "$qualification_scope" = full ] || [ "$qualification_scope" = match-results ] || [ "$qualification_scope" = carriers ]; then
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_match_results.py" --output-dir ./match-result-evidence
fi
if [ "$qualification_scope" = full ] || [ "$qualification_scope" = defer-control-flow ] || [ "$qualification_scope" = native-features ] || [ "$qualification_scope" = async ]; then
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_defer_control_flow.py" \
  --sdk-root "$OBJC3C_SDK_ROOT" --output ./defer-control-flow-evidence
fi
if [ "$qualification_scope" = full ] || [ "$qualification_scope" = task-destinations ] || [ "$qualification_scope" = native-features ] || [ "$qualification_scope" = async ]; then
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_structured_runtime.py" --output-dir ./structured-runtime-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_task_coroutines.py" --output-dir ./task-coroutine-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_async_c_abi.py" --output-dir ./async-c-abi-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_native_async.py" --output-dir ./native-async-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_native_async_packages.py" --output-dir ./native-async-package-evidence
fi
if [ "$qualification_scope" = full ] || [ "$qualification_scope" = native-features ] || [ "$qualification_scope" = features ]; then
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_linux_capabilities.py" \
  --sdk-root "$OBJC3C_SDK_ROOT" --behavior-source ./preview-language.objc3 \
  --output ./capability-queries.json
cat ./capability-queries.json
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/run_linux_compiler_witnesses.py" \
  --sdk-root "$OBJC3C_SDK_ROOT" --output-dir ./compiler-witness-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_typed_keypath_packages.py" \
  --output-dir ./typed-keypath-package-evidence
if [ "$qualification_scope" = features ]; then
  set -- --feature captures --feature keypaths --feature async --feature spawn --feature strict-async
else
  set --
fi
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/run_linux_feature_batch.py" \
  "$OBJC3C_SDK_ROOT" ./native-feature-evidence \
  --fixtures "$OBJC3C_SDK_ROOT/share/objc3c/examples/linux-features" "$@"
for native_suite in guard_bindings optional_access recursive_carriers carrier_debugger; do
  python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_$native_suite.py" \
    --sdk-root "$OBJC3C_SDK_ROOT" --output "./$native_suite-evidence"
done
fi
if [ "$qualification_scope" = isolation ]; then
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/run_linux_feature_batch.py" \
  "$OBJC3C_SDK_ROOT" ./native-feature-evidence \
  --fixtures "$OBJC3C_SDK_ROOT/share/objc3c/examples/linux-features" --feature isolation
fi
if [ "$qualification_scope" = full ] || [ "$qualification_scope" = carriers ]; then
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/examples/native/qualify-carrier-calls.py" \
  --sdk-root "$OBJC3C_SDK_ROOT" --output-dir ./carrier-call-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/examples/native/qualify-runtime-carrier-calls.py" \
  --sdk-root "$OBJC3C_SDK_ROOT" --output-dir ./runtime-carrier-call-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/examples/native/qualify-managed-throws.py" \
  --sdk-root "$OBJC3C_SDK_ROOT" --output-dir ./managed-throws-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/examples/native/qualify-direct-carrier-calls.py" \
  --sdk-root "$OBJC3C_SDK_ROOT" --output-dir ./direct-carrier-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/examples/native/qualify-nested-carrier-calls.py" \
  --sdk-root "$OBJC3C_SDK_ROOT" --output-dir ./nested-carrier-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/examples/native/qualify-captured-carriers.py" \
  --sdk-root "$OBJC3C_SDK_ROOT" --output-dir ./captured-carrier-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/examples/native/qualify-array-carriers.py" \
  --sdk-root "$OBJC3C_SDK_ROOT" --output-dir ./array-carrier-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/examples/native/qualify-record-carriers.py" \
  --sdk-root "$OBJC3C_SDK_ROOT" --output-dir ./record-carrier-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/examples/native/qualify-heap-carriers.py" \
  --sdk-root "$OBJC3C_SDK_ROOT" --output-dir ./heap-carrier-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/examples/native/qualify-cpp-interfaces.py" \
  --sdk-root "$OBJC3C_SDK_ROOT" --output-dir ./cxx-interface-evidence
for optimization in O0 O2; do
  objc3c carrier-transfer.mm -std=c++20 -fexceptions -fobjc-arc-exceptions \
    -"$optimization" -g -o carrier-transfer
  env -u LD_LIBRARY_PATH ./carrier-transfer
  for language in objective-c objective-c++; do
    if [ "$language" = objective-c++ ]; then standard=c++20; else standard=c17; fi
    objc3c -x "$language" carrier-assignment.m -std="$standard" \
      -fexceptions -fobjc-arc-exceptions -"$optimization" -g -o carrier-assignment
    env -u LD_LIBRARY_PATH ./carrier-assignment
    "$OBJC3C_SDK_ROOT/bin/llvm-dwarfdump" --verify ./carrier-assignment
    printf 'Installed ARC assignment (%s, %s): PASS\n' "$language" "$optimization"
  done
done
"$OBJC3C_SDK_ROOT/bin/llvm-dwarfdump" --verify ./carrier-transfer
fi
if [ "$qualification_scope" = cxx-class-packages ]; then
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/source-build/qualify_native_async_packages.py" --output-dir ./native-async-package-evidence
python3 -B "$OBJC3C_SDK_ROOT/share/objc3c/examples/native/qualify-cpp-interfaces.py" \
  --sdk-root "$OBJC3C_SDK_ROOT" --output-dir ./cxx-interface-evidence
fi
if [ "$smoke" = 1 ]; then
"$OBJC3C_SDK_ROOT/bin/lldb" --batch -o 'settings set target.disable-aslr false' \
  -o 'breakpoint set --name main' -o run -o 'expression -- cleanup_order + 42' -o continue ./application
fi
python3 "$OBJC3C_SDK_ROOT/share/objc3c/verify-sdk.py" "$OBJC3C_SDK_ROOT"
if [ "$qualification_scope" = full ]; then
  printf 'Unprivileged Linux SDK consumer: PASS\n'
elif [ "$qualification_scope" = cxx-class-packages ]; then
  printf 'Unprivileged Linux C++ class package consumer: PASS\n'
elif [ "$qualification_scope" = native-features ]; then
  printf 'Unprivileged Linux native feature consumer: PASS\n'
elif [ "$qualification_scope" = match-results ]; then
  printf 'Unprivileged Linux native match consumer: PASS\n'
elif [ "$qualification_scope" = defer-control-flow ]; then
  printf 'Unprivileged Linux deferred cleanup consumer: PASS\n'
elif [ "$qualification_scope" = stdlib ]; then
  printf 'Unprivileged Linux native standard-library consumer: PASS\n'
elif [ "$qualification_scope" = task-destinations ]; then
  printf 'Unprivileged Linux task destination consumer: PASS\n'
else
  printf 'Unprivileged Linux %s consumer: PASS\n' "$qualification_scope"
fi
SH
if [ "$qualification_scope" = full ]; then
  printf 'Fresh Linux archive qualification: PASS\n'
elif [ "$qualification_scope" = cxx-class-packages ]; then
  printf 'Fresh Linux C++ class package qualification: PASS\n'
elif [ "$qualification_scope" = native-features ]; then
  printf 'Fresh Linux native feature qualification: PASS\n'
elif [ "$qualification_scope" = match-results ]; then
  printf 'Fresh Linux native match qualification: PASS\n'
elif [ "$qualification_scope" = defer-control-flow ]; then
  printf 'Fresh Linux deferred cleanup qualification: PASS\n'
elif [ "$qualification_scope" = stdlib ]; then
  printf 'Fresh Linux native standard-library qualification: PASS\n'
elif [ "$qualification_scope" = task-destinations ]; then
  printf 'Fresh Linux task destination qualification: PASS\n'
else
  printf 'Fresh Linux %s qualification: PASS\n' "$qualification_scope"
fi
