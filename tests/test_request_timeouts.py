"""Tests for the timeout hardening (NEXT-STEPS Commit 3).

Static: every requests.<verb>() call in main.py and py_modules/lib (vendored
externals excluded) carries an explicit timeout=, and no bare requests.get
reference is handed to run_in_executor (which would bypass any timeout).

Behavioral (via ast extraction, as in the K1 tests):
  - download_artwork degrades to None/(None, None) when the API call or the
    image download times out - it must never raise into the scan cycle.
  - The "icons" fallback path returns a 2-tuple even when downloads fail
    (callers unpack `icon, icon_path = ...`; the old code returned a single
    value from the icons_ico recursion and crashed the scanner with a
    TypeError precisely when downloads failed).
  - add_launchers still calls track_game when create_new_entry blows up -
    a network/artwork error must not count as "launcher missing" toward
    removal detection (AUDIT M25). A ShortcutsVdfError still propagates
    (AUDIT K1: the scan must abort).
"""

import ast
import logging
import os
import sys
import types

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCANNER = os.path.join(REPO, "py_modules", "lib", "scanner.py")

HTTP_VERBS = {"get", "post", "put", "head", "delete", "patch"}

failures = []


def check(name, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def make_decky_stub():
    logger = logging.getLogger("timeouttest")
    logger.addHandler(logging.NullHandler())
    return types.SimpleNamespace(logger=logger)


def source_files():
    yield os.path.join(REPO, "main.py")
    lib = os.path.join(REPO, "py_modules", "lib")
    for root, dirs, files in os.walk(lib):
        dirs[:] = [d for d in dirs if d != "externals"]
        for f in files:
            if f.endswith(".py"):
                yield os.path.join(root, f)


def is_requests_attr(node, verbs=HTTP_VERBS):
    return (
        isinstance(node, ast.Attribute)
        and node.attr in verbs
        and isinstance(node.value, ast.Name)
        and node.value.id == "requests"
    )


def test_static():
    missing = []
    bare_refs = []
    for path in source_files():
        with open(path) as f:
            tree = ast.parse(f.read())
        rel = os.path.relpath(path, REPO)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if is_requests_attr(node.func):
                if not any(kw.arg == "timeout" for kw in node.keywords):
                    missing.append(f"{rel}:{node.lineno}")
            for arg in node.args:
                if is_requests_attr(arg):
                    bare_refs.append(f"{rel}:{node.lineno}")
    check("every requests call has an explicit timeout", missing == [], str(missing))
    check("no bare requests.<verb> passed as callback", bare_refs == [], str(bare_refs))


def extract(path, names):
    with open(path) as f:
        tree = ast.parse(f.read())
    nodes = [
        n for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name in names
    ]
    assert len(nodes) == len(names), f"expected {names}, found {[n.name for n in nodes]}"
    return compile(ast.Module(body=nodes, type_ignores=[]), path, "exec")


def load_download_artwork(first_asset_impl, urlopen_impl, tmp_home):
    """download_artwork talks to SteamGridDB through first_asset() and
    urllib since the upstream 1.3.83 rewrite; both are replaced by fakes."""
    import urllib.error
    from base64 import b64encode
    log = lambda *a, **kw: None
    fake_urllib = types.SimpleNamespace(
        request=types.SimpleNamespace(Request=FakeRequest, urlopen=urlopen_impl),
        error=urllib.error,
    )
    g = {
        "os": os,
        "b64encode": b64encode,
        "urllib": fake_urllib,
        "SSL_CONTEXT": None,
        "first_asset": first_asset_impl,
        "get_file_name": lambda art_type, game_id, dimensions=None: f"{game_id}_{art_type}.png",
        "file_exists_with_any_ext": lambda path: False,
        "sgdb_log": log,
        "sgdb_warning": log,
        "sgdb_error": log,
        "logged_in_home": tmp_home,
        "steamid3": "12345",
    }
    exec(extract(SCANNER, {"download_artwork"}), g)
    return g["download_artwork"]


class FakeRequest:
    def __init__(self, url):
        self.url = url

    def add_header(self, key, value):
        pass


def test_download_artwork():
    import tempfile
    import urllib.error

    def timeout_everything(*a, **kw):
        raise urllib.error.URLError("simulated timeout")

    with tempfile.TemporaryDirectory() as home:
        # first_asset() swallows API errors itself and reports "nothing found"
        da = load_download_artwork(lambda *a, **kw: None, timeout_everything, home)
        check("API failure (logos) -> None, no raise", da(42, "logos") is None)
        check("API failure (icons) -> (None, None), no raise", da(42, "icons") == (None, None))

        asset = {"url": "https://cdn.invalid/thumb.png", "mime": "image/png"}
        da = load_download_artwork(lambda *a, **kw: asset, timeout_everything, home)
        check("image timeout (logos) -> None, no raise", da(42, "logos") is None)
        result = da(42, "icons")
        check(
            "image timeout (icons) -> 2-tuple for unpacking",
            isinstance(result, tuple) and len(result) == 2,
            repr(result),
        )
        icon, icon_path = result
        check("image timeout (icons) -> (None, None)", icon is None and icon_path is None)

        da = load_download_artwork(lambda *a, **kw: {"mime": "image/png"}, timeout_everything, home)
        check("artwork entry without url -> skipped, None", da(42, "logos") is None)

        def urlopen_records_timeout(request, timeout=None, context=None):
            check("artwork download passes a timeout", timeout is not None, repr(timeout))
            raise urllib.error.URLError("stop after the check")

        da = load_download_artwork(lambda *a, **kw: asset, urlopen_records_timeout, home)
        da(42, "heroes")


def test_add_launchers_tracking():
    tracked = []

    def load_add_launchers(create_impl, vdf_error_cls):
        g = {
            "decky_plugin": make_decky_stub(),
            "env_vars": {
                "epicshortcutdirectory": "/fake/dir",
                "epiclaunchoptions": "opts",
                "epicstartingdir": "/fake",
            },
            "create_new_entry": create_impl,
            "track_game": lambda name, launcher: tracked.append((name, launcher)),
            "ShortcutsVdfError": vdf_error_cls,
        }
        exec(extract(SCANNER, {"add_launchers"}), g)
        return g["add_launchers"]

    class VdfError(Exception):
        pass

    def boom(*a, **kw):
        raise RuntimeError("simulated artwork timeout")

    add_launchers = load_add_launchers(boom, VdfError)
    tracked.clear()
    try:
        add_launchers()
        raised = False
    except Exception:
        raised = True
    check("create_new_entry crash does not propagate", not raised)
    check(
        "launcher still tracked despite crash",
        ("Epic Games", "Launcher") in tracked,
        str(tracked),
    )

    def boom_vdf(*a, **kw):
        raise VdfError("unreadable shortcuts.vdf")

    add_launchers = load_add_launchers(boom_vdf, VdfError)
    tracked.clear()
    try:
        add_launchers()
        raised = False
    except VdfError:
        raised = True
    check("ShortcutsVdfError still aborts (K1)", raised)


if __name__ == "__main__":
    test_static()
    test_download_artwork()
    test_add_launchers_tracking()
    print()
    if failures:
        print(f"{len(failures)} FAILURE(S): {failures}")
        sys.exit(1)
    print("All timeout tests passed.")
    sys.exit(0)
