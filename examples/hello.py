"""Smallest rulc program: writes "0123456789\n" to stdout through an output region.
    python3 examples/hello.py build/hello.rls
    (cd build && ../rul/target/release/rul build hello.rls && ./build/hello)"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from rulc import Program

p = Program(caps="STDIO|DIVERGE", header="# rulc hello example")
OUT = p.region("stdout", "u8", 64, io="output")     # contents are written to stdout at exit
with p.func("main", [], ret="i64") as f:
    i = f.var("i", 0)
    with f.while_(i < 10):
        f.grow(OUT, 1)
        f.store(OUT, i, i + 48)
        f.set(i, i + 1)
    f.grow(OUT, 1)
    f.store(OUT, 10, 10)
    f.ret(0)

out = sys.argv[1] if len(sys.argv) > 1 else "build/hello.rls"
os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
open(out, "w").write(p.render("main"))
print("wrote", out)
