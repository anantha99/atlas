from atlas.indexer import extract


def test_python():
    syms, edges = extract("python", b"import os\nclass A(B):\n    '''doc'''\n    def f(self):\n        return g()\n")
    names = {(s.qualname, s.kind) for s in syms}
    assert ("A", "class") in names and ("A.f", "function") in names
    assert any(s.doc == "doc" for s in syms)
    kinds = {(e.kind, e.dst) for e in edges}
    assert ("import", "os") in kinds and ("call", "g") in kinds and ("extends", "B") in kinds


def test_java():
    syms, edges = extract("java", b"class A extends B { /** hi */ @Override void f(){ x.g(); } }")
    f = next(s for s in syms if s.name == "f")
    assert f.signature.startswith("void f") and f.doc == "hi"
    assert ("call", "g") in {(e.kind, e.dst) for e in edges}


def test_c():
    syms, edges = extract("c", b"struct S {int x;};\nint f(int a){ return g(a); }")
    assert {(s.name, s.kind) for s in syms} == {("S", "struct"), ("f", "function")}
