#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
#
# Copyright(c) 2026 Intel Corporation. All rights reserved.

"""Check the testbench API copies (api/include) against the SOF headers they copy.

Each copy names its origin in a provenance comment:

    Testbench copy of SOF src/include/sof/audio/buffer.h (SOF 193e06469)

The copies keep the client API of SOF (what the modules call and access) and
reimplement the internals, so bodies are not compared. What is checked, per
copy, against the SOF header of the same path:

  - every function, macro, struct, union, enum constant and typedef declared
    in the copy still exists in SOF;
  - function signatures (return and parameter types) and macro arity match;
  - struct and union members kept in the copy have the same type in SOF
    (members the copy drops are fine: they are the firmware internals);
  - enum constants have the same value.

An identifier missing from the original header may come from another SOF
header (a copy can take over a definition the original only included); it is
looked up in all of SOF src/include. Deliberate differences are listed in the
copy, in a comment:

    Testbench-only: module_resources.list

Mismatches are errors (exit 1). An SOF header that changed since the recorded
revision is reported as a notice, so it can be reviewed and the revision
bumped; that needs SOF to be a git checkout.

usage: check_api_copies.py [--sof SOF_SRC_DIR] [-v]
"""

import argparse
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
COPIES = os.path.join(HERE, 'include')
PROV = re.compile(r'Testbench copy of SOF (\S+)')
PROV_REV = re.compile(r'SOF ([0-9a-f]{7,40})\b')

TB_ONLY = re.compile(r'Testbench-only:\s*([\w., ]+)')
_sof_index = {}


def elsewhere_in_sof(sof, ident, kind):
    """the SOF header, other than the original, that declares ident"""
    key = (ident, kind)
    if key not in _sof_index:
        _sof_index[key] = None
        word = ident.split(' ')[-1]
        pat = re.compile(r'\b' + re.escape(word) + r'\b')
        inc = os.path.join(sof, 'src', 'include')
        for root, _, files in os.walk(inc):
            for f in files:
                path = os.path.join(root, f)
                if not f.endswith('.h') or not pat.search(open(path, errors='replace').read()):
                    continue
                d = parse(path).get(ident)
                if d and (d[0] == kind or {d[0], kind} <= {'function', 'macro'}):
                    _sof_index[key] = (os.path.relpath(path, inc), d)
                    break
            if _sof_index[key]:
                break
    return _sof_index[key]


def strip_comments(text):
    text = re.sub(r'/\*.*?\*/', ' ', text, flags=re.S)
    text = re.sub(r'//[^\n]*', '', text)
    return re.sub(r'\\\n', ' ', text)


def norm(s):
    s = re.sub(r'\s+', ' ', s).strip()
    s = re.sub(r'\s*([*(),\[\]])\s*', r'\1', s)
    return s


def param_type(p):
    """a parameter without its name"""
    p = norm(p)
    if p in ('void', '...'):
        return p
    m = re.match(r'^(.*)\(\*\w*\)(\(.*\))$', p)   # function pointer
    if m:
        return m.group(1) + '(*)' + m.group(2)
    p = re.sub(r'\[[^\]]*\]$', '[]', p)
    m = re.match(r'^(.*?[\w*])\s*\b\w+(\[\])?$', p)
    if m and re.search(r'[\w*]', m.group(1)) and m.group(1) not in ('struct', 'enum', 'union',
                                                                    'const', 'unsigned', 'signed'):
        return norm(m.group(1) + (m.group(2) or ''))
    return p


def split_top(s, sep):
    out, depth, cur = [], 0, ''
    for c in s:
        if c in '({[':
            depth += 1
        elif c in ')}]':
            depth -= 1
        if c == sep and depth == 0:
            out.append(cur)
            cur = ''
        else:
            cur += c
    if cur.strip():
        out.append(cur)
    return out


def statements(text):
    """top level statements; function bodies are dropped, aggregate bodies kept"""
    stmts, cur, depth, i = [], '', 0, 0
    body_kind = None
    while i < len(text):
        c = text[i]
        if depth == 0 and c == '{':
            body_kind = 'func' if re.search(r'\)\s*$', cur) else 'aggr'
        if c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0 and body_kind == 'func':
                stmts.append(cur + '{}')
                cur, body_kind = '', None
                i += 1
                continue
        if depth > 0 and body_kind == 'func':
            i += 1
            continue
        if c == ';' and depth == 0:
            stmts.append(cur)
            cur, body_kind = '', None
        else:
            cur += c
        i += 1
    return stmts


def enum_value(base, off):
    """the value of an enumerator: off after the last explicit value base"""
    if base is None:
        return str(off)
    try:
        return str(int(base, 0) + off)
    except ValueError:
        return base if off == 0 else f'{base}+{off}'


def member_entries(body):
    out = {}
    for m in split_top(body, ';'):
        m = norm(m)
        if not m:
            continue
        fm = re.match(r'^(.*)\(\*(\w+)\)(\(.*\))$', m)
        if fm:
            params = ','.join(param_type(p) for p in split_top(fm.group(3)[1:-1], ','))
            out[fm.group(2)] = norm(fm.group(1)) + '(*)(' + params + ')'
            continue
        m2 = re.sub(r'\s*:\s*\d+$', ':bits', m)
        for i, d in enumerate(split_top(m2, ',')):
            d = norm(d)
            nm = re.search(r'(\w+)(\[[^\]]*\])?(:bits)?$', d)
            if not nm:
                continue
            name = nm.group(1)
            if i == 0:
                base = d[:nm.start()]
            out[name] = norm(base + (nm.group(2) or '') + (nm.group(3) or ''))
    return out


def parse(path):
    """identifier -> (kind, normalized description)"""
    decls = {}
    text = strip_comments(open(path, encoding='utf-8', errors='replace').read())
    lines = []
    for line in text.split('\n'):
        m = re.match(r'^\s*#\s*define\s+(\w+)(\([^)]*\))?', line)
        if m:
            arity = None if m.group(2) is None else len([a for a in m.group(2)[1:-1].split(',')
                                                         if a.strip()])
            decls.setdefault(m.group(1), ('macro', arity))
            continue
        if re.match(r'^\s*#', line):
            continue
        lines.append(line)
    for st in statements('\n'.join(lines)):
        s = norm(st)
        if not s:
            continue
        # aggregates
        for m in re.finditer(r'\b(struct|union|enum)\s+(\w+)?\s*\{(.*)\}', s):
            kind, name, body = m.group(1), m.group(2), m.group(3)
            if kind == 'enum':
                # implicit values count on from the previous enumerator
                base, off = None, -1
                for e in split_top(body, ','):
                    e = norm(e)
                    if not e:
                        continue
                    en, eq, ev = e.partition('=')
                    if eq:
                        base, off = norm(ev), 0
                    else:
                        off += 1
                    decls[en.strip()] = ('enumerator', enum_value(base, off))
            elif name:
                decls[kind + ' ' + name] = (kind, member_entries(body))
        if s.startswith('typedef'):
            fm = re.match(r'^typedef(.*)\(\*(\w+)\)(\(.*\))$', s)
            if fm:
                params = ','.join(param_type(p) for p in split_top(fm.group(3)[1:-1], ','))
                decls[fm.group(2)] = ('typedef', norm(fm.group(1)) + '(*)(' + params + ')')
            else:
                nm = re.search(r'(\w+)$', s)
                if nm and '{' not in s:
                    decls[nm.group(1)] = ('typedef', norm(s[len('typedef'):nm.start()]))
            continue
        if re.match(r'^(struct|union|enum)\b[^(]*\{', s):
            continue
        # functions: declarations and inline definitions
        fm = re.match(r'^(.*?)\b(\w+)\s*\((.*)\)\s*(\{\})?$', s)
        if fm and not re.match(r'^(struct|union|enum)\s+\w+$', fm.group(1).strip()) \
                and fm.group(1).strip():
            ret = norm(re.sub(r'\b(static|inline|extern|__always_inline|__unused|'
                              r'__attribute__\(\(.*?\)\)|__syscall|__cold|__noreturn|'
                              r'__must_check)\b', '', fm.group(1)))
            params = ','.join(param_type(p) for p in split_top(fm.group(3), ','))
            decls[fm.group(2)] = ('function', ret + '(' + params + ')')
            continue
        # extern variables
        vm = re.match(r'^extern\s+(.*?)\b(\w+)(\[[^\]]*\])?$', s)
        if vm:
            decls[vm.group(2)] = ('variable', norm(vm.group(1)))
    return decls


def sof_changed(sof, rev, rel):
    try:
        r = subprocess.run(['git', '-C', sof, 'diff', '--numstat', rev, '--', rel],
                           capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return r.stdout.strip()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--sof', default=os.environ.get('SOF_SRC_DIR'),
                    help='SOF source tree (default: $SOF_SRC_DIR)')
    ap.add_argument('-v', '--verbose', action='store_true',
                    help='also list what each copy drops from SOF')
    args = ap.parse_args()
    if not args.sof or not os.path.isdir(os.path.join(args.sof, 'src', 'include')):
        ap.error('SOF source tree not found, use --sof or SOF_SRC_DIR')

    errors = notices = 0
    for root, _, files in sorted(os.walk(COPIES)):
        for f in sorted(files):
            if not f.endswith('.h'):
                continue
            copy = os.path.join(root, f)
            name = os.path.relpath(copy, COPIES)
            raw = open(copy, encoding='utf-8').read()
            head = raw[:2000]
            allowed = set()
            for am in TB_ONLY.finditer(raw):
                allowed.update(x for x in re.split(r'[\s,]+', am.group(1)) if x)
            pm = PROV.search(head)
            if not pm:
                print(f'{name}: no provenance comment')
                errors += 1
                continue
            rel = pm.group(1)
            rm = PROV_REV.search(head)
            orig = os.path.join(args.sof, rel)
            if not os.path.isfile(orig):
                print(f'{name}: {rel} no longer exists in SOF')
                errors += 1
                continue
            mine, theirs = parse(copy), parse(orig)
            problems = []
            for ident, (kind, desc) in sorted(mine.items()):
                if ident.split(' ')[-1] in allowed or ident.startswith('__') and kind == 'macro':
                    continue
                if ident in theirs:
                    tkind, tdesc = theirs[ident]
                else:
                    other = elsewhere_in_sof(args.sof, ident, kind)
                    if not other:
                        problems.append(f'{kind} {ident} is not in SOF')
                        continue
                    if args.verbose:
                        print(f'{name}: {ident} is from SOF {other[0]}')
                    tkind, tdesc = other[1]
                if kind in ('struct', 'union'):
                    for mem, mt in desc.items():
                        if f'{ident.split(" ")[-1]}.{mem}' in allowed:
                            continue
                        if mem not in tdesc:
                            problems.append(f'{ident}.{mem} is not in SOF')
                        elif mt != tdesc[mem]:
                            problems.append(f'{ident}.{mem}: "{mt}" in the copy, '
                                            f'"{tdesc[mem]}" in SOF')
                elif kind == 'macro':
                    if tkind == 'macro' and desc != tdesc and None not in (desc, tdesc):
                        problems.append(f'macro {ident} takes {desc} arguments, {tdesc} in SOF')
                elif kind != tkind and {kind, tkind} != {'function', 'macro'}:
                    problems.append(f'{ident} is a {kind} in the copy, a {tkind} in SOF')
                elif kind in ('function', 'typedef', 'variable') and desc != tdesc:
                    problems.append(f'{kind} {ident}: "{desc}" in the copy, "{tdesc}" in SOF')
                elif kind == 'enumerator' and desc != tdesc:
                    problems.append(f'{ident} = {desc} in the copy, {tdesc} in SOF')
            for p in problems:
                print(f'{name}: {p}')
            errors += len(problems)
            if rm:
                changed = sof_changed(args.sof, rm.group(1), rel)
                if changed:
                    a, d, _ = changed.split('\t', 2)
                    print(f'{name}: notice: {rel} changed in SOF since {rm.group(1)} '
                          f'(+{a} -{d}), review and bump the revision')
                    notices += 1
            if args.verbose:
                dropped = sorted(i for i in theirs if i not in mine)
                if dropped:
                    print(f'{name}: drops {len(dropped)}: {" ".join(dropped)}')
    print(f'api copies: {errors} error(s), {notices} notice(s)')
    return 1 if errors else 0


if __name__ == '__main__':
    sys.exit(main())
