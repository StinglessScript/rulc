# rulc

Build tools for writing native macOS apps in [Rul](https://rul-lang.org/):

- **`rulc.py`**: a small Python DSL that compiles structured code (variables, `if`/`while`,
  functions, regions, FFI, C callbacks) to Rul's `.rls` SSA assembly, which is impractical to
  write by hand.
- **`patches/rul-macos.patch`**: adds a macOS backend to the Rul compiler (Mach-O writer,
  `aarch64-macos` target, `rul bundle` for `.app` bundles with icon/agent/ad-hoc signing, and
  C callbacks via `ffi … lib="rulcb"`). It applies on top of the upstream commit in `RUL_COMMIT`.

Used by [RulKey](https://github.com/StinglessScript/rulkey).

## Setup

Apple Silicon Mac, Rust (`rustup`), Python 3.

```bash
./setup.sh                      # -> rul/target/release/rul
python3 examples/hello.py build/hello.rls
(cd build && ../rul/target/release/rul build hello.rls && ./build/hello)   # 0123456789
```

## DSL in one screen

```python
from rulc import Program

p = Program(caps="STDIO|FFI|DIVERGE")
st  = p.region("state", elem="i64", size=16)            # typed memory region
put = p.ffi("libc", "putchar", ["i64"], "i64")          # C function import

with p.func("main", [], ret="i64") as f:
    i = f.var("i", 0)
    with f.while_(i < 10):
        with f.if_(i % 2 == 0):
            f.store(st, 0, st[0] + i)
        f.set(i, i + 1)
    f.ret(st[0])

open("main.rls", "w").write(p.render("main"))
```

`p.callback("fn")` turns a Rul function into a C function pointer (macOS), e.g. for
`CGEventTapCreate`.

## Bundling an app

```bash
rul bundle app.rls --name "My App" --id com.example.myapp --version 1.0 \
  --icon AppIcon.icns --agent -o build            # --agent: menu-bar only, no Dock icon
```

## License

`rulc.py`, scripts and examples: MIT. `patches/rul-macos.patch` modifies Rul and is offered
under Rul's own terms (MIT / Apache-2.0).
