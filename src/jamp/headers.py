import os
import pickle
import re
import subprocess as sp
from functools import cache

headers_cache = None
headers_cache_loaded = None
FN_CACHE = "jamp_saved_headers.cache"
HEADERS_CACHE_VERSION = 6

HEADER_MACRO_DEFINE_RE = re.compile(
    r'^[ \t]*#[ \t]*define[ \t]*([A-Za-z][A-Za-z0-9_]*)[ \t]*[<"]([^">]*)[">].*$'
)
HEADER_MACRO_INCLUDE_RE = re.compile(
    r"^[ \t]*#[ \t]*include[ \t]*([A-Za-z][A-Za-z0-9_]*).*$"
)


def _header_names(groups) -> list[str]:
    """Return non-empty header names from a regex match group tuple."""
    return [h for h in groups if h]


def load_headers_cache():
    global headers_cache
    global headers_cache_loaded

    if headers_cache is not None or headers_cache_loaded:
        return

    if os.path.exists(FN_CACHE):
        with open(FN_CACHE, "rb") as f:
            headers_cache = pickle.load(f)
            version = headers_cache.get("jamp_version")
            if version != HEADERS_CACHE_VERSION:
                headers_cache = {}
                headers_cache["jamp_version"] = HEADERS_CACHE_VERSION
                print(
                    f"jamp: headers cache was invalidated, new version is {HEADERS_CACHE_VERSION}"
                )
    else:
        headers_cache = {}

    headers_cache_loaded = True


def save_headers_cache():
    if headers_cache:
        try:
            with open(FN_CACHE, "wb") as f:
                pickle.dump(headers_cache, f)
        except (OSError, pickle.PicklingError) as e:
            print(f"jamp: could not save to headers cache to {FN_CACHE}: {e}")
            if os.path.exists(FN_CACHE):
                os.unlink(FN_CACHE)


def scan_header_macros(state, fn: str) -> None:
    """Record ``#define NAME <header>`` declarations from *fn*.

    This implements FT-Jam's HdrMacro builtin. The first definition wins,
    matching the original implementation.
    """
    try:
        with open(fn, errors="surrogateescape") as f:
            for line in f:
                match = HEADER_MACRO_DEFINE_RE.match(line)
                if match:
                    name, header = match.groups()
                    state.header_macros.setdefault(name, header)
    except OSError:
        return


def _freeze_var(value) -> tuple:
    if isinstance(value, str):
        return (value,)
    if not value:
        return ()
    return tuple(value)


def header_rule_key(state, target, hdrrule, hdrscan) -> tuple:
    """Inputs that change the edges HdrRule produces for one source."""

    def freeze(name):
        return _freeze_var(state.vars.get(name, on_target=target))

    return (
        _freeze_var(hdrrule),
        _freeze_var(hdrscan),
        freeze("HDRGRIST"),
        freeze("HDRSEARCH"),
        freeze("HDRHOOK"),
    )


def lookup_header_cache(state, fn: str, timestamp: float):
    """Return `(headers, rule_key, effects, scanned_name)` when unchanged."""

    if not headers_cache:
        return None
    data = headers_cache.get(fn)
    if not data:
        return None
    saved_timestamp = data[0]
    if saved_timestamp < timestamp:
        if state.verbose:
            print(f"{fn} saved headers ignored, {saved_timestamp} < {timestamp}")
        del headers_cache[fn]
        return None
    return data[1], data[2], data[3], data[4]


def _rename_scanned(name: str, scanned_name: str, current_name: str) -> str:
    """Point edges recorded for the cached Jam target at the one being scanned.

    The cache key is the file path. Two Jam targets can share that path
    (a gristed library source and an ungristed one). Includes were recorded
    against whichever name was scanned first.
    """

    if name == scanned_name:
        return current_name
    return name


def replay_header_effects(state, effects, scanned_name: str, current_name: str) -> None:
    """Replay Includes / Depends / on-target assigns / NoCare from a cache entry."""

    from jamp.classes import Target
    from jamp.executors import apply_target_assignment

    for effect in effects:
        kind = effect[0]
        if kind == "inc" or kind == "dep":
            _, targets, sources = effect
            add = Target.add_includes if kind == "inc" else Target.add_depends
            for target_name in targets:
                name = _rename_scanned(target_name, scanned_name, current_name)
                add(Target.bind(state, name), state, sources)
        elif kind == "on":
            _, target_names, varname, assign_type, value = effect
            if isinstance(target_names, str):
                target_names = (target_names,)
            for target_name in target_names:
                name = _rename_scanned(target_name, scanned_name, current_name)
                apply_target_assignment(
                    Target.bind(state, name).vars,
                    varname,
                    assign_type,
                    value,
                )
        elif kind == "nocare":
            name = _rename_scanned(effect[1], scanned_name, current_name)
            Target.bind(state, name).nocare = True


def _store_header_cache(fn, ts, headers, rule_key, effects, scanned_name: str) -> None:
    if headers_cache is None:
        return
    headers_cache[fn] = (ts, list(headers), rule_key, effects, scanned_name)


def target_find_headers(state, target, db: dict | None = None) -> bool:
    from jamp.executors import exec_one_rule

    before_incs = len(target.includes)

    if target.boundname is None:
        return False

    if target.headers:
        return False

    hdrscan = state.vars.get("HDRSCAN", on_target=target)
    hdrrule = state.vars.get("HDRRULE", on_target=target)

    if not hdrscan or not hdrrule:
        return False

    lol = [[target.name]]
    headers = db.get(target.boundname) if db else None
    cached = None

    ts = None
    if headers is None:
        stat = state.file_stat(target.boundname)
        if stat is not None:
            ts = stat.st_mtime
            # Macro definitions can change independently of the source file.
            # Do not reuse source-only cache entries when HdrMacro is active.
            if not state.header_macros:
                cached = lookup_header_cache(state, target.boundname, ts)
                if cached is not None:
                    headers = cached[0]

    if headers is not None and state.header_macros:
        headers = [*headers, *scan_header_macro_includes(state, target.boundname)]

    if headers is None:
        scanned = scan_headers(state, target.boundname, tuple(hdrscan))
        headers = list(scanned) if scanned else []
    target.headers = headers

    if state.debug_headers:
        if state.limit_target is not None:
            if state.limit_target in target.name:
                print(target.name, target.headers)
        else:
            print(target.name, target.headers)

    rule_key = header_rule_key(state, target, hdrrule, hdrscan)
    can_cache = ts is not None and not state.header_macros and headers_cache is not None

    if target.headers:
        lol.append(target.headers)
        effects = cached[2] if cached is not None and cached[1] == rule_key else None
        if effects is not None:
            replay_header_effects(state, effects, cached[3], target.name)
        else:
            record = []
            prev = state.header_record
            state.header_record = record
            try:
                with target.overlay(state):
                    for rule_name in hdrrule:
                        exec_one_rule(state, rule_name, lol)
            finally:
                state.header_record = prev
            if can_cache:
                _store_header_cache(
                    target.boundname, ts, target.headers, rule_key, record, target.name
                )
    elif can_cache and cached is None:
        _store_header_cache(target.boundname, ts, [], rule_key, [], target.name)

    if before_incs != len(target.includes):
        change_pairs = []

        for inc in target.includes:
            found_inc = inc.bind_location(state, strict=True)

            # Sometimes new found includes already have a some location but
            # just with different grist for example.
            # Then just use an old target.
            if found_inc is not None and inc != found_inc:
                change_pairs.append((inc, found_inc))

        if change_pairs:
            for old, new in change_pairs:
                target.includes.remove(old)
                target.includes.add(new)

        return True

    return False


def skip_include(state, boundname):
    sub_root = state.sub_root()
    if not boundname:
        return True

    if sub_root and not boundname.startswith(sub_root[0]):
        # skip outside headers scanning
        if state.verbose and boundname not in state.scan_skipped:
            if len(state.scan_skipped) == 0:
                print(
                    "info: headers outside the source root "
                    "directory will be skipped from headers scan"
                )
            print(f"skipped from headers scan: {boundname}")
            state.scan_skipped.add(boundname)

        return True

    return False


def scan_header_macro_includes(state, fn: str) -> list[str]:
    """Return headers referenced through registered header-name macros."""
    headers = []
    try:
        with open(fn, errors="surrogateescape") as f:
            for line in f:
                macro_include = HEADER_MACRO_INCLUDE_RE.match(line)
                if macro_include:
                    header = state.header_macros.get(macro_include.group(1))
                    if header:
                        headers.append(header)
    except OSError:
        return []
    return headers


@cache
def scan_headers(state, fn: str, hdrscan: tuple):
    patterns = []
    for pattern in hdrscan:
        patterns.append(re.compile(pattern))

    if not state.file_exists(fn):
        if not state.verbose and not state.headers_complained:
            print(
                "jamp: errors while headers searching, "
                "use verbose option to turn on all messages"
            )
            state.headers_complained = True

        if state.verbose:
            print(f"jamp: {fn} not found while searching headers, skipped")

        return

    headers = []
    with open(fn, errors="surrogateescape") as f:
        for line in f:
            for pattern in patterns:
                for match in pattern.finditer(line):
                    headers += _header_names(match.groups())

    headers.extend(scan_header_macro_includes(state, fn))
    return headers


def scan_ripgrep_output(state, pattern):
    expect_fn = True
    headers = None
    fn = None
    skip_file = False

    res = {}

    lines = sp.check_output(["rg", "--heading", "-N", pattern])
    for line in lines.splitlines():
        if line == b"":
            expect_fn = True
            continue

        try:
            line = line.decode("utf8")
        except UnicodeDecodeError:
            continue

        if expect_fn:
            expect_fn = False
            fn = os.path.abspath(line)
            skip_file = fn.endswith(".yi")
            continue

        if skip_file:
            continue

        headers = res.setdefault(fn, [])

        for m in re.finditer(pattern, line):
            headers += _header_names(m.groups())

    return res


def scan_grep_output(state, pattern):
    from jamp.paths import check_vms

    res = {}
    lines = sp.check_output(["grep", "-I", "-s", "-H", "-r", "-E", pattern])

    for line in lines.splitlines():
        try:
            line = line.decode("utf8")
        except UnicodeDecodeError:
            continue

        try:
            fn, match = line.split(":", 1)
        except ValueError:
            print(f"grep returned unexpected output: {line}")
            continue

        fn = os.path.abspath(fn) if not check_vms() else fn
        if fn.endswith(".yi"):
            continue

        headers = res.setdefault(fn, [])

        for m in re.finditer(pattern, match):
            headers += _header_names(m.groups())

    return res
