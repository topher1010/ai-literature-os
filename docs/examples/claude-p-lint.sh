#!/usr/bin/env bash
# claude-p-lint.sh: static check that every unattended `claude -p` call site declares one of the two
# patterns in docs/unattended-claude.md and actually carries that pattern's flags. Never runs a job.
#
#   claude-p-lint.sh DIR_OR_FILE ...   scan these trees (for example your scripts directory)
#   claude-p-lint.sh --self-test       run the built-in good and bad fixtures
#
# Every call site needs, within five lines above it, a comment:
#   claude-p-lint: pattern-z | pattern-r | pattern-r bash | exempt <reason>
#
# pattern-z  --tools "" (empty), --mcp-config <a file named *empty-mcp*>, --strict-mcp-config,
#            --permission-prompts none
# pattern-r  --restricted, --settings, --tools <non-empty list>, --mcp-config, --strict-mcp-config,
#            --permission-prompts none; Bash in --tools only under "pattern-r bash"
# exempt     skipped, but the reason is required (interactive launchers, version probes, ...)
#
# When the argv comes from a named array or constant ("${ARGS[@]}", ...CLAUDE_FLAGS, *CLAUDE_ARGS),
# the lint looks for that name's definition in the scanned files and checks it together with the
# call. A name it cannot find is a finding, so a new argv builder cannot slip past unchecked.
#
# Exit 0 clean, 1 findings. Run it nightly or in CI; a failure means a job drifted from its pattern.
# Detection is heuristic (regular expressions, not a parser). Add a fixture when you add a call style.

set -u
exec python3 -I - "$0" "$@" <<'PY'
import os
import re
import sys
import tempfile
from pathlib import Path

SKIP_DIRS = {".git", "node_modules", "venv", ".venv", "__pycache__", "tests", "fixtures", "logs"}
SKIP_NAME = re.compile(r"\.(bak|pkl|log|json|md|txt|toml|lock|png|jpg|pdf)$|\.bak-")

# Lines that invoke the CLI. A line that only mentions the variable (a test, an echo, a definition)
# is not a call site.
INVOKE = [
    re.compile(r'(^|[|&(;]\s*|\$\(\s*|^\s*if\s+!?\s*)"?\$\{?CLAUDE_BIN\}?"?(\s|$)'),
    re.compile(r'^\s*"\$\{?CLAUDE_BIN\}?"'),
    re.compile(r"\[\s*CLAUDE_BIN\s*,"),
    re.compile(r"\[\s*(find_claude|resolve_claude)\(\)\s*,"),
    re.compile(r"""\[\s*["']claude["']\s*,"""),
    re.compile(r"(^\s*|[|&;]\s*|\$\(\s*)claude\s+(-p|--print)\b"),
    re.compile(r"\b(execFileSync|execFile|spawn|spawnSync)\(\s*[\w.]+\s*,\s*\[\s*['\"](-p|--print)['\"]"),
    re.compile(r"""=\s*\[\s*["'](-p|--print)["']\s*,"""),
]
NOT_A_CALL = [
    re.compile(r"-x\s+\"?\$\{?CLAUDE_BIN"),
    re.compile(r"^\s*(echo|printf|log)\b[^|]*CLAUDE_BIN"),
    re.compile(r"--version"),
    re.compile(r"^\s*(async\s+)?function\b"),
    re.compile(r"^\s*def\b"),
]
# A JS call whose arguments start on the next lines: execFileSync(\n  bin,\n  ['-p', ...]).
# The site is the opening line; the next three lines are joined and matched with INVOKE_JS.
OPENS_CALL = re.compile(r"\b(execFileSync|execFile|spawn|spawnSync)\(\s*$")
INVOKE_JS = INVOKE[6]
MARKER = re.compile(r"claude-p-lint:\s*(pattern-z|pattern-r bash|pattern-r|exempt(?:\s+\S.*)?)")
# Indirection: shell array expansion, JS spread, Python star-args.
INDIRECT = [
    re.compile(r"\"?\$\{(\w+)\[@\]\}\"?"),
    re.compile(r"\.\.\.\s*([A-Za-z_]\w*)"),
    re.compile(r"(?<![\w*])\*\s*([A-Za-z_]\w*)"),
    re.compile(r"\+\s*([A-Z][A-Z0-9_]*)\b"),
]


def docstring_mask(path, lines):
    """For Python files, True for lines inside a triple-quoted string (a mention, not a call)."""
    mask = [False] * len(lines)
    if path.suffix != ".py":
        return mask
    inside = False
    for i, line in enumerate(lines):
        count = line.count('"""') + line.count("'''")
        mask[i] = inside or count > 0
        if count % 2:
            inside = not inside
    return mask


def is_comment(line):
    s = line.strip()
    return s.startswith("#") or s.startswith("//") or s.startswith("*")


def source_files(roots):
    for root in roots:
        root = Path(root)
        if root.is_file():
            yield root
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for name in filenames:
                if not SKIP_NAME.search(name):
                    yield Path(dirpath) / name


def read(path):
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None


def call_expression(lines, i):
    """The call's own text: shell continuation lines or the bracketed Python/JS expression."""
    out, depth, j = [], 0, i
    while j < len(lines) and j < i + 40:
        line = lines[j]
        if is_comment(line):
            j += 1
            continue
        out.append(line)
        depth += sum(line.count(c) for c in "([{") - sum(line.count(c) for c in ")]}")
        tail = line.rstrip()
        if not tail.endswith("\\") and not tail.endswith(",") and depth <= 0:
            break
        j += 1
    return "\n".join(out)


def definition(name, texts):
    """Text that fills `name`: a shell array, a mapfile builder function, or a JS/Python list."""
    for text in texts:
        m = re.search(rf"mapfile -t {name} < <\(\s*(\w+)", text)
        if m:
            fn = m.group(1)
            for t in texts:
                d = re.search(rf"^{fn}\(\)\s*\{{\n.*?^\}}", t, re.M | re.S)
                if d:
                    return d.group(0)
        for pat in (rf"^\s*(?:local\s+|declare\s+-a\s+)?{name}=\((.*?)\)\s*$",
                    rf"\b(?:const|let|var)\s+{name}\s*=\s*\[(.*?)\]\s*;",
                    rf"^\s*{name}\s*(?::[^=]*)?=\s*\[(.*?)\]\s*$"):
            d = re.search(pat, text, re.M | re.S)
            if d:
                return d.group(0)
    return None


def has_flag_value(text, flag, value_re):
    """flag followed by a value, in shell (--flag value) or list ('--flag', 'value') form."""
    return re.search(re.escape(flag) + r"""["']?\s*,?\s*\\?\s*""" + value_re, text) is not None


def check_z(text):
    problems = []
    if not re.search(r"""--tools["']?\s*,?\s*\\?\s*(""|'')""", text) and not re.search(r"--tools=(\s|$|\"\"|'')", text):
        problems.append('--tools is not followed by an empty value')
    if re.search(r"--allowedTools", text):
        problems.append("--allowedTools only adds allow rules; it does not remove tools (use --tools)")
    if not has_flag_value(text, "--mcp-config", r"""["']?[^\s"',]*(?i:empty[-_]mcp)"""):
        problems.append("--mcp-config does not name an empty-mcp file")
    if "--strict-mcp-config" not in text:
        problems.append("--strict-mcp-config missing")
    if not has_flag_value(text, "--permission-prompts", r"""["']?none\b"""):
        problems.append("--permission-prompts none missing")
    return problems


def check_r(text, marker):
    problems = [f"{f} missing" for f in ("--restricted", "--settings", "--mcp-config", "--strict-mcp-config")
                if f not in text]
    if not has_flag_value(text, "--permission-prompts", r"""["']?none\b"""):
        problems.append("--permission-prompts none missing")
    m = (re.search(r"""--tools["']?\s*,?\s*\\?\s*["']([^"']*)["']""", text)
         or re.search(r"--tools[=\s]+([^\s\\]+)", text))
    if not m or not m.group(1).strip():
        problems.append("--tools value is empty or missing")
    elif "Bash" in m.group(1) and marker != "pattern-r bash":
        problems.append(f"--tools holds Bash under a plain pattern-r marker: {m.group(1)}")
    return problems


def lint(roots):
    files = [(p, read(p)) for p in sorted(source_files(roots))]
    files = [(p, t) for p, t in files if t is not None]
    texts = [t for _, t in files]
    findings, sites = [], 0
    for path, text in files:
        lines = text.split("\n")
        in_docstring = docstring_mask(path, lines)
        for i, line in enumerate(lines):
            if in_docstring[i] or is_comment(line) or any(p.search(line) for p in NOT_A_CALL):
                continue
            if not any(p.search(line) for p in INVOKE) and not (
                    OPENS_CALL.search(line) and INVOKE_JS.search("\n".join(lines[i:i + 4]))):
                continue
            sites += 1
            where = f"{path}:{i + 1}"
            window = "\n".join(lines[max(0, i - 5):i])
            markers = [m.group(1).strip() for m in MARKER.finditer(window)]
            if not markers:
                findings.append(f"{where}: call site without a claude-p-lint marker")
                continue
            marker = markers[-1]
            if marker.startswith("exempt"):
                if marker == "exempt":
                    findings.append(f"{where}: exempt marker without a reason")
                continue
            expr = call_expression(lines, i)
            resolved = expr
            for pat in INDIRECT:
                for name in pat.findall(expr):
                    d = definition(name, [text] + texts)
                    if d is None:
                        findings.append(f"{where}: argv comes from {name}, whose definition was not found")
                    else:
                        resolved += "\n" + d
            if marker == "pattern-z":
                problems = check_z(resolved)
            else:
                problems = check_r(resolved, marker)
            findings += [f"{where}: {marker}: {p}" for p in problems]
    return findings, sites


FIXTURES = {
    "good-z.sh": '''
# claude-p-lint: pattern-z
"$CLAUDE_BIN" -p "$PROMPT" --tools "" --mcp-config "$HOME/empty-mcp.json" --strict-mcp-config \\
    --permission-prompts none --output-format json < "$INPUT" 2>> "$LOG"
''',
    "good-r.sh": '''
# claude-p-lint: pattern-r
"$CLAUDE_BIN" -p "Run the agent." \\
    --restricted --add-dir "$DATA" --settings "$SETTINGS" \\
    --tools "Read,Glob,Grep,Write,Edit" \\
    --mcp-config "$EMPTY_MCP" --strict-mcp-config \\
    --permission-mode default --permission-prompts none \\
    --agents "$AGENTS" --agent my-agent 2>> "$LOG"
''',
    "good-exempt.sh": '''
# claude-p-lint: exempt interactive launcher, never scheduled
claude -p "hello"
''',
    "good-js-spread.js": '''
const ZERO_TOOL_FLAGS = ['--tools', '', '--mcp-config', '/etc/ai-lit/empty-mcp.json', '--strict-mcp-config',
  '--permission-prompts', 'none'];
// claude-p-lint: pattern-z
const out = execFileSync(bin, ['-p', ...ZERO_TOOL_FLAGS, '--output-format', 'json'], { input: prompt });
''',
    "good-js-multiline.js": '''
// claude-p-lint: pattern-z
const raw = execFileSync(
  CLAUDE_BIN,
  ['-p', '--output-format', 'json', ...ZERO_TOOL_FLAGS],
  { input: prompt }
);
const ZERO_TOOL_FLAGS = ['--tools', '', '--mcp-config', 'empty-mcp.json', '--strict-mcp-config', '--permission-prompts', 'none'];
''',
    "good-py-list.py": '''
# claude-p-lint: pattern-z
result = subprocess.run([CLAUDE_BIN, "-p", "--tools", "", "--mcp-config", "/etc/empty-mcp.json",
                         "--strict-mcp-config", "--permission-prompts", "none"], input=text)
''',
    "good-shell-builder.sh": '''
zero_args() {
    printf '%s\\n' --tools "" --mcp-config "$CFG/empty-mcp.json" --strict-mcp-config --permission-prompts none
}
mapfile -t ARGS < <(zero_args)
# claude-p-lint: pattern-z
"$CLAUDE_BIN" -p "$P" "${ARGS[@]}"
''',
    "good-py-concat.py": '''
"""Docstring mention, not a call: subprocess.run(["claude", "-p", ...])."""
ZERO_ARGS = [
    "--tools", "",
    "--mcp-config", str(EMPTY_MCP_CONFIG),
    "--strict-mcp-config",
    "--permission-prompts", "none",
]
# claude-p-lint: pattern-z
args = ["-p", "--model", model] + ZERO_ARGS
''',
    "bad-no-marker.sh": '''
"$CLAUDE_BIN" -p "$PROMPT" --tools "" --mcp-config empty-mcp.json --strict-mcp-config --permission-prompts none
''',
    "bad-allowedtools.sh": '''
# claude-p-lint: pattern-z
"$CLAUDE_BIN" -p "$PROMPT" --allowedTools "" --output-format json
''',
    "bad-z-no-strict.py": '''
# claude-p-lint: pattern-z
subprocess.run([CLAUDE_BIN, "-p", "--tools", "", "--mcp-config", "empty-mcp.json",
                "--permission-prompts", "none"])
''',
    "bad-r-bash-plain.sh": '''
# claude-p-lint: pattern-r
"$CLAUDE_BIN" -p "x" --restricted --settings s.json --tools "Read,Bash" \\
    --mcp-config m.json --strict-mcp-config --permission-prompts none
''',
    "bad-r-no-restricted.sh": '''
# claude-p-lint: pattern-r
"$CLAUDE_BIN" -p "x" --settings s.json --tools "Read" --mcp-config m.json --strict-mcp-config --permission-prompts none
''',
    "bad-unknown-builder.js": '''
// claude-p-lint: pattern-z
execFileSync(bin, ['-p', ...FLAGS_FROM_ELSEWHERE]);
''',
    "bad-js-multiline-no-marker.js": '''
const raw = execFileSync(
  CLAUDE_BIN,
  ['-p', '--output-format', 'json'],
  { input: prompt }
);
''',
    "bad-exempt-no-reason.sh": '''
# claude-p-lint: exempt
claude -p "hello"
''',
}


def self_test():
    failed = 0
    with tempfile.TemporaryDirectory() as td:
        for name, body in FIXTURES.items():
            path = Path(td) / name
            path.write_text(body.lstrip("\n"))
            findings, sites = lint([path])
            want_fail = name.startswith("bad-")
            ok = sites > 0 and bool(findings) == want_fail
            print(f"{'PASS' if ok else 'FAIL'}: {name}: {'; '.join(f.split(': ', 1)[1] for f in findings)[:160] if findings else 'clean'}")
            failed += 0 if ok else 1
    return failed


args = sys.argv[2:]
if args[:1] == ["--self-test"]:
    sys.exit(1 if self_test() else 0)
if not args or args[0].startswith("-"):
    print("usage: claude-p-lint.sh DIR_OR_FILE ... | --self-test", file=sys.stderr)
    sys.exit(2)
findings, sites = lint(args)
for f in findings:
    print(f)
print(f"claude-p-lint: {sites} call site(s), {len(findings)} finding(s)")
sys.exit(1 if findings else 0)
PY
