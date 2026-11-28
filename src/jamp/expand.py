import itertools
import re
from dataclasses import dataclass
from functools import cache

from jamp.classes import Exec, State, Vars
from jamp.jam_syntax import Arg, Node
from jamp.paths import Pathname

MAGIC_COLON = "\x01"
MAGIC_LEFT = "\x02"
MAGIC_RIGHT = "\x03"
_VAR_MAGIC = {":": MAGIC_COLON, "[": MAGIC_LEFT, "]": MAGIC_RIGHT}


def lol_get(lol: list, idx: int):
    if lol and idx < len(lol):
        return lol[idx]

    return []


def flatten(res: list):
    # try to remove one level
    if isinstance(res, list) and len(res) == 1:
        res = res[0]

    return res


def iter_var(var, skip_empty=True):
    if isinstance(var, str):
        yield var
    elif isinstance(var, list):
        yield from var
    else:
        raise TypeError(f"unexpected var for iteration: {var}")


def validate(var):
    if not isinstance(var, list):
        raise TypeError(f"validation: expected list, got: {var}")
    if len(var) > 0 and not isinstance(var[0], str):
        raise ValueError(f"validation: expected str on second level, got: {var[0]}")


def validate_lol(var):
    if not isinstance(var, list):
        raise TypeError(f"LOL validation: expected list, got: {var}")
    if len(var) > 0 and not isinstance(var[0], list):
        raise ValueError(
            f"LOL validation: expected list on second level, got: {var[0]}"
        )


def _read_var_body(var: str, i: int) -> tuple[str, int]:
    """Read the inside of `$(...)` starting at the first body character.

    `:` `[` `]` are swapped for the magic markers the editor looks for.
    Nested parentheses are kept. Returns the body and the index just past
    the closing `)`.
    """

    end = var.find(")", i)
    if end != -1 and var.find("(", i, end) == -1:
        inside = var[i:end]
        if ":" in inside or "[" in inside or "]" in inside:
            inside = (
                inside.replace(":", MAGIC_COLON)
                .replace("[", MAGIC_LEFT)
                .replace("]", MAGIC_RIGHT)
            )
        return inside, end + 1

    depth = 1
    parts: list[str] = []
    chunk = i
    n = len(var)
    while i < n and depth:
        ch = var[i]
        if ch == "(":
            depth += 1
            i += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                parts.append(var[chunk:i])
                return "".join(parts), i + 1
            i += 1
        elif ch in _VAR_MAGIC:
            parts.append(var[chunk:i])
            parts.append(_VAR_MAGIC[ch])
            i += 1
            chunk = i
        else:
            i += 1
    parts.append(var[chunk:i])
    return "".join(parts), i


_NOT_PLAIN = object()


def _plain_expansion(var: str, lol, state_vars):
    """Expand a string that contains one plain `$(name)`.

    Returns `_NOT_PLAIN` when the string has a modifier, a subscript, or more
    than one variable. `$(<)` / `$(>)` of length 4 are handled by the caller.
    """

    start = var.find("$(")
    if start < 0:
        return _NOT_PLAIN
    end = var.find(")", start + 2)
    if end < 0 or "$(" in var[end + 1 :]:
        return _NOT_PLAIN
    name = var[start + 2 : end]
    if (
        not name
        or ":" in name
        or "[" in name
        or "]" in name
        or "(" in name
    ):
        return _NOT_PLAIN
    if not (name.isidentifier() or name.isdigit() or name in ("<", ">")):
        return _NOT_PLAIN

    if name == "<":
        value = lol_get(lol, 0)
    elif name == ">":
        value = lol_get(lol, 1)
    elif len(name) == 1 and "1" <= name <= "9":
        value = lol_get(lol, int(name) - 1)
    elif state_vars is None:
        return _NOT_PLAIN
    else:
        value = state_vars.get(name)

    if not value:
        return []
    if not isinstance(value, list):
        value = [value]

    prefix = var[:start]
    suffix = var[end + 1 :]
    if not prefix and not suffix:
        return list(value)
    return [prefix + item + suffix for item in value]


def var_expand(
    var: str, lol: list | None, state_vars: Vars | dict, keep_max=True
):
    """
    var_expand() - variable-expand input string into list of strings

    Would just copy input to output, performing variable expansion,
    except that since variables can contain multiple values the result
    of variable expansion may contain multiple values (a list).  Properly
    performs "product" operations that occur in "$(var1)xxx$(var2)" or
    even "$($(var2))".

    Returns a newly created list.
    """

    # This gets alot of cases: $(<) and $(>)
    if len(var) == 4 and var[0] == "$" and var[1] == "(" and var[3] == ")":
        if (var[2] == "1") or (var[2] == "<"):
            return lol_get(lol, 0)
        if (var[2] == "2") or (var[2] == ">"):
            return lol_get(lol, 1)

    plain = _plain_expansion(var, lol, state_vars)
    if plain is not _NOT_PLAIN:
        return plain

    i = var.find("$(")
    if i == -1:
        return [var] if var else []

    prefix = var[:i]
    inside, i = _read_var_body(var, i + 2)

    # Recursively expand variable name & rest of input
    variables = var_expand(inside, lol, state_vars) if inside else []

    has_remainder = i < len(var)
    remainder = var_expand(var[i:], lol, state_vars) if has_remainder else []
    vals_out = []

    # Now produce the result chain
    for variable in variables:
        varname = variable

        # Look for a : modifier in the variable name
        colon_idx = variable.find(MAGIC_COLON)
        edits: Edits = None
        if colon_idx > 0:
            varname = variable[:colon_idx]
            edits = var_edit_parse(variable[colon_idx + 1 :])

        # Look for [x-y] subscripting
        # sub1 is x (0 default)
        # sub2 is length (-1 means forever)
        left_idx = variable.find(MAGIC_LEFT)
        sub1 = 0
        sub2 = 0

        subscript = False

        if left_idx > 0:
            subscript = True
            right_idx = varname[left_idx + 1 :].find(MAGIC_RIGHT)
            parts = varname[left_idx + 1 :][:right_idx].split("-")
            sub1 = int(parts[0]) - 1
            if len(parts) == 1:
                sub2 = sub1 + 1
            elif len(parts) == 2 and parts[1]:
                sub2 = int(parts[1])
            else:
                sub2 = -1

            varname = varname[0:left_idx]

        # Get variable value, specially handling $(<), $(>), $(n)
        value = None

        if varname == "<":
            value = lol_get(lol, 0)
        elif varname == ">":
            value = lol_get(lol, 1)
        elif len(varname) == 1 and varname[0] >= "1" and varname[0] <= "9":
            value = lol_get(lol, int(varname) - 1)
        else:
            value = state_vars.get(varname)
            if value is None:
                value = []

        if not isinstance(value, list):
            value = [value]

        if subscript:
            if sub2 == -1:
                value = value[sub1:]
            else:
                value = value[sub1:sub2]

        if not value and edits and edits.empty is not None:
            value = [edits.empty]

        if value and edits and edits.join is not None:
            value = [edits.join.join(value)]

        for val in value:
            if edits:
                if edits.filemods:
                    val = var_edit_file(val, edits)

                    if val == "":
                        continue

                if val and edits.upshift or edits.downshift:
                    val = var_edit_shift(val, edits)

                if edits.quote:
                    val = var_edit_quote(val)

            vals_out.append(val)

    if not vals_out:
        return []
    if not has_remainder:
        if not prefix:
            return vals_out
        return [prefix + val for val in vals_out]

    out = []
    product_args = []
    if prefix:
        product_args.append([prefix])
    product_args.append(vals_out)
    product_args.append(remainder)
    for product in itertools.product(*product_args):
        out.append("".join(product))
    return out


@dataclass
class Edits:
    f: None | Pathname
    parent: bool = False  # :P -- go to parent directory
    filemods: bool = False  # one of the above applied
    downshift: bool = False  # :L -- downshift result
    upshift: bool = False  # :U -- upshift result
    quote: bool = False  # :Q -- quote
    empty: None | str = None  # E -- default for empties
    join: None | str = None  # J -- join list with char
    zeroed: bool = False


# var_edit_parse() - parse : modifiers into PATHNAME structure
#
# The : modifiers in a $(varname:modifier) currently support replacing
# or omitting elements of a filename, and so they are parsed into a
# PATHNAME structure (which contains pointers into the original string).
#
# Modifiers of the form "X=value" replace the component X with
# the given value.  Modifiers without the "=value" cause everything
# but the component X to be omitted.  X is one of:
#
#  G <grist>
#  D directory name
#  B base name
#  S .suffix
#  M (member)
#  R root directory - prepended to whole path
#
# This routine sets:
#
#  f.xxx = None
#   leave the original component xxx
#
#  f.xxx = string
#   replace component xxx with string
#
#  f.xxx = ""
#   omit component xxx
#
# var_edit_file() below and path_build() obligingly follow this convention.
@cache
def var_edit_parse(colon_part: str):
    edits = Edits(f=Pathname())

    def strval(part):
        if len(part) == 0 or part[0] != "=":
            return "", 1

        colon_idx = part.find(MAGIC_COLON)
        if colon_idx > 0:
            return part[1:colon_idx], colon_idx + 2

        return part[1:], len(part[1:]) + 2  # skip modificator + '=' + text

    def fileval(colon_part):
        edits.filemods = True

        if not colon_part or colon_part[0] != "=":
            if not edits.zeroed:
                edits.f.zero()
                edits.zeroed = True

            return None, 1

        val, skip = strval(colon_part)
        return val, skip

    i = 0
    while i < len(colon_part):
        skip = 1
        match colon_part[i]:
            case "L":
                edits.downshift = True
            case "U":
                edits.upshift = True
            case "Q":
                edits.quote = True
            case "P":
                edits.parent = True
                edits.filemods = True
            case "@":
                pass
            case "E":
                edits.empty, skip = strval(colon_part[i + 1 :])
            case "J":
                edits.join, skip = strval(colon_part[i + 1 :])
            case "G":
                edits.f.grist, skip = fileval(colon_part[i + 1 :])
            case "R":
                edits.f.root, skip = fileval(colon_part[i + 1 :])
            case "D":
                edits.f.directory, skip = fileval(colon_part[i + 1 :])
            case "B":
                edits.f.base, skip = fileval(colon_part[i + 1 :])
            case "S":
                edits.f.suffix, skip = fileval(colon_part[i + 1 :])
            case "M":
                edits.f.member, skip = fileval(colon_part[i + 1 :])
            case _:
                # just ignore for now
                # in original it stops here, but I decided to just skip
                # unexpected chars
                pass

        i += skip

    return edits


# var_edit_file() - copy input target name to output, modifying filename
def var_edit_file(path: str, edits: Edits):
    res_path = Pathname()
    res_path.parse(path)

    # Replace any res_path with edits.f
    if edits.f.grist is not None:
        res_path.grist = edits.f.grist

    if edits.f.root is not None:
        res_path.root = edits.f.root

    if edits.f.directory is not None:
        res_path.directory = edits.f.directory

    if edits.f.base is not None:
        res_path.base = edits.f.base

    if edits.f.suffix is not None:
        res_path.suffix = edits.f.suffix

    if edits.f.member is not None:
        res_path.member = edits.f.member

    # if requested, modify res_path to point to parent
    if edits.parent:
        res_path.keep_only_parent()

    # put filename back together
    return res_path.build()


def var_edit_shift(string: str, edits: Edits):
    # Handle upshifting, downshifting now
    if edits.upshift:
        return string.upper()
    elif edits.downshift:
        return string.lower()


def var_edit_quote(string):
    # Handle quoting now
    return string.replace("\\", "\\\\")


def var_string(
    var: str, lol: list, state_vars: Vars | dict, targets_cnt: int, alone=False
):
    parts: list[str] = []
    i = 0
    n = len(var)
    while i < n:
        begin = i
        while i < n and var[i].isspace():
            i += 1
        if i > begin:
            parts.append(var[begin:i])
        if i >= n:
            break

        begin = i
        dollar_found = False
        while i < n and not var[i].isspace():
            if var[i] == "$" and i + 1 < n and var[i + 1] == "(":
                dollar_found = True
            i += 1

        text = var[begin:i]
        if not dollar_found:
            parts.append(text)
            continue

        if alone and targets_cnt == 1 and "$(<)" in text:
            # easy case, no need to expand the list
            text = text.replace("$(<)", "<NINJA_SIGIL>out")

        if alone and text == "$(<)":
            parts.append("<NINJA_SIGIL>out")
        elif alone and text == "$(>)":
            parts.append("<NINJA_SIGIL>in <NINJA_SIGIL>n")
        else:
            parts.append(" ".join(var_expand(text, lol, state_vars, keep_max=False)))

    return "".join(parts)


def _expand(state: State, arg: Arg | tuple | str, skip_empty: bool) -> list:
    """Expand an argument whose recursive results are already lists."""
    if arg is None or (skip_empty and arg == ""):
        return []
    if arg == "":
        return [""]
    if isinstance(arg, str):
        if "$(" not in arg:
            return [arg]
        return var_expand(arg, state.params, state.vars)
    if isinstance(arg, Exec):
        from jamp.executors import Result

        execval = arg.execute(state)
        if execval is None:
            return []
        if isinstance(execval, Result):
            validate(execval.val)
            return execval.val
        raise TypeError(f"expected result, got {execval}")
    if isinstance(arg, Arg):
        return _expand(state, arg.value, skip_empty)
    if isinstance(arg, list):
        res = []
        for item in arg:
            res.extend(_expand(state, item, skip_empty))
        return res

    print(type(arg))
    raise TypeError(f"could not expand arg: {arg}")


def expand(state: State, arg: Arg | tuple | str, skip_empty=True):
    """Make list of strings from some type of an argument."""
    res = _expand(state, arg, skip_empty)
    if type(res) is not list or (res and type(res[0]) is not str):
        validate(res)
    return res


def expand_lol(state: State, arg: tuple):
    """Make string from some type of an argument"""

    if isinstance(arg, tuple) and len(arg) and arg[0] == Node.LOL:
        res = [expand(state, lol_list) for lol_list in arg[1:]]
    elif isinstance(arg, list):
        res = [[expand(state, item) for item in arg]]
    else:
        raise TypeError(f"could not expand LOL: {arg}")

    validate_lol(res)
    return res


def re_expand(state: State, string: str, params: list):
    def exp(m: re.Match[str]) -> str:
        expanded = var_expand(m.string[m.start() : m.end()], params, state.vars)
        return " ".join(expanded)

    return re.sub(r"\$\([^\(]+\)", exp, string)
