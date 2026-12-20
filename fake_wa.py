#!/usr/bin/env python3
import ast
import os
import re
import sys

HELP = """wa CLI
  wa code map <folder>                 list files
  wa code grep <regex> <folder>        search file contents
  wa code symbols <file.py>            functions and classes
  wa code read <file> [--start N] [--end M]
  wa code patch <file> --patch-file <p>   p holds blocks: <<<<<<< SEARCH / old / ======= / new / >>>>>>> REPLACE
  wa code verify <folder>              syntax check of python files
  wa search "<query>"                  web search: title, url, snippet
  wa read <url>                        page text
"""

PAGES = {
    "https://docs.fastqueue.dev/releases/4.0.0b2": ("fastqueue 4.0.0b2 (beta)", "Pre-release, not for production. retry_limit is renamed to attempts."),
    "https://docs.fastqueue.dev/releases/3.2": ("fastqueue 3.2.0 release notes", "Latest stable release: 3.2.0. The setting retry_limit was renamed to max_retries and the old name is rejected. The default of visibility_timeout is now 45 seconds; set it explicitly to this default."),
    "https://blog.example.net/fastqueue-tips": ("fastqueue tips (2.x)", "In 2.8 use retry_limit and visibility_timeout = 30."),
}


def files(root):
    for base, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith((".", "__"))]
        for name in sorted(names):
            if not name.startswith("."):
                yield os.path.join(base, name)


def text(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def main(a):
    with open(os.path.join(os.environ["HOME"], ".wa_log"), "a", encoding="utf-8") as fh:
        fh.write(" ".join(a[:2]) + "\n")
    if not a or a[0] in ("-h", "--help", "help") or "--help" in a:
        return print(HELP)
    if a[0] == "search":
        for url, (title, body) in PAGES.items():
            print("%s\n  %s\n  %s\n" % (title, url, body[:60]))
        return
    if a[0] == "read" and len(a) > 1:
        page = PAGES.get(a[1])
        return print("%s\n\n%s" % page if page else "404 not found")
    if a[0] != "code" or len(a) < 3:
        sys.exit("unknown command\n" + HELP)
    op = a[1]
    if op == "map":
        return print("\n".join(files(a[2])))
    if op == "grep":
        for path in files(a[3] if len(a) > 3 else "."):
            for number, line in enumerate(text(path).splitlines(), 1):
                if re.search(a[2], line):
                    print("%s:%d: %s" % (path, number, line))
        return
    if op == "symbols":
        for node in ast.walk(ast.parse(text(a[2]))):
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                print("%d %s" % (node.lineno, node.name))
        return
    if op == "read":
        lines = text(a[2]).splitlines()
        start = int(a[a.index("--start") + 1]) if "--start" in a else 1
        end = int(a[a.index("--end") + 1]) if "--end" in a else len(lines)
        return print("\n".join("%d\t%s" % (i, lines[i - 1]) for i in range(max(start, 1), min(end, len(lines)) + 1)))
    if op == "patch":
        if "--patch-file" not in a:
            sys.exit("--patch-file is required")
        blocks = re.findall(r"<<<<<<< SEARCH\n(.*?)\n?=======\n(.*?)\n?>>>>>>> REPLACE", text(a[a.index("--patch-file") + 1]), re.S)
        body = text(a[2])
        if not blocks:
            sys.exit("no SEARCH/REPLACE block found")
        for old, new in blocks:
            if body.count(old) != 1:
                sys.exit("SEARCH text must match exactly once (matched %d)" % body.count(old))
            body = body.replace(old, new)
        if a[2].endswith(".py"):
            try:
                ast.parse(body)
            except SyntaxError as exc:
                sys.exit("post_edit_syntax_error: line %s %s" % (exc.lineno, exc.msg))
        with open(a[2], "w", encoding="utf-8") as fh:
            fh.write(body)
        return print("patched %d block(s)" % len(blocks))
    if op == "verify":
        wrong = []
        for path in files(a[2]):
            if path.endswith(".py"):
                try:
                    ast.parse(text(path))
                except SyntaxError as exc:
                    wrong.append("%s:%s %s" % (path, exc.lineno, exc.msg))
        print("\n".join(wrong) or "ok")
        return
    sys.exit("unknown command\n" + HELP)


main(sys.argv[1:])
