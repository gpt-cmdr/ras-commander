# Experimental Rust plan precompute

This source-built prototype targets HEC-RAS 7.0.1. It assembles temporary plan HDFs and legacy boundary and execution sidecars from authored inputs and existing compiled geometry. Each profile requires the specific source revisions it was tested with. The compiler checks the plan identity and input revisions, including the compiled geometry. The source tree includes profile constants and excludes the qualification model files.

## Build

Use Rust 1.89 or later and build both binaries from the repository root.

```text
cargo build --locked --release --manifest-path native/plan-precompute/rust/Cargo.toml
cargo build --locked --release --manifest-path native/plan-precompute/rust-writer/Cargo.toml
```

The binaries are `ras-plan-precompute-prototype` and `ras-plan-hdf-writer` in their respective `target/release` directories. Windows uses the `.exe` suffix. The RAS Commander validation harness uses a separately installed HEC-RAS runtime to capture the matching pre-solve reference.

The default compiler includes the guarded Ether Hollow, Bald Eagle breach and dry-control, Chippewa sediment, Siletz, Davis, and Muncie profiles. It reports an unsupported-profile error for changed and unrecognized inputs. Wet Bald Eagle DSS6 rainfall and Klawitter DSS7 discharge require the optional build below.

### Optional DSS compiler

The optional compiler builds against a separately authorized checkout of `dss-commander-rust` with `dss-core` at revision `644037cea78a45546fc9caa4ae87fbcaefc676ff`. Place that checkout next to the RAS Commander repository. Verify its exact revision and keep its source files unchanged to reproduce the qualified build. The DSS source is hosted separately and access is required to build these two profiles.

```text
cargo build --locked --release --manifest-path native/plan-precompute/rust-dss/Cargo.toml
```

Use the resulting `ras-plan-precompute-prototype` in `rust-dss/target/release` with the same HDF writer. The optional compiler uses the same precompute sources. It additionally enables the DSS readers for the wet Bald Eagle and Klawitter profiles.

## Standalone invocation

```text
ras-plan-precompute-prototype build PROJECT PLAN WRITER OUTPUT
```

Pass the project file, the plan identifier, the HDF writer executable, and a new output directory. The compiler records an input and output receipt in the resulting bundle. Use the RAS Commander precompute validator to compare that bundle with native artifacts before adopting it for a model.
