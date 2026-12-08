#
# Pathname - a name of a file, broken into <grist>dir/base/suffix(member)
#
# <grist> is salt to distinguish between targets that otherwise would
# have the same name:  it never appears in the bound name of a target.
# (member) is an archive member name: the syntax is arbitrary, but must
# agree in parse(), build() and the Jambase.
#
# On VMS, we keep track of whether the original path was a directory
# (without a file), so that $(VAR:D) can climb to the parent.
#

import platform
import sys
from enum import Enum
from functools import cache
from pathlib import PurePath


@cache
def check_vms():
    return platform.system() == "OpenVMS"


@cache
def check_windows():
    return platform.system() == "Windows"


@cache
def check_linux():
    return platform.system() == "Linux"


def escape_path(s):
    if check_vms():
        return s.replace("$", "$$").lower()
    return s


def add_paths(s, deps):
    if check_vms():
        for dep in deps:
            s.add(dep.lower())
    else:
        s.update(deps)


class Dir(Enum):
    EMPTY = 0  # empty string */
    DEV = 1  # dev: */
    DEVDIR = 2  # dev:[dir] */
    DOTDIR = 3  # [.dir] */
    DASHDIR = 4  # [-] or [-.dir] */
    ABSDIR = 5  # [dir] */
    ROOT = 6  # [000000] or dev:[000000] */


G_DIR = 0  # take just dir */
G_ROOT = 1  # take just root */
G_VAD = 2  # root's dev: + [abs] */
G_DRD = 3  # root's dev:[dir] + [.rel] */
G_VRD = 4  # root's dev: + [.rel] made [abs] */
G_DDD = 5  # root's dev:[dir] + . + [dir] */

grid = [
    # root/dir	EMPTY	DEV	DEVDIR	DOTDIR	DASH,	ABSDIR	ROOT
    [G_DIR, G_DIR, G_DIR, G_DIR, G_DIR, G_DIR, G_DIR],  # empty
    [G_ROOT, G_DIR, G_DIR, G_VRD, G_VAD, G_VAD, G_VAD],  # dev
    [G_ROOT, G_DIR, G_DIR, G_DRD, G_VAD, G_VAD, G_VAD],  # dev:[dir]
    [G_ROOT, G_DIR, G_DIR, G_DRD, G_DIR, G_DIR, G_DIR],  # dot
    [G_ROOT, G_DIR, G_DIR, G_DRD, G_DDD, G_DIR, G_DIR],  # dash
    [G_ROOT, G_DIR, G_DIR, G_DRD, G_DIR, G_DIR, G_DIR],  # abs
    [G_ROOT, G_DIR, G_DIR, G_VRD, G_DIR, G_DIR, G_DIR],  # root
]


class DirFlags:
    def __init__(self):
        self.flags = Dir.EMPTY
        self.dev = ""
        self.dir = ""

    def __repr__(self):
        return f"{self.flags} {self.dev} {self.dir}"


def _posix_parts(string: str) -> tuple[str, list[str]]:
    """Split a posix path the way PurePosixPath does.

    A leading `//` (but not `///`) is its own anchor. `.` and empty
    components are dropped. `..` is kept.
    """

    if string.startswith("//") and not string.startswith("///"):
        anchor = "//"
        rest = string[2:]
    elif string.startswith("/"):
        anchor = "/"
        rest = string[1:]
    else:
        anchor = ""
        rest = string

    parts = []
    for bit in rest.split("/"):
        if bit == "" or bit == ".":
            continue
        parts.append(bit)
    return anchor, parts


# pathlib 3.14 treats a trailing dot as a suffix (`file.` -> `file` + `.`).
# 3.10–3.13 leave that dot in the stem (`file.` -> `file.` + ``).
_TRAILING_DOT_IS_SUFFIX = sys.version_info >= (3, 14)


def _stem_suffix(name: str) -> tuple[str, str]:
    """Split a final path component the way pathlib's stem/suffix do.

    A dot in the first position is not a suffix (`.hidden`, `.c`). `.`
    itself has an empty stem. On 3.14+, the part before the last dot must
    contain a non-dot character, so `...` and `..a` stay unsuffixed.
    """

    if name == ".":
        return "", ""
    dot = name.rfind(".")
    if dot <= 0:
        return name, ""
    if not _TRAILING_DOT_IS_SUFFIX and dot == len(name) - 1:
        return name, ""
    stem = name[:dot]
    if _TRAILING_DOT_IS_SUFFIX and not stem.lstrip("."):
        return name, ""
    return stem, name[dot:]


def _join_posix(*parts: str) -> str:
    """Join path pieces the way PurePosixPath does."""

    anchor = ""
    segs: list[str] = []
    saw = False
    for part in parts:
        if not part:
            continue
        saw = True
        if part.startswith("//") and not part.startswith("///"):
            anchor = "//"
            rest = part[2:]
            segs = []
        elif part.startswith("/"):
            anchor = "/"
            rest = part[1:]
            segs = []
        else:
            rest = part
        for bit in rest.split("/"):
            if bit == "" or bit == ".":
                continue
            segs.append(bit)
    if not segs:
        if anchor:
            return anchor
        return "." if saw else ""
    return anchor + "/".join(segs)


class Pathname:
    def __init__(self, is_vms=None):
        self.grist = None
        self.root = None
        self.directory = None
        self.base = None
        self.member = None
        self.suffix = None
        self.is_dir = False  # only for VMS, keep track if it's a directory
        self.parent = False

        if is_vms is not None:
            # for testing purposes
            self.is_vms = is_vms
        else:
            self.is_vms = check_vms()
        # Posix file edits are on the hot path (`$(var:S=)`, `$(var:G=)`).
        # PurePath spends most of that time in pathlib.
        self._posix = not self.is_vms and not check_windows()

    def zero(self):
        self.grist = ""
        self.root = ""
        self.directory = ""
        self.base = ""
        self.member = ""
        self.suffix = ""
        self.parent = False

    def __repr__(self):
        return (
            f"Path[{self.grist},R={self.root},D={self.directory},B={self.base},"
            f"S={self.suffix},M={self.member}]"
        )

    def parse(self, string):
        # Empty names occur when HDRSCAN patterns capture nothing (e.g. a
        # secondary ESQL pattern matching `exec sql include <foo.sh>`).
        # Treat them as an empty path rather than indexing string[0].
        if not string:
            self.zero()
            return

        idx = string.find(">")

        # check for grist
        if string[0] == "<" and idx > 0:
            self.grist = string[1:idx]
            string = string[idx + 1 :]

        # check for member
        if string.endswith(")"):
            idx = string.rfind("(")
            if idx > 0:
                self.member = string[idx + 1 : -1]
                string = string[0:idx]

        if self.is_vms:
            self.parse_vms(string)
        elif self._posix:
            self._parse_posix(string)
        else:
            self._parse_pure(string)

    def out_member(self):
        if self.member:
            return "(" + self.member + ")"
        return ""

    def out_grist(self):
        if self.grist:
            if self.grist.startswith("<"):
                return self.grist

            return "<" + self.grist + ">"

        return ""

    def _parse_pure(self, string):
        path = PurePath(string)
        self.suffix = path.suffix
        self.base = path.stem
        self.root = None
        self.directory = str(path.parent)

    def _parse_posix(self, string):
        anchor, parts = _posix_parts(string)
        self.root = None
        if not parts:
            self.base = ""
            self.suffix = ""
            self.directory = anchor if anchor else "."
            return

        self.base, self.suffix = _stem_suffix(parts[-1])
        if len(parts) == 1:
            self.directory = anchor if anchor else "."
        else:
            self.directory = anchor + "/".join(parts[:-1])

    def _filename(self):
        if self.base:
            fn = self.base + self.suffix
        else:
            fn = self.suffix
        if fn is None:
            return ""
        return fn

    def _build_pure(self):
        fn = self._filename()
        directory = self.directory
        is_abs = PurePath(directory).is_absolute() if directory else False
        if self.root or directory or fn:
            if self.root and self.root != "." and not is_abs:
                return str(PurePath(self.root, directory, fn))
            return str(PurePath(directory, fn))
        return ""

    def _build_posix(self):
        fn = self._filename()
        directory = self.directory if isinstance(self.directory, str) else ""
        is_abs = directory.startswith("/")
        if self.root or directory or fn:
            if self.root and self.root != "." and not is_abs:
                return _join_posix(self.root, directory, fn)
            return _join_posix(directory, fn)
        return ""

    def build(self, binding=False):
        if self.is_vms:
            return self.build_vms(binding=binding)

        if self._posix:
            path = self._build_posix()
        else:
            path = self._build_pure()
        return self.out_grist() + path + self.out_member()

    def keep_only_parent(self):
        if not self.is_vms or (self.is_vms and self.base):
            self.base = None
            self.suffix = None
            self.member = None
        elif self.is_vms:
            self.parent = True

    def parse_vms(self, string):
        # Look for dev:[dir] or dev
        idx = string.find("]")

        if idx > 0:
            self.directory = string[: idx + 1]
        else:
            idx = string.find(":")
            if idx > 0:
                self.directory = string[: idx + 1]

        if idx > 0:
            string = string[idx + 1 :]

        # find suffix
        idx = string.rfind(".")
        if idx > 0:
            self.suffix = string[idx:]
            string = string[0:idx]

        # Leaves base
        self.root = None
        self.base = string

    def dir_flags(self, string: str) -> DirFlags:
        info = DirFlags()

        if string:
            idx = string.find(":")
            if idx > 0:
                info.dev = string[: idx + 1]
                info.dir = string[idx + 1 :]

                if len(info.dir) and info.dir[0] == "[":
                    info.flags = Dir.DEVDIR
                else:
                    info.flags = Dir.DEV
            else:
                info.dev = ""
                info.dir = string

                if string[:2] == "[]":
                    info.flags = Dir.EMPTY
                elif string[:2] == "[.":
                    info.flags = Dir.DOTDIR
                elif string[:2] == "[-":
                    info.flags = Dir.DASHDIR
                else:
                    info.flags = Dir.ABSDIR

        # But if its rooted in any way */
        if info.dir == "[000000]":
            info.flags = Dir.ROOT

        return info

    def build_vms(self, binding=False):
        info_root = self.dir_flags(self.root)
        info_dir = self.dir_flags(self.directory)

        res_path = ""
        g = grid[info_root.flags.value][info_dir.flags.value]

        directory = self.directory or ""
        root = self.root or ""

        if g == G_DIR:
            # take dir
            res_path += directory

        elif g == G_ROOT:
            # take root
            res_path += root

        elif g == G_VAD:
            # root's dev + abs directory
            res_path += info_root.dev + info_dir.dir

        elif g == G_DRD or g == G_DDD:
            # root's dev:[dir] + rel directory
            # sanity checks: root ends with ] */
            if self.root.endswith("]"):
                res_path += root[:-1]
            else:
                res_path += root

            # Add . if separating two -'s
            if g == G_DDD:
                res_path += "."

            # skip [ of dir
            res_path += info_dir.dir[1:]

        elif g == G_VRD:
            # root's dev + rel directory made abs
            res_path += info_root.dev
            res_path += "["

            # skip [. of rel dir */
            res_path += info_dir.dir[2:]

        # Now do the special :P modifier when no file was present.
        # (none)		(none)
        # [dir1.dir2]	[dir1]
        # [dir]		[000000]
        # [.dir]		[]
        # []		[]

        if res_path.endswith("]") and self.parent:
            i = len(res_path) - 1
            prev_c = None
            while i >= 0:
                idx = None
                c = res_path[i]
                if c == ".":
                    idx = i
                elif c == "-":
                    idx = i
                    if i != 0 and res_path[i - 1] == ".":
                        idx = i - 1

                if idx is not None:
                    res_path = res_path[:i] + "]"
                    break

                if c == "[" and prev_c != "]":
                    res_path = res_path[:i] + "[000000]"
                    break

                prev_c = c
                i -= 1

        without_dir = False
        if self.base:
            if not res_path:
                without_dir = True

            res_path += self.base

        # If there is no suffix, we append a "." onto all generated
        # names.  This keeps VMS from appending its own (wrong) idea
        # of what the suffix should be.
        if self.suffix:
            res_path += self.suffix
        elif binding and self.base:
            res_path += "."

        if without_dir and binding:
            res_path = "[]" + res_path

        return self.out_grist() + res_path + self.out_member()
