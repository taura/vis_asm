"""
vis_asm: Visualize the control-flow graph (CFG) of a function in an
assembly file.

Given an assembly file produced by Go (``go tool objdump -gnu``), Julia,
OCaml (``ocamlopt -S``), Rust (``rustc --emit asm``), C/C++ (``-S``),
NVIDIA PTX (e.g. ``clang --offload-device-only -S``), or NVIDIA SASS
(``cuobjdump -sass``), and the function
name as it appears in the source code, ``vis_asm`` writes a DOT file and
renders an SVG showing the CFG of that function.

Usage in a Jupyter notebook::

    from vis_asm import vis_asm_fun, vis_asm_file
    vis_asm_fun("go/template.s", "Collatz")   # one function
    vis_asm_file("go/template.s")             # every function in the file
"""

import re
import shutil
import subprocess
from pathlib import Path


# ---------------------------------------------------------------------------
# Regexes shared across formats
# ---------------------------------------------------------------------------

# x86 jump mnemonic followed by its target.  Any mnemonic starting with "j"
# (e.g. j, jmp, jmpq, je, jne, jae, jbe, jg, jge, jl, jle, jp, jnp, ...)
_X86_JUMP_RE = re.compile(r'^\s*(j[a-z]+)\s+(.+?)\s*$', re.IGNORECASE)

# AArch64 conditional branch: b.<cond> <target>   (e.g. b.eq, b.ne, b.ls, ...)
_ARM_BCOND_RE = re.compile(r'^\s*(b\.[a-z]+)\s+(.+?)\s*$', re.IGNORECASE)

# The same without the dot (b<cond>, e.g. bne, ble), the legacy spelling
# GCC emits.  The condition list is explicit so bl, br, bic, ... never match.
_ARM_BCOND_NODOT_RE = re.compile(
    r'^\s*(b(?:eq|ne|cs|hs|cc|lo|mi|pl|vs|vc|hi|ls|ge|lt|gt|le|al|nv))'
    r'\s+(.+?)\s*$', re.IGNORECASE)

# AArch64 unconditional branch: b <target>  (must not match bl, br, bic, ...)
_ARM_B_RE = re.compile(r'^\s*b\s+(.+?)\s*$', re.IGNORECASE)

# AArch64 compare-and-branch: cbz/cbnz <reg>, <target>
_ARM_CBZ_RE = re.compile(
    r'^\s*(cbn?z)\s+\S+\s*,\s*(.+?)\s*$', re.IGNORECASE)

# AArch64 test-bit-and-branch: tbz/tbnz <reg>, #<imm>, <target>
_ARM_TBZ_RE = re.compile(
    r'^\s*(tbn?z)\s+\S+\s*,\s*\S+\s*,\s*(.+?)\s*$', re.IGNORECASE)

# AArch64 indirect branch: br/braa/brab/braaz/brabz <reg> — ends a block but
# has no statically resolvable target.
_ARM_BR_RE = re.compile(r'^\s*(br|braa|brab|braaz|brabz)\s+\S+', re.IGNORECASE)

# Return mnemonic: x86 retq/ret, AArch64 ret (optionally with link register),
# NVIDIA PTX ret/exit (unpredicated only; ``@%p ret`` does not end a path).
_RET_RE = re.compile(r'^\s*(retq|ret|eret|exit)\b', re.IGNORECASE)

# NVIDIA PTX branch: [@[!]%p] bra[.uni] <target>
_PTX_BRA_RE = re.compile(r'^\s*(@!?%\w+\s+)?bra(?:\.uni)?\s+([^\s;]+)\s*;?\s*$')

# NVIDIA PTX function header: [.visible|.weak] (.func|.entry) [(retval)] name
_PTX_FUNC_RE = re.compile(
    r'^(?:\.(?:visible|weak)\s+)?\.(?:func|entry)\s+(?:\([^)]*\)\s*)?([\w$]+)')

# NVIDIA SASS (``cuobjdump -sass``): function header and instruction line
#   "        /*0040*/   @!P0 BRA 0x910 ;   /* 0x0000000800288947 */"
# (each instruction is followed by a line holding only the rest of its
# encoding, which the instruction regex does not match).
_SASS_FUNC_RE = re.compile(r'^\s*Function\s*:\s*(\S+)')
_SASS_INSN_RE = re.compile(
    r'^\s*/\*([0-9a-fA-F]+)\*/\s+(.*?)\s*;?\s*(?:/\*[^*]*\*/)?\s*$')
# SASS branch: [@[!]P|UP] BRA[.mods] [cond-operand,] 0xTARGET
_SASS_BRA_RE = re.compile(
    r'^(@!?U?P\w*\s+)?BRA(\.[\w.]+)?\s+(?:([^,]+),\s*)?(0x[0-9a-fA-F]+)\s*$')
# SASS predicated exit (``@!P0 EXIT``): leaves the kernel for some threads,
# so it ends a block with a fall-through edge.
_SASS_PRED_EXIT_RE = re.compile(r'^@!?U?P\w*\s+(EXIT|RET)\b')

# Go's objdump line: "  src:line<TAB>0xaddr<TAB>bytes<TAB>INSTR<TAB>// gnu"
_GO_INSN_RE = re.compile(r'^\s+\S+\s+(0x[0-9a-f]+)\s+[0-9a-f]+\s+(.+?)\s*$')
_GO_TEXT_RE = re.compile(r'^TEXT\s+(.+?)\(SB\)')

# A GAS label at column 0, possibly followed by more content on the same
# line (an instruction or trailing comment).  OCaml's amd64/arm backends
# emit ``LABEL:<TAB>INSN`` for out-of-line code, so we capture both the
# label and the rest of the line.
_GAS_LABEL_RE = re.compile(r'^([A-Za-z_.$][\w.$]*):(.*)$')

# ANSI SGR escape sequences (Julia's `code_native` colourises its output by
# default; stripping these lets us parse such files unchanged).
_ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')


# ---------------------------------------------------------------------------
# Format detection
# ---------------------------------------------------------------------------

# OCaml's ocamlopt emits ``caml<ModuleName>.<symbol>``; the module name is
# the source file's basename with its first letter capitalised.
_OCAML_PREFIX_RE = re.compile(r'^(caml[A-Z][A-Za-z0-9_]*)\.')


def _detect_format(lines):
    for line in lines[:400]:
        if _SASS_FUNC_RE.match(line) or re.match(r'^\s*code for sm_', line):
            return 'sass'
        if line.startswith('TEXT '):
            return 'go'
        if _OCAML_PREFIX_RE.match(line):
            return 'ocaml'
        if re.match(r'^julia_\w+_\d+:', line):
            return 'julia'
        if re.match(r'^\.target\s+sm_', line):
            return 'ptx'
    return 'gas'  # rust / generic GAS


def _ocaml_module_prefix(lines):
    """Return the ``caml<ModuleName>`` prefix used in this OCaml asm file."""
    for line in lines[:400]:
        m = _OCAML_PREFIX_RE.match(line)
        if m:
            return m.group(1)
    return 'camlTemplate'


# ---------------------------------------------------------------------------
# Function location
# ---------------------------------------------------------------------------

def _find_go_function(lines, fun_name):
    """Return (start, end, label) for a Go function, or (None, None, None)."""
    for i, line in enumerate(lines):
        m = _GO_TEXT_RE.match(line)
        if not m:
            continue
        full = m.group(1)
        short = full.rsplit('.', 1)[-1]
        if short == fun_name or full == fun_name:
            end = len(lines)
            for j in range(i + 1, len(lines)):
                if lines[j].startswith('TEXT '):
                    end = j
                    break
            return i, end, full
    return None, None, None


_DEMANGLE_CACHE = {}


def _demangled_name(symbol):
    """The name part of the demangled ``symbol`` (``chase<1>`` for
    ``_Z5chaseILi1EEvPKlS1_lPl``, i.e. without the return type and the
    parameter list), using ``c++filt``.  ``None`` if it cannot be demangled."""
    if symbol in _DEMANGLE_CACHE:
        return _DEMANGLE_CACHE[symbol]
    name = None
    if symbol.startswith('_Z') and shutil.which('c++filt') is not None:
        r = subprocess.run(['c++filt', symbol], capture_output=True, text=True)
        dem = r.stdout.strip()
        if r.returncode == 0 and dem and dem != symbol:
            # cut the parameter list at the first top-level '(' and the
            # return type at the last top-level space
            depth, cut, last_space = 0, len(dem), -1
            for k, ch in enumerate(dem):
                if ch == '<':
                    depth += 1
                elif ch == '>':
                    depth -= 1
                elif depth == 0 and ch == '(':
                    cut = k
                    break
                elif depth == 0 and ch == ' ':
                    last_space = k
            name = dem[last_space + 1:cut] if last_space < cut else dem[:cut]
    _DEMANGLE_CACHE[symbol] = name
    return name


def _mangled_name_matches(symbol, fun_name):
    """True if PTX/SASS ``symbol`` (often an Itanium-mangled C++ name such as
    ``_Z10sum_kernelPllS_``) is ``fun_name``: either exactly, or its first
    identifier after ``_Z`` / ``_ZN`` is ``fun_name``, or (when ``fun_name``
    has ``<`` or ``::``, e.g. ``chase<1>``) its demangled name is ``fun_name``."""
    if symbol == fun_name:
        return True
    if '<' in fun_name or '::' in fun_name:
        # a template instance (``chase<1>``) or a qualified name: compare
        # with the demangled name, ignoring spaces
        dem = _demangled_name(symbol)
        return dem is not None and dem.replace(' ', '') == fun_name.replace(' ', '')
    m = re.match(r'^_ZN?(\d+)', symbol)
    if not m:
        return False
    n = int(m.group(1))
    begin = m.end()
    return symbol[begin:begin + n] == fun_name


def _find_sass_function(lines, fun_name):
    """Return (start, end, label) for a SASS function: the lines after its
    ``Function :`` header up to the next header (or ``.....`` padding)."""
    for i, line in enumerate(lines):
        m = _SASS_FUNC_RE.match(line)
        if not m or not _mangled_name_matches(m.group(1), fun_name):
            continue
        end = len(lines)
        for j in range(i + 1, len(lines)):
            if (_SASS_FUNC_RE.match(lines[j]) or lines[j].strip().startswith('.....')
                    or lines[j].startswith('Fatbin ')):
                end = j
                break
        return i + 1, end, m.group(1)
    return None, None, None


def _find_ptx_function(lines, fun_name):
    """Return (start, end, label) for a PTX function: the lines between
    the ``{`` after its header and the matching ``}`` at column 0."""
    for i, line in enumerate(lines):
        m = _PTX_FUNC_RE.match(line)
        if not m or not _mangled_name_matches(m.group(1), fun_name):
            continue
        # skip a forward declaration (the header followed by ``;`` rather
        # than ``{``), which PTX emits at the top of the file
        start = i
        while (start < len(lines) and lines[start] != '{'
               and not lines[start].rstrip().endswith(';')):
            start += 1
        if start >= len(lines) or lines[start] != '{':
            continue
        end = start + 1
        while end < len(lines) and lines[end] != '}':
            end += 1
        return start + 1, end, m.group(1)
    return None, None, None


def _find_gas_function(lines, fun_name, fmt):
    """Return (start, end, label) for a GAS-style function."""
    if fmt == 'ocaml':
        prefix = _ocaml_module_prefix(lines)
        patterns = [re.compile(
            r'^(' + re.escape(prefix) + r'\.' + re.escape(fun_name) + r'_\d+):')]
    elif fmt == 'julia':
        patterns = [re.compile(r'^(julia_' + re.escape(fun_name) + r'_\d+):')]
    else:
        patterns = [re.compile(r'^(' + re.escape(fun_name) + r'):')]

    size_re_tpl = r'^\s*\.size\s+{}\b'
    end_label_re = re.compile(r'^\.Lfunc_end\d+:')
    for pat in patterns:
        for i, line in enumerate(lines):
            m = pat.match(line)
            if not m:
                continue
            label = m.group(1)
            size_re = re.compile(size_re_tpl.format(re.escape(label)))
            end = len(lines)
            for j in range(i + 1, len(lines)):
                # Stop before the closing marker label or .size directive.
                if end_label_re.match(lines[j]) or size_re.match(lines[j]):
                    end = j
                    break
            return i, end, label
    return None, None, None


# ---------------------------------------------------------------------------
# Parsing into a stream of ('label', name) / ('insn', addr, text) items
# ---------------------------------------------------------------------------

_ARM_PC_REL_RE = re.compile(r'\.\+0x[0-9a-fA-F]+')


def _resolve_arm_pc_rel(text, addr_hex):
    """In a Go ARM ``//`` instruction, replace ``.+0xHEX`` with the absolute
    target address (as ``0xHEX``).  ``0xHEX`` is a signed 64-bit offset.
    """
    base = int(addr_hex, 16)

    def repl(m):
        off = int(m.group(0)[2:], 16)
        if off >= 0x8000000000000000:
            off -= 0x10000000000000000
        return '0x{:x}'.format(base + off)

    return _ARM_PC_REL_RE.sub(repl, text)


def _parse_go_items(fun_lines):
    """Parse Go function lines.

    Go's objdump output has no source-level labels; instead each instruction
    carries an address.  We synthesise labels by treating every hex jump
    target (and the function entry) as a label.
    """
    insns = []  # list of (addr, text)
    # Strip a trailing relocation comment like "[1:5]R_CALL:runtime.foo".
    reloc_tail = re.compile(r'\s*\[\d+:\d+\]R_\S+.*$')
    for line in fun_lines:
        m = _GO_INSN_RE.match(line)
        if not m:
            continue
        addr, rest = m.group(1), m.group(2)
        # Use the native (GNU/AT&T or AArch64) instruction after "//", which
        # objdump emits as a translation of Go's Plan 9 form.  Falling back
        # to the Plan 9 form if no "//" is present.  Also resolves tail-call
        # jumps to their target addresses (Plan 9 names them symbolically).
        if '//' in rest:
            text = rest.split('//', 1)[1]
        else:
            text = rest
        text = reloc_tail.sub('', text).strip()
        # On ARM Go objdump, branch targets are written PC-relative as
        # ``.+0xHEX``; rewrite them to absolute hex so downstream code
        # treats them like x86 absolute targets.
        text = _resolve_arm_pc_rel(text, addr)
        insns.append((addr, text))

    return _items_from_addr_insns(insns)


def _items_from_addr_insns(insns):
    """Turn (addr, text) pairs into items, emitting a label at the function
    entry and at every address that a branch targets."""
    if not insns:
        return []

    func_addrs = {a for a, _ in insns}
    targets = set()
    for _, text in insns:
        jinfo = _get_jump(text)
        if jinfo is None:
            continue
        tok = jinfo[1]
        if tok.startswith('0x') and tok in func_addrs:
            targets.add(tok)
    targets.add(insns[0][0])  # function entry is always a leader

    items = []
    for addr, text in insns:
        if addr in targets:
            items.append(('label', addr))
        items.append(('insn', addr, text))
    return items


def _parse_sass_items(fun_lines):
    """Parse SASS function lines (``cuobjdump -sass``).

    Like Go, SASS has no labels: addresses (normalised to ``0x<hex>``) of the
    entry and of branch targets become labels.  The trailing ``BRA`` to
    itself and ``NOP`` padding after the final ``EXIT`` are dropped.
    """
    insns = []
    for line in fun_lines:
        m = _SASS_INSN_RE.match(line)
        if not m:
            continue
        addr = '0x{:x}'.format(int(m.group(1), 16))
        text = m.group(2).strip()
        mb = _SASS_BRA_RE.match(text)
        if mb:  # normalise the target the same way as addresses
            tgt = '0x{:x}'.format(int(mb.group(4), 16))
            text = text[:mb.start(4)] + tgt + text[mb.end(4):]
        insns.append((addr, text))
    while insns:
        addr, text = insns[-1]
        mb = _SASS_BRA_RE.match(text)
        if text == 'NOP' or (mb and not mb.group(1) and mb.group(4) == addr):
            insns.pop()
        else:
            break
    return _items_from_addr_insns(insns)


_TRAIL_SLASH_COMMENT = re.compile(r'\s*//.*$')
_TRAIL_HASH_COMMENT = re.compile(r'\s+#(?:\s.*)?$')
_TRAIL_SEMI_COMMENT = re.compile(r'\s+;.*$')


def _parse_gas_items(fun_lines):
    """Parse GAS-style function lines.  Skip directives, keep labels & insns."""
    items = []
    for line in fun_lines:
        s = line.rstrip()
        if not s.strip():
            continue
        stripped = s.lstrip()
        # Full-line comments: '#' / ';' / '//' at column 0.
        if (stripped.startswith('#') or stripped.startswith(';')
                or stripped.startswith('//')):
            continue
        # PTX call sequences are wrapped in ``{ // callseq`` ... ``}``.
        if stripped.startswith('{') or stripped.startswith('}'):
            continue
        # A leading label at column 0 may be followed on the same line by
        # an instruction (OCaml does this for out-of-line code).  Emit the
        # label, then fall through to parse the rest of the line.
        m = _GAS_LABEL_RE.match(s)
        if m:
            items.append(('label', m.group(1)))
            s = m.group(2)
            stripped = s.lstrip()
            if not stripped:
                continue
            if (stripped.startswith('#') or stripped.startswith(';')
                    or stripped.startswith('//')):
                continue
        if stripped.startswith('.'):
            continue  # directive
        # Strip trailing comments.  AArch64 uses '#' to introduce immediates
        # (e.g. "[sp, #-16]", "add x0, x8, #123"), so we only treat '#' as a
        # comment marker when preceded by whitespace AND followed by either
        # whitespace or end-of-line — never when glued to its operand.
        text = _TRAIL_SLASH_COMMENT.sub('', stripped)
        text = _TRAIL_HASH_COMMENT.sub('', text)
        text = _TRAIL_SEMI_COMMENT.sub('', text)
        text = text.rstrip().rstrip(';').rstrip()  # PTX ends insns with ';'
        if text:
            items.append(('insn', None, text))
    return items


# ---------------------------------------------------------------------------
# Block construction
# ---------------------------------------------------------------------------

def _ends_block(instr):
    """True if ``instr`` is a control-transfer that ends a basic block:
    any jump (conditional or unconditional) or a return."""
    if instr is None:
        return False
    if _RET_RE.match(instr):
        return True
    if _ARM_BR_RE.match(instr):
        return True
    if _SASS_PRED_EXIT_RE.match(instr):
        return True
    return _get_jump(instr) is not None


def _build_blocks(items):
    """Group items into basic blocks.

    A block starts at every label.  In addition, the instruction immediately
    following a jump/return starts a new block even if no source-level label
    precedes it (compilers sometimes omit such labels for fall-throughs).
    Consecutive labels with no instructions between them collapse into a
    single block whose ``aliases`` list all of them.
    """
    blocks = []
    current = None
    synth_counter = [0]

    def new_block(name, synthetic=False):
        blk = {
            'id': name,
            'aliases': [name],
            'instrs': [],
            'last_insn': None,
            'synthetic': synthetic,
        }
        blocks.append(blk)
        return blk

    for item in items:
        if item[0] == 'label':
            name = item[1]
            if current is not None and not current['instrs']:
                current['aliases'].append(name)
                current['synthetic'] = False
                if current['id'].startswith('__bb_synth_'):
                    current['id'] = name
            else:
                current = new_block(name)
        else:  # ('insn', addr, text)
            _, addr, text = item
            if current is None:
                current = new_block(addr if addr is not None else '_entry')
            elif _ends_block(current['last_insn']):
                if addr is not None:
                    current = new_block(addr)
                else:
                    synth_counter[0] += 1
                    current = new_block(
                        '__bb_synth_{}'.format(synth_counter[0]),
                        synthetic=True,
                    )
            current['instrs'].append(text)
            current['last_insn'] = text
    # Drop trailing labels with no instructions (e.g. GCC's ``.LFE0:``
    # end-of-function marker), which would otherwise show up as empty boxes.
    while blocks and not blocks[-1]['instrs']:
        blocks.pop()
    return blocks


# ---------------------------------------------------------------------------
# Edge construction
# ---------------------------------------------------------------------------

def _is_return(instr):
    return instr is not None and _RET_RE.match(instr) is not None


def _get_jump(instr):
    """Return (is_conditional, target) if ``instr`` is a direct branch.

    Recognises x86 jumps (jmp/jcc) as well as AArch64 ``b``, ``b.<cond>``,
    ``cbz``/``cbnz`` and ``tbz``/``tbnz``.  Returns ``None`` for calls
    (``call``/``bl``), indirect branches (``br``) and non-branches.
    """
    if instr is None:
        return None
    m = _SASS_BRA_RE.match(instr)
    if m:
        # conditional if predicated (``@P0 BRA``), or with a condition
        # operand / modifier such as ``BRA.DIV UR4, 0x...``
        is_cond = bool(m.group(1) or m.group(3) or m.group(2))
        return (is_cond, m.group(4))
    m = _PTX_BRA_RE.match(instr)
    if m:
        return (m.group(1) is not None, m.group(2))
    m = _X86_JUMP_RE.match(instr)
    if m:
        mnemonic = m.group(1).lower()
        target = m.group(2).split(None, 1)[0].rstrip(',')
        is_uncond = mnemonic in ('jmp', 'jmpq')
        return (not is_uncond, target)
    m = _ARM_BCOND_RE.match(instr) or _ARM_BCOND_NODOT_RE.match(instr)
    if m:
        target = m.group(2).split(None, 1)[0].rstrip(',')
        return (True, target)
    m = _ARM_CBZ_RE.match(instr)
    if m:
        target = m.group(2).split(None, 1)[0].rstrip(',')
        return (True, target)
    m = _ARM_TBZ_RE.match(instr)
    if m:
        target = m.group(2).split(None, 1)[0].rstrip(',')
        return (True, target)
    m = _ARM_B_RE.match(instr)
    if m:
        target = m.group(1).split(None, 1)[0].rstrip(',')
        return (False, target)
    return None


def _build_edges(blocks):
    """Return a list of (src_id, dst_id, edge_label)."""
    alias_to_id = {}
    for b in blocks:
        for a in b['aliases']:
            alias_to_id[a] = b['id']

    edges = []
    for i, b in enumerate(blocks):
        last = b['last_insn']
        if _is_return(last):
            continue
        if last is not None and _ARM_BR_RE.match(last):
            continue  # indirect branch: no statically resolvable target
        if last is not None and _SASS_PRED_EXIT_RE.match(last):
            if i + 1 < len(blocks):  # threads that did not exit go on
                edges.append((b['id'], blocks[i + 1]['id'], 'F'))
            continue
        jinfo = _get_jump(last)
        if jinfo is None:
            if i + 1 < len(blocks):
                edges.append((b['id'], blocks[i + 1]['id'], None))
            continue
        is_cond, target = jinfo
        dst = alias_to_id.get(target)
        if dst is not None:
            edges.append((b['id'], dst, 'T' if is_cond else None))
        # else: jump leaves the function (tail call / external) — no edge
        if is_cond and i + 1 < len(blocks):
            edges.append((b['id'], blocks[i + 1]['id'], 'F'))
    return edges


# ---------------------------------------------------------------------------
# DOT emission
# ---------------------------------------------------------------------------

def _safe_id(name):
    return '"' + name.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _escape(s):
    # Escape for DOT string labels: backslash, quote, and the literal
    # characters that DOT treats specially in record labels.
    return (s.replace('\\', '\\\\')
             .replace('"', '\\"')
             .replace('<', '\\<')
             .replace('>', '\\>')
             .replace('|', '\\|')
             .replace('{', '\\{')
             .replace('}', '\\}'))


def _emit_block(b, prefix=''):
    parts = []
    if not b.get('synthetic'):
        for alias in b['aliases']:
            parts.append(_escape(alias) + ':')
    for ins in b['instrs']:
        parts.append(_escape(ins))
    # Join with the DOT left-justified-newline separator `\l`.  Each part
    # is already escaped, so we splice the literal two-char `\l` in here
    # unescaped.
    label = '\\l'.join(parts)
    if parts:
        label += '\\l'
    return '{nid} [label="{lab}"];'.format(
        nid=_safe_id(prefix + b['id']), lab=label,
    )


def _emit_edge(src, dst, lab, prefix=''):
    s = _safe_id(prefix + src)
    d = _safe_id(prefix + dst)
    if src == dst:
        # Self loop (a single-block loop).  By default dot draws it as a
        # tiny arc beside the box; leave from the bottom-right corner and
        # re-enter at the top-right corner so it reads as "go back up".
        s += ':se'
        d += ':ne'
    if lab:
        return '{} -> {} [label={}];'.format(s, d, _safe_id(lab))
    return '{} -> {};'.format(s, d)


def _write_dot(blocks, edges, dot_path, title=''):
    out = []
    out.append('digraph CFG {')
    if title:
        out.append('  label=' + _safe_id(title) + ';')
        out.append('  labelloc=t;')
    out.append('  node [shape=box, fontname="monospace", fontsize=10];')
    out.append('  edge [fontname="monospace", fontsize=10];')
    for b in blocks:
        out.append('  ' + _emit_block(b))
    for src, dst, lab in edges:
        out.append('  ' + _emit_edge(src, dst, lab))
    out.append('}')
    Path(dot_path).write_text('\n'.join(out) + '\n')


def _write_dot_multi(funs, dot_path, title=''):
    """Write a single DOT with every function as its own cluster.

    ``funs`` is a list of ``(name, blocks, edges, label)``.  Each function's
    node ids are namespaced with ``f<i>_`` so labels can repeat freely
    across functions without colliding.
    """
    out = []
    out.append('digraph CFG {')
    if title:
        out.append('  label=' + _safe_id(title) + ';')
        out.append('  labelloc=t;')
    out.append('  node [shape=box, fontname="monospace", fontsize=10];')
    out.append('  edge [fontname="monospace", fontsize=10];')
    for i, (name, blocks, edges, label) in enumerate(funs):
        prefix = 'f{}_'.format(i)
        out.append('  subgraph cluster_{} {{'.format(i))
        out.append('    label=' + _safe_id(label or name) + ';')
        out.append('    labelloc=t;')
        out.append('    style=rounded;')
        for b in blocks:
            out.append('    ' + _emit_block(b, prefix=prefix))
        for src, dst, lab in edges:
            out.append('    ' + _emit_edge(src, dst, lab, prefix=prefix))
        out.append('  }')
    out.append('}')
    Path(dot_path).write_text('\n'.join(out) + '\n')


def _render_svg(dot_path, svg_path):
    if shutil.which('dot') is None:
        raise RuntimeError("graphviz 'dot' not found in PATH")
    subprocess.run(
        ['dot', '-Tsvg', str(dot_path), '-o', str(svg_path)],
        check=True,
    )


def _svg_result(svg_path):
    try:
        from IPython.display import SVG  # type: ignore
        return SVG(filename=str(svg_path))
    except ImportError:
        return str(svg_path)


# ---------------------------------------------------------------------------
# Function enumeration (used by vis_asm_file)
# ---------------------------------------------------------------------------

def _list_functions(lines, fmt):
    """Return source-level function names found in ``lines``, in file order.

    The names returned are exactly those that can be passed to
    ``vis_asm_fun`` for this file (i.e. source-level names for Go / OCaml /
    Julia, and the symbol as it appears at column 0 for generic GAS / Rust).
    """
    names = []
    seen = set()
    if fmt == 'go':
        for line in lines:
            m = _GO_TEXT_RE.match(line)
            if not m:
                continue
            full = m.group(1)
            short = full.rsplit('.', 1)[-1]
            if short not in seen:
                seen.add(short)
                names.append(short)
    elif fmt == 'ocaml':
        prefix = _ocaml_module_prefix(lines)
        pat = re.compile(
            r'^' + re.escape(prefix) + r'\.([A-Za-z_][A-Za-z0-9_]*)_\d+:')
        for line in lines:
            m = pat.match(line)
            if m and m.group(1) not in seen:
                seen.add(m.group(1))
                names.append(m.group(1))
    elif fmt == 'julia':
        pat = re.compile(r'^julia_([A-Za-z_][A-Za-z0-9_]*)_\d+:')
        for line in lines:
            m = pat.match(line)
            if m and m.group(1) not in seen:
                seen.add(m.group(1))
                names.append(m.group(1))
    elif fmt == 'sass':
        for line in lines:
            m = _SASS_FUNC_RE.match(line)
            if m and m.group(1) not in seen:
                seen.add(m.group(1))
                names.append(m.group(1))
    elif fmt == 'ptx':
        for line in lines:
            m = _PTX_FUNC_RE.match(line)
            if m and m.group(1) not in seen:
                seen.add(m.group(1))
                names.append(m.group(1))
    else:
        # GAS / Rust: trust ``.type <name>, @function`` directives.
        type_pat = re.compile(
            r'^\s*\.type\s+([^\s,]+)\s*,\s*[@%]function\b')
        for line in lines:
            m = type_pat.match(line)
            if m and m.group(1) not in seen:
                seen.add(m.group(1))
                names.append(m.group(1))
    return names


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

def _read_asm(a_asm):
    lines = Path(a_asm).read_text().splitlines(keepends=False)
    lines = [_ANSI_RE.sub('', line) for line in lines]
    return lines, _detect_format(lines)


def _analyze(lines, fmt, fun_name, src=None):
    """Locate ``fun_name`` in ``lines`` and return (blocks, edges, label)."""
    if fmt == 'go':
        start, end, label = _find_go_function(lines, fun_name)
    elif fmt == 'ptx':
        start, end, label = _find_ptx_function(lines, fun_name)
    elif fmt == 'sass':
        start, end, label = _find_sass_function(lines, fun_name)
    else:
        start, end, label = _find_gas_function(lines, fun_name, fmt)
    if start is None:
        raise ValueError(
            "Function {!r} not found in {} (format={})".format(
                fun_name, src if src is not None else '<input>', fmt))
    fun_lines = lines[start:end]
    if fmt == 'go':
        items = _parse_go_items(fun_lines)
    elif fmt == 'sass':
        items = _parse_sass_items(fun_lines)
    else:
        items = _parse_gas_items(fun_lines)
    blocks = _build_blocks(items)
    edges = _build_edges(blocks)
    return blocks, edges, label


def _output_paths(default_stem, output_dir, output):
    """Return (dot_path, svg_path).  ``output`` (``NAME``, ``NAME.svg`` or
    ``NAME.dot``, possibly with directories) gives ``NAME.dot`` and
    ``NAME.svg``; otherwise ``default_stem`` (a Path) is used, moved into
    ``output_dir`` if given.  Missing parent directories are created."""
    if output is not None:
        stem = Path(output)
        if stem.suffix in ('.svg', '.dot'):
            stem = stem.with_suffix('')
    else:
        stem = default_stem
        if output_dir is not None:
            stem = Path(output_dir) / stem.name
    stem.parent.mkdir(parents=True, exist_ok=True)
    return (stem.parent / (stem.name + '.dot'),
            stem.parent / (stem.name + '.svg'))


def _render_fun(a_asm, fun_name, output_dir=None, output=None):
    a_asm = Path(a_asm)
    lines, fmt = _read_asm(a_asm)
    blocks, edges, label = _analyze(lines, fmt, fun_name, src=a_asm)
    dot_path, svg_path = _output_paths(
        a_asm.parent / "{}_{}".format(a_asm.stem, fun_name), output_dir, output)
    _write_dot(blocks, edges, dot_path, title=label)
    _render_svg(dot_path, svg_path)
    return svg_path


def _render_file(a_asm, output_dir=None, output=None):
    a_asm = Path(a_asm)
    lines, fmt = _read_asm(a_asm)
    names = _list_functions(lines, fmt)
    funs = []
    for name in names:
        blocks, edges, label = _analyze(lines, fmt, name, src=a_asm)
        funs.append((name, blocks, edges, label))
    dot_path, svg_path = _output_paths(
        a_asm.parent / a_asm.stem, output_dir, output)
    _write_dot_multi(funs, dot_path, title=a_asm.stem)
    _render_svg(dot_path, svg_path)
    return svg_path


def vis_asm_fun(a_asm, fun_name, output_dir=None, output=None):
    """Render the CFG of ``fun_name`` from assembly file ``a_asm``.

    Writes ``<stem>_<fun_name>.dot`` and ``<stem>_<fun_name>.svg`` next to
    the assembly file (or in ``output_dir`` if given).  If ``output`` is
    given (``NAME`` or ``NAME.svg``), writes ``NAME.dot`` and ``NAME.svg``
    instead.

    Returns an ``IPython.display.SVG`` instance when IPython is available,
    so the SVG renders inline in a Jupyter notebook.  Otherwise returns the
    path to the SVG file as a string.
    """
    return _svg_result(_render_fun(a_asm, fun_name, output_dir, output))


def vis_asm_file(a_asm, output_dir=None, output=None):
    """Render every function in ``a_asm`` into a single combined CFG.

    Discovers every function defined in the file and emits one DOT file
    (``<stem>.dot``) and one SVG (``<stem>.svg``) in which each function is
    drawn as its own labelled cluster (``NAME.dot`` and ``NAME.svg`` if
    ``output`` is given).

    Returns an ``IPython.display.SVG`` instance when IPython is available,
    so the SVG renders inline in a Jupyter notebook.  Otherwise returns the
    path to the SVG file as a string.
    """
    return _svg_result(_render_file(a_asm, output_dir, output))


# ---------------------------------------------------------------------------
# Command-line interface
# ---------------------------------------------------------------------------

def main(argv=None):
    """CLI entry point: ``vis-asm <asm_file> [<function>] [-o NAME]``.

    If ``<function>`` is omitted, every function in the file is visualized.
    Prints the path of the SVG file written.
    """
    import argparse

    parser = argparse.ArgumentParser(
        prog='vis-asm',
        description='Visualize the control-flow graph of one function '
                    '(or every function) in an assembly file.',
    )
    parser.add_argument(
        'asm_file',
        help='assembly file (Go `objdump -gnu`, OCaml `-S`, Julia, '
             'Rust `--emit asm`, C/C++ `-S`, NVIDIA PTX, or NVIDIA SASS '
             '`cuobjdump -sass`)',
    )
    parser.add_argument(
        'function', nargs='?', default=None,
        help='function name as it appears in the source code; '
             'if omitted, every function in the file is visualized',
    )
    parser.add_argument(
        '-o', '--output', default=None, metavar='NAME',
        help='write NAME.dot and NAME.svg (NAME may end with .svg and '
             'may include directories, which are created if missing; '
             'default: <asm_stem>_<function> next to the assembly file)',
    )
    args = parser.parse_args(argv)

    if args.function is None:
        svg_path = _render_file(args.asm_file, output=args.output)
    else:
        svg_path = _render_fun(args.asm_file, args.function, output=args.output)
    print(svg_path)


if __name__ == '__main__':
    main()
