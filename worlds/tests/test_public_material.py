"""worlds/ is PUBLIC: nothing read from production goes in any file under it (DESIGN.md §1, README).

A file under ``worlds/`` may hold only what is public already (coord's public migrations, the public
repositories) or made up. The test cannot read the cited repositories (they are not in this one),
so ``coord/public-tokens.toml`` (THE LISTING) is the reviewed claim, one public source per token,
and this test is what keeps a token from slipping in unreviewed.

WHAT IS READ. The contents of every file under ``worlds/`` (``scanned_files``): qworld/, tests/,
coord/ (the listing included), README.md and DESIGN.md, whatever the extension. Only tool caches
(``SKIP_DIRS``) are left out, and a file's name is not read. A file that is not UTF-8 text fails: a
scanner that cannot read a file cannot vouch for it. Of each file, ``units`` gives two parts.
WRITTEN is the text a person writes: the comments and string literals of code (Python, SQL, TOML),
the strings of JSON, all of any other file. PROSE is the prose among it: Python comments and
docstrings, SQL comments, TOML comments and the values of ``PROSE_KEYS``, nothing of JSON (data: a
profile has its own validator), all of any other file. THE LISTING is read apart
(``listing_figures``): its comments and every one of its values (each a source, written as prose)
are PROSE, and its keys and table names are neither (a key is the token it claims). It keeps one
entry, table header or comment to a line (``listing_lines``), so a reader of lines sees all of it.

THREE RULES, one per shape a production fact takes.

1. Id-like tokens, in ALL the text of every file (code included, and all of the listing: a key of
   an id section is listed by being one): a uuid (its hyphenated text, any case), a uuid
   abbreviated to its first group and ``-...``, and a run of eight or more hex digits holding a
   letter and a digit. A run is read whole (a hex digit touching it belongs to it) unless an ASCII
   letter that is no hex digit touches it, which makes it part of a word: so a Unicode escape, a
   ``0x`` constant and the letter-prefixed commit ids of the migrator image's tag are not read.
   ``_`` separates a run like ``-``, ``.``, a space or any character other than an ASCII letter or
   digit, so ``w_<hex>_qworld`` reads ``<hex>``; an abbreviated uuid after ``_`` is read too. Not
   id-like: a ``sha256:`` content digest written in full (it names content, never a row) and the
   fraction and exponent of a decimal float (the run after ``<digit>.`` in a float such as
   FLT_MAX). Each token is listed with where a reader finds it: ``[commits]`` (a commit of a
   ``PUBLIC_REPOS`` repository), ``[other_commits]`` (a commit of another fleet repository: an
   opaque source-control id, the value names the repository), ``[sessions]`` (a Session-Id
   trailer), ``[public_text]`` (quoted from a public file) or ``[synthetic]``; or it is a synthetic
   value (below).

2. Figures: an integer of two or more digits standing on its own, a comma-grouped one (``N,NNN``)
   and a k/M one (``N.Nk``). Two readings, against the same exemptions:
     * in the WRITTEN text of every file, a figure after the word "production" on its line, and
       any comma-grouped or k/M figure;
     * in the PROSE of every file, every figure.
   THE LIMIT, kept so test data stays readable: a bare figure (neither comma-grouped nor k/M) in a
   string literal of code (a Python or SQL string, a JSON string, a TOML value outside
   ``PROSE_KEYS`` in any TOML file but the listing) is not read unless the word "production" comes
   before it on its line. A count written bare there (``"<N> open alerts"``, ``SELECT 'there were
   <N> rows'``) passes this test; reading string literals for figures is the reviewer's.
   ``ScannerTests`` pins the limit, so a change to it changes this text.
   Not figures (``figures``): dates (``YYYY-MM-DD`` with an optional time, ``YYYY-MM``,
   ``year N``) and times of day; PostgreSQL's numeric SQLSTATEs (``SQLSTATES``); line references
   (``:N``, ``:N-M``, ``:N,M``, ``line N``, ``lines N-M``, ``lines N and M``); versions (any
   dotted number, and a number after a name in ``VERSIONED``); references (``§N``, ``#N``,
   ``review finding N``, and the number that starts a line of a numbered heading or list);
   Unicode code points (``U+NNNN``); regex bounds (``{N}``, ``{N,M}``); a number with a leading
   zero (a code or a padded field, never a count); single digits; and digits inside a name
   (``_01``, ``v2``, ``pr-1060``, ``3rd``). Any other figure is listed under ``[figures."<glob>"]``
   with where a reader finds it. The glob is a path relative to ``worlds/`` (fnmatch, whose ``*``
   also crosses ``/``; ``|`` separates alternatives). A figure is a small number, so a listing
   names the files it may stand in: one listed for DESIGN.md does not pass in coord/CASES.md.
   In THE LISTING, a figure in the value of a ``[figures."<glob>"]`` entry passes when that same
   table lists it (a source may restate the figures of its own table); every other figure of the
   listing, in a comment or in any value, is exempt or listed under a table whose glob names the
   listing (``[figures."coord/public-tokens.toml"]``), like any file's.

3. Account labels, in ALL the text of every file: the ``<label>`` of a sync-conflict sidecar name
   ``<file>.conflict-<label>-<YYYY-MM-DDTHH-MM-SSZ>``, and a quoted name followed by a quoted
   sidecar stamp (``"<label>", "<YYYY-MM-DDTHH-MM-...>"``, an f-string stamp included), the form
   qontinui-web's memhold migration and the memhold recipe pass them in. Each is listed under
   ``[account_labels]`` with the public source that names it, or under ``[synthetic]``; and every
   ``[account_labels]`` entry is one a file other than the listing carries (the section lists the
   labels the memhold case holds, nothing else).

SYNTHETIC VALUES (for whoever adds a test). A made-up id passes without a listing in one shape:
  * a COUNTER UUID, ``00000000-0000-V000-W000-00000000NNNN`` with V in {0, 4}, W in {0, 8} and
    NNNN any four hex digits (``COUNTER_UUID``): zero but for the version and variant nibbles and
    the last four digits, which no id generator produces (a random uuid draws its bits at random, a
    time-ordered one starts with its timestamp). ``uuid.UUID(int=n)`` for an n of at most four hex
    digits is one, and so is the nil uuid.
Any other made-up id or label is listed under ``[synthetic]`` with what it is, or assembled at run
time from pieces so no literal holds it, as ``ScannerTests`` does. Rule 1 reads a made-up name like
any text: a world name ``w_<hex>_qworld`` or a key ``<prefix>_<hex>`` holds an id when ``<hex>`` is
a run of eight or more hex digits holding a letter and a digit (``w_sc_qworld`` and ``w_t1_qworld``
hold none, and neither does ``w_s<hex>_qworld``, whose run a letter that is no hex digit touches).
A made-up figure in test CODE (a number, a name) needs nothing; in a string literal it is read only
after the word "production" or when comma-grouped or k/M (THE LIMIT); in a comment or docstring it
is listed like any other figure, under ``[figures."tests/<file>.py"]``.

WHEN THIS FAILS. Read the token at the file:line it names. A value read from production (a row id,
a count, the date of an incident, a label) is removed, never listed: there is no public place for it.
A public value is listed with the place a reader finds it (``<repo> <commit>:<path>:<line>``); a
made-up one is rewritten into the synthetic shape or listed with what it is. The figures failure
prints the TOML to paste, with ``<where a reader finds it>`` for the source to fill in (into the
file's table when it has one: TOML defines a table once; a figure of the listing's own text goes
under ``[figures."coord/public-tokens.toml"]``). Adding a line to ``coord/public-tokens.toml`` is a
review: the reviewer checks the source it names.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _pg  # noqa: E402  (sys.path)

import ast  # noqa: E402
import fnmatch  # noqa: E402
import io  # noqa: E402
import re  # noqa: E402
import tokenize  # noqa: E402
import tomllib  # noqa: E402
import unittest  # noqa: E402
import uuid  # noqa: E402

WORLDS = _pg.WORLDS
#: the listing, relative to worlds/: the reviewed claim, and a file this test reads like any other
LISTING = "coord/public-tokens.toml"
ALLOW = WORLDS / LISTING
FORMAT = "qworld-public-tokens/v2"
#: tool caches: written by running things, never committed
SKIP_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".hypothesis"})
#: the public repositories a [commits] entry may name; any other repository's commit is [other_commits]
PUBLIC_REPOS = ("qontinui-web", "qontinui-stack")
ID_SECTIONS = ("commits", "other_commits", "sessions", "public_text", "synthetic")
SECTIONS = ID_SECTIONS + ("account_labels", "figures")
#: TOML keys whose string values are prose (a declaration's intent, a mutant's or an override's why)
PROSE_KEYS = frozenset({"intent", "why", "note", "notes", "reason", "description", "summary", "comment"})

# -- rule 1: id-like tokens ---------------------------------------------------------------------

UUID = re.compile(r"(?<![0-9A-Fa-f-])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
                  r"(?![0-9A-Fa-f-])")
#: a whole hex run: an ASCII letter that is no hex digit touching it makes it part of a word; "_" separates
HEX = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{8,}(?![0-9A-Za-z])")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
#: the fraction and exponent of a decimal float, read as a hex run when it follows "<digit>."
FLOAT_TAIL = re.compile(r"[0-9]+[eE][0-9]*")
COUNTER_UUID = re.compile(r"00000000-0000-[04]000-[08]000-00000000[0-9a-f]{4}")
#: an abbreviated uuid, its first group then ``-...``: an id even when the group holds no letter
ABBREVIATED_UUID = re.compile(r"(?<![0-9A-Za-z-])[0-9a-fA-F]{8}(?=-(?:\.\.\.|…))")


def id_tokens(text: str) -> list[str]:
    """The uuid and hex id-like tokens of a text, lower case (a hex run counts only with a letter and a digit)."""
    text = DIGEST.sub(" ", text)
    out = [m.group(0).lower() for m in UUID.finditer(text)]
    text = UUID.sub(" ", text)
    out += [m.group(0).lower() for m in ABBREVIATED_UUID.finditer(text)]
    text = ABBREVIATED_UUID.sub(" ", text)
    for m in HEX.finditer(text):
        token = m.group(0)
        if not (re.search(r"[a-fA-F]", token) and re.search(r"[0-9]", token)):
            continue
        if FLOAT_TAIL.fullmatch(token) and re.search(r"[0-9]\.$", text[:m.start()]):
            continue
        out.append(token.lower())
    return out


def is_synthetic_id(token: str) -> bool:
    """A made-up id in the one shape that needs no listing (a counter uuid)."""
    return COUNTER_UUID.fullmatch(token) is not None


# -- rule 2: figures ----------------------------------------------------------------------------

#: PostgreSQL's numeric SQLSTATEs (Appendix A, "PostgreSQL Error Codes"); codes holding a letter are no figure
SQLSTATES = frozenset("""
00000 01000 01003 01004 01006 01007 01008 02000 02001 03000 08000 08001 08003 08004 08006 08007 09000
20000 21000 22000 22001 22002 22003 22004 22005 22007 22008 22009 22010 22011 22012 22013 22014 22015
22016 22018 22019 22021 22022 22023 22024 22025 22026 22027 22030 22031 22032 22033 22034 22035 22036
22037 22038 22039 23000 23001 23502 23503 23505 23514 24000 25000 25001 25002 25003 25004 25005 25006
25007 25008 26000 27000 28000 34000 38000 38001 38002 38003 38004 39000 39001 39004 40000 40001 40002
40003 42000 42501 42601 42602 42611 42622 42701 42702 42703 42704 42710 42712 42723 42725 42803 42804
42809 42830 42846 42883 42939 44000 53000 53100 53200 53300 53400 54000 54001 54011 54023 55000 55006
57000 57014 58000 58030 72000
""".split())
#: names a number after which is a version or a standard's number, not a figure
VERSIONED = ("PostgreSQL", "Postgres", "postgres", "psql", "pg_dump", "pg_restore", "PG", "pg", "pgvector",
             "Python", "python", "Ubuntu", "ubuntu", "Debian", "RFC", "ISO", "UTF", "utf", "Unicode", "AGPL",
             "GPL", "TOML", "glibc")
_DATE = (r"(?<![0-9])[0-9]{4}-(?:[0-9]{2}-[0-9]{2}(?:/[0-9]{2})?(?:[T ][0-9]{2}[:-][0-9]{2}(?:[:-][0-9]{2}(?:\.[0-9]+)?)?"
         r"(?:Z|[+-][0-9]{2}(?::?[0-9]{2})?)?)?|(?:0[1-9]|1[0-2]))(?![0-9])"  # a full date (valid or not), a year-month
         r"|\byear\s*(?:[<>]=?\s*)?[0-9]{1,4}(?![0-9])(?:\s+(?:and|or|to)\s+[0-9]{1,4}(?![0-9]))*")  # year 9999
_TIME = (r"(?<![\w.:])(?:[01]?[0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9](?:\.[0-9]+)?)?"
         r"(?:Z|[+-][0-9]{2}(?::?[0-9]{2})?)?(?![\w:])")
_LINES = (r":[0-9]+(?:[-–][0-9]+)?(?:,[0-9]+(?:[-–][0-9]+)?)*"
          r"|\blines?\s+[0-9]+(?:\s*[-–]\s*[0-9]+)?(?:(?:\s*,\s*|\s+(?:and|or|to)\s+)[0-9]+(?:\s*[-–]\s*[0-9]+)?)*")
_VERSION = (r"\b(?:" + "|".join(VERSIONED) + r")[\s-]?v?[0-9]{1,4}(?:\.[0-9]+)*(?![0-9])\+?"
            r"(?:\s*(?:,|/|and|or|to)\s*[0-9]{1,2}(?:\.[0-9]+)*(?![0-9])\+?)*")  # psql 16 and 17; RFC 3339
_REFERENCE = (r"§+\s*[0-9]+(?:\.[0-9]+)*(?:\s*[-–]\s*[0-9]+(?:\.[0-9]+)*)?|#[0-9]+"
              r"|\b[Rr]eview\s+findings?\s+[0-9]+(?:\s*(?:[-–,]|\.\.|and)\s*[0-9]+)*"
              r"|^\s*(?:#+\s*|--+\s*)?findings?\s+[0-9]+"  # "review" ended the line before
              r"|\bU\+[0-9A-Fa-f]{4,6}|\{[0-9]+(?:,[0-9]*)?\}")
#: a line's own numbering: a numbered heading or list item (``## N. x``, ``N. x``, ``# N) x``, ``-- N. x``)
_ORDINAL = r"^\s*(?:#+\s*|--+\s*|[-*]\s+)?[0-9]+(?:\.[0-9]+)*[.)](?=\s|$)"
#: stripped before figures are read, in this order (a time before a line reference: 13:37 is no line)
_NOT_FIGURES = [re.compile(p) for p in (_ORDINAL, DIGEST.pattern, UUID.pattern, ABBREVIATED_UUID.pattern, _DATE, _TIME,
                                        _LINES, _VERSION, _REFERENCE)]
_NAME_DIGITS = re.compile(r"(?<=[A-Za-z_])-[0-9]+")  # pr-1060, gate-17: digits that end a name
_NUMBER = re.compile(r"(?<![\w.,])[0-9](?:[0-9,.]*[0-9])?(?:[kKM](?![\w]))?")
_GROUPED = re.compile(r"[0-9]{1,3}(?:,[0-9]{3})+")
_SCALED = re.compile(r"[0-9]+(?:\.[0-9]+)?[kKM]")
FIGURE_KEY = re.compile(r"[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+(?:\.[0-9]+)?[kKM]|[1-9][0-9]+")


def figures(text: str) -> list[str]:
    """The figures of a text: what is left after the exemptions (the module docstring's rule 2)."""
    for pattern in _NOT_FIGURES:
        text = pattern.sub(" ", text)
    text = _NAME_DIGITS.sub(" ", text)  # a hex id's digits touch its letters, so no figure is read in one
    out = []
    for m in _NUMBER.finditer(text):
        token, after = m.group(0), text[m.end():m.end() + 1]
        if after.isalnum() or after == "_":
            continue  # digits inside a word: 3rd, 10x, 64bit
        if _SCALED.fullmatch(token) or _GROUPED.fullmatch(token):
            out.append(token)
            continue
        if "." in token:
            continue  # a decimal or a dotted version
        for part in token.split(","):  # a comma list of small numbers: 1,2,3
            if len(part) >= 2 and not part.startswith("0") and part not in SQLSTATES:
                out.append(part)
    return out


def grouped(figure: str) -> bool:
    """True for a comma-grouped or k/M figure: read in all the WRITTEN text, not only prose."""
    return bool(_GROUPED.fullmatch(figure) or _SCALED.fullmatch(figure))


_PRODUCTION = re.compile(r"\bproduction\b", re.IGNORECASE)
Units = list[tuple[int, str]]  # (line number, one line of text)


def _lines(first: int, text: str) -> Units:
    return [(first + k, part) for k, part in enumerate(text.split("\n"))]


def _python_units(text: str) -> tuple[Units, Units] | None:
    """(written, prose) of Python source: comments and string literals; comments and docstrings."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
        tree = ast.parse(text)
    except (SyntaxError, tokenize.TokenError, ValueError):
        return None
    comments = [(t.start[0], t.string) for t in tokens if t.type == tokenize.COMMENT]
    docstrings = {id(node.value) for node in ast.walk(tree)
                  if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)}
    written, prose_ = list(comments), list(comments)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            units = _lines(node.lineno, node.value)
            written.extend(units)
            if id(node) in docstrings:
                prose_.extend(units)
    return written, prose_


def _sql_units(text: str) -> tuple[Units, Units]:
    """(written, prose) of SQL: comments and quoted literals; comments (``--`` and nested ``/* */``)."""
    comments: Units = []
    literals: Units = []
    depth, quote, start = 0, "", 0
    for number, line in enumerate(text.splitlines(), 1):
        i, start = 0, 0
        while i < len(line):
            if depth:
                if line.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif line.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                    if not depth:
                        comments.append((number, line[start:i]))
                else:
                    i += 1
            elif quote:
                if line[i] == quote:
                    literals.append((number, line[start:i]))
                    quote = ""
                i += 1
            elif line[i] in "'\"":
                quote, start, i = line[i], i + 1, i + 1
            elif line.startswith("--", i):
                comments.append((number, line[i:]))
                break
            elif line.startswith("/*", i):
                depth, start, i = 1, i, i + 2
            else:
                i += 1
        if depth:
            comments.append((number, line[start:]))
        elif quote:
            literals.append((number, line[start:]))
    return comments + literals, comments


def _toml_parts(text: str) -> tuple[Units, Units, Units]:
    """(comments, string values, the string values of PROSE_KEYS) of TOML text: no key or table name is in one."""
    comments: Units = []
    values: Units = []
    prose_values: Units = []
    i, n = 0, len(text)
    word = key = value_of = ""  # value_of: the key whose value is being read ("" in key position)
    stack: list[tuple[str, str]] = []  # open arrays and inline tables of a value, with the value_of to restore

    def take(start: int, end: int) -> None:
        units = _lines(text.count("\n", 0, start) + 1, text[start:end])
        values.extend(units)
        if value_of in PROSE_KEYS:
            prose_values.extend(units)

    while i < n:
        c = text[i]
        if text.startswith(('"""', "'''"), i):
            end = text.find(text[i:i + 3], i + 3)
            end = n if end < 0 else end
            if value_of:
                take(i + 3, end)
            i = end + 3
            continue
        if c in "\"'":
            j = i + 1
            while j < n and text[j] not in (c, "\n"):
                j += 2 if (c == '"' and text[j] == "\\") else 1
            if value_of:
                take(i + 1, j)
            else:
                key = text[i + 1:j]
            i = j + 1
            continue
        if c == "#":
            end = text.find("\n", i)
            end = n if end < 0 else end
            comments.append((text.count("\n", 0, i) + 1, text[i:end]))
            i = end
            continue
        if c.isalnum() or c in "_-":
            word += c
            i += 1
            continue
        if word:
            key, word = word, ""
        if c == "=":
            value_of = key
        elif c == "[" and value_of:
            stack.append(("[", value_of))
        elif c == "{":
            stack.append(("{", value_of))
            value_of = ""
        elif c in "]}" and stack:
            value_of = stack.pop()[1]
        elif c == "," and stack and stack[-1][0] == "{":
            value_of = ""
        elif c == "\n" and not stack:
            value_of = ""
        i += 1
    return comments, values, prose_values


def _toml_units(text: str) -> tuple[Units, Units]:
    """(written, prose) of TOML: comments and string values; comments and the values of PROSE_KEYS."""
    comments, values, prose_values = _toml_parts(text)
    return comments + values, comments + prose_values


_JSON_STRING = re.compile(r'"(?:[^"\\\n]|\\.)*"')


def units(path: Path, text: str) -> tuple[Units, Units]:
    """(written, prose) of a file, one line per unit (the listing's figures are ``listing_figures``'s).

    WRITTEN is the text a person writes: comments and string literals of code (Python, SQL, TOML),
    the strings of JSON, all of any other file. PROSE is its prose: Python comments and docstrings,
    SQL comments, TOML comments and PROSE_KEYS values, nothing of JSON, all of any other file.
    """
    everything = list(enumerate(text.splitlines(), 1))
    if path.suffix == ".py":
        python = _python_units(text)
        return python if python is not None else (everything, everything)  # not Python: all of it
    if path.suffix == ".sql":
        return _sql_units(text)
    if path.suffix == ".toml":
        return _toml_units(text)
    if path.suffix == ".json":
        return [(n, s) for n, line in everything for s in _JSON_STRING.findall(line)], []
    return everything, everything


Entry = tuple[int, tuple[str, ...], str | None, object]  # (line, table, key, value); a header: key None


def listing_lines(text: str) -> list[Entry]:
    """The listing read a line at a time: (line, table, key, value) for each entry, (line, table, None, None)
    for each table header, nothing for a comment or a blank line.

    The listing keeps one entry, table header or comment to a line, so this reader sees all it holds: a
    line TOML cannot read on its own (a multi-line value, an array of tables) raises ValueError, and the
    well-formed test checks that the lines rebuild the document tomllib reads.
    """
    out: list[Entry] = []
    table: tuple[str, ...] = ()
    for number, line in enumerate(text.splitlines(), 1):
        try:
            entry = tomllib.loads(line)
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"{LISTING}:{number} is not one entry, table header or comment") from exc
        if line.lstrip().startswith("["):
            path: list[str] = []
            node: object = entry
            while isinstance(node, dict) and len(node) == 1:
                (name, node), = node.items()
                path.append(name)
            if node != {}:
                raise ValueError(f"{LISTING}:{number} is not a [table] header")
            table = tuple(path)
            out.append((number, table, None, None))
        else:
            out.extend((number, table, key, value) for key, value in entry.items())
    return out


def listing_figures(text: str) -> list[tuple[int, str]]:
    """(line, figure) for every figure the listing holds outside its keys and table names, each once.

    Its comments and its values are prose, so every figure of them is read; a figure in the value of a
    ``[figures."<glob>"]`` entry is left out when that same table lists it (a source may restate the
    figures of its own table). What is left must be exempt or listed for LISTING, like any file's figure.
    """
    doc = tomllib.loads(text)
    comments, _, _ = _toml_parts(text)
    out = {(number, f) for number, line in comments for f in figures(line)}
    for number, table, key, value in listing_lines(text):
        if key is None:
            continue
        own = (doc.get("figures") or {}).get(table[1], {}) if len(table) == 2 and table[0] == "figures" else {}
        for part in str(value).split("\n"):
            out.update((number, f) for f in figures(part) if f not in own)
    return sorted(out)


def is_listing(path: Path) -> bool:
    """True for the listing, as the scan names it (absolute) or as a test names it (relative to worlds/)."""
    return path == ALLOW or path.as_posix() == LISTING


def file_figures(path: Path, text: str) -> list[tuple[int, str]]:
    """(line, figure) for every figure rule 2 reads in a file, each once."""
    if is_listing(path):
        return listing_figures(text)
    written, prose_ = units(path, text)
    out: set[tuple[int, str]] = set()
    for number, line in written:
        m = _PRODUCTION.search(line)
        if m:
            out.update((number, f) for f in figures(line[m.end():]))
        out.update((number, f) for f in figures(line) if grouped(f))
    for number, line in prose_:
        out.update((number, f) for f in figures(line))
    return sorted(out)


# -- rule 3: account labels ---------------------------------------------------------------------

_STAMP = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-"
SIDECAR_NAME = re.compile(r"\.conflict-([A-Za-z0-9_]+(?:-[A-Za-z0-9_]+)*?)-" + _STAMP)
LABEL_ARGUMENT = re.compile(r"[\"']([A-Za-z0-9_.-]+)[\"'],\s*f?[\"']" + _STAMP)


def account_labels(text: str) -> list[tuple[int, str]]:
    """(line, label) for every account label of a text (the module docstring's rule 3)."""
    out = []
    for pattern in (SIDECAR_NAME, LABEL_ARGUMENT):
        out.extend((text.count("\n", 0, m.start(1)) + 1, m.group(1)) for m in pattern.finditer(text))
    return sorted(set(out))


def label_sites(files: list[tuple[str, str]]) -> tuple[dict[str, list[str]], set[str]]:
    """({label: ["<rel>:<line>", ...]}, the labels some file other than the listing carries) of (rel, text).

    The listing is read for labels like any file, but it cannot vouch for its own [account_labels] entries.
    """
    found: dict[str, list[str]] = {}
    carried: set[str] = set()
    for rel, text in files:
        for number, label in account_labels(text):
            found.setdefault(label, []).append(f"{rel}:{number}")
            if rel != LISTING:
                carried.add(label)
    return found, carried


# -- the listing and the files ------------------------------------------------------------------


def listing() -> dict:
    return tomllib.loads(ALLOW.read_text(encoding="utf-8"))


def allowed_ids(doc: dict | None = None) -> set[str]:
    """The tokens of the id sections of a listing (the committed one by default), lower case."""
    doc = listing() if doc is None else doc
    return {str(token).lower() for section in ID_SECTIONS for token in (doc.get(section) or {})}


def glob_matches(glob: str, path: str) -> bool:
    """A [figures."<glob>"] key against a path relative to worlds/: fnmatch, ``|`` between alternatives."""
    return any(fnmatch.fnmatchcase(path, alternative) for alternative in glob.split("|"))


def figure_allowed(doc: dict, path: str, figure: str) -> bool:
    return any(glob_matches(glob, path) and figure in table for glob, table in (doc.get("figures") or {}).items())


def unlisted_ids(rel: str, text: str, listed: set[str]) -> dict[str, list[str]]:
    """{token: ["<rel>:<line>", ...]} for each id-like token of a file that is neither listed nor synthetic."""
    out: dict[str, list[str]] = {}
    for number, line in enumerate(text.splitlines(), 1):
        for token in id_tokens(line):
            if token not in listed and not is_synthetic_id(token):
                out.setdefault(token, []).append(f"{rel}:{number}")
    return out


def unlisted_figures(doc: dict, rel: str, path: Path, text: str) -> list[tuple[str, int, str]]:
    """(rel, line, figure) for each figure of a file that is neither exempt nor listed for it in ``doc``."""
    return [(rel, number, figure) for number, figure in file_figures(path, text)
            if not figure_allowed(doc, rel, figure)]


def paste_this(unlisted: list[tuple[str, int, str]]) -> str:
    """The [figures."<file>"] TOML for unlisted (path, line, figure), each source left to fill in."""
    out = []
    for path in sorted({p for p, _, _ in unlisted}):
        lines_of: dict[str, list[int]] = {}
        for p, line, figure in unlisted:
            if p == path:
                lines_of.setdefault(figure, []).append(line)
        out.append(f'[figures."{path}"]')
        out.extend(f'"{figure}" = "<where a reader finds it>"  # line {", ".join(map(str, sorted(lines)))}'
                   for figure, lines in sorted(lines_of.items()))
        out.append("")
    return "\n".join(out)


def scanned_files() -> list[Path]:
    """Every file under worlds/ but tool caches, the listing included."""
    return sorted(p for p in WORLDS.rglob("*")
                  if p.is_file() and not SKIP_DIRS.intersection(p.relative_to(WORLDS).parts))


def texts() -> list[tuple[str, Path, str]]:
    """(path relative to worlds/, path, text) of every scanned file that is UTF-8."""
    out = []
    for path in scanned_files():
        try:
            out.append((path.relative_to(WORLDS).as_posix(), path, path.read_text(encoding="utf-8")))
        except UnicodeDecodeError:
            pass
    return out


class PublicMaterialTests(unittest.TestCase):
    def test_the_listing_is_well_formed(self) -> None:
        doc = listing()
        self.assertEqual(doc.get("format"), FORMAT)
        self.assertEqual(set(doc) - {"format"} - set(SECTIONS), set(), "unknown sections")
        # one entry, table header or comment to a line, so listing_figures reads all of it
        rebuilt: dict = {}
        for number, table, key, value in listing_lines(ALLOW.read_text(encoding="utf-8")):
            node = rebuilt
            for name in table:
                node = node.setdefault(name, {})
            if key is not None:
                self.assertIsInstance(value, str, f"{LISTING}:{number}: a value is a source, a string")
                node[key] = value
        self.assertEqual(rebuilt, doc, "read a line at a time, the listing is not the document tomllib reads")
        for section in ID_SECTIONS + ("account_labels",):
            for token, source in (doc.get(section) or {}).items():
                self.assertIsInstance(source, str, f"{section}.{token}")
                self.assertTrue(source.strip(), f"{section}.{token} names no source")
        public = "(?:" + "|".join(map(re.escape, PUBLIC_REPOS)) + r")(?=[\s:(,])"
        for token, source in (doc.get("commits") or {}).items():
            self.assertRegex(token, r"^[0-9a-f]{7,40}$", f"commits.{token}")
            self.assertRegex(source, "^" + public,
                             f"commits.{token} must name a public repository first: {PUBLIC_REPOS}")
        for token, source in (doc.get("other_commits") or {}).items():
            self.assertRegex(token, r"^[0-9a-f]{7,40}$", f"other_commits.{token}")
            self.assertRegex(source, r"^qontinui-[a-z-]+(?=[\s:(,])",
                             f"other_commits.{token} must name its repository first")
            self.assertNotRegex(source, "^" + public,
                                f"other_commits.{token}: a public repository's commit is [commits]")
        for token in doc.get("account_labels") or {}:
            self.assertRegex(token, r"^[A-Za-z0-9_.-]+$", f"account_labels.{token}")
        for glob, table in (doc.get("figures") or {}).items():
            self.assertIsInstance(table, dict, f"figures.{glob} is a table of figure = source")
            for alternative in glob.split("|"):
                self.assertTrue(any(fnmatch.fnmatchcase(rel, alternative) for rel, _, _ in texts()),
                                f"figures.{glob}: {alternative} matches no file")
            for figure, source in table.items():
                self.assertRegex(figure, "^(?:" + FIGURE_KEY.pattern + ")$", f"figures.{glob}.{figure}")
                self.assertIsInstance(source, str, f"figures.{glob}.{figure}")
                self.assertTrue(source.strip(), f"figures.{glob}.{figure} names no source")

    def test_every_file_is_read(self) -> None:
        unreadable = []
        for path in scanned_files():
            try:
                path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                unreadable.append(path.relative_to(WORLDS).as_posix())
        self.assertEqual(unreadable, [], "files the scanner cannot read as UTF-8 text")
        names = {rel for rel, _, _ in texts()}
        for must in ("README.md", "DESIGN.md", "coord/CASES.md", LISTING, "tests/test_public_material.py",
                     "qworld/pg.py", "qworld/recipes/coord_cases.py"):
            self.assertIn(must, names)

    def test_every_id_like_token_is_listed_or_synthetic(self) -> None:
        listed = allowed_ids()
        unlisted: dict[str, list[str]] = {}
        for rel, _, text in texts():
            for token, where in unlisted_ids(rel, text, listed).items():
                unlisted.setdefault(token, []).extend(where)
        self.assertEqual(unlisted, {}, "id-like tokens with no source in coord/public-tokens.toml")

    def test_every_figure_is_exempt_or_listed_for_its_file(self) -> None:
        doc = listing()
        unlisted = [u for rel, path, text in texts() for u in unlisted_figures(doc, rel, path, text)]
        self.assertEqual(unlisted, [], "figures with no source in coord/public-tokens.toml; a figure read from "
                         "production is removed, any other is listed with its source:\n\n" + paste_this(unlisted))

    def test_every_account_label_is_listed(self) -> None:
        doc = listing()
        known = set(doc.get("account_labels") or {}) | set(doc.get("synthetic") or {})
        found, carried = label_sites([(rel, text) for rel, _, text in texts()])
        self.assertEqual({k: v for k, v in found.items() if k not in known}, {},
                         "account labels with no source in coord/public-tokens.toml [account_labels]")
        self.assertEqual(set(doc.get("account_labels") or {}) - carried, set(),
                         "[account_labels] entries no file but the listing carries")


class ScannerTests(unittest.TestCase):
    """The scanners' own mutation tests: each shape a review found is caught, each exemption holds, and
    the one limit the module docstring states (a bare figure in a string literal) is what it says.

    Every made-up value is assembled at run time from pieces, so none of them is a literal of this file.
    """

    def setUp(self) -> None:
        self.doc = listing()
        self.count = ",".join(("4" + "1", "7" + "05"))  # a made-up comma-grouped count
        self.bare = "3" + "7"  # a made-up bare count

    def test_a_row_id_is_caught_in_every_file(self) -> None:
        """The pre-PR review's first shape: row ids quoted in a test's string, a file the old scope never read."""
        first, second = "c0ffee" + "42", "5eed" + "0bad"
        header = f"-- In production row {first} pointed back at row {second}: the shape a leaked row id takes.\n"
        self.assertEqual(id_tokens(header), [first, second])
        self.assertFalse({first, second} & allowed_ids())
        self.assertFalse(is_synthetic_id(first))
        scanned = {p.relative_to(WORLDS).as_posix() for p in scanned_files()}
        for path in ("tests/test_public_material.py", "tests/_pg.py", "README.md", "DESIGN.md", "qworld/pg.py",
                     "coord/CASES.md", "qworld/recipes/coord_cases.py", LISTING):
            self.assertIn(path, scanned)
        # an abbreviated uuid is an id even when its first group holds no letter
        digits = "9725" + "6396"
        self.assertEqual(id_tokens(f"Session-Id {digits}-... and {first}-..."), [digits, first])
        self.assertEqual(figures(f"Session-Id {digits}-..."), [])

    def test_a_hex_id_glued_to_an_underscore_is_read(self) -> None:
        """The re-review's second blind spot: ``_`` joined a hex id to a word, so a world name hid it."""
        first, second, digits = "c0ffee" + "42", "5eed" + "0bad", "8642" + "1357"
        self.assertEqual(id_tokens(f"_WORLD = 'w_{first}_qworld'"), [first])
        self.assertEqual(id_tokens(f"KEY_{first} {first}_{second} __{second}__"), [first, first, second, second])
        self.assertEqual(id_tokens(f"x_{digits}-..."), [digits])  # an abbreviated uuid after "_"
        self.assertEqual(figures(f"x_{digits}-..."), [])
        self.assertFalse({first, second, digits} & allowed_ids())
        # a letter that is no hex digit touching a run still makes it part of a word: escapes, 0x constants, tags
        self.assertEqual(id_tokens(f"w{first} 0x{first} s{second}-k{second} {first}g"), [])
        self.assertEqual(id_tokens(f"9{first}"), ["9" + first])  # a hex digit touching it is the run's own
        self.assertEqual(id_tokens("w_sc_qworld w_t" + "1_qworld"), [])

    def test_the_listing_is_read_like_any_file(self) -> None:
        """The re-review's first blind spot: the listing was never read, so a grouped count and an id in one
        of its comments passed. Its comments and values are prose; a key is the claim, read for ids only."""
        self.assertIn(ALLOW, scanned_files())
        self.assertIn(LISTING, {rel for rel, _, _ in texts()})
        count, bare, other, key_only = self.count, self.bare, "5" + "8", "6" + "1"
        first = "c0ffee" + "42"
        text = "\n".join((
            f'format = "{FORMAT}"',
            f"# {count} open alerts on 2026-01-02, read from the live table; row {first} was the first",
            f"# {bare} more of them",
            "[synthetic]",
            f'"{first}0" = "made up: a key is listed by being one; the value names {first}"',
            '[figures."DESIGN.md"]',
            f'"{bare}" = "made up: {bare} of {other} rows"',
            f'"{key_only}" = "made up: a key is never read as a figure"',
            "",
        ))
        doc = tomllib.loads(text)
        self.assertEqual(unlisted_ids(LISTING, text, allowed_ids(doc)), {first: [f"{LISTING}:2", f"{LISTING}:5"]})
        # the comments' figures, and a value's figure its own table does not list; the restated one passes
        self.assertEqual(unlisted_figures(doc, LISTING, Path(LISTING), text),
                         [(LISTING, 2, count), (LISTING, 3, bare), (LISTING, 7, other)])
        # what is left is listed for the listing itself, like any file's figure
        listed = text + "\n".join((f'[figures."{LISTING}"]', f'"{other}" = "made up: listed where it stands"',
                                   f'"{bare}" = "made up"', ""))
        self.assertEqual(unlisted_figures(tomllib.loads(listed), LISTING, Path(LISTING), listed),
                         [(LISTING, 2, count)])
        # a value the line reader cannot see whole is refused, so nothing hides from it
        for hidden in ('[synthetic]\n"x" = """made up:\n' + bare + ' rows"""\n', "[[figures]]\n"):
            with self.assertRaises(ValueError):
                listing_lines(hidden)
        # an account label in the listing is read, but the listing cannot vouch for its own entry
        label = "zz" + "acct"
        found, carried = label_sites([(LISTING, f"# notes.md.conflict-{label}-2026-01-02T03-04-05Z.md\n"),
                                      ("coord/CASES.md", "")])
        self.assertEqual((found, carried), ({label: [f"{LISTING}:1"]}, set()))

    def test_the_string_literal_limit_is_what_the_docs_say(self) -> None:
        """The limit the module docstring, the listing, README.md and coord/CASES.md state: a bare figure in a
        string literal of code is not read (test data stays readable); after "production", grouped, or in a
        comment or docstring it is. The re-review's two string plants are this shape."""
        count, bare = self.count, self.bare
        self.assertEqual(file_figures(Path("tests/test_x.py"), f'_NOTE = "{bare} open alerts on 2026-01-02"\n'), [])
        self.assertEqual(file_figures(Path("coord/changes/x.sql"), f"SELECT 'there were {bare} rows';\n"), [])
        self.assertEqual(file_figures(Path("coord/x.toml"), f'where = "x > {bare}"\n'), [])
        self.assertEqual(file_figures(Path("coord/x.json"), f'{{"s": "{bare} rows"}}\n'), [])
        read = f'a = "production had {bare} rows"\nb = "{count} rows"\nc = 1  # {bare} rows\n"""{bare} rows"""\n'
        self.assertEqual(file_figures(Path("tests/test_x.py"), read), [(1, bare), (2, count), (3, bare), (4, bare)])

    def test_the_synthetic_shape_and_what_is_not_an_id(self) -> None:
        self.assertTrue(is_synthetic_id(str(uuid.UUID(int=7))))
        self.assertTrue(is_synthetic_id("-".join(("0" * 8, "0" * 4, "4" + "0" * 3, "8" + "0" * 3, "0" * 10 + "aa"))))
        self.assertFalse(is_synthetic_id(str(uuid.uuid4())))
        self.assertFalse(is_synthetic_id(str(uuid.UUID(int=1 << 20))))
        # a content digest, a float's fraction and exponent, letters alone and digits alone are no ids
        self.assertEqual(id_tokens("sha256:" + "ab12" * 16 + " x " + "dead" + "beef " + "1234" + "5678"), [])
        self.assertEqual(id_tokens("3." + "4028234" + "e38 and 1." + "17549435" + "e-38"), [])
        token = "c0ffee" + "42"
        self.assertEqual(id_tokens(f"x {token}"), [token])

    def test_a_figure_in_prose_is_caught_without_the_word_production(self) -> None:
        """The pre-PR review's second shape: a count in a case table cell, after no word "production"."""
        count, bare = self.count, self.bare
        cell = f"| physical | `replica_required` above `large_rows` ({count} open alerts on 2026-01-02) |\n"
        self.assertEqual(file_figures(Path("coord/CASES.md"), cell), [(1, count)])
        self.assertFalse(figure_allowed(self.doc, "coord/CASES.md", count))
        self.assertEqual(file_figures(Path("DESIGN.md"), f"{bare} rows were wedged\n"), [(1, bare)])
        # a run of eight or more digits is a figure, not a hex id
        long_run = bare * 4
        self.assertEqual(file_figures(Path("DESIGN.md"), f"{long_run} rows\n"), [(1, long_run)])
        # a version's continuation takes a major, never a count
        self.assertEqual(figures(f"psql 16 and 17; psql 16 and {bare}0 rows"), [bare + "0"])
        # the scaled form
        scaled = "2" + "4.4" + "k"
        self.assertEqual(figures(f"about {scaled} rows"), [scaled])
        # a range of counts is two figures, unless it is a line range
        self.assertEqual(figures("2" + "44-1" + ",461 inserts a day; lines 422-499"), ["2" + "44", "1" + ",461"])

    def test_what_each_kind_of_file_shows_the_figure_rules(self) -> None:
        count, bare = self.count, self.bare
        # SQL: comments are prose; a literal is written text; code is not read
        sql = f"SELECT {bare}; -- {bare} rows\n/* {bare}\n   {bare} */ SELECT 'production had {bare}', '{count}';\n"
        self.assertEqual(file_figures(Path("coord/changes/x.sql"), sql), [(1, bare), (2, bare), (3, bare), (3, count)])
        # TOML: comments and PROSE_KEYS values are prose (an inline table's too); other strings are written text
        toml = (f'why = "{bare} rows"\nn = {bare}\n# {bare}\nwhere = "x > {bare}"\n'
                f'm = [{{ name = "a", why = "{bare}" }}]\nsource = "{count}"\n')
        self.assertEqual(file_figures(Path("coord/x.toml"), toml), [(1, bare), (3, bare), (5, bare), (6, count)])
        # Python: a number is not read; a string literal is written text, a comment or docstring is prose
        code = (f"x = {bare}\n"
                f"y = '{count}'\n"
                f"basis, n = 'production', {bare}\n"
                f"note = 'production had {bare} rows'\n"
                f"z = 1  # {bare} rows\n")
        self.assertEqual(file_figures(Path("tests/test_x.py"), code), [(2, count), (4, bare), (5, bare)])
        docstring = 'def f():\n    """' + bare + ' rows"""\n'
        self.assertEqual(file_figures(Path("tests/test_x.py"), docstring), [(2, bare)])
        # JSON is data: its strings are written text, never prose
        self.assertEqual(file_figures(Path("coord/x.json"), f'{{"n": {bare}, "s": "{count}", "t": "{bare}"}}\n'),
                         [(1, count)])

    def test_the_exemptions_hold(self) -> None:
        quiet = ("on 2026-01-02 at 13:45Z, 2026-01, stamp 2026-01-02T03-04-05Z, 2026-01-02/03, year 1 and 9999, "
                 "year > 9999; raises 23503 and 22P02; file.py:421 and :16-27,177; line 40, lines 105 and 106; "
                 "psql 16 and 17, PostgreSQL 16.10+, RFC 3339, v2, 3.12, 0.753; §15, #12, review finding 15, "
                 "Review findings 9-15; U+2028; [0-9]{4}, {1,40}; mode 0600; pr-1060, coord_wu_authored_at_01, 10x, 3rd")
        self.assertEqual(figures(quiet), [])
        for ordinal in ("## 10. effects.py", "10. a list item", "# 10) a comment's item", "-- 10. a step"):
            self.assertEqual(figures(ordinal), [], ordinal)
        self.assertEqual(figures(f"# {self.bare} rows"), [self.bare])  # a comment's figure is no heading
        self.assertEqual(figures("# finding 12): a reference wrapped after review"), [])
        self.assertEqual(figures(f"after finding {self.bare} orphans"), [self.bare])  # no review finding

    def test_a_listing_names_the_files_a_figure_may_stand_in(self) -> None:
        doc = {"figures": {"a.md|coord/*.sql": {self.bare: "src"}}}
        self.assertTrue(figure_allowed(doc, "a.md", self.bare))
        self.assertTrue(figure_allowed(doc, "coord/mutants/x/y.sql", self.bare))
        self.assertFalse(figure_allowed(doc, "b.md", self.bare))
        self.assertIn(f'[figures."b.md"]\n"{self.bare}" =', paste_this([("b.md", 3, self.bare)]))

    def test_account_labels_are_read_in_every_form(self) -> None:
        """The account labels a sidecar name carries, as the case files, the migration and the recipe write them."""
        label = "zz" + "acct"
        name = "notes.md.conflict-" + label + "-2026-01-02T03-04-05Z.md"
        self.assertEqual(account_labels(f"'{name}'"), [(1, label)])
        self.assertEqual(account_labels(f'e.sidecar("S", F1, "{label}", "2026-01-02T03-04-05Z", P)'), [(1, label)])
        self.assertEqual(account_labels(f'e.sidecar("S", F1, "{label}", f"2026-01-02T03-04-{{n:02d}}Z", P)'),
                         [(1, label)])
        self.assertEqual(account_labels(f'(\n    "{label}",\n    "2026-01-02T03-04-05Z",\n)'), [(2, label)])
        self.assertNotIn(label, set(self.doc.get("account_labels") or {}) | set(self.doc.get("synthetic") or {}))
        # the listing's [account_labels] section is the memhold case's four, each named in a public migration
        self.assertEqual(len(self.doc.get("account_labels") or {}), 4)
        for source in (self.doc.get("account_labels") or {}).values():
            self.assertRegex(source,
                             r"^qontinui-web [0-9a-f]{12} backend/alembic/versions/memhold_adjudicate_01_\S+\.py:")


if __name__ == "__main__":
    unittest.main()
