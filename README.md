# rulc

Build tools for writing native macOS apps in [Rul](https://rul-lang.org/):

- **`rulc`**: compiler for **`.rul`**, a small structured language (functions, `let`,
  `if`/`while`, regions, data tables, `extern` C functions, C callbacks, `import`) that compiles
  to Rul's `.rls` SSA assembly, which is impractical to write by hand. Written in Python
  (`lang.py` front end on top of the `rulc.py` code generator).
- **`patches/rul-macos.patch`**: adds a macOS backend to the Rul compiler (Mach-O writer,
  `aarch64-macos` target, `rul bundle` for `.app` bundles with icon/agent/ad-hoc signing, and
  C callbacks via `ffi … lib="rulcb"`). It applies on top of the upstream commit in `RUL_COMMIT`.

Used by [RulKey](https://github.com/StinglessScript/rulkey).

## Setup

Apple Silicon Mac, Rust (`rustup`), Python 3.

```bash
./setup.sh                      # -> rul/target/release/rul
./rulc examples/hello.rul -o build/hello.rls
(cd build && ../rul/target/release/rul build hello.rls && ./build/hello)   # 0123456789
```

## .rul in one screen

```rust
// hello.rul
cap STDIO|FFI|DIVERGE;
import "util.rul";                          // share code between programs

const N = 10;
region OUT: u8[64] output;                  // typed memory; `output` is written to stdout
data DIGITS: u8 = "0123456789";             // constant table
extern "libc" fn getenv(ptr_nul) -> i64;    // C function import

fn digit(i) -> i64 { return DIGITS[i]; }

fn main() -> i64 {
    let i = 0;
    while i < N {
        grow(OUT, 1);
        OUT[i] = i % 2 == 0 ? digit(i) : '-';
        i += 1;
    }
    if getenv("DEBUG") != 0 { OUT[0] = '!'; }   // string literals -> C strings
    return 0;
}
```

All values are `i64`. Operators follow Rust precedence; `&&`/`||` short-circuit, `c ? a : b`.
`callback(fn)` turns a Rul function into a C function pointer (e.g. for `CGEventTapCreate`),
`ptr(R, off, len)` passes a region to C, `lease(R)`/`end_lease(R)` guard it, and
`rulc -D NAME=value` overrides a `const` at build time. See the docstring in `lang.py`.

The Python API (`rulc.py`) is still available for generating code programmatically.

## Bundling an app

```bash
rul bundle app.rls --name "My App" --id com.example.myapp --version 1.0 \
  --icon AppIcon.icns --agent -o build            # --agent: menu-bar only, no Dock icon
```

## License

`rulc`, `lang.py`, `rulc.py`, scripts and examples: MIT. `patches/rul-macos.patch` modifies Rul and is offered
under Rul's own terms (MIT / Apache-2.0).
