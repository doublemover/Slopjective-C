# Parcel quotes from a source-free SDK package

`Parcel.Quotes` returns an Objective-C 3 `Result` with a native C++ price record
or a weight error enum. The Objective-C++ consumer passes a parcel batch through
`std::span` and formats approved quotes and rejected shipments using C++20.

## Build and run

From the repository root, use a verified Linux preview SDK and a fresh output
directory. The [SDK setup guide](../../docs/tutorials/getting_started.md) sets
`OBJC3C_SDK_ROOT`.

```sh
mkdir -p out
sh showcase/parcel-quotes/run.sh "$OBJC3C_SDK_ROOT" ./out/parcel-quote-output
```

```text
Books (1250 g, standard): $8.00, 5 business days
Glassware (750 g, express): $10.50, 2 business days
Empty parcel (0 g, standard): rejected, weight must be positive
Oversized carton (22000 g, express): rejected, weight exceeds 20 kg
```

The runner builds the [producer workspace](producer/workspace.json) with
`objc3c-build`. It publishes and installs the provider object and both files
of the semantic interface with `objc3c-package`. The consumer uses the
installed package's content SHA-256 and its semantic fingerprint when
importing `Parcel.Quotes`.

The runner removes its staged producer sources and build outputs before
`objc3c-package consume` compiles the [separate client](consumer/main.mm).
`consumer-build/consumer-report.json` records the package and SDK identities,
the compiler and linker commands, and `provider_compilations: 0`.

Run the application again with
`./out/parcel-quote-output/consumer-build/application.bin`. To quote a different
batch, edit `consumer/main.mm` and run the example with a new output directory.
Use `sh showcase/parcel-quotes/verify.sh` with the SDK active to check the
formatted output and zero provider compilations from a fresh directory.
[Immutable package commands](../../docs/roadmap/linux_immutable_packages.md)

## Replay through a registry

After `run.sh` completes, try the development package CLI from this checkout.
Pass the same SDK and output directory to the [registry example](registry.py).

```sh
python3 showcase/parcel-quotes/registry.py "$OBJC3C_SDK_ROOT" ./out/parcel-quote-output
```

The example serves the published package on a temporary loopback HTTP server,
resolves the exact `Parcel.Quotes` identity and restores it into an empty store.
It shuts down the server, removes the registry and moves the store before
building offline. It compares all four output lines with the original run and
checks that the client reused the published object.

Inspect `registry-replay/dependencies.lock.json` and
`registry-replay/build/consumer-report.json` under the output directory.
The example's URL expires with the server. Keep the relocated cache for
offline use. For a shared project, [pin a persistent snapshot](../../docs/roadmap/linux_hosted_package_registry.md#lock-and-build-an-application).

## Build just the library

With the SDK activated, run the development commands from the repository root.
The [library manifest](producer/libraries.json) selects `Parcel.Quotes` directly.
This path compiles the provider and publishes its artifacts without building
or running the smoke application.

```sh
python3 -B -m scripts.objc3c_toolchain build-packages \
  --workspace showcase/parcel-quotes/producer/libraries.json \
  --output-dir out/quote-library
python3 -B -m scripts.objc3c_toolchain packages publish \
  --build-dir out/quote-library --store out/quote-store \
  --module Parcel.Quotes parcel-quotes-v1
```

## Build three applications in one workspace

The [shared workspace](workspace.json) builds the quote printer, provider
smoke test and rate audit with one compilation of `Parcel.Quotes`. From the checkout with the
SDK active, run all three products, then rebuild just the printer without running it.

```sh
python3 -B -m scripts.objc3c_toolchain build-packages \
  --workspace showcase/parcel-quotes/workspace.json --jobs 2 --output-dir out/quotes
cat out/quotes/applications/Quotes/execution.log
python3 -B -m scripts.objc3c_toolchain build-packages \
  --workspace showcase/parcel-quotes/workspace.json --output-dir out/quotes \
  --product Quotes --build-only
./out/quotes/applications/Quotes/application.bin
```

`Smoke` checks the price and delivery time for a 500 g shipment. `Quotes` prints
the four results shown above. The [workspace guide](../../docs/roadmap/linux_source_packages.md#build-several-applications-together)
explains product selection, output paths and incremental reuse.

## Verify every supported weight

The two-file `Audit` product checks standard and express delivery for every
weight from −1 through 20,001 grams. This covers both invalid ranges and
every 500 g price boundary. [The entry point](audit/main.mm) uses only
[a local header](audit/audit.h). [The policy check](audit/policy.mm)
imports `Parcel.Quotes` and matches the returned value or error against an
independent price calculation.

```sh
python3 -B -m scripts.objc3c_toolchain build-packages \
  --workspace showcase/parcel-quotes/workspace.json --output-dir out/quotes \
  --product Audit --jobs 2
cat out/quotes/applications/Audit/execution.log
```

The expected output is `40006 parcel quotes verified`. To repeat this test
against the package from the library-only build, replace `CONTENT_SHA256`
with the digest printed by publication.

```sh
python3 -B -m scripts.objc3c_toolchain packages consume \
  --application showcase/parcel-quotes/audit/application.json \
  --package out/quote-store/CONTENT_SHA256 --content-sha256 CONTENT_SHA256 \
  --output-dir out/quote-audit --jobs 2
cat out/quote-audit/execution.log
```
