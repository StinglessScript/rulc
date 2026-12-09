"""rulc — a tiny structured front-end that compiles Python-built programs to Rul `.rls`.

Rul is an SSA-DAG assembly language; writing real programs directly in it is
impractical by hand.  This module offers a small embedded DSL:

    p = Program(caps="STDIO|FFI|DIVERGE")
    st = p.region("state", elem="i64", size=16)
    put = p.ffi("libc", "putchar", ["i64"], "i64")

    with p.func("main", [], ret="i64") as f:
        i = f.var("i")
        f.set(i, 0)
        with f.while_(i < 10):
            f.do(put(i + 48))
            f.set(i, i + 1)
        f.ret(0)

    open("out.rls", "w").write(p.render(entry="main"))

Semantics: every variable is a Rul local slot (`LocalGet`/`LocalSet`), every expression is
re-materialised as fresh SSA nodes at the statement that uses it (so no SSA value ever leaks
out of the `Block`/`Loop`/`If` scope it was defined in), global state lives in regions.
"""
from __future__ import annotations

import struct
from contextlib import contextmanager

# ----------------------------------------------------------------------------- expressions


def _wrap(v):
    if isinstance(v, Expr):
        return v
    if isinstance(v, bool):
        return Const(int(v))
    if isinstance(v, int):
        return Const(v)
    if isinstance(v, float):
        return ConstF(v)
    raise TypeError(f"cannot use {v!r} as a Rul expression")


class Expr:
    kind = "i"  # "i" = i64 scalar, "m" = mask, "f" = f64

    # arithmetic
    def __add__(self, o): return Bin("Add", self, _wrap(o))
    def __radd__(self, o): return Bin("Add", _wrap(o), self)
    def __sub__(self, o): return Bin("Sub", self, _wrap(o))
    def __rsub__(self, o): return Bin("Sub", _wrap(o), self)
    def __mul__(self, o): return Bin("Mul", self, _wrap(o))
    def __rmul__(self, o): return Bin("Mul", _wrap(o), self)
    def __floordiv__(self, o): return Bin("Div", self, _wrap(o))
    def __mod__(self, o): return Bin("Rem", self, _wrap(o))
    def __and__(self, o):
        o = _wrap(o)
        if self.kind == "m" or o.kind == "m":
            return Bin("MaskAnd", truth(self), truth(o), kind="m")
        return Bin("BitAnd", self, o)
    def __rand__(self, o): return _wrap(o).__and__(self)
    def __or__(self, o):
        o = _wrap(o)
        if self.kind == "m" or o.kind == "m":
            return Bin("MaskOr", truth(self), truth(o), kind="m")
        return Bin("BitOr", self, o)
    def __ror__(self, o): return _wrap(o).__or__(self)
    def __xor__(self, o): return Bin("BitXor", self, _wrap(o))
    def __lshift__(self, o): return Bin("Shl", self, _wrap(o))
    def __rshift__(self, o): return Bin("ShrU", self, _wrap(o))
    def __invert__(self):
        if self.kind == "m":
            return Not(self)
        return Bin("BitXor", self, Const(-1))

    # comparisons -> masks
    def __eq__(self, o): return Bin("CmpEq", self, _wrap(o), kind="m")  # type: ignore[override]
    def __ne__(self, o): return Not(Bin("CmpEq", self, _wrap(o), kind="m"))  # type: ignore[override]
    def __lt__(self, o): return Bin("CmpLt", self, _wrap(o), kind="m")
    def __gt__(self, o): return Bin("CmpGt", self, _wrap(o), kind="m")
    def __le__(self, o): return Not(Bin("CmpGt", self, _wrap(o), kind="m"))
    def __ge__(self, o): return Not(Bin("CmpLt", self, _wrap(o), kind="m"))

    __hash__ = object.__hash__


class Const(Expr):
    def __init__(self, v): self.v = int(v)
    def emit(self, f): return f.node(f"ConstI64 i64x1 const_i64={self.v}")


class ConstF(Expr):
    kind = "f"
    def __init__(self, v): self.v = float(v)
    def emit(self, f): return f.node(f"ConstF64 f64x1 const={self.v!r}")


class Bin(Expr):
    def __init__(self, op, a, b, kind="i"):
        self.op, self.a, self.b, self.kind = op, a, b, kind

    def emit(self, f):
        a = self.a.emit(f)
        b = self.b.emit(f)
        lane = "maskx1" if self.kind == "m" else "i64x1"
        return f.node(f"{self.op} {lane} a={a} b={b}")


class Not(Expr):
    kind = "m"
    def __init__(self, a): self.a = a
    def emit(self, f): return f.node(f"MaskNot maskx1 a={self.a.emit(f)} b=0")


def truth(e) -> Expr:
    """Coerce an i64 expression to a mask (non-zero = true)."""
    e = _wrap(e)
    if e.kind == "m":
        return e
    return Not(Bin("CmpEq", e, Const(0), kind="m"))


def select(c, a, b) -> Expr:
    """Branch-free c ? a : b for i64 values (c is a mask)."""
    return Select(truth(c), _wrap(a), _wrap(b))


class Select(Expr):
    def __init__(self, c, a, b): self.c, self.a, self.b = c, a, b

    def emit(self, f):
        # mask -> 0/1 via If..Else into a scratch local
        slot = f._scratch()
        m = self.c.emit(f)
        f.raw(f"If i64x1 a={m} b=0")
        f.raw(f"LocalSet i64x1 a={slot} b={self.a.emit(f)}")
        f.raw("Else i64x1 a=0 b=0")
        f.raw(f"LocalSet i64x1 a={slot} b={self.b.emit(f)}")
        f.raw("End i64x1 a=0 b=0")
        v = f.node(f"LocalGet i64x1 a={slot} b=0")
        f._release(slot)
        return v


class Var(Expr):
    def __init__(self, name, slot): self.name, self.slot = name, slot
    def emit(self, f): return f.node(f"LocalGet i64x1 a={self.slot} b=0")


class Load(Expr):
    def __init__(self, region, idx): self.r, self.idx = region, _wrap(idx)

    def emit(self, f):
        f.touch(self.r)
        i = self.idx.emit(f)
        if self.r.elem == "u8":
            v = f.node(f"RegionLoad u8x1 a={self.r.slot} b={i}")
            return f.node(f"Cast i64x1 a={v} b=0")
        return f.node(f"RegionLoad i64x1 a={self.r.slot} b={i}")


class RLen(Expr):
    def __init__(self, region): self.r = region

    def emit(self, f):
        f.touch(self.r)
        return f.node(f"RegionLen i64x1 a={self.r.slot} b=0")


class DataLoad(Expr):
    def __init__(self, seg, off, width): self.seg, self.off, self.w = seg, _wrap(off), width

    def emit(self, f):
        o = self.off.emit(f)
        if self.w == 1:
            v = f.node(f"ConstDataLoad u8x1 a={self.seg} b={o}")
            return f.node(f"Cast i64x1 a={v} b=0")
        return f.node(f"ConstDataLoad i64x1 a={self.seg} b={o}")


class CallE(Expr):
    def __init__(self, fn, args): self.fn, self.args = fn, [_wrap(a) for a in args]

    def emit(self, f):
        f.calls.add(self.fn.name)
        vals = [a.emit(f) for a in self.args]
        if len(vals) > 2:
            extra = vals[2:] + ["none"] * (4 - len(vals))
            f.raw(f"CallArg i64x1 a={extra[0]} b={extra[1]}")
        first = vals[:2] + ["none"] * (2 - len(vals[:2]))
        return f.node(f"Call i64x1 a={self.fn.fid} b={first[0]} c={first[1]}")


class FfiE(Expr):
    def __init__(self, imp, args):
        self.imp, self.args = imp, list(args)
        if imp.ret == "f64":
            self.kind = "f"

    def emit(self, f):
        vals = []
        for kind, a in zip(self.imp.params, self.args):
            if isinstance(a, Buf):
                vals.append(a.emit(f))
            elif kind == "f64":
                vals.append(_wrap(float(a) if isinstance(a, int) else a).emit(f))
            else:
                vals.append(_wrap(a).emit(f))
        if len(vals) > 3:
            rest = vals[3:] + ["none"] * (3 - len(vals[3:]))
            f.raw(f"CallArg i64x1 proof=1 a={rest[0]} b={rest[1]} c={rest[2]}")
        first = vals[:3] + ["none"] * (3 - len(vals[:3]))
        lane = "f64x1" if self.imp.ret == "f64" else "i64x1"
        return f.node(f"FfiCall {lane} a={self.imp.id} b={first[0]} c={first[1]} d={first[2]}")


class Buf(Expr):
    """Pointer into a region for an FFI argument (`FfiBuf`)."""

    def __init__(self, region, mode, off, length):
        self.r, self.mode, self.off, self.len = region, mode, _wrap(off), _wrap(length)

    def emit(self, f):
        f.touch(self.r)
        o = self.off.emit(f)
        n = self.len.emit(f)
        return f.node(f"FfiBuf i64x1 a={self.r.slot} b={self.mode} c={o} d={n}")


# ----------------------------------------------------------------------------- declarations


class Region:
    def __init__(self, name, slot, elem, size, io="plain", leased=False):
        self.name, self.slot, self.elem, self.size, self.io = name, slot, elem, size, io
        self.lo = size if io == "plain" else 0
        self.leased = leased  # permanently leased by the entry function (read-only for callees)

    def __getitem__(self, idx): return Load(self, idx)
    def len(self): return RLen(self)
    def ptr(self, mode, off=0, length=None):
        return Buf(self, mode, off, self.size if length is None else length)


class FfiImport:
    def __init__(self, id, lib, sym, params, ret):
        self.id, self.lib, self.sym, self.params, self.ret = id, lib, sym, params, ret

    def __call__(self, *args):
        if len(args) != len(self.params):
            raise TypeError(f"{self.sym}: expected {len(self.params)} args, got {len(args)}")
        return FfiE(self, args)


class FuncDecl:
    def __init__(self, name, fid, params, ret):
        self.name, self.fid, self.params, self.ret = name, fid, params, ret
        self.lines: list[str] = []
        self.touched: set[int] = set()
        self.calls: set[str] = set()

    def __call__(self, *args):
        if len(args) != len(self.params):
            raise TypeError(f"{self.name}: expected {len(self.params)} args, got {len(args)}")
        return CallE(self, args)


class Program:
    def __init__(self, caps="STDIO|FFI|DIVERGE", header=""):
        self.caps = caps
        self.header = header
        self.ffis: list[FfiImport] = []
        self._ffi_key: dict = {}
        self.regions: list[Region] = []
        self.funcs: dict[str, FuncDecl] = {}
        self.order: list[str] = []
        self.segs: list[bytes] = []
        self.strings: dict[str, int] = {}  # text -> offset in string region
        self.strtab = bytearray()
        self.str_region = None

    # -- declarations
    def region(self, name, elem="i64", size=16, io="plain"):
        r = Region(name, len(self.regions), elem, size, io)
        self.regions.append(r)
        return r

    def ffi(self, lib, sym, params, ret="i64"):
        key = (lib, sym, tuple(params), ret)
        if key not in self._ffi_key:
            imp = FfiImport(len(self.ffis), lib, sym, list(params), ret)
            self.ffis.append(imp)
            self._ffi_key[key] = imp
        return self._ffi_key[key]

    def callback(self, func_name):
        """Returns an FFI import yielding the C-ABI function pointer of `func_name`."""
        fn = self.funcs[func_name]
        return self.ffi("rulcb", f"func{fn.fid}", [], "i64")

    def declare(self, name, params, ret="i64"):
        if name not in self.funcs:
            self.funcs[name] = FuncDecl(name, len(self.order), list(params), ret)
            self.order.append(name)
        return self.funcs[name]

    def data(self, blob: bytes) -> int:
        self.segs.append(bytes(blob))
        return len(self.segs) - 1

    def i64_table(self, values) -> int:
        return self.data(b"".join(struct.pack("<q", v) for v in values))

    def use_string_table(self):
        """Reserve the string-table region (must be the first region)."""
        assert not self.regions, "string table must be region 0"
        self.str_region = self.region("__strings", elem="u8", size=0)
        self.str_region.leased = True
        return self.str_region

    def cstr(self, text: str) -> Buf:
        """`ptr_nul` pointer to a NUL-terminated UTF-8 copy of `text`."""
        if text not in self.strings:
            self.strings[text] = len(self.strtab)
            self.strtab += text.encode("utf-8") + b"\0"
        off = self.strings[text]
        n = len(text.encode("utf-8")) + 1
        return Buf(self.str_region, "ptr_nul", off, n)

    @contextmanager
    def func(self, name, params, ret="i64"):
        fd = self.declare(name, params, ret)
        f = FuncBuilder(self, fd)
        yield f
        f.finish()

    # -- output
    def render(self, entry: str) -> str:
        assert self.order[-1] == entry, "entry function must be declared last"
        if self.str_region is not None:
            self.str_region.size = max(1, len(self.strtab))
        # transitive region footprints
        changed = True
        while changed:
            changed = False
            for fd in self.funcs.values():
                for callee in list(fd.calls):
                    extra = self.funcs[callee].touched - fd.touched
                    if extra:
                        fd.touched |= extra
                        changed = True
        out = ["# generated by rulc — do not edit", self.header, f"cap {self.caps}"]
        proofs = ["rule=loop_bound target=0 lo=0 hi=1 witness=0"]
        for r in self.regions:
            lo = r.size if r.io == "plain" else 0
            proofs.append(f"rule=region_decl target={r.slot} lo={lo} hi={r.size} witness={r.elem}:{r.io}")
        for name in self.order:
            fd = self.funcs[name]
            hi = ",".join("i64" for _ in fd.params) or "0"
            ret = "void" if fd.ret is None else fd.ret
            proofs.append(f"rule=func_sig target={fd.fid} lo={len(fd.params)} hi={hi} witness={ret}")
        for name in self.order:
            fd = self.funcs[name]
            slots = sorted(fd.touched)
            if name == entry:
                slots = [r.slot for r in self.regions]
            if not slots:
                proofs.append(f"rule=func_region_effect func={fd.fid} slot=none pre=owned post=owned")
            for s in slots:
                leased = self.regions[s].leased
                pre = "leased" if (leased and name != entry) else "owned"
                post = "leased" if leased else "owned"
                proofs.append(f"rule=func_region_effect func={fd.fid} slot={s} pre={pre} post={post}")
        for i, pr in enumerate(proofs, 1):
            out.append(f"proof {i} {pr}")
        segs = list(self.segs)
        str_seg = None
        if self.str_region is not None:
            str_seg = len(segs)
            segs.append(bytes(self.strtab) or b"\0")
        for i, blob in enumerate(segs):
            out.append(f'data seg {i} hex "{blob.hex()}"')
        for imp in self.ffis:
            params = ",".join(imp.params) or "none"
            out.append(f'ffi {imp.id} lib="{imp.lib}" sym="{imp.sym}" params={params} ret={imp.ret}')
        for name in self.order:
            fd = self.funcs[name]
            if name == entry and str_seg is not None:
                fd.lines = _strtab_prologue(fd, str_seg, self.str_region.slot)
            out.extend(fd.lines)
        out.append(f"output $fn_{self.funcs[entry].fid}")
        return "\n".join(out) + "\n"


def _strtab_prologue(fd, seg, slot):
    """Entry prologue: copy the string table into its region and lease it for the run."""
    head, rest = fd.lines[0], fd.lines[1:]
    # find a free local slot: use 63 (reserved)
    p = f"st{fd.fid}_"
    lines = [
        f"node ${p}n = ConstDataLen i64x1 a={seg} b=0",
        f"node ${p}z = ConstI64 i64x1 const_i64=0",
        f"node ${p}s0 = LocalSet i64x1 a=63 b=${p}z",
        f"node ${p}b = Block i64x1 a=0 b=0",
        f"node ${p}l = Loop i64x1 proof=0 a=0 b=0",
        f"node ${p}i = LocalGet i64x1 a=63 b=0",
        f"node ${p}lt = CmpLt maskx1 a=${p}i b=${p}n",
        f"node ${p}dn = MaskNot maskx1 a=${p}lt b=0",
        f"node ${p}x = BrIf i64x1 a=${p}dn b=1",
        f"node ${p}c = ConstDataLoad u8x1 a={seg} b=${p}i",
        f"node ${p}st = RegionStore u8x1 a={slot} b=${p}i c=${p}c",
        f"node ${p}one = ConstI64 i64x1 const_i64=1",
        f"node ${p}i2 = Add i64x1 a=${p}i b=${p}one",
        f"node ${p}s1 = LocalSet i64x1 a=63 b=${p}i2",
        f"node ${p}br = Br i64x1 a=0 b=0",
        f"node ${p}e0 = End i64x1 a=0 b=0",
        f"node ${p}e1 = End i64x1 a=0 b=0",
        f"node ${p}lease = RegionLease u8x1 a={slot} b=0",
    ]
    return [head] + lines + rest


# ----------------------------------------------------------------------------- builder


class FuncBuilder:
    def __init__(self, prog: Program, fd: FuncDecl):
        self.p, self.fd = prog, fd
        self.n = 0
        self.vars: dict[str, Var] = {}
        self.next_slot = len(fd.params)
        self.free_scratch: list[int] = []
        self.scopes: list[str] = []  # "block", "loop", "if"
        self.loops: list[int] = []   # index into scopes of each loop's Block
        self.calls = fd.calls
        fd.lines.append(f"node $fn_{fd.fid} = Func i64x1 a={fd.fid} b=0")
        self.args = [Var(nm, i) for i, nm in enumerate(fd.params)]
        for v in self.args:
            self.vars[v.name] = v

    # -- low level
    def node(self, text):
        self.n += 1
        name = f"$f{self.fd.fid}_{self.n}"
        self.fd.lines.append(f"node {name} = {text}")
        return name

    def raw(self, text):
        return self.node(text)

    def touch(self, region):
        self.fd.touched.add(region.slot)

    def _scratch(self):
        if self.free_scratch:
            return self.free_scratch.pop()
        s = self.next_slot
        self.next_slot += 1
        if self.next_slot > 62:
            raise RuntimeError(f"{self.fd.name}: out of local slots")
        return s

    def _release(self, s):
        self.free_scratch.append(s)

    # -- statements
    def var(self, name, init=None) -> Var:
        if name in self.vars:
            raise NameError(f"{self.fd.name}: variable {name} already declared")
        s = self.next_slot
        self.next_slot += 1
        if self.next_slot > 62:
            raise RuntimeError(f"{self.fd.name}: out of local slots")
        v = Var(name, s)
        self.vars[name] = v
        if init is not None:
            self.set(v, init)
        return v

    def arg(self, i) -> Var:
        return self.args[i]

    def set(self, var: Var, value):
        val = _wrap(value)
        if val.kind == "m":
            val = select(val, 1, 0)
        self.raw(f"LocalSet i64x1 a={var.slot} b={val.emit(self)}")

    def store(self, region: Region, idx, value):
        self.touch(region)
        i = _wrap(idx).emit(self)
        v = _wrap(value)
        if v.kind == "m":
            v = select(v, 1, 0)
        ve = v.emit(self)
        if region.elem == "u8":
            ve = self.node(f"Cast u8x1 a={ve} b=0")
            self.raw(f"RegionStore u8x1 a={region.slot} b={i} c={ve}")
        else:
            self.raw(f"RegionStore i64x1 a={region.slot} b={i} c={ve}")

    def grow(self, region, delta):
        """Appends `delta` zeroed elements; returns the new-length node label."""
        self.touch(region)
        return self.raw(f"RegionGrow i64x1 a={region.slot} b={_wrap(delta).emit(self)}")

    def do(self, expr):
        """Evaluate an expression for its side effects (calls)."""
        _wrap(expr).emit(self)

    def lease(self, region):
        self.touch(region)
        self.raw(f"RegionLease {region.elem}x1 a={region.slot} b=0")

    def end_lease(self, region):
        self.raw(f"RegionEndLease {region.elem}x1 a={region.slot} b=0")

    def ret(self, value=None):
        if value is None or self.fd.ret is None:
            self.raw("Return i64x1 a=0 b=0")
        else:
            v = _wrap(value)
            if v.kind == "m":
                v = select(v, 1, 0)
            self.raw(f"Return i64x1 a={v.emit(self)} b=0")

    @contextmanager
    def if_(self, cond):
        m = truth(cond).emit(self)
        self.raw(f"If i64x1 a={m} b=0")
        self.scopes.append("if")
        yield
        self.scopes.pop()
        self._pending_if = True
        self.raw("End i64x1 a=0 b=0")

    @contextmanager
    def if_else(self, cond):
        """with f.if_else(c) as orelse: ...then...; with orelse(): ...else..."""
        m = truth(cond).emit(self)
        self.raw(f"If i64x1 a={m} b=0")
        self.scopes.append("if")
        state = {"else": False}

        @contextmanager
        def orelse():
            self.raw("Else i64x1 a=0 b=0")
            state["else"] = True
            yield

        yield orelse
        self.scopes.pop()
        self.raw("End i64x1 a=0 b=0")

    @contextmanager
    def while_(self, cond=None):
        """Loop while `cond` (an Expr, or None for an infinite loop)."""
        self.raw("Block i64x1 a=0 b=0")
        self.scopes.append("block")
        self.loops.append(len(self.scopes) - 1)
        self.raw("Loop i64x1 proof=0 a=0 b=0")
        self.scopes.append("loop")
        if cond is not None:
            m = Not(truth(cond)).emit(self)
            self.raw(f"BrIf i64x1 a={m} b=1")
        yield
        self.raw("Br i64x1 a=0 b=0")
        self.scopes.pop()
        self.raw("End i64x1 a=0 b=0")
        self.scopes.pop()
        self.loops.pop()
        self.raw("End i64x1 a=0 b=0")

    def brk(self):
        depth = len(self.scopes) - 1 - self.loops[-1]
        self.raw(f"Br i64x1 a={depth} b=0")

    def cont(self):
        depth = len(self.scopes) - 1 - (self.loops[-1] + 1)
        self.raw(f"Br i64x1 a={depth} b=0")

    def brk_if(self, cond):
        depth = len(self.scopes) - 1 - self.loops[-1]
        self.raw(f"BrIf i64x1 a={truth(cond).emit(self)} b={depth}")

    def finish(self):
        z = self.node("ConstI64 i64x1 const_i64=0")
        if self.fd.ret is None:
            self.fd.lines.append(f"node $end_{self.fd.fid} = End i64x1 a=0 b=0")
        else:
            self.fd.lines.append(f"node $end_{self.fd.fid} = End i64x1 a={z} b=1")


# ----------------------------------------------------------------------------- CLI

def main(argv=None):
    """rulc app.rul -o app.rls [-D NAME=value ...]"""
    import argparse
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from lang import RulError, compile_file

    ap = argparse.ArgumentParser(prog="rulc", description="Compile a .rul program to Rul .rls")
    ap.add_argument("src")
    ap.add_argument("-o", "--output", help="output .rls (default: <src>.rls)")
    ap.add_argument("-D", "--define", action="append", default=[], metavar="NAME=VALUE",
                    help="override a const (integers or strings)")
    a = ap.parse_args(argv)
    defines = {}
    for d in a.define:
        k, _, v = d.partition("=")
        try:
            defines[k] = int(v, 0)
        except ValueError:
            defines[k] = v
    try:
        text = compile_file(a.src, defines)
    except RulError as e:
        print(f"rulc: {e}", file=sys.stderr)
        return 1
    out = a.output or os.path.splitext(a.src)[0] + ".rls"
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w") as fh:
        fh.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
