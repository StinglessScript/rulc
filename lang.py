"""The .rul language: a small structured source language that compiles to Rul `.rls`.

    // comments                      import "engine.rul";
    cap STDIO|FFI|DIVERGE;           const MAXW = 30;      const NAME = "RulKey";
    region BUF: i64[32];             region OUT: u8[4096] output;      (io: input / output)
    data CP: i64 = "aáà";            data KEYS: u8 = ['a', 's', 0];    (string = code points)
    extern "libc" fn getenv(ptr_nul) -> i64;
    extern "libobjc.A.dylib" fn msg2 = objc_msgSend(i64, i64) -> i64;

    fn add(a, b) -> i64 { return a + b; }        fn reset() { ST[0] = 0; }

Statements: let x = e;  x = e;  x += e;  R[i] = e;  if c {..} else if c {..} else {..}
            while c {..}  loop {..}  break;  continue;  return e;  call(..);
Expressions (Rust precedence, all values i64): + - * / % & | ^ << >> ~ ! == != < > <= >=
            && || (short-circuit)  c ? a : b  R[i] (region)  T[i] (data)  'a'  'ngh' (bytes,
            little-endian)  0x1F 0b101 0o644 1.5 "text" (only as a pointer argument)
Builtins:   len(R) / len(T)  ptr(R, off, len)  grow(R, n)  lease(R)  end_lease(R)  callback(fn)

The entry point is `fn main()`.  String literals passed to `ptr_*` parameters of extern
functions become NUL-terminated constants; `ptr(R, off, len)` passes a pointer into a region.
"""
from __future__ import annotations

import os
import re

import rulc
from rulc import Program, Const, ConstF, Bin, Not, Load, RLen, DataLoad, select, truth

KEYWORDS = {"fn", "let", "if", "else", "while", "loop", "break", "continue", "return", "region",
            "data", "const", "extern", "cap", "import", "true", "false"}


class RulError(Exception):
    pass


# ----------------------------------------------------------------------------- lexer

TOKEN_RE = re.compile(r"""
    (?P<ws>[ \t\r]+) | (?P<nl>\n) | (?P<comment>//[^\n]*) |
    (?P<float>\d+\.\d+) |
    (?P<int>0[xX][0-9a-fA-F_]+|0[bB][01_]+|0[oO][0-7_]+|\d[\d_]*) |
    (?P<char>'(?:\\.|[^'\\])+') |
    (?P<str>"(?:\\.|[^"\\])*") |
    (?P<ident>[A-Za-z_][A-Za-z0-9_]*) |
    (?P<op><<=|>>=|\+=|-=|\*=|\|=|&=|\^=|->|==|!=|<=|>=|&&|\|\||<<|>>|[-+*/%&|^~!<>=?:;,(){}\[\]])
""", re.VERBOSE)

ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "0": "\0", "\\": "\\", "'": "'", '"': '"'}


def unescape(s, line):
    out, i = [], 0
    while i < len(s):
        c = s[i]
        if c == "\\":
            i += 1
            e = s[i]
            if e == "x":
                out.append(chr(int(s[i + 1:i + 3], 16)))
                i += 3
                continue
            if e == "u" and s[i + 1] == "{":
                j = s.index("}", i)
                out.append(chr(int(s[i + 2:j], 16)))
                i = j + 1
                continue
            if e not in ESCAPES:
                raise RulError(f"line {line}: unknown escape \\{e}")
            out.append(ESCAPES[e])
        else:
            out.append(c)
        i += 1
    return "".join(out)


class Tok:
    def __init__(self, kind, val, line, path):
        self.kind, self.val, self.line, self.path = kind, val, line, path

    def __repr__(self):
        return f"{self.kind}:{self.val!r}"


def lex(src, path):
    toks, line, pos = [], 1, 0
    while pos < len(src):
        m = TOKEN_RE.match(src, pos)
        if not m:
            raise RulError(f"{path}:{line}: unexpected character {src[pos]!r}")
        kind = m.lastgroup
        text = m.group()
        pos = m.end()
        if kind == "nl":
            line += 1
            continue
        if kind in ("ws", "comment"):
            continue
        if kind == "int":
            val = int(text.replace("_", ""), 0)
        elif kind == "float":
            val = float(text)
        elif kind == "char":
            val = unescape(text[1:-1], line)
        elif kind == "str":
            val = unescape(text[1:-1], line)
        elif kind == "ident" and text in KEYWORDS:
            kind, val = "kw", text
        else:
            val = text
        toks.append(Tok(kind, val, line, path))
    toks.append(Tok("eof", None, line, path))
    return toks


# ----------------------------------------------------------------------------- AST

class Node:
    def __init__(self, kind, line, **kw):
        self.kind, self.line = kind, line
        self.__dict__.update(kw)


class Parser:
    def __init__(self, toks):
        self.t, self.i = toks, 0

    def peek(self, k=0):
        return self.t[self.i + k]

    def err(self, msg, tok=None):
        tok = tok or self.peek()
        raise RulError(f"{tok.path}:{tok.line}: {msg}")

    def next(self):
        tok = self.t[self.i]
        self.i += 1
        return tok

    def at(self, kind, val=None):
        tok = self.peek()
        return tok.kind == kind and (val is None or tok.val == val)

    def accept(self, kind, val=None):
        if self.at(kind, val):
            return self.next()
        return None

    def expect(self, kind, val=None):
        if not self.at(kind, val):
            self.err(f"expected {val or kind}, found {self.peek().val!r}")
        return self.next()

    def op(self, v):
        return self.accept("op", v)

    def ident(self):
        return self.expect("ident").val

    # -- items
    def program(self):
        items = []
        while not self.at("eof"):
            items.append(self.item())
        return items

    def item(self):
        tok = self.peek()
        ln = tok.line
        if self.accept("kw", "cap"):
            caps = [self.ident()]
            while self.op("|"):
                caps.append(self.ident())
            self.expect("op", ";")
            return Node("cap", ln, caps="|".join(caps))
        if self.accept("kw", "import"):
            path = self.expect("str").val
            self.expect("op", ";")
            return Node("import", ln, path=path, src=tok.path)
        if self.accept("kw", "const"):
            name = self.ident()
            self.expect("op", "=")
            e = self.expr()
            self.expect("op", ";")
            return Node("const", ln, name=name, expr=e)
        if self.accept("kw", "region"):
            name = self.ident()
            self.expect("op", ":")
            elem = self.ident()
            self.expect("op", "[")
            size = self.expr()
            self.expect("op", "]")
            io = "plain"
            if self.at("ident"):
                io = self.ident()
                if io not in ("input", "output"):
                    self.err(f"unknown region kind {io!r} (input / output)")
            self.expect("op", ";")
            return Node("region", ln, name=name, elem=elem, size=size, io=io)
        if self.accept("kw", "data"):
            name = self.ident()
            self.expect("op", ":")
            elem = self.ident()
            self.expect("op", "=")
            if self.at("str"):
                vals = self.next().val
            else:
                self.expect("op", "[")
                vals = []
                while not self.op("]"):
                    vals.append(self.expr())
                    if not self.op(","):
                        self.expect("op", "]")
                        break
            self.expect("op", ";")
            return Node("data", ln, name=name, elem=elem, vals=vals)
        if self.accept("kw", "extern"):
            lib = self.expect("str").val
            self.expect("kw", "fn")
            name = self.ident()
            sym = name
            if self.op("="):
                sym = self.ident()
            self.expect("op", "(")
            params = []
            while not self.op(")"):
                params.append(self.ident())
                if not self.op(","):
                    self.expect("op", ")")
                    break
            ret = "void"
            if self.op("->"):
                ret = self.ident()
            self.expect("op", ";")
            return Node("extern", ln, name=name, lib=lib, sym=sym, params=params, ret=ret)
        if self.accept("kw", "fn"):
            name = self.ident()
            self.expect("op", "(")
            params = []
            while not self.op(")"):
                params.append(self.ident())
                if not self.op(","):
                    self.expect("op", ")")
                    break
            ret = None
            if self.op("->"):
                ret = self.ident()
                if ret != "i64":
                    self.err("functions return i64 (or nothing)")
            body = self.block()
            return Node("fn", ln, name=name, params=params, ret=ret, body=body)
        self.err(f"expected a declaration, found {tok.val!r}")

    # -- statements
    def block(self):
        self.expect("op", "{")
        out = []
        while not self.op("}"):
            out.append(self.stmt())
        return out

    def stmt(self):
        tok = self.peek()
        ln = tok.line
        if self.accept("kw", "let"):
            name = self.ident()
            e = self.expr() if self.op("=") else None
            self.expect("op", ";")
            return Node("let", ln, name=name, expr=e)
        if self.accept("kw", "if"):
            return self.if_rest(ln)
        if self.accept("kw", "while"):
            c = self.expr()
            return Node("while", ln, cond=c, body=self.block())
        if self.accept("kw", "loop"):
            return Node("while", ln, cond=None, body=self.block())
        if self.accept("kw", "break"):
            self.expect("op", ";")
            return Node("break", ln)
        if self.accept("kw", "continue"):
            self.expect("op", ";")
            return Node("continue", ln)
        if self.accept("kw", "return"):
            e = None if self.at("op", ";") else self.expr()
            self.expect("op", ";")
            return Node("return", ln, expr=e)
        e = self.expr()
        for aop in ("=", "+=", "-=", "*=", "|=", "&=", "^=", "<<=", ">>="):
            if self.op(aop):
                rhs = self.expr()
                self.expect("op", ";")
                if e.kind not in ("name", "index"):
                    self.err("cannot assign to this expression", tok)
                if aop != "=":
                    rhs = Node("bin", ln, op=aop[:-1], a=e, b=rhs)
                return Node("assign", ln, target=e, expr=rhs)
        self.expect("op", ";")
        return Node("expr", ln, expr=e)

    def if_rest(self, ln):
        c = self.expr()
        then = self.block()
        other = None
        if self.accept("kw", "else"):
            if self.accept("kw", "if"):
                other = [self.if_rest(self.peek().line)]
            else:
                other = self.block()
        return Node("if", ln, cond=c, then=then, other=other)

    # -- expressions
    def expr(self):
        c = self.binary(0)
        if self.op("?"):
            a = self.expr()
            self.expect("op", ":")
            b = self.expr()
            return Node("ternary", c.line, cond=c, a=a, b=b)
        return c

    LEVELS = [["||"], ["&&"], ["==", "!=", "<", ">", "<=", ">="], ["|"], ["^"], ["&"],
              ["<<", ">>"], ["+", "-"], ["*", "/", "%"]]

    def binary(self, lvl):
        if lvl == len(self.LEVELS):
            return self.unary()
        a = self.binary(lvl + 1)
        while self.at("op") and self.peek().val in self.LEVELS[lvl]:
            o = self.next().val
            b = self.binary(lvl + 1)
            a = Node("bin", a.line, op=o, a=a, b=b)
        return a

    def unary(self):
        tok = self.peek()
        if self.at("op") and tok.val in ("-", "!", "~"):
            self.next()
            return Node("un", tok.line, op=tok.val, a=self.unary())
        return self.postfix(self.primary())

    def postfix(self, e):
        while True:
            if self.op("("):
                args = []
                while not self.op(")"):
                    args.append(self.expr())
                    if not self.op(","):
                        self.expect("op", ")")
                        break
                e = Node("call", e.line, fn=e, args=args)
            elif self.op("["):
                idx = self.expr()
                self.expect("op", "]")
                e = Node("index", e.line, base=e, idx=idx)
            else:
                return e

    def primary(self):
        tok = self.next()
        if tok.kind == "int":
            return Node("num", tok.line, val=tok.val)
        if tok.kind == "float":
            return Node("num", tok.line, val=tok.val)
        if tok.kind == "char":
            data = tok.val.encode("utf-8") if len(tok.val) > 1 else None
            if data is None:
                return Node("num", tok.line, val=ord(tok.val))
            if len(data) > 8:
                self.err("multi-character literal longer than 8 bytes", tok)
            return Node("num", tok.line, val=int.from_bytes(data, "little"))
        if tok.kind == "str":
            return Node("str", tok.line, val=tok.val)
        if tok.kind == "kw" and tok.val in ("true", "false"):
            return Node("num", tok.line, val=1 if tok.val == "true" else 0)
        if tok.kind == "ident":
            return Node("name", tok.line, name=tok.val)
        if tok.kind == "op" and tok.val == "(":
            e = self.expr()
            self.expect("op", ")")
            return e
        self.err(f"unexpected {tok.val!r}", tok)


# ----------------------------------------------------------------------------- compiler

def as_int(e):
    """mask -> 0/1 for arithmetic"""
    return select(e, 1, 0) if e.kind == "m" else e


ARITH = {"+": "Add", "-": "Sub", "*": "Mul", "/": "Div", "%": "Rem", "^": "BitXor",
         "<<": "Shl", ">>": "ShrU"}
CMP = {"==": lambda a, b: Bin("CmpEq", a, b, kind="m"),
       "!=": lambda a, b: Not(Bin("CmpEq", a, b, kind="m")),
       "<": lambda a, b: Bin("CmpLt", a, b, kind="m"),
       ">": lambda a, b: Bin("CmpGt", a, b, kind="m"),
       "<=": lambda a, b: Not(Bin("CmpGt", a, b, kind="m")),
       ">=": lambda a, b: Not(Bin("CmpLt", a, b, kind="m"))}
FOLD = {"+": lambda a, b: a + b, "-": lambda a, b: a - b, "*": lambda a, b: a * b,
        "/": lambda a, b: int(a / b), "%": lambda a, b: a - b * int(a / b),
        "&": lambda a, b: a & b, "|": lambda a, b: a | b, "^": lambda a, b: a ^ b,
        "<<": lambda a, b: a << b, ">>": lambda a, b: a >> b}


class Compiler:
    def __init__(self, defines=None):
        self.defines = dict(defines or {})
        self.items = []
        self.seen = set()
        self.consts = {}
        self.regions = {}
        self.datas = {}      # name -> (seg, elem, count)
        self.externs = {}
        self.fns = {}
        self.caps = "STDIO|FFI|DIVERGE"

    # -- loading
    def load(self, path):
        path = os.path.abspath(path)
        if path in self.seen:
            return
        self.seen.add(path)
        with open(path, encoding="utf-8") as fh:
            items = Parser(lex(fh.read(), os.path.relpath(path))).program()
        for it in items:
            if it.kind == "import":
                self.load(os.path.join(os.path.dirname(path), it.path))
            else:
                self.items.append(it)

    def err(self, node, msg):
        raise RulError(f"line {node.line}: {msg}")

    # -- compile-time constants
    def cval(self, e):
        k = e.kind
        if k == "num" or k == "str":
            return e.val
        if k == "name":
            if e.name in self.consts:
                return self.consts[e.name]
            if e.name in self.datas:
                self.err(e, f"{e.name} is a data table, not a constant")
            self.err(e, f"unknown constant {e.name}")
        if k == "un":
            v = self.cval(e.a)
            return {"-": lambda: -v, "~": lambda: ~v, "!": lambda: int(not v)}[e.op]()
        if k == "bin":
            a, b = self.cval(e.a), self.cval(e.b)
            if isinstance(a, str) or isinstance(b, str):
                if e.op != "+":
                    self.err(e, "only + works on strings")
                return str(a) + str(b)
            if e.op in FOLD:
                return FOLD[e.op](a, b)
            if e.op in CMP or e.op in ("&&", "||"):
                return int({"==": a == b, "!=": a != b, "<": a < b, ">": a > b, "<=": a <= b,
                            ">=": a >= b, "&&": bool(a and b), "||": bool(a or b)}[e.op])
        if k == "call" and e.fn.kind == "name" and e.fn.name == "len" and len(e.args) == 1:
            a = e.args[0]
            if a.kind == "name" and a.name in self.datas:
                return self.datas[a.name][2]
            if a.kind == "str":
                return len(a.val.encode("utf-8"))
        self.err(e, "not a compile-time constant")

    def is_const(self, e):
        try:
            self.cval(e)
            return True
        except RulError:
            return False

    # -- whole program
    def compile(self, header=""):
        uses_strings = any(isinstance(n, Node) and n.kind == "str" for n in self._walk_all())
        for it in self.items:
            if it.kind == "cap":
                self.caps = it.caps
        p = self.p = Program(caps=self.caps, header=header)
        if uses_strings:
            p.use_string_table()
        for it in self.items:
            if it.kind == "const":
                self.consts[it.name] = self.defines.get(it.name, self.cval(it.expr))
            elif it.kind == "region":
                if it.elem not in ("i64", "u8"):
                    self.err(it, "region element type is i64 or u8")
                self.regions[it.name] = p.region(it.name, it.elem, int(self.cval(it.size)), it.io)
            elif it.kind == "data":
                self.datas[it.name] = self._data(it)
            elif it.kind == "extern":
                self.externs[it.name] = p.ffi(it.lib, it.sym, it.params, it.ret)
        fns = [it for it in self.items if it.kind == "fn"]
        if not any(f.name == "main" for f in fns):
            raise RulError("no fn main()")
        fns.sort(key=lambda f: f.name == "main")          # the entry must come last
        for f in fns:
            if f.name in self.fns:
                self.err(f, f"fn {f.name} defined twice")
            if len(f.params) > 4:
                self.err(f, "at most 4 parameters")
            self.fns[f.name] = (f, p.declare(f.name, f.params, f.ret))
        for f in fns:
            FnCompiler(self, f).run()
        return p.render("main")

    def _walk_all(self):
        def walk(x):
            if isinstance(x, Node):
                yield x
                for v in x.__dict__.values():
                    yield from walk(v)
            elif isinstance(x, list):
                for v in x:
                    yield from walk(v)
        for it in self.items:
            yield from walk(it)

    def _data(self, it):
        if it.elem not in ("i64", "u8"):
            self.err(it, "data element type is i64 or u8")
        if isinstance(it.vals, str):
            vals = [ord(c) for c in it.vals] if it.elem == "i64" else list(it.vals.encode("utf-8"))
        else:
            vals = [int(self.cval(v)) for v in it.vals]
        if it.elem == "i64":
            seg = self.p.i64_table(vals)
        else:
            seg = self.p.data(bytes(v & 255 for v in vals))
        return seg, it.elem, len(vals)


class FnCompiler:
    def __init__(self, c: Compiler, fn):
        self.c, self.fn = c, fn
        self.vars = {}

    def err(self, node, msg):
        raise RulError(f"fn {self.fn.name}, line {node.line}: {msg}")

    def run(self):
        c = self.c
        with c.p.func(self.fn.name, self.fn.params, self.fn.ret) as f:
            self.f = f
            for a in f.args:
                self.vars[a.name] = a
            self.block(self.fn.body)

    # -- statements
    def block(self, stmts):
        for s in stmts:
            self.stmt(s)

    def stmt(self, s):
        f, k = self.f, s.kind
        if k == "let":
            if s.name in self.c.consts or s.name in self.c.regions:
                self.err(s, f"{s.name} shadows a global")
            if s.name in self.vars:          # function-scoped: re-declaring reuses the slot
                if s.expr is not None:
                    f.set(self.vars[s.name], self.expr(s.expr))
                return
            v = f.var(s.name)
            self.vars[s.name] = v
            if s.expr is not None:
                f.set(v, self.expr(s.expr))
        elif k == "assign":
            t = s.target
            if t.kind == "name":
                if t.name not in self.vars:
                    self.err(s, f"unknown variable {t.name} (declare it with let)")
                f.set(self.vars[t.name], self.expr(s.expr))
            else:
                r = self.region_of(t.base)
                f.store(r, self.expr(t.idx), self.expr(s.expr))
        elif k == "if":
            cond = self.expr(s.cond)
            if s.other is None:
                with f.if_(cond):
                    self.block(s.then)
            else:
                with f.if_else(cond) as orelse:
                    self.block(s.then)
                    with orelse():
                        self.block(s.other)
        elif k == "while":
            with f.while_(None if s.cond is None else self.expr(s.cond)):
                self.block(s.body)
        elif k == "break":
            if not f.loops:
                self.err(s, "break outside a loop")
            f.brk()
        elif k == "continue":
            if not f.loops:
                self.err(s, "continue outside a loop")
            f.cont()
        elif k == "return":
            if s.expr is not None and self.fn.ret is None:
                self.err(s, "this fn returns nothing")
            f.ret(None if s.expr is None else self.expr(s.expr))
        elif k == "expr":
            e = s.expr
            if e.kind == "call" and e.fn.kind == "name" and e.fn.name in ("grow", "lease", "end_lease"):
                self.builtin_stmt(e)
            elif e.kind == "call":
                f.do(self.expr(e))
            else:
                self.err(s, "expression statement has no effect")
        else:
            self.err(s, f"unexpected {k}")

    def builtin_stmt(self, e):
        name = e.fn.name
        if name == "grow":
            if len(e.args) != 2:
                self.err(e, "grow(region, n)")
            self.f.grow(self.region_of(e.args[0]), self.expr(e.args[1]))
        else:
            if len(e.args) != 1:
                self.err(e, f"{name}(region)")
            r = self.region_of(e.args[0])
            (self.f.lease if name == "lease" else self.f.end_lease)(r)

    def region_of(self, e):
        if e.kind != "name" or e.name not in self.c.regions:
            self.err(e, "expected a region name")
        return self.c.regions[e.name]

    # -- expressions
    def expr(self, e):
        k = e.kind
        if self.c.is_const(e) and not (e.kind == "name" and e.name in self.vars):
            v = self.c.cval(e)
            if isinstance(v, str):
                self.err(e, "a string can only be passed to a ptr_* parameter of an extern fn")
            return ConstF(v) if isinstance(v, float) else Const(v)
        if k == "name":
            if e.name in self.vars:
                return self.vars[e.name]
            if e.name in self.c.regions or e.name in self.c.datas:
                self.err(e, f"{e.name} must be indexed: {e.name}[i]")
            self.err(e, f"unknown name {e.name}")
        if k == "un":
            a = self.expr(e.a)
            if e.op == "-":
                return Bin("Sub", Const(0), as_int(a))
            if e.op == "!":
                return Not(truth(a))
            return Bin("BitXor", as_int(a), Const(-1))
        if k == "bin":
            o = e.op
            if o == "&&":
                return select(truth(self.expr(e.a)), as_int(truth(self.expr(e.b))), 0)
            if o == "||":
                return select(truth(self.expr(e.a)), 1, as_int(truth(self.expr(e.b))))
            a, b = self.expr(e.a), self.expr(e.b)
            if o in CMP:
                return CMP[o](as_int(a), as_int(b))
            if o in ("&", "|"):
                if a.kind == "m" and b.kind == "m":
                    return Bin("MaskAnd" if o == "&" else "MaskOr", a, b, kind="m")
                return Bin("BitAnd" if o == "&" else "BitOr", as_int(a), as_int(b))
            return Bin(ARITH[o], as_int(a), as_int(b))
        if k == "ternary":
            return select(truth(self.expr(e.cond)), as_int(self.expr(e.a)), as_int(self.expr(e.b)))
        if k == "index":
            if e.base.kind != "name":
                self.err(e, "only regions and data tables can be indexed")
            n = e.base.name
            if n in self.c.regions:
                return Load(self.c.regions[n], self.expr(e.idx))
            if n in self.c.datas:
                seg, elem, _ = self.c.datas[n]
                idx = self.expr(e.idx)
                return DataLoad(seg, idx if elem == "u8" else Bin("Mul", as_int(idx), Const(8)),
                                1 if elem == "u8" else 8)
            self.err(e, f"{n} is not a region or data table")
        if k == "call":
            return self.call(e)
        if k == "str":
            self.err(e, "a string can only be passed to a ptr_* parameter of an extern fn")
        self.err(e, f"unexpected {k}")

    def call(self, e):
        if e.fn.kind != "name":
            self.err(e, "only named functions can be called")
        name, args = e.fn.name, e.args
        c = self.c
        if name == "len":
            if len(args) == 1 and args[0].kind == "name" and args[0].name in c.regions:
                return RLen(c.regions[args[0].name])
            self.err(e, "len(region) or len(data)")
        if name == "callback":
            if len(args) != 1 or args[0].kind != "name" or args[0].name not in c.fns:
                self.err(e, "callback(fn_name)")
            return c.p.callback(args[0].name)()
        if name in ("ptr", "grow", "lease", "end_lease"):
            self.err(e, f"{name}(...) can only be used " +
                     ("as an extern fn argument" if name == "ptr" else "as a statement"))
        if name in c.fns:
            fn, decl = c.fns[name]
            if len(args) != len(fn.params):
                self.err(e, f"{name} takes {len(fn.params)} arguments, got {len(args)}")
            if fn.ret is None:
                pass  # value is ignored by callers using it as a statement
            return decl(*[as_int(self.expr(a)) for a in args])
        if name in c.externs:
            imp = c.externs[name]
            if len(args) != len(imp.params):
                self.err(e, f"{name} takes {len(imp.params)} arguments, got {len(args)}")
            vals = []
            for kind, a in zip(imp.params, args):
                if kind.startswith("ptr"):
                    vals.append(self.pointer(a, kind))
                elif kind == "f64":
                    if self.c.is_const(a):
                        vals.append(ConstF(float(self.c.cval(a))))
                    else:
                        vals.append(self.expr(a))
                else:
                    vals.append(as_int(self.expr(a)))
            return imp(*vals)
        self.err(e, f"unknown function {name}")

    def pointer(self, a, mode):
        c = self.c
        if a.kind == "str" or (a.kind in ("name", "bin") and c.is_const(a) and isinstance(c.cval(a), str)):
            text = a.val if a.kind == "str" else c.cval(a)
            buf = c.p.cstr(text)
            buf.mode = mode
            return buf
        if a.kind == "call" and a.fn.kind == "name" and a.fn.name == "ptr":
            if not 1 <= len(a.args) <= 3:
                self.err(a, "ptr(region, offset, length)")
            r = self.region_of(a.args[0])
            off = self.expr(a.args[1]) if len(a.args) > 1 else 0
            ln = self.expr(a.args[2]) if len(a.args) > 2 else r.size
            return r.ptr(mode, off, ln)
        self.err(a, f"a {mode} argument must be a string literal or ptr(region, offset, length)")


def compile_file(path, defines=None):
    c = Compiler(defines)
    c.load(path)
    return c.compile(header=f"# compiled from {os.path.basename(path)} by rulc")
