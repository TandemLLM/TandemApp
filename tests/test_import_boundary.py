"""TandemApp never imports or runs the engine (SRV-748): every .py under app/ (plugins/ included;
the package's build output build/, dist/ and *.egg-info, dashboard/node_modules, dashboard/dist
and __pycache__ left out) and the dashboard's own reads.

  1  no import at any depth (lazy, in a try, under TYPE_CHECKING) whose top name is server,
     engine, models, bench or manual; no tools.X or tests.X that app/tools or app/tests does
     not hold; no literal importlib.import_module, __import__, runpy.run_module/run_path or
     importlib.util.spec_from_file_location (positional or keyword) naming a server./engine.
     module or a path under server/ or engine/                  test_no_engine_import
  2  no argv (a list, or the separate arguments of os.execl*, os.spawnl* and
     create_subprocess_exec) or command string given to subprocess.*, os.exec*, os.spawn*,
     os.system or asyncio's subprocesses, under any import alias, with '-m' and a server.* or
     engine.* module, a '-c' code that imports server or engine, or a path that starts with
     server/ or engine/ (after ./, ../, a joined root or --opt=) or a .py file under one; URLs
     and words with spaces are no paths; a '-m' server.*/engine.* pair in any list or tuple
     counts too                                                  test_no_engine_exec
  3  no torch, numpy or triton import at module level outside a try that catches ImportError
                                                                  test_no_bare_heavy_import
  4  torch, numpy and triton are imported only at the sites in HOOKS, each an engine-process hook
     until ENG-413 or of the engine extension (tandemapp/engine_ext.py, which runs in an engine's
     process); every site there still holds its import          test_heavy_imports_only_at_hooks
  5  the dashboard reads nothing outside app/: new URL(..., import.meta.url), fileURLToPath,
     join/resolve(__dirname, ...) and join/resolve(X, ...) for a name X set from __dirname,
     dirname(fileURLToPath(import.meta.url)), fileURLToPath(new URL(..., import.meta.url)) or
     such a join, fs reads of a relative literal (from app/dashboard, the cwd of vitest and
     playwright) and import/export ... from in mock, tests, e2e, scripts, src and the vite,
     vitest and playwright configs                           test_dashboard_reads_stay_in_app
  6  a child process (python -I -B, app/ the only path of the tree) imports every module of
     proxy, chatd and tandemapp with server, engine, torch, numpy, triton, models and bench
     blocked; none fails, and none binds, listens, forks or starts a process while it imports
                                                         test_every_module_imports_alone
  7  the checks above find, in a made-up tree, a lazy 'from server import app', an
     import_module(name='engine.cache'), an argv ['python', '-m', 'server.app'], a '-c'
     'import engine.cache', a shell string through `import subprocess as _sp`, an os.execl and a
     create_subprocess_exec with '-m' server.app, name each x.py:N, and pass a curl URL and a
     log text that hold engine/, and skip a copy of x.py under build/lib
                                                                  test_the_checks_find_planted_hits
     and eight reads out of a made-up dashboard     test_the_dashboard_check_finds_planted_reads

Each hit is one line: app/<file>:<line>: <source> -- TandemApp reaches the engine; use the engine
API (app/contracts/engine-api-v1). Checks 1 and 2 allow nothing.

Standard library only. Run: python tests/test_import_boundary.py
"""

from __future__ import annotations

import ast
import os
import re
import shlex
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
sys.path.insert(0, HERE)

WHY = "TandemApp reaches the engine; use the engine API (app/contracts/engine-api-v1)"
#: top-level names of the engine's tree
ENGINE_TOPS = ("server", "engine", "models", "bench", "manual")
HEAVY = ("torch", "numpy", "triton")
#: (file under app/, function or <module>) -> why; each an engine-process hook until ENG-413
HOOKS = {
    ("tandemapp/metrics.py", "_gpu_memory"): "engine-process hook until ENG-413: GPU gauge",
    ("tandemapp/metrics.py", "_gpu_reserved"): "engine-process hook until ENG-413: GPU gauge",
    ("tandemapp/metrics.py", "_unified_free"): "engine-process hook until ENG-413: GPU gauge",
    ("tandemapp/conductor/router.py", "_apply"): "engine-process hook until ENG-413: torch tensors",
    ("tandemapp/engine_ext.py", "prompt"):
        "engine-process hook of the engine extension (engine-ext-v1): the router's prompt as a tensor",
    ("tandemapp/dashboard_api.py", "<module>"):
        "engine-process hook until ENG-413: numpy percentiles, sorted() without it",
}
#: what a local build (pip install ./app) writes into app/: copies, not sources
SKIP = ("build", "dist", "dashboard/node_modules", "dashboard/dist")
EXEC_MODULES = {
    "subprocess": {"run", "call", "check_call", "check_output", "Popen", "getoutput",
                   "getstatusoutput"},
    "os": {"system", "popen", "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp",
           "execvpe", "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp",
           "spawnvpe", "posix_spawn", "posix_spawnp"},
    "asyncio": {"create_subprocess_exec", "create_subprocess_shell"},
}
ENGINE_PATH = re.compile(r"(?:^|[\s/'\"=*])(?:server|engine)/")
#: exec functions that take the argv as separate arguments
VARARGS = {"execl", "execle", "execlp", "execlpe", "spawnl", "spawnle", "spawnlp", "spawnlpe",
           "create_subprocess_exec"}
#: an argv word that starts with server/ or engine/, after ./, ../, a joined root ('*/') or --opt=
ARGV_PATH = re.compile(r"(?:[\w-]+=)?(?:(?:\*|\.\.?)/)*(?:server|engine)/")
ENGINE_M = re.compile(r"(?:^|\s)-m\s+(?:server|engine)(?:\.|\s|$)")


def _hit(rel: str, line: int, source: str) -> str:
    return f"app/{rel}:{line}: {source.strip()} -- {WHY}"


def py_files(app: str = APP) -> list[str]:
    """Every .py under app/, as paths relative to it."""
    out = []
    for base, dirs, names in os.walk(app):
        rel_base = os.path.relpath(base, app).replace(os.sep, "/")
        dirs[:] = sorted(d for d in dirs if d != "__pycache__" and not d.endswith(".egg-info")
                         and (d if rel_base == "." else f"{rel_base}/{d}") not in SKIP)
        out += [os.path.normpath(os.path.join(rel_base, n)).replace(os.sep, "/")
                for n in sorted(names) if n.endswith(".py")]
    return out


def _parse(app: str, rel: str):
    with open(os.path.join(app, rel), encoding="utf-8") as f:
        src = f.read()
    return src, ast.parse(src, filename=rel)


def _line(src: str, n: int) -> str:
    lines = src.splitlines()
    return lines[n - 1] if 0 < n <= len(lines) else ""


# ------------------------------------------------------------------------------- 1 imports

def _held(app: str, sub: str, name: str) -> bool:
    p = os.path.join(app, sub, name)
    return os.path.isfile(p + ".py") or os.path.isdir(p)


def _bad_module(app: str, name: str) -> bool:
    parts = name.split(".")
    if parts[0] in ENGINE_TOPS:
        return True
    return parts[0] in ("tools", "tests") and len(parts) > 1 and not _held(app, parts[0], parts[1])


def _str_path(node) -> str | None:
    """A path a call argument spells: a literal, an f-string or os.path.join/Path(...) of
    literals; '*' stands for a part that is not literal."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "*" for v in node.values)
    if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) in \
            ("join", "Path", "PurePath"):
        return "/".join(_str_path(a) or "*" for a in node.args)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return f"{_str_path(node.left) or '*'}/{_str_path(node.right) or '*'}"
    return None


#: call -> (position, keyword) of the module name or path it loads
NAME_ARG = {"import_module": (0, "name"), "__import__": (0, "name"), "run_module": (0, "mod_name"),
            "run_path": (0, "path_name"), "spec_from_file_location": (1, "location")}


def _imports(tree) -> list[tuple[int, str]]:
    """(line, module) for every import of an engine module in `tree`, at any depth."""
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out += [(n.lineno, a.name) for a in n.names]
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            out.append((n.lineno, n.module))
            if n.module in ("tools", "tests"):
                out += [(n.lineno, f"{n.module}.{a.name}") for a in n.names]
        elif isinstance(n, ast.Call):
            fn = getattr(n.func, "attr", getattr(n.func, "id", ""))
            if fn not in NAME_ARG:
                continue
            pos, kw = NAME_ARG[fn]
            kws = {k.arg: k.value for k in n.keywords if k.arg}
            arg = n.args[pos] if len(n.args) > pos else kws.get(kw)
            if arg is None:
                continue
            if fn in ("import_module", "__import__", "run_module"):
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    out.append((n.lineno, arg.value))
            else:
                path = _str_path(arg)
                if path is not None and ENGINE_PATH.search(path):
                    out.append((n.lineno, "server" if "server/" in path else "engine"))
    return out


def import_hits(app: str = APP) -> list[str]:
    hits = []
    for rel in py_files(app):
        src, tree = _parse(app, rel)
        hits += [_hit(rel, ln, _line(src, ln)) for ln, mod in _imports(tree)
                 if _bad_module(app, mod)]
    return hits


# ------------------------------------------------------------------------------ 2 execution

def _exec_names(tree) -> tuple[dict, dict]:
    """({name: exec function} bound by `from subprocess import run [as x]` and the like,
    {name: module} for subprocess, os and asyncio and every `import subprocess as x`)."""
    funcs, mods = {}, {m: m for m in EXEC_MODULES}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module in EXEC_MODULES:
            funcs.update({a.asname or a.name: a.name for a in n.names
                          if a.name in EXEC_MODULES[n.module]})
        elif isinstance(n, ast.Import):
            mods.update({a.asname: a.name for a in n.names if a.asname and a.name in EXEC_MODULES})
    return funcs, mods


def _exec_func(call: ast.Call, funcs: dict, mods: dict) -> str | None:
    """The exec function `call` calls, or None."""
    f = call.func
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and \
            f.attr in EXEC_MODULES.get(mods.get(f.value.id, ""), ()):
        return f.attr
    return funcs.get(f.id) if isinstance(f, ast.Name) else None


def _module_strings(tree) -> dict:
    """NAME -> text for module-level `NAME = "..."`."""
    out = {}
    for n in tree.body:
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) and \
                isinstance(n.value.value, str):
            out.update({t.id: n.value.value for t in n.targets if isinstance(t, ast.Name)})
    return out


def _code_imports_engine(code: str) -> bool:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return bool(re.search(r"\b(?:import|from)\s+(?:server|engine)\b", code))
    return any(m.split(".")[0] in ("server", "engine") for _, m in _imports(tree))


def _engine_path(word: str) -> bool:
    """`word` is a path into the engine's tree: no URL and no text with spaces."""
    if "://" in word or re.search(r"\s", word):
        return False
    return bool(ARGV_PATH.match(word) or
                (re.search(r"/(?:server|engine)/", word) and word.endswith(".py")))


def _bad_argv(elts: list, consts: dict, paths: bool) -> bool:
    texts = []
    for e in elts:
        if isinstance(e, ast.Name) and e.id in consts:
            texts.append(consts[e.id])
        else:
            literal = e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else None
            texts.append(_str_path(e) if paths else literal)
    for i, t in enumerate(texts):
        nxt = texts[i + 1] if i + 1 < len(texts) else None
        if t == "-m" and nxt and nxt.split(".")[0] in ("server", "engine"):
            return True
        if t == "-c" and nxt and _code_imports_engine(nxt):
            return True
        if paths and t and t != "-c" and (i == 0 or texts[i - 1] != "-c") and _engine_path(t):
            return True
    return False


def _bad_command(text: str) -> bool:
    try:
        words = shlex.split(text)
    except ValueError:
        words = text.split()
    return bool(ENGINE_M.search(text) or any(_engine_path(w) for w in words) or
                re.search(r"-c\s+['\"][^'\"]*\b(?:import|from)\s+(?:server|engine)\b", text))


def exec_hits(app: str = APP) -> list[str]:
    hits = set()
    for rel in py_files(app):
        src, tree = _parse(app, rel)
        (funcs, mods), consts = _exec_names(tree), _module_strings(tree)
        for n in ast.walk(tree):
            func = _exec_func(n, funcs, mods) if isinstance(n, ast.Call) else None
            if func:
                if func in VARARGS and _bad_argv(n.args, consts, paths=True):
                    hits.add((rel, n.lineno))
                for a in list(n.args) + [k.value for k in n.keywords if k.arg == "args"]:
                    if isinstance(a, (ast.List, ast.Tuple)):
                        bad = _bad_argv(a.elts, consts, paths=True)
                    else:
                        text = consts.get(a.id) if isinstance(a, ast.Name) else _str_path(a)
                        bad = text is not None and _bad_command(text)
                    if bad:
                        hits.add((rel, n.lineno))
            elif isinstance(n, (ast.List, ast.Tuple)) and _bad_argv(n.elts, consts, paths=False):
                hits.add((rel, n.lineno))
    out = []
    for rel, ln in sorted(hits):
        src, _ = _parse(app, rel)
        out.append(_hit(rel, ln, _line(src, ln)))
    return out


# ------------------------------------------------------------------- 3 and 4 heavy imports

def _catches_import_error(t: ast.Try) -> bool:
    for h in t.handlers:
        types = h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]
        if any(isinstance(x, ast.Name) and x.id in ("ImportError", "ModuleNotFoundError")
               for x in types):
            return True
    return False


def heavy_imports(app: str = APP) -> list[tuple[str, int, str, bool, str]]:
    """(file, line, function or <module>, guarded, source line) for every torch, numpy or triton
    import under app/; `guarded` is a try that catches ImportError around it."""
    out = []
    for rel in py_files(app):
        src, tree = _parse(app, rel)

        def walk(node, func, guarded):
            for child in ast.iter_child_nodes(node):
                f, g = func, guarded
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                    f = getattr(child, "name", "<lambda>")
                if isinstance(node, ast.Try) and child in node.body and _catches_import_error(node):
                    g = True
                if isinstance(child, (ast.Import, ast.ImportFrom)):
                    mods = [a.name for a in child.names] if isinstance(child, ast.Import) else \
                        [child.module or ""] if child.level == 0 else []
                    if any(m.split(".")[0] in HEAVY for m in mods):
                        out.append((rel, child.lineno, f, g, _line(src, child.lineno)))
                walk(child, f, g)
        walk(tree, "<module>", False)
    return out


# ---------------------------------------------------------------------- 5 dashboard reads

DASH_DIRS = ("mock", "tests", "e2e", "scripts", "src")
DASH_EXT = (".ts", ".tsx", ".mts", ".cts", ".js", ".mjs", ".cjs")
LIT = r"""(?:'[^'\n]*'|"[^"\n]*"|`[^`]*`)"""
URL_LIT = re.compile(r"new\s+URL\(\s*(" + LIT + r")\s*,\s*import\.meta\.url")
URL_VAR = re.compile(r"new\s+URL\(\s*[A-Za-z_$][\w$]*\s*,\s*import\.meta\.url")
LITS = r"((?:\s*,\s*" + LIT + r")*)"
#: join/resolve(<name>, '<lit>', ...): <name> is __dirname or a name _bases() knows
JOIN = re.compile(r"\b(?:join|resolve)\(\s*([A-Za-z_$][\w$]*)" + LITS)
#: `const X = ` and what sets a directory name X: the file's own directory or a URL from it
ASSIGN = re.compile(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::\s*[\w$.]+\s*)?=\s*")
HERE_DIR = re.compile(r"__dirname\b|import\.meta\.dirname\b|(?:[\w$]+\.)?dirname\(\s*"
                      r"(?:[\w$]+\.)?fileURLToPath\(\s*import\.meta\.url\s*\)\s*\)")
URL_DIR = re.compile(r"(?:[\w$]+\.)?fileURLToPath\(\s*new\s+URL\(\s*(" + LIT +
                     r")\s*,\s*import\.meta\.url\s*\)\s*\)")
#: fs reads of a literal path, relative to the cwd
FS_LIT = re.compile(r"\b(?:readFileSync|readdirSync|existsSync|statSync|lstatSync|accessSync|"
                    r"opendirSync|realpathSync|createReadStream|readFile|readdir|stat|lstat|"
                    r"access|opendir)\(\s*(" + LIT + ")")
FROM = re.compile(r"""(?:\bfrom|\bimport|\bimport\s*\()\s*(['"])(\.\.?/[^'"\n]*)\1""")
REL_LIT = re.compile(r"""(['"`])(\.\.?/[^'"`$\n]*)""")


def _lit(text: str) -> str:
    """A literal's text up to its first ${...}."""
    return text[1:-1].split("${")[0]


def dashboard_files(app: str = APP) -> list[str]:
    dash = os.path.join(app, "dashboard")
    out = []
    for d in DASH_DIRS:
        for base, dirs, names in os.walk(os.path.join(dash, d)):
            dirs[:] = sorted(x for x in dirs if x not in ("node_modules", "dist"))
            out += [os.path.join(base, n) for n in sorted(names) if n.endswith(DASH_EXT)]
    out += [os.path.join(dash, n) for n in sorted(os.listdir(dash) if os.path.isdir(dash) else [])
            if re.fullmatch(r"(vite|vitest|playwright[\w.-]*|pw-[\w.-]+)\.config\.[mc]?[jt]s", n)]
    return out


def _joined(m, bases: dict) -> list[str]:
    """The paths a JOIN match spells, relative to its file's directory."""
    parts = [_lit(x) for x in re.findall(LIT, m.group(2))]
    roots = ["."] if m.group(1) == "__dirname" else sorted(bases.get(m.group(1), ()))
    return ["/".join([r] + parts) for r in roots]


def _bases(src: str) -> dict:
    """{name: directories} for each `const X = ` set from the file's directory, a URL from it,
    or a join/resolve of one, relative to the file's directory; in source order."""
    bases: dict = {}
    for m in ASSIGN.finditer(src):
        name, at = m.group(1), m.end()
        here, url, join = HERE_DIR.match(src, at), URL_DIR.match(src, at), JOIN.match(src, at)
        if url:
            bases.setdefault(name, set()).add(_lit(url.group(1)) or ".")
        elif join and _joined(join, bases):
            bases.setdefault(name, set()).update(_joined(join, bases))
        elif here:
            bases.setdefault(name, set()).add(".")
    return bases


def dashboard_reads(app: str = APP) -> tuple[int, list[str]]:
    """(reads seen, hits): each relative path the dashboard resolves, against app/."""
    seen, hits = 0, []
    top = os.path.realpath(app)
    dash = os.path.join(app, "dashboard")
    for path in dashboard_files(app):
        with open(path, encoding="utf-8") as f:
            src = f.read()
        here = os.path.dirname(path)
        found = []                                     # (offset, path, directory it is from)
        found += [(m.start(), _lit(m.group(1)), here) for m in URL_LIT.finditer(src)]
        bases = _bases(src)
        for m in JOIN.finditer(src):
            found += [(m.start(), p, here) for p in _joined(m, bases)]
        found += [(m.start(), m.group(2), here) for m in FROM.finditer(src)]
        if URL_VAR.search(src):                              # a helper: new URL(p, import.meta.url)
            found += [(m.start(), m.group(2), here) for m in REL_LIT.finditer(src)]
        found += [(m.start(), _lit(m.group(1)), dash) for m in FS_LIT.finditer(src)
                  if not m.group(1)[1:].startswith(("/", "${"))]
        rel = os.path.relpath(path, app).replace(os.sep, "/")
        for off, p, base in found:
            seen += 1
            target = os.path.realpath(os.path.join(base, p))
            if target != top and not target.startswith(top + os.sep):
                ln = src.count("\n", 0, off) + 1
                hits.append(_hit(rel, ln, _line(src, ln)))
    return seen, sorted(set(hits))


# --------------------------------------------------------------------- 6 imports, alone

CHILD = r'''
import importlib, os, socket, subprocess, sys
APP = sys.argv[1]
BLOCK = ("server", "engine", "torch", "numpy", "triton", "models", "bench")
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in BLOCK:
            raise ModuleNotFoundError(f"blocked: {name}", name=name)
        return None
sys.meta_path.insert(0, Block())
sys.path = [APP] + [p for p in sys.path if p and not os.path.realpath(p).startswith(
    os.path.realpath(os.path.dirname(APP)) + os.sep)]
started = []
def refuse(what):
    def f(*a, **k):
        started.append(what)
        raise OSError(f"{what} refused while importing")
    return f
socket.socket.bind = refuse("bind")
socket.socket.listen = refuse("listen")
subprocess.Popen.__init__ = refuse("subprocess")
for name in ("fork", "forkpty", "system", "execv", "execve", "execvp", "execvpe", "posix_spawn",
             "posix_spawnp", "spawnv", "spawnve"):
    if hasattr(os, name):
        setattr(os, name, refuse(name))
mods = []
for top in ("proxy", "chatd", "tandemapp"):
    for base, dirs, names in os.walk(os.path.join(APP, top)):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for n in sorted(names):
            if n.endswith(".py") and n != "__main__.py":
                rel = os.path.relpath(os.path.join(base, n), APP)[:-3].replace(os.sep, ".")
                mods.append(rel[:-9] if rel.endswith(".__init__") else rel)
bad = []
for m in mods:
    try:
        importlib.import_module(m)
    except BaseException as e:
        bad.append(f"{m}: {type(e).__name__}: {str(e)[:200]}")
loaded = sorted(k for k in sys.modules if k.split(".")[0] in BLOCK)
print(len(mods), "modules")
for line in bad + [f"started {w}" for w in started] + [f"loaded {k}" for k in loaded]:
    print(line)
'''


def import_alone(app: str = APP) -> tuple[int, list[str]]:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH" and not k.startswith(("TANDEM_ENGINE_", "QWEN38_"))}
    with tempfile.TemporaryDirectory(prefix="tandemapp-imports-") as cwd:
        p = subprocess.run([sys.executable, "-I", "-B", "-c", CHILD, app], capture_output=True,
                           text=True, timeout=600, env=env, cwd=cwd)
    lines = p.stdout.splitlines()
    assert p.returncode == 0 and lines and lines[0].endswith(" modules"), \
        (p.returncode, p.stdout[-2000:], p.stderr[-2000:])
    return int(lines[0].split()[0]), lines[1:]


# ---------------------------------------------------------------------------------- tests

def test_no_engine_import():
    hits = import_hits()
    assert not hits, "\n" + "\n".join(hits)
    return f"{len(py_files())} files"


def test_no_engine_exec():
    hits = exec_hits()
    assert not hits, "\n" + "\n".join(hits)


def test_no_bare_heavy_import():
    hits = [_hit(rel, ln, src) for rel, ln, func, guarded, src in heavy_imports()
            if func == "<module>" and not guarded]
    assert not hits, "\n" + "\n".join(hits)


def test_heavy_imports_only_at_hooks():
    found = heavy_imports()
    hits = [_hit(rel, ln, src) for rel, ln, func, guarded, src in found if (rel, func) not in HOOKS]
    assert not hits, "\n" + "\n".join(hits)
    stale = sorted(set(HOOKS) - {(rel, func) for rel, _, func, _, _ in found})
    assert not stale, f"HOOKS names sites without a torch, numpy or triton import: {stale}"
    assert all(why.startswith(("engine-process hook until ENG-413",
                               "engine-process hook of the engine extension")) for why in HOOKS.values())
    return f"{len(found)} imports at {len(HOOKS)} sites"


def test_dashboard_reads_stay_in_app():
    seen, hits = dashboard_reads()
    assert not hits, "\n" + "\n".join(hits)
    assert seen, "no dashboard read found: the patterns no longer match the sources"
    return f"{seen} reads in {len(dashboard_files())} files"


def test_every_module_imports_alone():
    n, bad = import_alone()
    assert n > 100 and not bad, (n, bad)
    return f"{n} modules"


PLANTED = {
    "x.py": ("import asyncio\nimport importlib\nimport os\nimport subprocess as _sp\nimport sys\n"
             "\n\ndef lazy():\n    from server import app\n"
             "    return app, importlib.import_module(name='engine.cache')\n"
             "\n\ndef run():\n    _sp.run(['python', '-m', 'server.app'])\n"
             "    _sp.run([sys.executable, '-c', 'import engine.cache'])\n"
             "    _sp.run('python -m server.app', shell=True)\n"
             "    os.execl(sys.executable, sys.executable, '-m', 'server.app')\n"
             "\n\nasync def spawn():\n"
             "    await asyncio.create_subprocess_exec(sys.executable, '-m', 'server.app')\n"),
    "ok.py": ("import subprocess\nimport sys\n\nHELP = 'python -m server.app runs the engine'\n\n\n"
              "def run():\n    subprocess.run([sys.executable, '-m', 'proxy', 'version'])\n"
              "    subprocess.run(['curl', '-s', 'http://localhost:8000/engine/health'])\n"
              "    subprocess.run('curl -s http://localhost:8000/engine/health', shell=True)\n"
              "    subprocess.run(['logger', '-t', 'tandem', 'engine/server restarted'])\n"),
}


def test_the_checks_find_planted_hits():
    with tempfile.TemporaryDirectory() as d:
        app = os.path.join(d, "app")
        os.makedirs(app)
        for name, body in PLANTED.items():
            with open(os.path.join(app, name), "w") as f:
                f.write(body)
        os.makedirs(os.path.join(app, "build", "lib"))
        with open(os.path.join(app, "build", "lib", "x.py"), "w") as f:
            f.write(PLANTED["x.py"])
        got = import_hits(app) + exec_hits(app)
    want = ["app/x.py:9: from server import app",
            "app/x.py:10: return app, importlib.import_module(name='engine.cache')",
            "app/x.py:14: _sp.run(['python', '-m', 'server.app'])",
            "app/x.py:15: _sp.run([sys.executable, '-c', 'import engine.cache'])",
            "app/x.py:16: _sp.run('python -m server.app', shell=True)",
            "app/x.py:17: os.execl(sys.executable, sys.executable, '-m', 'server.app')",
            "app/x.py:21: await asyncio.create_subprocess_exec(sys.executable, '-m', 'server.app')"]
    assert len(got) == len(want) and all(g.startswith(w) and g.endswith(WHY)
                                         for g, w in zip(got, want)), got
    return f"{len(got)} planted hits named"


def test_the_dashboard_check_finds_planted_reads():
    with tempfile.TemporaryDirectory() as d:
        mock = os.path.join(d, "app", "dashboard", "mock")
        os.makedirs(mock)
        with open(os.path.join(mock, "x.ts"), "w") as f:
            f.write("import a from '../../tools/a';\nimport b from '../../../models/b';\n"
                    "const u = new URL('../../../server/c.json', import.meta.url);\n"
                    "const j = join(__dirname, '..', '..', '..', 'engine');\n"
                    "const here = (p: string) => new URL(p, import.meta.url);\n"
                    "const r = here('../../../docs');\n")
        with open(os.path.join(mock, "y.ts"), "w") as f:
            f.write("const HERE = dirname(fileURLToPath(import.meta.url));\n"
                    "const a = readFileSync(resolve(HERE, '../../../server/app.py'));\n"
                    "const b = readFileSync('../../server/setup.ts', 'utf8');\n"
                    "const c = readFileSync(join(HERE, '..', 'src', 'main.ts'));\n"
                    "const ROOT = fileURLToPath(new URL('../../', import.meta.url));\n"
                    "const e = join(ROOT, '..', 'engine', 'x.py');\n"
                    "const f = readFileSync('src/main.ts', 'utf8');\n")
        with open(os.path.join(mock, "..", "vitest.config.ts"), "w") as f:
            f.write("const v = join(__dirname, '../../server/setup.ts');\n")
        seen, hits = dashboard_reads(os.path.join(d, "app"))
    assert seen >= 15 and [h.split(": ")[0] for h in hits] == \
        [f"app/dashboard/mock/x.ts:{n}" for n in (2, 3, 4, 6)] + \
        [f"app/dashboard/mock/y.ts:{n}" for n in (2, 3, 6)] + \
        ["app/dashboard/vitest.config.ts:1"], (seen, hits)
    return f"{len(hits)} of {seen} planted reads named"


if __name__ == "__main__":
    from scriptmode import run
    run(globals())
