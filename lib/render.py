#!/usr/bin/env python3
"""render.py TEMPLATE OUT - fill a template from the environment.

${NAME} is replaced by the environment variable NAME (an unset NAME is an error, so a typo never renders empty).
Lines between `#@if NAME` and `#@endif` are kept only when NAME is "true". `#@each NAME` ... `#@end` repeats its
lines once per space-separated word of NAME, with ${ITEM} set to that word. Directive lines are dropped."""
import os, re, sys

def render(text):
    out, stack, each = [], [], None
    for line in text.splitlines(keepends=True):
        s = line.strip()
        if s.startswith("#@if "):
            stack.append(os.environ.get(s[5:].strip(), "") == "true"); continue
        if s == "#@endif":
            stack.pop(); continue
        if s.startswith("#@each "):
            each = (s[7:].strip(), []); continue
        if s == "#@end" and each:
            name, body = each; each = None
            if all(stack):
                for item in os.environ.get(name, "").split():
                    out.extend(sub(l, item) for l in body)
            continue
        if each:
            each[1].append(line); continue
        if all(stack):
            out.append(sub(line))
    if stack or each:
        sys.exit("render: unclosed #@if/#@each")
    return "".join(out)

def sub(line, item=None):
    def rep(m):
        n = m.group(1)
        if n == "ITEM" and item is not None:
            return item
        if n not in os.environ:
            sys.exit(f"render: {n} is not set")
        return os.environ[n]
    return re.sub(r"\$\{([A-Z][A-Z0-9_]*)\}", rep, line)

if __name__ == "__main__":
    src, dst = sys.argv[1], sys.argv[2]
    data = render(open(src, encoding="utf-8").read())
    tmp = dst + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
    os.replace(tmp, dst)
