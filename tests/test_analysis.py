from cleanup_agent.analysis import analyze_file, analyze_project
from cleanup_agent.analysis.cfamily import strip_code
from cleanup_agent.models import Issue
from cleanup_agent.refactor.rule_fixes import build_rule_fix
from conftest import SAMPLE


def cats(fa):
    return sorted(i.category for i in fa.issues)


def test_python_metrics(cfg):
    src = (SAMPLE / "shop" / "orders.py").read_text()
    fa = analyze_file("shop/orders.py", src, "python", cfg)
    calc = next(f for f in fa.functions if f.name == "calcTotal")
    assert calc.complexity == 15 and calc.nesting == 5 and calc.params == 6
    titles = " | ".join(i.title for i in fa.issues)
    assert "Bare 'except:'" in titles and "Mutable default" in titles
    assert "Unused variable 'unused_timestamp'" in titles
    unused = {i.symbol for i in fa.issues if i.category == "unused_import"}
    assert unused == {"os", "sys", "timedelta", "OrderedDict"}


def test_elif_chain_is_not_nesting(cfg):
    src = "def f(x):\n    if x == 1:\n        return 1\n    elif x == 2:\n        return 2\n    elif x == 3:\n        return 3\n    return 0\n"
    fn = analyze_file("m.py", src, "python", cfg).functions[0]
    assert fn.nesting == 1


def test_keywords_in_strings_and_comments_are_ignored(cfg):
    src = """function f(a) {
  // if (a) { if (b) { if (c) { } } }
  const s = "if (x) { while (y) { for (;;) {} } }";
  const re = /if\\(/g;
  return `${a} if`;
}
"""
    fa = analyze_file("a.js", src, "javascript", cfg)
    assert fa.functions[0].complexity == 1 and fa.functions[0].nesting == 0
    stripped = strip_code(src, "javascript")
    assert len(stripped) == len(src) and stripped.count("\n") == src.count("\n")
    assert "${a}" in stripped  # template expressions stay visible


def test_import_used_only_in_docblock_is_kept(cfg):
    src = "<?php\nuse App\\Order;\nuse App\\Unused;\n/** @param Order $o */\nfunction f($o) { return $o; }\n"
    fa = analyze_file("a.php", src, "php", cfg)
    assert [i.symbol for i in fa.issues if i.category == "unused_import"] == ["Unused"]


def test_jsx_keeps_react_import(cfg):
    src = "import React from 'react';\nimport { useState } from 'react';\nexport function App() {\n  return <div>hi</div>;\n}\n"
    fa = analyze_file("App.jsx", src, "javascript", cfg)
    assert [i.symbol for i in fa.issues if i.category == "unused_import"] == ["useState"]


def test_function_detection_cfamily(cfg):
    java = (SAMPLE / "backend" / "InvoiceService.java").read_text()
    names = [f.name for f in analyze_file("I.java", java, "java", cfg).functions]
    assert names == ["computeInvoice", "lines"]
    ts = (SAMPLE / "api" / "routes.ts").read_text()
    assert [f.name for f in analyze_file("r.ts", ts, "typescript", cfg).functions] == ["getOrder", "do_stuff"]


def test_duplicates_across_files(tmp_path, cfg):
    block = "".join(f"    total = total + item.price * {k}\n" for k in range(8))
    for name in ("a.py", "b.py"):
        (tmp_path / name).write_text(f"def {name[0]}_fn(item):\n    total = 0\n{block}    return total\n")
    pa = analyze_project(tmp_path, ["a.py", "b.py"], cfg)
    dups = [i for i in pa.issues if i.category == "duplicate_code"]
    assert len(dups) == 1 and dups[0].related[0]["file"] == "b.py"
    assert dups[0].metrics["copies"] == 2


def test_repeated_logic_detected(cfg):
    pa = analyze_project(SAMPLE, ["shop/orders.py", "web/cart.js"], cfg)
    groups = [i for i in pa.issues if i.category == "repeated_logic"]
    assert {i.file for i in groups} == {"shop/orders.py", "web/cart.js"}


def _issue(file, line, symbol, end=None):
    return Issue(file=file, line=line, end_line=end or line, category="unused_import", severity="low",
                 title="t", message="m", suggestion="s", symbol=symbol, fixable=True)


def test_python_import_fix_keeps_other_names():
    src = "from a.b import c, d as e, f\nprint(c, f)\n"
    assert build_rule_fix(src, "python", _issue("m.py", 1, "e")) == ("from a.b import c, d as e, f\n", "from a.b import c, f\n")


def test_js_import_fix_variants():
    src = "import Def, { a, b as bee, type T } from \"./m\";\n"
    orig, new = build_rule_fix(src, "javascript", _issue("m.js", 1, "bee,Def"))
    assert new == "import { a, type T } from \"./m\";\n"
    multi = "import {\n  a,\n  b,\n} from './m';\n"
    assert build_rule_fix(multi, "typescript", _issue("m.ts", 1, "b", end=4))[1] == "import { a } from './m';\n"
