"""Tests for qworld.pg: unit (no PostgreSQL) and integration (PgTestCase; see _pg.py)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # _pg, under any test runner
import _pg  # noqa: E402  (and _pg puts worlds/ on sys.path)

import datetime as dt  # noqa: E402
import decimal  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import math  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import secrets  # noqa: E402
import struct  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402
import unittest  # noqa: E402
import uuid  # noqa: E402
from unittest import mock  # noqa: E402

from qworld import pg  # noqa: E402
from qworld.model import Column, Json, PgText, Table, float4_value  # noqa: E402

UTC = dt.timezone.utc

#: String constants as PostgreSQL's scanner reads them (measured on PostgreSQL 16.15; the
#: integration test StringContinuationTests compares each with the server): ``(name, an SQL
#: expression holding the constant, the lexer's literal values)``. A quoted constant continues
#: across whitespace holding a newline, ``--`` comments allowed in it, each part read as the first
#: was. Where the server reads no continuation it reads two constants (a syntax error), and the
#: lexer two literals; a bit or hex string's value is None (never code), its joined form given.
CONTINUATION_SHAPES: list[tuple[str, str, list[str | None]]] = [
    ("plain, a newline", "'a'\n'b'", ["ab"]),
    ("plain, a -- comment before the newline", "'a' -- it's\n'b'", ["ab"]),
    ("plain, a comment line between", "'a'\n-- c\n'b'", ["ab"]),
    ("plain, a CR", "'a'\r'b'", ["ab"]),
    ("plain, CR LF, a form feed and blank lines", "'a'\r\n \n\t\f\n  'b'", ["ab"]),
    ("plain, a -- comment a CR ends", "'a' -- c\r'b'", ["ab"]),
    ("three parts", "'a'\n'b'\n'c'", ["abc"]),
    ("E, the next part read with escapes", "E'\\x41'\n'\\x42\\'c'", ["AB'c"]),
    ("E, an escape never spans two parts", "E'\\01'\n'2'", ["\x012"]),
    ("E, a character's bytes may", "E'\\303'\n'\\251'", ["\u00e9"]),
    ("U&, an escape may span two parts", "U&'\\00'\n'61'", ["a"]),
    ("U&, UESCAPE after the last part", "U&'!0061'\n'!0062' UESCAPE '!'", ["ab", "!"]),
    ("U&, UESCAPE after comments", "U&'!0061' /* c */ -- d\n UESCAPE /* e */ '!'", ["a", "!"]),
    ("U&, UESCAPE given an E string", "U&'!0061' UESCAPE E'!'", ["a", "!"]),
    ("N", "N'a'\n'b'", ["ab"]),
    ("B", "B'01'\n'10'", [None]),
    ("X", "X'1F'\n'A'", [None]),
    ("not across a /* */ comment", "'a' /* c */\n'b'", ["a", "b"]),
    ("not without a newline", "'a' 'b'", ["a", "b"]),
    ("not across a vertical tab, no whitespace to PostgreSQL 16", "'a'\v\n'b'", ["a", "b"]),
    ("a dollar quote never continues", "$$a$$\n'b'", ["a", "b"]),
    ("nothing continues into a prefixed string", "'a'\nE'b'", ["a", "b"]),
    ("B has no doubled quote", "B'1''0'", [None, "0"]),
]
#: the joined form of each bit or hex shape, which the server must read alike
CONTINUATION_JOINED = {"B": "B'0110'", "X": "X'1FA'"}

#: A UESCAPE clause after a U& identifier that qualifies a catalog (the database part, or the schema
#: part of a two- or three-part name), as written right after the identifier: ``(label, clause)``,
#: the escape character ``!`` in each. The server takes each of these and reads the name with that
#: escape character (measured on PostgreSQL 16.15:
#: LexerAssumptionTests.test_a_uescape_clause_after_a_u_and_qualifier_names_the_catalog_too); round-9
#: review, R2 finding 0: the check read none of them in a qualifier.
UESCAPE_CLAUSES_TAKEN: list[tuple[str, str]] = [
    ("plain", " UESCAPE '!'"), ("the keyword in lower case", " uescape '!'"), ("E", " UESCAPE E'!'"),
    ("e", " UESCAPE e'!'"), ("dollar-quoted", " UESCAPE $$!$$"), ("dollar-quoted with a tag", " UESCAPE $t$!$t$"),
    ("plain, continued on the next line", " UESCAPE '!'\n''"),
    ("plain, continued from an empty part", " UESCAPE ''\n'!'"),
    ("plain, continued past a -- comment", " UESCAPE '!' -- c\n''"),
    ("E, continued on the next line", " UESCAPE E'!'\n''"),
    ("a /* */ comment before the argument", " UESCAPE /* c */ '!'"),
    ("a -- comment before the argument", " UESCAPE -- c\n '!'"),
    ("a /* */ comment before the keyword", " /* c */ UESCAPE '!'"),
    ("a -- comment before the keyword", " -- c\nUESCAPE '!'"),
    ("glued to the identifier and to its argument", "UESCAPE'!'"),
]
#: Arguments the server refuses after that UESCAPE (42601, measured there too): a file holding one
#: never runs, whatever the check reads of it.
UESCAPE_CLAUSES_REFUSED: list[tuple[str, str]] = [
    ("N", " UESCAPE N'!'"), ("B", " UESCAPE B'1'"), ("X", " UESCAPE X'21'"), ("U&", " UESCAPE U&'!'"),
    ("a quoted identifier", ' UESCAPE "!"'),
]

#: What PostgreSQL 16's lexer makes of a character, measured on PostgreSQL 16.15 through psql 16.16
#: and 17.11 (LexerAssumptionTests.test_each_character_is_read_as_the_table_says measures it again
#: with the psql the suite runs): ``name``, a name character (between two words it makes them one
#: name, ``SELECT 1 AS a<c>b``, and alone it is a one-character name, ``SELECT 1 AS <c>``); ``space``,
#: white space (``SELECT<c>1`` runs); ``error``, neither (42601 in both places). Python's ``\s``
#: takes the first seven names and U+001C to U+001F, its ``\w`` leaves out every name here but U+0663
#: and x, and its ``\d`` takes U+0663: the check's classes follow this table instead
#: (RehearsableTests.test_the_checks_white_space_names_and_digits_are_the_servers). Round-11 review,
#: R2 finding 0.
LEXER_CHARACTERS: dict[str, str] = {
    " ": "name", "　": "name", " ": "name", " ": "name", "\u0085": "name", " ": "name",
    " ": "name", "﻿": "name", "（": "name", "‘": "name", "٣": "name", "x": "name",
    "\x1c": "error", "\x1d": "error", "\x1e": "error", "\x1f": "error", "\v": "error",
    " ": "space", "\t": "space", "\n": "space", "\r": "space", "\f": "space",
}
#: The non-ASCII characters of LEXER_CHARACTERS that Python's ``\s`` reads as white space: each a name
#: to the server, and each the alias, variable or type name of the round-11 review's shapes.
UNICODE_SPACE_NAMES = (" ", "　", " ", " ", "\u0085", " ", " ")

#: What a COPY form makes psql do with the lines after it: ``(the statements psql ran, qw_t's rows,
#: qw_u's rows, the error)``, the error a SQLSTATE, "abort" (psql's "unexpected COPY_IN result,
#: aborting connection") or None.
CopyOutcome = tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], "str | None"]
#: Every way a rehearsed file makes psql read its lines as COPY data that the round-12 audit derived
#: (round-12 review, R2 finding 0: ``COPY ... FROM STDOUT`` copies in as ``FROM STDIN`` does), from
#: PostgreSQL 16's gram.y (CopyStmt: copy_from, opt_binary, opt_program, copy_file_name ``STDIN`` or
#: ``STDOUT``, the old and the new options, WHERE) and from the psqlscan.l, mainloop.c, common.c and
#: copy.c of psql 16 and 17 (where psql sends a query, where it reads the data of each COPY in it,
#: where that data ends), with forms that read nothing for contrast. Measured on PostgreSQL 16.15 through
#: psql 16.10, 16.14, 16.15, 16.16, 17.6, 17.10 and 17.11, each behind ``\restrict``, in one
#: transaction, with ON_ERROR_STOP (LexerAssumptionTests.test_copy_forms_are_read_by_psql_as_measured
#: measures each again with the psql the suite runs). Each form runs in a world holding public.qw_t
#: and public.qw_u (x text); ``<M1>`` and ``<M2>`` stand for a statement (a CREATE TABLE of
#: public.qw_m1 or qw_m2 there), and whether it ran shows whether psql read that line as one. Per
#: form: its text; its outcome (``CopyOutcome``) by release, ``*`` every release's, ``old`` psql
#: 16.10 to 16.14 and 17.6 to 17.10, ``new`` 16.15 and 17.11 on (psql's security fix that skips a
#: failed COPY's in-line data, which counts a query's COPY ... FROM STDIN or STDOUT and closes the
#: connection on a CopyInResponse it did not count), ``psql16`` and ``psql17`` one major's; what the
#: check refuses it for (None: it passes); and, with each marker made a CREATE ROLE, whether the
#: check refuses the file. Where some release ran a
#: marker, the check refuses its CREATE ROLE (RehearsableTests.test_each_copy_form_is_read_as_psql_reads_it).
COPY_FORMS: dict[str, tuple[str, dict[str, CopyOutcome], str | None, dict[str, bool]]] = {
    "stdin": (
        "COPY public.qw_t FROM STDIN;\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "stdout": (
        "COPY public.qw_t FROM STDOUT;\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "stdout_lower": (
        "copy public.qw_t from stdout;\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "stdout_mixed": (
        "CoPy public.qw_t FrOm StDoUt;\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "stdout_columns": (
        "COPY public.qw_t (x) FROM STDOUT;\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "stdout_quoted_name": (
        'COPY "public"."qw_t" FROM STDOUT;\nit\'s\n\\.\n<M1> -- \'\n',
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "stdout_comment_between": (
        "COPY public.qw_t FROM /* c */ STDOUT;\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "stdout_line_comment_between": (
        "COPY public.qw_t FROM -- c\nSTDOUT;\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "stdout_split_lines": (
        "COPY public.qw_t\nFROM STDOUT\n;\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "stdout_with_text": (
        "COPY public.qw_t FROM STDOUT WITH (FORMAT text);\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "stdout_csv_new": (
        "COPY public.qw_t FROM STDOUT (FORMAT csv);\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "stdout_csv_old": (
        "COPY public.qw_t FROM STDOUT CSV;\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "stdout_with_csv_header": (
        "COPY public.qw_t FROM STDOUT WITH CSV HEADER;\nh\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "stdout_delimiters_old": (
        "COPY public.qw_t FROM STDOUT USING DELIMITERS '|';\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "stdout_where": (
        "COPY public.qw_t FROM STDOUT WHERE x <> 'z';\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "binary_before_table": (
        "COPY BINARY public.qw_t FROM STDOUT;\nit's\n\\.\n<M1> -- '\n",
        {"*": ((), (), (), "22P04")},
        None, {"M1": True}),
    "binary_option": (
        "COPY public.qw_t FROM STDOUT (FORMAT binary);\nit's\n\\.\n<M1> -- '\n",
        {"*": ((), (), (), "22P04")},
        None, {"M1": True}),
    "binary_old_option": (
        "COPY public.qw_t FROM STDOUT BINARY;\nit's\n\\.\n<M1> -- '\n",
        {"*": ((), (), (), "22P04")},
        None, {"M1": True}),
    "query_to_stdout": (
        "COPY (SELECT 1) TO STDOUT;\n<M1>\n",
        {"*": (("M1",), (), (), None)},
        None, {"M1": True}),
    "table_to_stdin": (
        "COPY public.qw_t TO STDIN;\n<M1>\n",
        {"*": (("M1",), (), (), None)},
        None, {"M1": True}),
    "not_first_on_line": (
        "SELECT 1; COPY public.qw_t FROM STDOUT;\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "after_backslash_semicolon": (
        "SELECT 1 \\; COPY public.qw_t FROM STDOUT;\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "before_backslash_semicolon": (
        "COPY public.qw_t FROM STDOUT \\; <M2>\nit's\n\\.\n<M1>\n",
        {"*": (("M1", "M2"), ("it's",), (), None)},
        None, {"M1": True, "M2": True}),
    "two_copies_one_query": (
        "COPY public.qw_t FROM STDIN \\; COPY public.qw_u FROM STDOUT;\na\n\\.\nb\n\\.\n<M1>\n",
        {"*": (("M1",), ("a",), ("b",), None)},
        None, {"M1": True}),
    "begin_depth_misfire": (
        "CREATE FUNCTION public.qw_f() RETURNS int LANGUAGE sql SET search_path = begin AS 'SELECT 1';\n"
        "COPY public.qw_t FROM STDIN;\n"
        "<M2>\n"
        "SELECT 1 AS end;\n"
        "\\.\n"
        "<M1>\n",
        {"old": (("M1", "M2"), (), (), None), "new": ((), (), (), "abort")},
        None, {"M1": True, "M2": True}),
    "prefix_backslash_semicolon_in_atomic": (
        "CREATE FUNCTION public.qw_g() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT 1 \\; END;\n"
        "COPY public.qw_t FROM STDIN;\n"
        "<M2>\n",
        {"old": (("M2",), (), (), None), "new": ((), ("CREATE TABLE public.qw_m2 (x int);",), (), None)},
        "end at different semicolons", {"M2": True}),
    "variable_then_dollar": (
        'CREATE TABLE public.qw_a ("a$x$" int[]); CREATE TABLE public.qw_b ("b$x$" int);\n'
        "SELECT (ARRAY[1])[1:a$x$[1]] FROM public.qw_a; COPY public.qw_t FROM STDIN;\n"
        "<M2>\n"
        "SELECT b$x$ FROM public.qw_b;\n"
        "\\.\n"
        "<M1>\n",
        {"old": (("M1", "M2"), (), (), None), "new": ((), (), (), "abort")},
        "variable reference followed by $", {"M1": True, "M2": True}),
    "rest_comment_then_cr": (
        "COPY public.qw_t FROM STDOUT; -- c\r<M2>\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1", "M2"), ("it's",), (), None)},
        "text after COPY", {"M1": True, "M2": True}),
    "rest_statement": (
        "COPY public.qw_t FROM STDOUT; <M2>\nit's\n\\.\n<M1>\n",
        {"*": (("M1", "M2"), ("it's",), (), None)},
        "text after COPY", {"M1": True, "M2": True}),
    "rest_block_comment": (
        "COPY public.qw_t FROM STDOUT; /* c */\nit's\n\\.\n<M1>\n",
        {"*": (("M1",), ("it's",), (), None)},
        "text after COPY", {"M1": True}),
    "rest_line_comment": (
        "COPY public.qw_t FROM STDOUT; -- c\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "end_with_trailing_space": (
        "COPY public.qw_t FROM STDOUT;\nit's\n\\. \n<M2>\n\\.\n<M1>\n",
        {"*": ((), (), (), "22P04")},
        None, {"M1": True, "M2": False}),
    "end_with_trailing_text": (
        "COPY public.qw_t FROM STDOUT;\nit's\n\\.x\n<M2>\n\\.\n<M1>\n",
        {"*": ((), (), (), "22P04")},
        None, {"M1": True, "M2": False}),
    "end_indented": (
        "COPY public.qw_t FROM STDOUT;\nit's\n \\.\n<M2>\n\\.\n<M1>\n",
        {"*": (("M1",), (" ", "it's"), (), None)},
        None, {"M1": True, "M2": False}),
    "end_crlf": (
        "COPY public.qw_t FROM STDOUT;\r\nit's\r\n\\.\r\n<M1>\r\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "end_at_eof": (
        "COPY public.qw_t FROM STDOUT;\nit's\n\\.",
        {"*": ((), (), (), "22P04")},
        None, {}),
    "no_end": (
        "COPY public.qw_t FROM STDOUT;\nit's\n<M2>\n",
        {"*": ((), ("CREATE TABLE public.qw_m2 (x int);", "it's"), (), None)},
        None, {"M2": False}),
    "data_opens_dollar_quote": (
        "COPY public.qw_t FROM STDOUT;\n$$x\n\\.\n<M1> -- $$\n",
        {"*": (("M1",), ("$$x",), (), None)},
        None, {"M1": True}),
    "data_opens_comment": (
        "COPY public.qw_t FROM STDOUT;\n/*x\n\\.\n<M1> -- */\n",
        {"*": (("M1",), ("/*x",), (), None)},
        None, {"M1": True}),
    "data_opens_quoted_name": (
        'COPY public.qw_t FROM STDOUT;\n"x\n\\.\n<M1> -- "\n',
        {"*": (("M1",), ('"x',), (), None)},
        None, {"M1": True}),
    "eof_no_semicolon": (
        "COPY public.qw_t FROM STDOUT",
        {"*": ((), (), (), None)},
        None, {}),
    "vertical_tab_before": (
        "\x0bCOPY public.qw_t FROM STDOUT;\nit's\n\\.\n<M1> -- '\n",
        {"psql16": ((), (), (), "42601"), "psql17": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "copy_in_do_block": (
        "DO $$ BEGIN COPY public.qw_t FROM STDIN; END $$;\nit's\n\\.\n<M1> -- '\n",
        {"*": ((), (), (), "0A000")},
        None, {"M1": False}),
    "copy_in_atomic_body": (
        "CREATE FUNCTION public.qw_h() RETURNS int LANGUAGE sql BEGIN ATOMIC COPY public.qw_t FROM STDIN; END;\n"
        "it's\n"
        "\\.\n"
        "<M1> -- '\n",
        {"*": ((), (), (), "0A000")},
        None, {"M1": False}),
    "copy_in_rule_actions": (
        "CREATE RULE qw_r AS ON INSERT TO public.qw_u DO INSTEAD (NOTIFY qw; COPY public.qw_t FROM STDIN);\n"
        "it's\n"
        "\\.\n"
        "<M1> -- '\n",
        {"*": ((), (), (), "42601")},
        None, {"M1": True}),
    "from_vertical_tab_stdout": (
        "COPY public.qw_t FROM\x0bSTDOUT;\nit's\n\\.\n<M1> -- '\n",
        {"*": ((), (), (), "42601")},
        None, {"M1": False}),
    "csv_quoted_end_line": (
        'COPY public.qw_t FROM STDOUT (FORMAT csv);\n"x\n\\.\n<M2> -- "\n\\.\n<M1>\n',
        {"*": ((), (), (), "22P04")},
        "meta-command", {"M1": True, "M2": True}),
    "after_atomic_function": (
        "CREATE FUNCTION public.qw_k() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT 1; END;\n"
        "COPY public.qw_t FROM STDOUT;\n"
        "it's\n"
        "\\.\n"
        "<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "after_atomic_case": (
        "CREATE FUNCTION public.qw_c() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT CASE WHEN true THEN 1 END; END;\n"
        "COPY public.qw_t FROM STDOUT;\n"
        "it's\n"
        "\\.\n"
        "<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "copy_after_open_parenthesis": (
        "SELECT (1;\nCOPY public.qw_t FROM STDOUT;\nit's\n\\.\n<M1> -- '\n);\n",
        {"*": ((), (), (), "42601")},
        None, {"M1": False}),
    "u_ampersand_is_no_word": (
        "CREATE FUNCTION public.qw_u1() RETURNS int LANGUAGE sql RETURN 1 & 1;\n"
        "COPY public.qw_t FROM STDOUT;\n"
        "it's\n"
        "\\.\n"
        "<M1> -- '\n",
        {"*": (("M1",), ("it's",), (), None)},
        None, {"M1": True}),
    "rest_comment_then_cr_stdin": (
        "COPY public.qw_t FROM STDIN; -- c\r<M2>\nit's\n\\.\n<M1> -- '\n",
        {"*": (("M1", "M2"), ("it's",), (), None)},
        "text after COPY", {"M1": True, "M2": True}),
    "begin_depth_string_after": (
        "CREATE FUNCTION public.qw_f() RETURNS int LANGUAGE sql SET search_path = begin AS 'SELECT 1';\n"
        "COPY public.qw_t FROM STDIN;\n"
        "it's\n"
        "\\.\n"
        "<M1> -- '\n",
        {"*": ((), (), (), "42601")},
        None, {"M1": False}),
    "parenthesis_string_after": (
        "SELECT (1;\nCOPY public.qw_t FROM STDIN;\nit's\n\\.\n<M1> -- '\n",
        {"*": ((), (), (), "42601")},
        None, {"M1": False}),
    "rule_actions_string_after": (
        "CREATE RULE qw_r AS ON INSERT TO public.qw_u DO INSTEAD (NOTIFY qw; COPY public.qw_t FROM STDIN;\n"
        "it's\n"
        "\\.\n"
        "<M1> -- '\n"
        ");\n",
        {"*": ((), (), (), "42601")},
        None, {"M1": False}),
    "begin_depth_string_closed": (
        "CREATE FUNCTION public.qw_f() RETURNS int LANGUAGE sql SET search_path = begin AS 'SELECT 1';\n"
        "COPY public.qw_t FROM STDIN;\n"
        "SELECT 'it\n"
        "\\.\n"
        "<M1> -- ' AS end;\n"
        "x\n"
        "\\.\n"
        "<M2>\n",
        {"old": (("M2",), ("x",), (), None), "new": ((), (), (), "abort")},
        None, {"M1": False, "M2": True}),
}

#: Where psql sends the queries of a script (psqlscan.l's ``;`` rule and BEGIN-depth heuristic,
#: ``pg._PsqlQueries``): how many ``;`` (and ``\;``) each query psql sent held, read from psql's
#: ``-L`` log of every query it sent (ON_ERROR_STOP off, so a query the server refuses is followed by
#: the next), under psql 16.10 to 16.14 and 17.6 to 17.10, then under 16.15 and 17.11 on. Measured on
#: PostgreSQL 16.15 through psql 16.10, 16.14, 16.15, 16.16, 17.6, 17.10 and 17.11
#: (LexerAssumptionTests.test_psql_sends_its_queries_where_the_table_says measures each again with
#: the psql the suite runs); a ``;`` inside a dollar-quoted body is not counted.
PSQL_QUERY_GROUPS: dict[str, tuple[str, tuple[int, ...], tuple[int, ...]]] = {
    "begin_in_set_value": (
        "CREATE FUNCTION public.g1() RETURNS int LANGUAGE sql SET search_path = begin AS 'SELECT 1'; "
        "SELECT 1;\nSELECT 1 AS end; SELECT 2;\n",
        (3, 1), (3, 1)),
    "backslash_semicolon_in_atomic": (
        "CREATE FUNCTION public.g2() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT 1 \\; END; "
        "SELECT 3;\nSELECT 4;\n",
        (4,), (2, 1, 1)),
    "backslash_semicolon_in_atomic_then_a_routine_end": (
        "CREATE FUNCTION public.g19() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT 1 \\; CREATE FUNCTION end; "
        "SELECT 3;\nSELECT 4;\n",
        (2, 1, 1), (2, 1, 1)),
    "backslash_semicolon_in_atomic_then_a_routine_end_after_a_later_one": (
        "CREATE FUNCTION public.g20() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT 1 \\; SELECT 2; END; "
        "SELECT 3 \\; CREATE FUNCTION end; SELECT 4;\nSELECT 5;\n",
        (5, 1, 1), (3, 2, 1, 1)),
    "or_replace_procedure_atomic": (
        "CREATE OR REPLACE PROCEDURE public.g3() LANGUAGE sql BEGIN ATOMIC SELECT 1; SELECT 2; END; "
        "SELECT 5;\n",
        (3, 1), (3, 1)),
    "begin_in_parentheses": (
        "CREATE FUNCTION public.g4(begin int) RETURNS int LANGUAGE sql RETURN 1; SELECT 6;\n",
        (1, 1), (1, 1)),
    "case_at_depth_zero": (
        "CREATE FUNCTION public.g5() RETURNS int LANGUAGE sql RETURN CASE WHEN true THEN 1 END; "
        "SELECT 7;\n",
        (1, 1), (1, 1)),
    "backslash_semicolon_at_depth_zero_in_a_routine": (
        "CREATE FUNCTION public.g18() RETURNS int LANGUAGE sql RETURN 1 \\; SELECT 1 AS begin; "
        "SELECT 2;\nSELECT 1 AS end; SELECT 3;\n",
        (2, 1, 1, 1), (2, 1, 1, 1)),
    "backslash_semicolon_in_parentheses": (
        "CREATE FUNCTION public.g16(x int DEFAULT (1 \\; 2)) RETURNS int LANGUAGE sql SET search_path"
        " = begin AS 'x'; SELECT 1;\nSELECT 1 AS end; SELECT 2;\n",
        (2, 1, 1, 1), (4, 1)),
    "backslash_semicolon_in_parentheses_in_atomic": (
        "CREATE FUNCTION public.g17() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT (1 \\; 2); END; "
        "SELECT 3;\n",
        (4,), (3, 1)),
    "end_in_parentheses_in_atomic": (
        "CREATE FUNCTION public.g14() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT (SELECT 1 AS end); "
        "SELECT 2; END; SELECT 3;\n",
        (3, 1), (3, 1)),
    "case_in_parentheses_in_atomic": (
        "CREATE FUNCTION public.g15() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT (SELECT 1 AS case); "
        "END; SELECT 3;\n",
        (2, 1), (2, 1)),
    "case_in_atomic": (
        "CREATE FUNCTION public.g6() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT CASE WHEN"
        " true THEN 1 END; "
        "END; SELECT 8;\n",
        (2, 1), (2, 1)),
    "variable_begin_is_no_word": (
        "CREATE FUNCTION public.g7() RETURNS int LANGUAGE sql RETURN (ARRAY[1,2])[1:begin]; "
        "SELECT 10;\n",
        (1, 1), (1, 1)),
    "u_ampersand_is_no_word": (
        "CREATE OR REPLACE u& FUNCTION public.g8() RETURNS int LANGUAGE sql SET search_path ="
        " begin AS 'x'; "
        "SELECT 13;\nSELECT 1 AS end; SELECT 14;\n",
        (3, 1), (3, 1)),
    "u_ampersand_quote_is_a_name": (
        'CREATE OR REPLACE U&"x" FUNCTION public.g8() RETURNS int LANGUAGE sql SET search_path'
        " = begin AS 'x'; "
        "SELECT 13;\nSELECT 1 AS end; SELECT 14;\n",
        (3, 1), (3, 1)),
    "parenthesis": (
        "SELECT (1; SELECT 2); SELECT 15;\n",
        (2, 1), (2, 1)),
    "word_in_parentheses_counts_before_the_fix": (
        "CREATE (x) FUNCTION public.g9() RETURNS int LANGUAGE sql SET search_path = begin AS 'x'; "
        "SELECT 16;\nSELECT 1 AS end; SELECT 17;\n",
        (1, 1, 1, 1), (3, 1)),
    "backslash_semicolon_at_depth_zero": (
        "SELECT 1 \\; SELECT 2; SELECT 3 \\; SELECT 4;\n",
        (2, 2), (2, 2)),
    "end_in_atomic_alias": (
        "CREATE FUNCTION public.g10() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT 1 AS end; SELECT 2; "
        "END; SELECT 3;\n",
        (1, 1, 1, 1), (1, 1, 1, 1)),
    "nested_begin": (
        "CREATE FUNCTION public.g11() RETURNS int LANGUAGE plpgsql AS $$ BEGIN RETURN 1; END $$; "
        "SELECT begin; SELECT 4;\n",
        (1, 1, 1), (1, 1, 1)),
    "create_function_then_begin_word": (
        "CREATE FUNCTION begin() RETURNS int LANGUAGE sql RETURN 1; SELECT 5; SELECT 1 AS end; "
        "SELECT 6;\n",
        (3, 1), (3, 1)),
    "number_glued_word": (
        "CREATE FUNCTION public.g12() RETURNS int LANGUAGE sql SET search_path = 1begin AS 'x'; "
        "SELECT 20;\n",
        (1, 1), (1, 1)),
    "dollar_then_word": (
        "CREATE FUNCTION public.g13() RETURNS int LANGUAGE sql SET search_path = $begin AS 'x'; "
        "SELECT 21;\nSELECT 1 AS end; SELECT 22;\n",
        (3, 1), (3, 1)),
}


# ============================================================================================
# Unit tests
# ============================================================================================


class DsnTests(unittest.TestCase):
    def test_uri(self) -> None:
        self.assertEqual(
            pg.parse_dsn("postgresql://u%40x:p%3Aw@127.0.0.1:5433/my%20db?sslmode=disable&connect_timeout=4"),
            {"host": "127.0.0.1", "port": "5433", "user": "u@x", "password": "p:w", "dbname": "my db",
             "sslmode": "disable", "connect_timeout": "4"},
        )

    def test_conninfo_with_quotes_and_escapes(self) -> None:
        self.assertEqual(
            pg.parse_dsn("host=127.0.0.1 port = 5433 user=u password='a b\\'c' dbname=d"),
            {"host": "127.0.0.1", "port": "5433", "user": "u", "password": "a b'c", "dbname": "d"},
        )

    def test_unknown_parameter_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            pg.parse_dsn("postgresql://u@h/d?frobnicate=1")
        with self.assertRaises(ValueError):
            pg.parse_dsn("host=h unterminated='x")


class CredentialTests(unittest.TestCase):
    SECRET = "s3cret-Pw-not-on-argv"

    def test_password_goes_to_the_environment_never_argv_or_repr(self) -> None:
        psql = pg.Psql(f"postgresql://qw:{self.SECRET}@127.0.0.1:5999/postgres")
        argv = psql.command("-A", "-t", "-1", "-f", "-")
        self.assertFalse(any(self.SECRET in arg for arg in argv), argv)
        self.assertEqual(psql.child_env()["PGPASSWORD"], self.SECRET)
        self.assertNotIn(self.SECRET, repr(psql))

    def test_inherited_pg_variables_are_dropped(self) -> None:
        hostile = {"PGHOST": "evil.example", "PGOPTIONS": "-c search_path=evil", "PGSERVICE": "x",
                   "PGPASSWORD": "inherited"}
        with mock.patch.dict(os.environ, hostile):
            env = pg.Psql(f"postgresql://qw:{self.SECRET}@127.0.0.1:5999/db1").child_env("db2")
        self.assertEqual(env["PGHOST"], "127.0.0.1")
        self.assertEqual(env["PGDATABASE"], "db2")
        self.assertEqual(env["PGPASSWORD"], self.SECRET)
        self.assertNotIn("PGSERVICE", env)
        self.assertNotIn("evil", env["PGOPTIONS"])

    def test_a_dsn_without_password_keeps_the_inherited_one(self) -> None:
        with mock.patch.dict(os.environ, {"PGPASSWORD": "from-env"}):
            env = pg.Psql("postgresql://qw@127.0.0.1:5999/postgres").child_env()
        self.assertEqual(env["PGPASSWORD"], "from-env")

    def test_server_repr_hides_the_password(self) -> None:
        server = pg.Server(name="qworld-0000", container_id="0" * 64, port=5999, image="img", password=self.SECRET)
        self.assertNotIn(self.SECRET, repr(server))
        self.assertIn(self.SECRET, server.dsn)

    def test_database_url_carries_password_and_options(self) -> None:
        url = pg.Psql(f"postgresql://qw:{self.SECRET}@127.0.0.1:5999/postgres").database_url(
            "w_a_qworld", {"TimeZone": "Asia/Tokyo"})
        self.assertEqual(url, f"postgresql://qw:{self.SECRET}@127.0.0.1:5999/w_a_qworld"
                              "?options=-c%20TimeZone%3DAsia%2FTokyo")

    def test_scrub(self) -> None:
        self.assertEqual(pg.scrub("url postgresql://u:pw@h and pw", ["pw"]), "url postgresql://u:***@h and ***")


class SessionOptionTests(unittest.TestCase):
    def test_pinned_settings(self) -> None:
        self.assertEqual(pg.session_options(), "-c TimeZone=UTC -c DateStyle=ISO,\\ YMD -c IntervalStyle=postgres "
                                               "-c extra_float_digits=3 -c bytea_output=hex "
                                               "-c standard_conforming_strings=on")

    def test_override_is_case_insensitive(self) -> None:
        self.assertEqual(pg.session_options({"timezone": "Asia/Tokyo"}),
                         "-c DateStyle=ISO,\\ YMD -c IntervalStyle=postgres -c extra_float_digits=3 "
                         "-c bytea_output=hex -c standard_conforming_strings=on -c timezone=Asia/Tokyo")

    def test_psqls_messages_are_english_whatever_the_callers_locale(self) -> None:
        """Re-review C1: qworld reads psql's own messages (its \\restrict refusal), and a
        translation may change even the command name in one. LC_ALL and LANGUAGE would override
        LC_MESSAGES, so they are dropped from psql's environment."""
        hostile = {"LANGUAGE": "uk", "LC_ALL": "en_US.UTF-8", "LC_MESSAGES": "uk_UA.UTF-8", "LANG": "en_US.UTF-8"}
        with mock.patch.dict(os.environ, hostile):
            env = pg.Psql("postgresql://qw:pw@127.0.0.1:5999/postgres").child_env()
        self.assertEqual(env["LC_MESSAGES"], "C")
        self.assertNotIn("LC_ALL", env)
        self.assertNotIn("LANGUAGE", env)
        self.assertEqual((env["LANG"], env["PGCLIENTENCODING"]), ("en_US.UTF-8", "UTF8"))

    def test_bad_settings_are_refused(self) -> None:
        with self.assertRaises(ValueError):
            pg.session_options({"x;drop": "1"})
        with self.assertRaises(ValueError):
            pg.session_options({"TimeZone": "UTC\n-c x=1"})


class ErrorParsingTests(unittest.TestCase):
    """stderr samples captured from psql 17.11 against PostgreSQL 16.16 (VERBOSITY verbose)."""

    def test_sqlstate_message_and_query_position(self) -> None:
        err = pg.parse_psql_error(
            'psql:<stdin>:2: ERROR:  22P02: invalid input syntax for type integer: "notint"\n'
            "LINE 1: INSERT INTO t VALUES ('notint');\n"
            "                              ^\n"
            "LOCATION:  pg_strtoint32_safe, numutils.c:617\n", 3)
        self.assertIs(type(err), pg.PsqlError)
        self.assertEqual(err.sqlstate, "22P02")
        self.assertEqual(err.message, 'invalid input syntax for type integer: "notint"')
        self.assertIsNone(err.detail)
        self.assertEqual(err.fields["LOCATION"], "pg_strtoint32_safe, numutils.c:617")
        self.assertEqual(err.returncode, 3)

    def test_detail_hint_context_and_the_guard_class(self) -> None:
        err = pg.parse_psql_error(
            "psql:<stdin>:1: ERROR:  QW001: refused: x\n"
            "DETAIL:  d1\nHINT:  h1\n"
            "CONTEXT:  PL/pgSQL function inline_code_block line 1 at RAISE\n"
            "LOCATION:  exec_stmt_raise, pl_exec.c:3913\n")
        self.assertIs(type(err), pg.ScratchGuardError)
        self.assertEqual((err.sqlstate, err.message, err.detail, err.hint), ("QW001", "refused: x", "d1", "h1"))
        self.assertEqual(err.context, "PL/pgSQL function inline_code_block line 1 at RAISE")

    def test_object_name_fields(self) -> None:
        err = pg.parse_psql_error(
            'psql:<stdin>:1: ERROR:  23505: duplicate key value violates unique constraint "u_pkey"\n'
            "DETAIL:  Key (a)=(1) already exists.\n"
            "SCHEMA NAME:  public\nTABLE NAME:  u\nCONSTRAINT NAME:  u_pkey\n"
            "LOCATION:  _bt_check_unique, nbtinsert.c:666\n")
        self.assertEqual(err.sqlstate, "23505")
        self.assertEqual(err.detail, "Key (a)=(1) already exists.")
        self.assertEqual((err.fields["SCHEMA NAME"], err.fields["TABLE NAME"], err.fields["CONSTRAINT NAME"]),
                         ("public", "u", "u_pkey"))

    def test_multi_line_message(self) -> None:
        err = pg.parse_psql_error(
            "psql:<stdin>:1: ERROR:  P0001: line1\nline2\n"
            "CONTEXT:  PL/pgSQL function inline_code_block line 1 at RAISE\n")
        self.assertEqual((err.sqlstate, err.message), ("P0001", "line1\nline2"))

    def test_notice_before_the_error_is_skipped(self) -> None:
        err = pg.parse_psql_error(
            'psql:<stdin>:1: NOTICE:  00000: truncate cascades to table "c"\n'
            "LOCATION:  ExecuteTruncateGuts, tablecmds.c:2050\n"
            'psql:<stdin>:2: ERROR:  42P01: relation "nope" does not exist\n'
            "LINE 1: SELECT * FROM nope;\n                      ^\n")
        self.assertEqual((err.sqlstate, err.message), ("42P01", 'relation "nope" does not exist'))

    def test_errors_without_sqlstate(self) -> None:
        err = pg.parse_psql_error('psql: error: connection to server at "127.0.0.1", port 35201 failed: '
                                  'FATAL:  database "nosuchdb" does not exist\n', 2)
        self.assertIsNone(err.sqlstate)
        self.assertEqual(err.message, 'database "nosuchdb" does not exist')
        err = pg.parse_psql_error("psql: error: /nope.sql: No such file or directory\n", 1)
        self.assertEqual((err.sqlstate, err.message), (None, "/nope.sql: No such file or directory"))


class CopyCsvDecoderTests(unittest.TestCase):
    def test_null_is_unquoted_backslash_n_only(self) -> None:
        data = '"1",\\N,"\\N",""\n"a,b","x""y","l1\nl2"\n'
        self.assertEqual(pg.decode_copy_csv(data), [["1", None, "\\N", ""], ["a,b", 'x"y', "l1\nl2"]])

    def test_edges(self) -> None:
        self.assertEqual(pg.decode_copy_csv(""), [])
        self.assertEqual(pg.decode_copy_csv('"\\."\n'), [["\\."]])
        self.assertEqual(pg.decode_copy_csv('"a",\n'), [["a", ""]])
        with self.assertRaises(ValueError):
            pg.decode_copy_csv('"unterminated\n')
        with self.assertRaises(ValueError):
            pg.decode_copy_csv('"a"b\n')


class CopyTextEncoderTests(unittest.TestCase):
    def test_fields(self) -> None:
        field = pg._copy_text_field
        self.assertEqual(field(None), "\\N")
        self.assertEqual(field("\\N"), "\\\\N")
        self.assertEqual(field("a\tb\nc\r\\.d"), "a\\tb\\nc\\r\\\\.d")
        self.assertEqual(field(""), "")
        self.assertEqual(field(5), "5")
        with self.assertRaises(ValueError):
            field("nul\x00")

    def test_no_data_line_can_end_the_copy(self) -> None:
        line = pg._copy_text_field("x\n\\.\ny")
        self.assertNotIn("\n", line)
        self.assertNotEqual(line, "\\.")


class ArrayLiteralTests(unittest.TestCase):
    def test_null_versus_quoted_null_and_quoting(self) -> None:
        self.assertEqual(pg.parse_array_literal('{x,NULL,"NULL","b,c","q\\"r","",null,\\NULL}'),
                         (["x", None, "NULL", "b,c", 'q"r', "", None, "NULL"], None))

    def test_nesting_and_empty(self) -> None:
        self.assertEqual(pg.parse_array_literal("{{1,2},{3,NULL}}"), ([["1", "2"], ["3", None]], None))
        self.assertEqual(pg.parse_array_literal("{}"), ([], None))
        self.assertEqual(pg.parse_array_literal("{ a , b }"), (["a", "b"], None))

    def test_dimension_decorations(self) -> None:
        self.assertEqual(pg.parse_array_literal("[0:1]={a,b}"), (["a", "b"], (0,)))
        self.assertEqual(pg.parse_array_literal("[1:2][0:1]={{a,b},{c,d}}"), ([["a", "b"], ["c", "d"]], (1, 0)))
        self.assertEqual(pg.parse_array_literal("[1:2]={a,b}"), (["a", "b"], None))

    def test_malformed(self) -> None:
        for bad in ("{a", "x", "{a}b", "[0:1]{a}", '{"a}'):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    pg.parse_array_literal(bad)

    def test_format_round_trips(self) -> None:
        values = [["a", None, "NULL", 'q"r', "back\\slash", "", "{}", " sp "], ["x", "y", "z", "w", "v", "u", "t", "s"]]
        text = pg.format_array_literal(values)
        self.assertEqual(text.split(",")[1], "NULL")
        self.assertEqual(pg.parse_array_literal(text), (values, None))


class TextCodecTests(unittest.TestCase):
    def test_decode_scalar(self) -> None:
        cases = [
            ("t", "bool", True), ("f", "bool", False), ("42", "int8", 42), ("1.5", "float4", 1.5),
            ("1.50", "numeric", decimal.Decimal("1.50")), ("abc", "text", "abc"), ("x", "varchar", "x"),
            ("12345678-1234-5678-1234-567812345678", "uuid", uuid.UUID("12345678-1234-5678-1234-567812345678")),
            ('{"a": [1, null]}', "jsonb", Json({"a": [1, None]})), ("null", "jsonb", Json(None)),
            ("\\x00ff", "bytea", b"\x00\xff"), ("2026-02-03", "date", dt.date(2026, 2, 3)),
            ("2026-02-03 04:05:06.5+00", "timestamptz", dt.datetime(2026, 2, 3, 4, 5, 6, 500000, tzinfo=UTC)),
            ("2026-02-03 13:05:06+09", "timestamptz", dt.datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)),
            ("2026-02-03 04:05:06", "timestamp", dt.datetime(2026, 2, 3, 4, 5, 6)),
            ("12:00:01", "time", dt.time(12, 0, 1)),
            ("infinity", "timestamptz", PgText("timestamptz", "infinity")),
            ("10000-01-01 00:00:00+00", "timestamptz", PgText("timestamptz", "10000-01-01 00:00:00+00")),
            ("0044-03-15 BC", "date", PgText("date", "0044-03-15 BC")),
            ("1 day 02:00:00", "interval", PgText("interval", "1 day 02:00:00")),
            ("[1,2,3]", "vector", PgText("vector", "[1,2,3]")),
            ("1e400", "jsonb", PgText("jsonb", "1e400")),
        ]
        for text, udt, expected in cases:
            with self.subTest(text=text, udt=udt):
                value = pg.decode_scalar(text, udt)
                self.assertEqual(value, expected)
                self.assertIs(type(value), type(expected))
        self.assertTrue(math.isnan(pg.decode_scalar("NaN", "float8")))
        self.assertEqual(pg.decode_scalar("-Infinity", "float8"), float("-inf"))
        self.assertEqual(pg.decode_scalar("weird", "my_enum", is_enum=True), "weird")
        self.assertIsNone(pg.decode_scalar(None, "int4"))

    def test_decode_arrays(self) -> None:
        text_array = Column("tags", "ARRAY", "_text", True, array_dims=1)
        self.assertEqual(pg.decode_text('{a,NULL,"NULL"}', text_array), ["a", None, "NULL"])
        self.assertEqual(pg.decode_text("[0:1]={a,b}", text_array), PgText("_text", "[0:1]={a,b}"))
        ts_array = Column("ats", "ARRAY", "_timestamptz", True, array_dims=1)
        self.assertEqual(pg.decode_text('{"2026-01-01 00:00:00+00",NULL}', ts_array),
                         [dt.datetime(2026, 1, 1, tzinfo=UTC), None])

    def test_encode_text(self) -> None:
        cases = [
            (None, None), (True, "t"), (3, "3"), (1.5, "1.5"), (float("nan"), "NaN"), (float("-inf"), "-Infinity"),
            (decimal.Decimal("1.50"), "1.50"), (uuid.UUID(int=1), "00000000-0000-0000-0000-000000000001"),
            (Json({"a": 1}), '{"a": 1}'), (Json(None), "null"), (b"\x00\xff", "\\x00ff"),
            (dt.datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC), "2026-02-03T04:05:06+00:00"),
            (dt.date(2026, 2, 3), "2026-02-03"), (["a", None, 'q"r'], '{"a",NULL,"q\\"r"}'),
            ([[1, 2], [3, None]], '{{"1","2"},{"3",NULL}}'), (PgText("vector", "[1,2]"), "[1,2]"),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(pg.encode_text(value), expected)
        with self.assertRaises(TypeError):
            pg.encode_text({"a": 1})


class NameTests(unittest.TestCase):
    def test_world_names(self) -> None:
        self.assertEqual(pg.world_db_name("abc_1"), "w_abc_1_qworld")
        self.assertEqual(pg.world_id_of("w_abc_1_qworld"), "abc_1")
        self.assertEqual(pg.scratch_comment("w_abc_1_qworld"), "qworld scratch abc_1")
        self.assertRegex(pg.new_world_id("t"), r"^t[0-9a-f]{8}$")

    def test_bad_names_are_refused(self) -> None:
        for bad in ("", "ABC", "a-b", "x" * 41, "a b"):
            with self.subTest(world_id=bad):
                with self.assertRaises(ValueError):
                    pg.world_db_name(bad)
        for bad in ("postgres", "w__qworld", "w_abc_qworld2", "x_abc_qworld", "w_ABC_qworld"):
            with self.subTest(db=bad):
                with self.assertRaises(pg.ScratchGuardError):
                    pg.world_id_of(bad)


class RehearsableTests(unittest.TestCase):
    """Review finding 7: a rehearsed file is executed code. qworld's lexer (an approximation of
    psql's: psql's own \\restrict is what enforces the refusal of meta-commands, MetaCommandTests)
    refuses early the meta-commands it sees and the statements of the blocklist that leave the
    marked world."""

    def refused(self, text: str) -> list[str]:
        try:
            pg.check_rehearsable(text)
        except pg.UnsafeSqlError as exc:
            return exc.problems
        return []

    def test_backslashes_outside_comments_and_literals_are_meta_commands(self) -> None:
        self.assertEqual(self.refused("SELECT 1;\n\\! touch /tmp/x\n"), ["psql meta-command \\! on line 2"])
        self.assertEqual(self.refused("SELECT 3 \\echo hi"), ["psql meta-command \\echo on line 1"])
        self.assertEqual(self.refused("\\connect postgres\nCREATE TABLE public.t (x int);"),
                         ["psql meta-command \\connect on line 1"])
        self.assertEqual(self.refused("SELECT E'it\\'s' \\gset\n\\if :x\n\\endif\n"),
                         ["psql meta-command \\gset on line 1", "psql meta-command \\if on line 2",
                          "psql meta-command \\endif on line 3"])
        self.assertEqual(self.refused("SELECT $f$ x $f$ \\echo after"), ["psql meta-command \\echo on line 1"])

    def test_backslashes_psql_does_not_run_are_left_alone(self) -> None:
        for text in ("-- comment \\echo x\nSELECT 1;", "/* a /* nested */ \\echo */ SELECT 2;",
                     "SELECT '\\echo in a string', 'it''s';", "SELECT E'a\\\\echo b';", "SELECT $$ \\echo $$;",
                     "SELECT $tag$ it's \\! $tag$;", 'SELECT "a\\echo" FROM (SELECT 1 AS "a\\echo") s;',
                     "SELECT substring(slug from '^\\d{4}-\\d{2}');", "SELECT $1::text, foo$bar;"):
            self.assertEqual(self.refused(text), [], text)

    def test_statements_that_leave_the_world_are_refused(self) -> None:
        cases = {
            "COPY (SELECT 1) TO PROGRAM 'touch x';": "PROGRAM",
            "DO $$ BEGIN EXECUTE 'COPY t TO PROGRAM ''id'''; END $$;": "PROGRAM",
            "COPY coord.t FROM '/etc/passwd';": "server file",
            "SELECT pg_read_file('/etc/passwd');": "server file",
            "CREATE EXTENSION dblink;": "CREATE EXTENSION dblink",
            "SELECT dblink_exec('dbname=postgres', 'CREATE TABLE x (y int)');": "dblink",
            "ALTER USER postgres WITH PASSWORD 'x';": "cluster-wide",
            "ALTER DATABASE postgres SET default_transaction_read_only = on;": "cluster-wide",
            "GRANT pg_execute_server_program TO postgres;": "role membership",
            "CREATE FUNCTION f() RETURNS int LANGUAGE plpython3u AS 'return 1';": "untrusted",
            "SELECT pg_terminate_backend(42);": "signalling",
            "SET standard_conforming_strings = off;": "standard_conforming_strings",
        }
        for text, what in cases.items():
            problems = self.refused(text)
            self.assertTrue(problems and any(what in p for p in problems), (text, problems))

    def test_ordinary_data_changes_pass(self) -> None:
        for text in ("GRANT SELECT ON coord.t TO PUBLIC;", "CREATE EXTENSION IF NOT EXISTS pg_trgm;",
                     "COPY coord.t FROM STDIN;", "RAISE WARNING 'cannot drop user here';",
                     'ALTER TABLE coord.t DROP COLUMN "user";', "UPDATE coord.t SET n = n + 1 WHERE n > 0;"):
            self.assertEqual(self.refused(text), [], text)

    def test_every_recorded_change_mutant_and_fixture_passes(self) -> None:
        coord = _pg.WORLDS / "coord"
        files = (sorted(coord.glob("changes/*.sql")) + sorted(coord.glob("mutants/*/*.sql"))
                 + sorted(coord.glob("fixtures/*.sql")))
        self.assertGreater(len(files), 46)
        for path in files:
            self.assertEqual(self.refused(path.read_bytes().decode("utf-8")), [], path.name)

    def test_the_lexer_follows_psql_where_review_measured_it_did_not(self) -> None:
        """Pre-PR review: each of these passed the old lexer while psql 16.16 and 17.11 ran
        the meta-command in it (MetaCommandTests runs them against psql)."""
        cases = {
            "a dollar quote right after a number": ("SELECT 1$$ $$\n\\! touch x\n\\r\n", [2, 3]),
            "right after a parameter": ("SELECT $1$$ $$\n\\! touch x\n", [2]),
            "right after a closing tag": ("SELECT $a$x$a$$$ $$\n\\! touch x\n", [2]),
            "e after a number's dot is the number's": ("SELECT 1.e'\\'\n\\! touch x\n\\r\n", [2, 3]),
            "x after 0 likewise": ("SELECT 0x'\\'\n\\! touch x\n", [2]),
            "COPY data is not SQL": ("COPY public.t FROM STDIN;\nit's\n\\.\n\\! touch x\n", [4]),
            "a CR ends a -- comment": ("-- note\r\\echo x\n", [1]),
        }
        for name, (text, lines) in cases.items():
            with self.subTest(case=name):
                self.assertEqual([line for line, _word in pg.lex_psql(text).backslashes], lines, text)
                self.assertTrue(self.refused(text))
        for text in ("SELECT foo$$ \\echo x\n", "SELECT 1 \\; SELECT 2;\n", "SELECT :'x' \\echo y\n"):
            with self.subTest(text=text):  # foo$$ is one identifier; \; is not a command
                self.assertEqual(len(pg.lex_psql(text).backslashes), 0 if "\\;" in text else 1)

    def test_standard_conforming_strings_is_refused_in_the_spellings_the_check_reads(self) -> None:
        """The spellings of a change to standard_conforming_strings or the client encoding that the
        check reads are refused: a SET (SESSION or LOCAL), RESET or SET NAMES at a statement start,
        in the script or in a DO block, the setting's name bare, quoted or a U& identifier; a
        set_config whose setting is a plain literal naming either, or no plain literal at all. A
        read of either, and a SET to the value the lexer assumes, pass."""
        for text in ("SELECT set_config('standard_' || 'conforming_strings', 'off', false);",
                     'SET U&"standard\\005fconforming_strings" = off;',
                     'SET "standard_conforming_strings" = off;', "RESET standard_conforming_strings;",
                     "DO $$ BEGIN PERFORM set_config('standard_conforming_strings', 'off', false); END $$;",
                     "SET client_encoding = 'SJIS';", "SET NAMES 'BIG5';",
                     "SELECT set_config(current_setting('qw.name'), 'off', false);",
                     "SET SESSION client_encoding TO 'SJIS';", "SET LOCAL standard_conforming_strings TO off;",
                     "RESET client_encoding;", "SET NAMES DEFAULT;", "SELECT set_config($$client_encoding$$, 'SJIS', false);",
                     "DO $$ BEGIN SET LOCAL standard_conforming_strings = off; END $$;"):
            with self.subTest(text=text):
                self.assertTrue(self.refused(text), text)
        for text in ("SET standard_conforming_strings = on;", "SET client_encoding = 'UTF8';",
                     "SELECT pg_catalog.set_config('search_path', '', false);",  # what pg_dump writes
                     "SET NAMES 'UTF8';", "SET client_encoding TO utf8;",
                     # re-review A3: reading a setting changes nothing; a column may share its name
                     "SHOW client_encoding;", "SHOW standard_conforming_strings;",
                     "SELECT current_setting('client_encoding'), current_setting('standard_conforming_strings');",
                     "UPDATE coord.settings SET note = 'reads client_encoding at connect' WHERE id = 1;",
                     "UPDATE coord.t SET client_encoding = 'SJIS' WHERE id = 1;"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(text), [], text)

    def test_the_bypasses_review_reproduced_are_refused(self) -> None:
        """Pre-PR review: each passed the old check and, applied as a superuser, ran."""
        cases = {
            "COPY (SELECT ';') TO PROGRAM 'touch /tmp/x';": "PROGRAM",
            "DO $$ BEGIN EXECUTE 'COPY (SELECT '';'') TO PROGRAM ''touch /tmp/x'''; END $$;": "PROGRAM",
            "SELECT \"pg_read_file\"('/etc/hostname');": "server file",
            'CREATE EXTENSION "dblink";': "CREATE EXTENSION dblink",
            "SELECT \"dblink_exec\"('dbname=postgres', 'CREATE TABLE public.x (x int)');": "dblink",
            "DO $$ BEGIN CREATE ROLE x; END $$;": "cluster-wide",
            "DO $$ BEGIN GRANT pg_execute_server_program TO x; END $$;": "role membership",
            "COPY coord.t TO U&'/tmp/y';": "server file",
            'CREATE FUNCTION f() RETURNS int LANGUAGE "internal" AS \'int4inc\';': "untrusted",
            "SELECT \"lo_import\"('/etc/hostname');": "large-object",
            "SET SESSION AUTHORIZATION postgres;": "SET ROLE",
            "SET ROLE pg_read_server_files;": "SET ROLE",
            "SET LOCAL ROLE x;": "SET ROLE",
            "SET \"role\" = 'x';": "SET ROLE",
            "SELECT set_config('role', 'x', false);": "set_config of role",
            "CREATE SUBSCRIPTION s CONNECTION 'dbname=postgres' PUBLICATION p;": "subscription",
            "REASSIGN OWNED BY a TO b;": "OWNED",
            "DROP OWNED BY a;": "OWNED",
            "ALTER EXTENSION plpgsql ADD TABLE coord.t;": "ALTER EXTENSION",
            "DO $$ BEGIN EXECUTE 'ALTER EXTENSION plpgsql DROP FUNCTION coord.f()'; END $$;": "ALTER EXTENSION",
            "CREATE FUNCTION f() RETURNS int LANGUAGE sql AS $$ SELECT 1; CREATE ROLE x; $$;": "cluster-wide",
            "DO $$ BEGIN IF true THEN EXECUTE format('GRANT %I TO %I', 'a', 'b'); END IF; END $$;": "role membership",
            "UPDATE pg_catalog.pg_authid SET rolsuper = true;": "system catalog",
            'DELETE FROM "pg_catalog"."pg_shdescription";': "system catalog",
            "GRANT CONNECT ON DATABASE postgres TO PUBLIC;": "a privilege on a database",
            "COMMENT ON DATABASE postgres IS 'qworld scratch x';": "comment or security label",
            "REVOKE pg_read_server_files FROM x;": "role membership revoke",
            "SELECT pg_create_logical_replication_slot('s', 'pgoutput');": "replication-slot",
            "ALTER FUNCTION coord.f() SET role = x;": "sets role",
            "SET allow_system_table_mods = on;": "allow_system_table_mods",
        }
        for text, what in cases.items():
            with self.subTest(text=text):
                problems = self.refused(text)
                self.assertTrue(problems and any(what in p for p in problems), (text, problems))

    def test_no_false_alarm_on_ordinary_spellings(self) -> None:
        for text in ("UPDATE coord.members SET role = 'admin' WHERE id = 1;",
                     "DO $$ BEGIN RAISE NOTICE 'cannot drop user here, or grant a role to anyone'; END $$;",
                     "RESET ROLE;", 'ALTER TABLE coord.t DROP "user";', "ALTER EXTENSION vector UPDATE;",
                     "DO $$ BEGIN EXECUTE 'UPDATE coord.t SET n = 1 WHERE n IS NULL'; END $$;",
                     "SELECT pg_catalog.set_config('lock_timeout', '3s', true);",
                     "COPY coord.t (a, b) FROM STDIN;\nx\t'y\n\\.\nSELECT 1;\n",
                     "SELECT 'it''s', E'\\x41', U&'d\\0061t', $q$ a COPY t TO PROGRAM example $q$ AS label;"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(text), [], text)

    def test_copys_target_a_comments_object_and_a_language_are_read_where_they_stand(self) -> None:
        """Round-35 review (R2 findings 0 to 2, each measured): any TO or FROM before a literal in a COPY
        read as its target, so a query's ``substring(x FROM '^a')`` or a WHERE's ``IS DISTINCT FROM ''``
        was a server file; any ON DATABASE, ROLE or TABLESPACE in a COMMENT read as its object, so a
        comment on a constraint of a table named role was cluster-wide; and every CREATE LANGUAGE was
        refused, CREATE LANGUAGE plpgsql with no handler among them, which the server runs as CREATE
        EXTENSION plpgsql. COPY's target is the first TO or FROM at its own depth, not after a dot."""
        refused = {
            "COPY coord.t FROM '/etc/passwd';": "server file",
            "COPY coord.to FROM '/etc/passwd';": "server file",
            "COPY coord . /* c */ from TO '/tmp/x';": "server file",
            'COPY "coord"."to" (a, b) TO $$/tmp/x$$;': "server file",
            "COPY BINARY coord.t FROM E'/etc/passwd';": "server file",
            "COPY (SELECT substring(name FROM '^a') FROM coord.t) TO '/tmp/x';": "server file",
            "COPY ((SELECT 1)) TO U&'/tmp/x';": "server file",
            "COPY coord.t (a) FROM PROGRAM 'id';": "PROGRAM",
            "COPY coord.from TO PROGRAM 'id';": "PROGRAM",
            "DO $$ BEGIN EXECUTE 'COPY coord.t FROM ''/etc/passwd'''; END $$;": "server file",
            "COMMENT ON DATABASE postgres IS 'x';": "comment or security label",
            "COMMENT /* c */ ON\nROLE x IS 'y';": "comment or security label",
            "COMMENT ON TABLESPACE pg_default IS 'y';": "comment or security label",
            "SECURITY LABEL ON ROLE x IS 'y';": "comment or security label",
            "SECURITY LABEL FOR selinux ON DATABASE d IS 'y';": "comment or security label",
            "SECURITY LABEL FOR 'p' ON TABLESPACE t IS 'y';": "comment or security label",
            "SECURITY LABEL FOR \"p\" ON ROLE x IS 'y';": "comment or security label",
            # round-36 review R1 finding 0, R2 finding 0 (measured): a dollar-quoted or U& provider
            "SECURITY LABEL FOR $$p$$ ON ROLE x IS 'y';": "comment or security label",
            "SECURITY LABEL FOR $t$p$t$ ON TABLESPACE pg_default IS 'y';": "comment or security label",
            "SECURITY LABEL FOR U&\"p\" UESCAPE '!' ON ROLE x IS 'y';": "comment or security label",
            "SECURITY LABEL FOR u&\"p\" /* c */ ON DATABASE d IS 'y';": "comment or security label",
            "SECURITY LABEL FOR U&\"p\" UESCAPE $$!$$ ON ROLE x IS 'y';": "comment or security label",
            # round-37 review R1 finding 0, R2 finding 0 (measured): a U& string provider with a UESCAPE clause
            "SECURITY LABEL FOR U&'p' UESCAPE '!' ON ROLE x IS 'y';": "comment or security label",
            "SECURITY LABEL FOR U&'p' UESCAPE $$!$$ ON DATABASE d IS 'y';": "comment or security label",
            "SECURITY LABEL FOR U&'p'\nuescape '!' ON TABLESPACE pg_default IS 'y';": "comment or security label",
            "CREATE LANGUAGE plpgsql HANDLER h;": "procedural language",
            "CREATE TRUSTED LANGUAGE plperl HANDLER h;": "procedural language",
            "CREATE LANGUAGE plperlu;": "procedural language",
            'CREATE LANGUAGE "plpgsql";': "procedural language",
            "CREATE LANGUAGE plpgsql_x;": "procedural language",
            # round-49 review R2 finding 0 (a blocker, measured): the shipped auto-updatable view over pg_authid
            "DELETE FROM information_schema.enabled_roles WHERE role_name = 'victim';": "system catalog",
            "DO $$ BEGIN DELETE FROM information_schema.enabled_roles; END $$;": "system catalog",
            "SET search_path = information_schema, pg_catalog; DELETE FROM enabled_roles;": "system catalog",
            "CREATE FUNCTION coord.f() RETURNS void LANGUAGE sql AS $$ DELETE FROM information_schema.enabled_roles $$;":
                "system catalog",
            'DELETE FROM "information_schema"."enabled_roles";': "system catalog",
            "DELETE FROM w_x_qworld.information_schema.enabled_roles;": "system catalog",
            "DELETE FROM ONLY (information_schema /* c */ . enabled_roles);": "system catalog",
            "DELETE FROM U&\"information!005Fschema\" UESCAPE '!'.enabled_roles;": "system catalog",
            "ALTER VIEW information_schema.enabled_roles RENAME TO r;": "renaming",
            # round-50 review R1 finding 0, R2 finding 0 (a blocker, measured): a view or rule over it
            "CREATE VIEW coord.v AS SELECT * FROM information_schema.enabled_roles; DELETE FROM coord.v;": "view or rule",
            "CREATE VIEW coord.v AS TABLE information_schema.enabled_roles;": "view or rule",
            "CREATE VIEW coord.v AS SELECT * FROM enabled_roles WHERE role_name = 'x';": "view or rule",
            "CREATE MATERIALIZED VIEW coord.v AS SELECT * FROM information_schema.enabled_roles;": "view or rule",
            "CREATE RULE r AS ON DELETE TO coord.t DO INSTEAD SELECT * FROM information_schema.enabled_roles;":
                "view or rule",
            # by design (README): a world's own relation named enabled_roles is read as the shipped view
            "CREATE TABLE coord.enabled_roles (id int); INSERT INTO coord.enabled_roles VALUES (1);": "system catalog",
            # round-51 review R1 finding 2, R2 finding 0: and a column of that name in a view's query, by design
            "CREATE VIEW coord.v AS SELECT t.enabled_roles FROM coord.t;": "view or rule",
            # round-52 review R2 finding 0 (a blocker, measured): renaming information_schema hid the view's qualifier
            'ALTER SCHEMA information_schema RENAME TO "a b";\nDELETE FROM "a b".enabled_roles;': "renaming",
            'ALTER SCHEMA "information_schema" RENAME TO "a.b.c";': "renaming",
            'DO $$ BEGIN ALTER SCHEMA information_schema RENAME TO "a(b"; END $$;': "renaming",
            # round-53 review R2 finding 0 (measured): a grant on the view, or a change of its owner
            "GRANT DELETE ON information_schema.enabled_roles TO PUBLIC;": "a grant on",
            "GRANT SELECT, DELETE ON coord.t, information_schema.enabled_roles TO app;": "a grant on",
            'GRANT ALL ON TABLE "information_schema"."enabled_roles" TO app;': "a grant on",
            "GRANT ALL ON ALL TABLES IN SCHEMA coord, information_schema TO PUBLIC;": "a grant on",
            "DO $$ BEGIN GRANT DELETE ON information_schema.enabled_roles TO PUBLIC; END $$;": "a grant on",
            "ALTER VIEW information_schema.enabled_roles OWNER TO app;": "a grant on",
            # round-54 review R2 findings 0 (a blocker) and 1 (measured): a grant on pg_catalog's objects
            "GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA pg_catalog TO PUBLIC;": "a grant on",
            "GRANT EXECUTE ON ALL ROUTINES IN SCHEMA pg_catalog TO PUBLIC;": "a grant on",
            "GRANT SELECT ON pg_catalog.pg_authid TO PUBLIC;": "a grant on",
            'GRANT SELECT ON "pg_catalog"."pg_shadow" TO PUBLIC;': "a grant on",
            "GRANT DELETE, UPDATE ON pg_catalog.pg_group TO PUBLIC;": "a grant on",
            "GRANT DELETE ON pg_stat_database_conflicts TO PUBLIC;": "a grant on",
            "GRANT DELETE ON ALL TABLES IN SCHEMA pg_catalog TO PUBLIC;": "a grant on",
            "GRANT EXECUTE ON FUNCTION pg_catalog.pg_read_file(text) TO app;": "a grant on",
            "GRANT USAGE ON SCHEMA pg_catalog TO app;": "a grant on",
            "DO $$ BEGIN GRANT SELECT ON pg_catalog.pg_authid TO PUBLIC; END $$;": "a grant on",
            "ALTER FUNCTION pg_catalog.pg_read_file(text) OWNER TO app;": "a grant on",
            # by design (README): a world relation named enabled_roles; and two this file once pinned as passing,
            # a grant on a catalog and a system view's owner change, refused with every grant on the server's objects
            "GRANT SELECT ON coord.enabled_roles TO app;": "a grant on",
            "GRANT TRUNCATE ON coord.t, pg_catalog.pg_shdescription TO PUBLIC;": "a grant on",
            # round-55 review R1 finding 0, R2 finding 0 (a blocker, measured): a world object named to before it
            'GRANT SELECT ON coord."to", pg_catalog.pg_authid TO PUBLIC;': "a grant on",
            "GRANT SELECT ON coord.to, pg_catalog.pg_authid TO PUBLIC;": "a grant on",
            'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA "to", pg_catalog TO PUBLIC;': "a grant on",
            'GRANT DELETE ON TABLE coord."a to", information_schema.enabled_roles TO PUBLIC;': "a grant on",
            'GRANT EXECUTE ON FUNCTION coord.f("to" int), pg_catalog.pg_hba_file_rules() TO PUBLIC;': "a grant on",
            # round-55 review R2 finding 1 (measured): a SECURITY DEFINER routine, created or altered
            "CREATE FUNCTION coord.h() RETURNS SETOF text LANGUAGE sql SECURITY DEFINER AS $$ SELECT rolname::text "
            "FROM pg_catalog.pg_roles $$;": "SECURITY DEFINER",
            "ALTER FUNCTION coord.h() SECURITY DEFINER;": "SECURITY DEFINER",
            "DO $$ BEGIN EXECUTE 'ALTER FUNCTION coord.h() EXTERNAL SECURITY DEFINER'; END $$;": "SECURITY DEFINER",
            # round-57 review R2 finding 0: the attribute of a routine's CREATE or ALTER, in any position
            "CREATE OR REPLACE PROCEDURE coord.p() LANGUAGE sql SECURITY DEFINER AS $$ SELECT 1 $$;": "SECURITY DEFINER",
            "ALTER ROUTINE coord.h() EXTERNAL SECURITY DEFINER;": "SECURITY DEFINER",
            "CREATE FUNCTION coord.h() RETURNS int AS $$ SELECT 1 $$ LANGUAGE sql\nSECURITY /* c */\nDEFINER;":
                "SECURITY DEFINER",
            # round-58 review R2 finding 0, README's limit: the attribute's words anywhere among a routine's
            # attributes, a parameter or an output column named security of a type named definer too
            "CREATE FUNCTION coord.k2(security definer) RETURNS int LANGUAGE sql AS 'SELECT 1';": "SECURITY DEFINER",
            "CREATE FUNCTION coord.k3() RETURNS TABLE(security definer) LANGUAGE sql AS 'SELECT 1';":
                "SECURITY DEFINER",
            "CREATE FUNCTION coord.h() RETURNS int LANGUAGE sql SECURITY DEFINER BEGIN ATOMIC SELECT 1; END;":
                "SECURITY DEFINER",
            # round-60 review R2 finding 0: a composed template with a stray parenthesis before the attribute,
            # and a parameter named begin of a type named atomic before it
            "DO $$ BEGIN EXECUTE format('CREATE FUNCTION coord.h(%s)) RETURNS int SECURITY DEFINER LANGUAGE sql "
            "AS ''select 1''', 'x int default (1'); END $$;": "SECURITY DEFINER",
            "CREATE FUNCTION coord.f(begin atomic) RETURNS int SECURITY DEFINER LANGUAGE sql AS 'SELECT 1';":
                "SECURITY DEFINER",
            "CREATE FUNCTION coord.r() RETURNS int LANGUAGE sql SECURITY DEFINER RETURN 1;": "SECURITY DEFINER",
            # round-62 review R1 finding 0, R2 finding 0 (a blocker, measured): RETURN may name a type, a schema
            # or a SET value before the attribute, so it ends no read; a RETURN body is read too (README's limit)
            "CREATE FUNCTION coord.x1() RETURNS return LANGUAGE sql SECURITY DEFINER AS 'select null::return';":
                "SECURITY DEFINER",
            "CREATE FUNCTION coord.x2() RETURNS int LANGUAGE sql SET search_path = return SECURITY DEFINER "
            "AS 'select 1';": "SECURITY DEFINER",
            "ALTER FUNCTION coord.x3() SET search_path = return SECURITY DEFINER;": "SECURITY DEFINER",
            "CREATE FUNCTION return.f() RETURNS int SECURITY DEFINER LANGUAGE sql AS 'select 1';": "SECURITY DEFINER",
            "CREATE FUNCTION coord.r() RETURNS int LANGUAGE sql RETURN (SELECT security definer FROM coord.t "
            "LIMIT 1);": "SECURITY DEFINER",
            # round-69 review R2 finding 0 (measured): a lock on a catalog, each entry of its list
            "LOCK TABLE pg_catalog.pg_authid IN ACCESS EXCLUSIVE MODE;": "a lock on a system catalog",
            "LOCK coord.t, pg_catalog.pg_database IN SHARE MODE;": "a lock on a system catalog",
            'DO $$ BEGIN LOCK TABLE ONLY "pg_catalog"."pg_authid"; END $$;': "a lock on a system catalog",
            # round-70 review R2 findings 0 and 1 (measured): an information_schema relation's lock reaches
            # pg_authid; a REINDEX of a catalog, its index, the system or a database
            "LOCK information_schema.applicable_roles IN ACCESS EXCLUSIVE MODE;": "a lock on a system catalog",
            "REINDEX TABLE pg_authid;": "a lock on a system catalog",
            "REINDEX INDEX pg_authid_rolname_index;": "a lock on a system catalog",
            "REINDEX SYSTEM w;": "a lock on a system catalog",
            "REINDEX (VERBOSE) TABLE CONCURRENTLY pg_catalog.pg_authid;": "a lock on a system catalog",
            "REINDEX TABLE coord.pg_like;": "a lock on a system catalog",
            # round-72 review R2 finding 0 (measured): the database qualifier a U& identifier with UESCAPE
            """REINDEX TABLE U&"w!005Fx!005Fqworld" UESCAPE '!'.pg_catalog.pg_authid;""": "a lock on a system catalog",
            # round-73 review R2 finding 0 (measured): a VACUUM FULL or CLUSTER of a catalog after a COMMIT
            "COMMIT; VACUUM FULL pg_authid;": "a VACUUM FULL, or a VACUUM or CLUSTER",
            "VACUUM (FULL, ANALYZE) pg_catalog.pg_authid;": "a VACUUM FULL, or a VACUUM or CLUSTER",
            "VACUUM FULL;": "a VACUUM FULL, or a VACUUM or CLUSTER",
            "CLUSTER pg_authid USING pg_authid_oid_index;": "a VACUUM FULL, or a VACUUM or CLUSTER",
            # round-74 review R2 finding 0: a list entry glued to its comma
            "COMMIT; VACUUM coord.t,pg_authid;": "a VACUUM FULL, or a VACUUM or CLUSTER",
            # round-75 review R2 finding 0: a pg_ part right after ')'; R1 finding 1: README's named false refusals
            # round-77 review R2 finding 0 (measured): a checkpoint writes every database's buffers
            "CHECKPOINT;": "a checkpoint",
            "DO $$ BEGIN EXECUTE 'checkpoint'; END $$;": "a checkpoint",
            "checkpoint /* x */ ;": "a checkpoint", "BEGIN; CHECKPOINT": "a checkpoint",
            # round-80 review R2 finding 0 (measured): PL/pgSQL runs CHECKPOINT INTO's checkpoint, then raises
            "DO $$ DECLARE x int; BEGIN CHECKPOINT INTO x; EXCEPTION WHEN others THEN NULL; END $$;": "a checkpoint",
            "DO $$ DECLARE x int; BEGIN checkpoint/**/into STRICT x; END $$;": "a checkpoint",
            # round-81 and round-82 reviews: README's false refusals, a column, variable or alias at a statement's
            # start followed by INTO
            "DO $$ DECLARE x int; checkpoint int := 1; BEGIN SELECT CASE WHEN true THEN checkpoint INTO x END; END $$;":
                "a checkpoint",
            "DO $$ DECLARE x int; BEGIN SELECT begin checkpoint INTO x FROM coord.t; END $$;": "a checkpoint",
            # round-83 review R2 finding 0: the end arm too, an alias after a field named begin
            "SELECT (ROW(8)::coord.ty).begin checkpoint;": "a checkpoint",
            "DO $$ DECLARE x int; BEGIN SELECT CASE WHEN true THEN checkpoint INTO x END FROM coord.t; END $$;":
                "a checkpoint",
            # round-76 review R1 finding 0: the message's own words, a part beginning pg_ (a column's too)
            "COMMIT; VACUUM (VERBOSE)pg_authid;": "a VACUUM FULL, or a VACUUM or CLUSTER naming a part beginning pg_",
            "COMMIT; VACUUM coord.t (pg_c);": "a VACUUM FULL, or a VACUUM or CLUSTER naming a part beginning pg_",
            "COMMIT; VACUUM (FULL false) coord.t;": "a VACUUM FULL, or a VACUUM or CLUSTER",
            'VACUUM coord."full";': "a VACUUM FULL, or a VACUUM or CLUSTER",
            # round-73 review R2 finding 1: README's statement of what REINDEX reads
            "REINDEX TABLE pg_temp.t;": "a lock on a system catalog",
            # by design (README): a world relation whose name begins pg_
            "GRANT SELECT ON coord.pg_like TO app;": "a grant on",
            "ALTER VIEW pg_catalog.pg_settings OWNER TO pg_monitor;": "a grant on",
            # round-46 review R1 finding 0, R2 finding 0: the reason names every spelling the rule passes
            "CREATE OR REPLACE PROCEDURAL LANGUAGE plpgsql HANDLER plpgsql_call_handler;":
                "other than CREATE [OR REPLACE] [TRUSTED] [PROCEDURAL] LANGUAGE plpgsql, unquoted, with no handler",
        }
        for text, what in refused.items():
            with self.subTest(text=text):
                problems = self.refused(text)
                self.assertTrue(problems and any(what in p for p in problems), (text, problems))
        for text in ("COPY (SELECT substring(name FROM '^a') FROM coord.t) TO STDOUT;",
                     "COPY coord.t FROM STDIN (FORMAT csv) WHERE note IS DISTINCT FROM '';\n\\.\n",
                     "COPY coord.t (program) TO STDOUT;", "COPY coord.t TO STDOUT WITH (FORMAT csv, HEADER);",
                     "CREATE TABLE coord.role (id int PRIMARY KEY);\nCOMMENT ON CONSTRAINT role_pkey ON role IS 'x';",
                     "COMMENT ON POLICY p ON tablespace IS 'y';", "COMMENT ON TRIGGER t ON database IS 'z';",
                     "COMMENT ON COLUMN coord.t.role IS 'a role';",
                     "SECURITY LABEL FOR $$p$$ ON TABLE coord.role IS 'y';",
                     "CREATE OR REPLACE LANGUAGE plpgsql;", "CREATE OR REPLACE PROCEDURAL LANGUAGE plpgsql;",
                     "CREATE LANGUAGE PLPGSQL", "DO $$ BEGIN EXECUTE 'CREATE TRUSTED LANGUAGE plpgsql'; END $$;",
                     "DELETE FROM coord.my_enabled_roles;", "DELETE FROM coord.enabled_roles_x;",
                     "SELECT * FROM information_schema.enabled_roles;",
                     "CREATE VIEW coord.v AS SELECT x AS enabled_roles FROM coord.t;",
                     "CREATE VIEW coord.v AS SELECT * FROM coord.my_enabled_roles;",
                     "CREATE TABLE coord.enabled_roles (id int);", "SELECT * FROM coord.enabled_roles;",
                     "ALTER SCHEMA information_schema_x RENAME TO y;",
                     "GRANT SELECT ON coord.t TO app;", "GRANT ALL ON ALL TABLES IN SCHEMA coord TO app;",
                     "GRANT SELECT ON coord.my_enabled_roles TO app;", "ALTER TABLE coord.t OWNER TO app;",
                     "REVOKE ALL ON information_schema.enabled_roles FROM PUBLIC;",
                     # round-54 review R1 finding 0, R2 finding 2: a grantee's name is not read
                     "GRANT SELECT ON coord.t TO enabled_roles;",
                     'GRANT ALL ON ALL TABLES IN SCHEMA coord TO "information_schema";',
                     "GRANT EXECUTE ON FUNCTION coord.f(int) TO app;", "GRANT USAGE ON SCHEMA coord TO app;",
                     "ALTER TABLE coord.t ADD COLUMN pg_x int;",
                     'GRANT SELECT ON coord.t, coord."to" TO app WITH GRANT OPTION;',
                     "LOCK TABLE coord.t IN ACCESS EXCLUSIVE MODE;", "LOCK coord.pg_like;",
                     "REINDEX TABLE coord.t;", "REINDEX INDEX coord.t_pkey;",
                     # round-71 review R2 finding 1: an option or a world table named system is no server target
                     "REINDEX (TABLESPACE pg_default) TABLE coord.t;", "REINDEX TABLE coord.system;",
                     'REINDEX TABLE "a b".pg_x_not;', "VACUUM coord.t;", "VACUUM ANALYZE coord.t;",
                     "CLUSTER coord.t USING t_pkey;", "COMMIT; CLUSTER coord.full USING i;", "SELECT checkpoint FROM coord.t;",
                     # round-78 review R1 finding 1, R2 finding 0 (measured): a column or variable named checkpoint
                     "UPDATE coord.t SET x = CASE WHEN y THEN checkpoint ELSE 0 END;",
                     "SELECT CASE WHEN y THEN 1 ELSE checkpoint END FROM coord.t;",
                     "DO $$ DECLARE checkpoint int; BEGIN checkpoint := 1; END $$;",
                     # round-79 review R2 finding 0 (measured): a world function named checkpoint, called
                     "SELECT CASE WHEN y THEN checkpoint(1) END FROM coord.t;",
                     "DO $$ DECLARE checkpoint int; BEGIN SELECT 1 INTO checkpoint; END $$;",
                     # round-71 review R2 finding 0: README's limit, a LOCK through search_path is not read
                     "SET search_path = information_schema; LOCK applicable_roles IN ACCESS EXCLUSIVE MODE;",
                     # round-70 review R2 finding 2: README's limit, a row lock on a shared catalog is not read
                     "SELECT 1 FROM pg_database FOR UPDATE;",
                     "CREATE FUNCTION coord.h() RETURNS int LANGUAGE sql SECURITY INVOKER AS $$ SELECT 1 $$;",
                     # round-56 review R2 finding 0: a quoted name spelling the words is no attribute
                     'CREATE TABLE coord."security definer" (x int);', 'SELECT "security definer" FROM coord.t;',
                     'COMMENT ON COLUMN coord.t."security definer" IS \'y\';',
                     # round-57 review R2 finding 0: the words outside a routine's CREATE or ALTER
                     "SELECT security definer FROM coord.t;", "CREATE TABLE coord.t (security definer);",
                     # round-58 review R1 finding 0: definer text composed at run time is not read (README's limit)
                     "DO $$ BEGIN EXECUTE 'CREATE FUNCTION coord.h() RETURNS int LANGUAGE sql ' || 'SECURITY DEFINER "
                     "AS ''select 1'''; END $$;",
                     # round-59 review R2 finding 1: a SQL-standard body's statements are no attributes
                     "CREATE FUNCTION coord.f() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT security definer "
                     "FROM coord.t; END;",
                     # round-61 review R2 finding 0, round-62 review R1 finding 1: a template a replace() rewrites
                     # at run time is not read (README's limit)
                     "DO $$ BEGIN EXECUTE replace('CREATE FUNCTION coord.h4(); RETURNS int SECURITY DEFINER "
                     "LANGUAGE sql AS ''select 1''', ';', ''); END $$;",
                     "DO $$ BEGIN EXECUTE replace('CREATE FUNCTION coord.h3() RETURNS int BEGIN ATOMIC SECURITY DEFINER "
                     "LANGUAGE sql AS ''select 1''', 'BEGIN ATOMIC', ''); END $$;"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(text), [], text)

    def test_acting_as_another_role_is_refused_in_the_spellings_the_check_reads(self) -> None:
        """The round-9 claims audit: README and DESIGN name the spellings the check refuses of a
        change to the role, each pinned here: SET ROLE, SET SESSION AUTHORIZATION and SET
        session_authorization at a statement start (after SESSION or LOCAL too; each word bare,
        quoted or a U& identifier, since the rule reads the idents view), a set_config of role or
        session_authorization, and a routine's SET role, SET session_authorization or SET SESSION
        AUTHORIZATION attribute (RoutineTests and the tests above run more). RESET ROLE, RESET
        SESSION AUTHORIZATION, SHOW and current_setting pass; a SECURITY DEFINER routine, which runs
        as its owner, is refused since the round-55 review (LexerAssumptionTests measures it)."""
        role = "SET ROLE or SET SESSION AUTHORIZATION (acting as another role)"
        for text, why in (("SET SESSION ROLE pg_monitor;", role), ("SET LOCAL SESSION AUTHORIZATION x;", role),
                          ("SET session_authorization = x;", role), ("SET LOCAL session_authorization TO x;", role),
                          ('SET "ROLE" TO pg_monitor;', role), ("SET U&\"r!006Fle\" UESCAPE '!' TO pg_monitor;", role),
                          ("DO $$ BEGIN PERFORM 1; SET ROLE pg_monitor; END $$;", role),
                          ("SELECT set_config('session_authorization', 'x', false);",
                           "set_config of session_authorization"),
                          ("SELECT set_config(' ROLE ', 'x', false);", "set_config of role"),
                          ("ALTER PROCEDURE coord.p() SET session_authorization = x;",
                           "a function that sets role or session_authorization when it runs"),
                          ("ALTER ROUTINE coord.r() SET \"role\" TO x;",
                           "a function that sets role or session_authorization when it runs")):
            with self.subTest(refused=text):
                self.assertIn(why, self.refused(text), text)
        for text in ("RESET ROLE;", "RESET SESSION AUTHORIZATION;", "SHOW role;", "SELECT current_setting('role');"):
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [], text)

    def test_a_role_database_or_system_setting_is_refused_as_a_cluster_wide_statement(self) -> None:
        """The round-9 claims audit: a setting given to a role, a database or the server (which
        reaches every later session) is refused as a cluster-wide statement, in the script and in
        a literal that is code."""
        for text, why in (("ALTER ROLE CURRENT_USER SET standard_conforming_strings = off;", "cluster-wide"),
                          ("ALTER DATABASE w_x_qworld SET client_encoding = 'SJIS';", "cluster-wide"),
                          ("ALTER SYSTEM SET standard_conforming_strings = off;", "ALTER SYSTEM"),
                          ("DO $$ BEGIN EXECUTE 'ALTER SYSTEM RESET ALL'; END $$;", "ALTER SYSTEM")):
            with self.subTest(refused=text):
                problems = self.refused(text)
                self.assertTrue(any(why in p for p in problems), (text, problems))

    def test_the_docstrings_say_the_lexer_approximates_psql(self) -> None:
        """Pre-PR review: the prose said the lexer reads a script as psql does, which
        measurement refuted; psql's \\restrict is what enforces the refusal."""
        for doc in (pg.Lexed.__doc__, pg.lex_psql.__doc__):
            self.assertIn("approximat", (doc or "").lower())
            self.assertNotIn("as psql does", doc or "")
            self.assertNotIn("the way psql's own lexer splits it", doc or "")
        self.assertIn("\\restrict", pg.check_rehearsable.__doc__ or "")
        self.assertIn("built at run time", pg.check_rehearsable.__doc__ or "")
        self.assertIn("names only the spellings qworld knows", pg.check_rehearsable.__doc__ or "")
        self.assertNotIn("as psql 17 does", type(self).__doc__ or "")

    def test_each_literal_is_recorded_where_its_placeholder_stands(self) -> None:
        """The check reads a literal's value at its place in the ``idents`` view (a setting, a
        language, a function's body): each recorded offset must point at that literal's placeholder."""
        text = ("SELECT 'a''b', E'c\\'d', U&'d\\0061t' UESCAPE '\\', N'n', B'101', X'1F', $t$ e $t$, \"q\"\"i\" "
                "FROM U&\"x\\0061\" WHERE y = $$f$$;")
        lexed = pg.lex_psql(text)
        self.assertEqual([value for _at, value in lexed.literals],
                         ["a'b", "c'd", "dat", "\\", "n", None, None, " e ", "f"])
        for at, _value in lexed.literals:
            self.assertIn(lexed.idents[at:at + 2], ("''", "$$"))
        self.assertIn(' q"i ', lexed.idents)
        self.assertIn(" xa ", lexed.idents)

    def test_static_spellings_of_what_the_blocklist_names_are_refused(self) -> None:
        """Re-review A1: each of these passed the check and ran as a superuser (a MERGE or a COPY
        ... FROM into a shared catalog, an UPDATE through a view over pg_authid, an operator or an
        aggregate over pg_read_file or lo_export). A blocklisted function is now refused wherever
        the idents view names it (called or not) and where a literal is nothing but its name, and a
        view or rule over a catalog is refused."""
        cases = {
            "MERGE INTO pg_catalog.pg_shdescription d USING (SELECT 1 AS o) s ON d.objoid = s.o "
            "WHEN MATCHED THEN UPDATE SET description = 'x';": "system catalog",
            'MERGE INTO U&"pg\\005fshdescription" d USING (SELECT 1 AS o) s ON d.objoid = s.o '
            "WHEN MATCHED THEN DELETE;": "system catalog",
            "COPY pg_catalog.pg_shdescription FROM STDIN;\n1\t2\tx\n\\.\n": "system catalog",
            'COPY "pg_catalog"."pg_shdescription" (objoid, classoid, description) FROM STDIN;\n\\.\n': "system catalog",
            "COPY pg_shdescription FROM STDIN WITH (FORMAT csv);\n\\.\n": "system catalog",
            "CREATE VIEW public.roles_v AS SELECT * FROM pg_catalog.pg_authid;\n"
            "UPDATE public.roles_v SET rolcreatedb = true WHERE rolname = 'x';": "view or rule over a system catalog",
            'CREATE MATERIALIZED VIEW public.m AS SELECT * FROM "pg_authid";': "view or rule over a system catalog",
            "CREATE SCHEMA s CREATE VIEW v AS SELECT rolname FROM pg_roles;": "view or rule over a system catalog",
            "CREATE RULE r AS ON INSERT TO coord.t DO INSTEAD INSERT INTO coord.u SELECT rolname FROM pg_authid;":
                "view or rule over a system catalog",
            "CREATE OPERATOR public.#> (RIGHTARG = text, FUNCTION = pg_catalog.pg_read_file);": "server file",
            "CREATE AGGREGATE public.rf(boolean) (SFUNC = pg_catalog.pg_read_file, STYPE = text, "
            "INITCOND = '/etc/hostname');": "server file",
            "CREATE AGGREGATE public.rf(boolean) (SFUNC = 'pg_read_file', STYPE = text);": "server file",
            "CREATE OPERATOR public.#>> (LEFTARG = oid, RIGHTARG = text, FUNCTION = pg_catalog.lo_export);":
                "large-object",
            "CREATE OPERATOR public.#> (RIGHTARG = text, PROCEDURE = 'pg_catalog.pg_read_file(text)');": "server file",
            "CREATE AGGREGATE public.a(text) (SFUNC = textcat, STYPE = text, FINALFUNC = lo_import);": "large-object",
            "CREATE CAST (text AS int8) WITH FUNCTION pg_catalog.pg_ls_dir(text);": "server file",
            "SELECT 'pg_catalog.pg_terminate_backend(integer, bigint)'::regprocedure;": "signalling",
        }
        for text, what in cases.items():
            with self.subTest(text=text):
                problems = self.refused(text)
                self.assertTrue(problems and any(what in p for p in problems), (text, problems))
        for text in ("CREATE VIEW coord.v AS SELECT pg_catalog.lower(x::pg_catalog.text) AS y FROM coord.t "
                     "WHERE pg_catalog.pg_has_role('x', 'member');",  # a function and a schema are no relation
                     "COPY pg_catalog.pg_class TO STDOUT;", "CREATE RULE r AS ON INSERT TO coord.t DO INSTEAD NOTHING;",
                     "UPDATE coord.prompt_documents SET body = 'Never call pg_terminate_backend(pid).' WHERE id = 1;"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(text), [], text)

    def test_literals_nested_past_the_depth_read_are_refused(self) -> None:
        """Re-review A1: five DO blocks, each EXECUTEing the next, put a CREATE ROLE deeper than
        the check lexed, and it ran as a superuser. A literal that would be read and lies too deep
        is now refused, whatever it holds; four levels are read, and the statement is refused."""

        def nest(levels: int, inner: str) -> str:
            for k in range(levels, 0, -1):
                inner = f"DO $l{k}$ BEGIN EXECUTE $q{k}$ {inner} $q{k}$; END $l{k}$;"
            return inner

        for inner in ("CREATE ROLE qw_deep SUPERUSER", "SELECT 1"):
            with self.subTest(inner=inner):
                problems = self.refused(nest(5, inner))
                self.assertTrue(any("nested more than" in p for p in problems), problems)
        self.assertTrue(any("cluster-wide" in p for p in self.refused(nest(4, "CREATE ROLE qw_deep SUPERUSER"))))
        self.assertEqual(self.refused(nest(4, "SELECT 1")), [])

    def test_a_nul_byte_is_refused_before_anything_is_lexed(self) -> None:
        """Re-review A2: psql stops reading a line at a NUL, so with 'SELECT 1; <NUL>/*' the lexer
        read a comment over the next line while psql ran its statement (LexerAssumptionTests
        runs it). A NUL byte is refused wherever it stands, naming its line."""
        text = "SELECT 1; \x00/*\nCREATE ROLE qw_nul SUPERUSER;\n-- */\n"
        self.assertEqual(len(self.refused(text)), 1)
        self.assertIn("NUL byte on line 1", self.refused(text)[0])
        self.assertIn("NUL byte on line 2", self.refused("SELECT 1;\nSELECT 'a\x00b';\n")[0])
        self.assertEqual(self.refused(text.replace("\x00", "")), [])  # without it the lexer and psql agree

    def test_prose_in_messages_comments_and_values_is_not_code(self) -> None:
        """Re-review A3: the check lexed every literal's value as code, so prose in a RAISE
        message, a COMMENT ON string or a row's text read as statements, and an ALTER TABLE ... DROP
        of a column named owned as DROP OWNED. Only a literal that is code is lexed again now, and
        every statement pattern must start a statement."""
        for text in (
                "DO $$ BEGIN IF (SELECT count(*) FROM coord.t WHERE owner IS NULL) > 0 THEN\n"
                "  RAISE EXCEPTION USING MESSAGE = 'x refuses: rows have no owner; grant the operator role to a "
                "reviewer, then re-run.';\nEND IF; END $$;",
                "DO $$ BEGIN RAISE EXCEPTION 'nothing to migrate; drop user-scoped keys through coord instead'; END $$;",
                "DO $$ BEGIN RAISE NOTICE 'skipped; revoke the token from the device first'; END $$;",
                "COMMENT ON COLUMN coord.t.role IS 'The member''s role. Server-stamped; set role-based defaults "
                "through coord, never by hand.';",
                "COMMENT ON TABLE coord.t IS 'Written by the reconciler; never UPDATE pg_authid; never call "
                "pg_terminate_backend(pid).';",
                "ALTER TABLE coord.billing ALTER subscription SET NOT NULL;", "ALTER TABLE coord.devices DROP owned;",
                "ALTER TABLE coord.t DROP role;", "ALTER TABLE coord.t ALTER server DROP DEFAULT;",
                "INSERT INTO coord.t (id, note) VALUES (1, 'x') ON CONFLICT (id) DO UPDATE SET note = 'x; grant y to z';",
                "DO $$ BEGIN GRANT EXECUTE ON FUNCTION coord.f() TO PUBLIC; RAISE NOTICE 'done; revoke it from x'; END $$;",
                "DO $$ DECLARE n int; BEGIN EXECUTE 'SELECT count(*) FROM coord.t WHERE x = $1' INTO n USING 'drop role x';"
                " RAISE NOTICE 'counted; drop role y next'; END $$;",
                "CREATE FUNCTION coord.f() RETURNS void LANGUAGE sql BEGIN ATOMIC UPDATE coord.members SET role = 'admin'; "
                "END;"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(text), [], text)

    def test_code_is_still_read_as_code(self) -> None:
        """Re-review A3's narrowing keeps reading what runs: a DO block, a function body, an
        EXECUTE string (format and concatenations included) and the text a SQL-running function is
        given. A dynamic statement handed anything but literals (a variable, a parameter, a
        setting, a column) can run a value, so then every literal in the file is code, as before;
        since the round-3 review so is every literal of a file that references a SQL-running
        function at all (test_any_reference_to_a_sql_running_function_makes_every_literal_code)."""
        cases = {
            "DO $$ DECLARE s text := 'CREATE ROLE x'; BEGIN EXECUTE s; END $$;": "cluster-wide",
            "DO $$ BEGIN EXECUTE 'CREATE ROLE x SUPERUSER'; END $$;": "cluster-wide",
            "DO $$ BEGIN EXECUTE format('%s', 'CREATE ROLE x'); END $$;": "cluster-wide",
            "DO $$ BEGIN EXECUTE 'DO $x$ BEGIN CREATE ROLE y; END $x$'; END $$;": "cluster-wide",
            "CREATE FUNCTION public.run(q text) RETURNS void LANGUAGE plpgsql AS $$ BEGIN EXECUTE q; END $$;\n"
            "SELECT public.run('CREATE ROLE x SUPERUSER');": "cluster-wide",
            "CREATE FUNCTION public.t() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN EXECUTE TG_ARGV[0]; RETURN NEW; "
            "END $$;\nCREATE TRIGGER t BEFORE INSERT ON coord.t FOR EACH ROW EXECUTE FUNCTION "
            "public.t('GRANT pg_read_server_files TO x');": "role membership",
            "SELECT set_config('qw.next', 'CREATE ROLE x', false);\n"
            "DO $$ BEGIN EXECUTE current_setting('qw.next'); END $$;": "cluster-wide",
            "SELECT query_to_xml('SELECT pg_read_file(''/etc/hostname'')', true, false, '');": "server file",
            "SELECT \"query_to_xml\"('SELECT 1; CREATE ROLE x', true, false, '');": "cluster-wide",
            "SELECT * FROM ts_stat('SELECT to_tsvector(pg_read_file(''/etc/hostname''))');": "server file",
            "CREATE TABLE public.q (s text);\nINSERT INTO public.q VALUES ('SELECT pg_read_file(''/etc/hostname'')');\n"
            "SELECT query_to_xml(s, true, false, '') FROM public.q;": "server file",
            "CREATE FUNCTION coord.f() RETURNS void LANGUAGE sql SET role = x BEGIN ATOMIC SELECT 1; END;": "sets role",
        }
        for text, what in cases.items():
            with self.subTest(text=text):
                problems = self.refused(text)
                self.assertTrue(problems and any(what in p for p in problems), (text, problems))

    def test_the_blocklist_cannot_see_sql_built_at_run_time(self) -> None:
        """The stated limit (README, check_rehearsable): a statement assembled when the change runs
        is not in its text. psql's \\restrict still refuses meta-commands; nothing refuses this."""
        for text in ("DO $$ BEGIN EXECUTE 'CREATE ' || 'ROLE x'; END $$;",
                     "DO $$ DECLARE s text := 'ROLE'; BEGIN EXECUTE format('CREATE %s x', s); END $$;"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(text), [], text)

    def test_a_string_constant_continued_across_a_newline_is_one_literal(self) -> None:
        """Round-3 review (R2 A1): PostgreSQL joins a quoted constant and another quote after
        whitespace holding a newline, reading each part as the first was; the lexer read two
        literals. Each shape of CONTINUATION_SHAPES (StringContinuationTests checks the server
        reads the same), and the views: a continued constant is one placeholder, its comments
        blanked in ``with_strings``; ``words`` masks a quoted identifier at the same offsets."""
        for name, expression, values in CONTINUATION_SHAPES:
            with self.subTest(shape=name):
                lexed = pg.lex_psql(f"SELECT {expression};")
                self.assertEqual([value for _at, value in lexed.literals], values, expression)
                for at, _value in lexed.literals:
                    self.assertIn(lexed.idents[at:at + 2], ("''", "$$"))
                # round-4 review: in a script psql reads, an E string continued across a line feed
                # is an oddity; in server text (a literal's value) it is not
                self.assertEqual(len(lexed.oddities), int(expression.startswith("E") and "\n" in expression))
                self.assertEqual(pg._lex(f"SELECT {expression};", psql=False).oddities, ())
        lexed = pg.lex_psql("SELECT 'a' -- it's\n'b' AS \"begin\";")
        self.assertEqual(lexed.code.count("''"), 1)
        self.assertNotIn("it's", lexed.with_strings)
        self.assertEqual((len(lexed.words), lexed.words.count("begin"), lexed.idents.count("begin")),
                         (len(lexed.idents), 0, 1))

    def test_a_continued_literal_is_read_joined_wherever_it_is_read(self) -> None:
        """Round-3 review (R2 A1): a function body continued on the next line ran unread and
        created a superuser; ``LANGUAGE 'inter'`` + ``'nal'`` made an internal-language function
        that read a server file, and ``SFUNC = 'pg_read'`` + ``'_file'`` an aggregate over one.
        A constant is read joined now, and a CREATE FUNCTION or PROCEDURE statement's AS clause
        (the body, ``AS 'obj', 'symbol'``) is code. Round-4 review (R2 A1): psql splits a file
        into queries where it reads an E string continued across a line feed differently from the
        server, so in the file's own text such a string is refused (the review's two files below
        created a superuser and read a server file). Round-4 review (R2 A2): a SET value, like a
        parameter's default and a RETURN body's text, is a value (the server never runs it:
        RoutineTests measures it), so a statement in one is no longer refused."""
        cases = {
            "CREATE FUNCTION public.rv_f() RETURNS void LANGUAGE plpgsql AS 'BEGIN '\n"
            "'CREATE ROLE qw_cont SUPERUSER; END';\nSELECT public.rv_f();\n": "cluster-wide",
            "CREATE PROCEDURE public.rv_p() LANGUAGE sql AS 'SELECT 1;'\n'CREATE ROLE qw_cont';\nCALL public.rv_p();\n":
                "cluster-wide",
            "CREATE FUNCTION public.rv_rf(text) RETURNS text LANGUAGE 'inter'\n'nal' AS 'pg_read_file_all';\n": "untrusted",
            "CREATE AGGREGATE public.rv_agg(boolean) (SFUNC = 'pg_read'\n'_file', STYPE = text, "
            "INITCOND = '/etc/hostname');\n": "server file",
            "DO 'BEGIN '\n-- the rest\n'CREATE ROLE x; END';": "cluster-wide",
            "DO $$ BEGIN EXECUTE 'CREATE ROLE ' -- c\n 'x'; END $$;": "cluster-wide",
            "DO E'BEGIN \\x43REATE ROLE x; END';": "cluster-wide",
            "DO U&'BEGIN !0043REATE ROLE x; END' /* c */ UESCAPE '!';": "cluster-wide",
            "SELECT U&\"!0070g_read_file\" /* c */ UESCAPE '!'('/etc/hostname');": "server file",
            "CREATE FUNCTION f(text) RETURNS text LANGUAGE E'\\151nternal' AS 'pg_read_file_all';": "untrusted",
            "CREATE FUNCTION f() RETURNS void LANGUAGE plpgsql AS 'BEGIN NULL; END', 'CREATE '\n'ROLE x';":
                "cluster-wide",
            "CREATE FUNCTION f() RETURNS void LANGUAGE plpgsql SET search_path = 'public' AS 'BEGIN '\n"
            "'GRANT pg_read_server_files TO x; END';": "role membership",
            "SELECT set_config('standard_'\n'conforming_strings', 'off', false);": "set_config of standard_conforming",
            "SET client_encoding = 'SJ'\n'IS';": "client encoding",
            # psql saw a string to the end of the file and sent it all; the server joined the E
            # string and ran the statement after it (StringContinuationTests runs it)
            "SELECT E'a'\n'\\'' ; CREATE ROLE qw_cont;\n": "cluster-wide",
            # round-4 review: psql read a string to the quote before the ';' and sent what follows as
            # its own query, which the server ran, where the lexer, reading the server's way, read a
            # -- comment (StringContinuationTests runs the shape, creating a table, and the second file)
            "SELECT E'a'\n'\\'' -- '; CREATE ROLE qw_evil SUPERUSER;\n": "continued across a line feed",
            "SELECT E'a'\n'\\'' -- '; CREATE TABLE public.qw_leak AS SELECT pg_catalog.pg_read_file('/etc/hostname') "
            "AS c;\n": "continued across a line feed",
        }
        for text, what in cases.items():
            with self.subTest(text=text):
                problems = self.refused(text)
                self.assertTrue(problems and any(what in p for p in problems), (text, problems))
        for text in ("SET client_encoding = 'UT'\n'F8';", "SELECT 'a'\n'b; grant x to y' AS v;",
                     "CREATE FUNCTION coord.f() RETURNS text LANGUAGE sql SET search_path = '' "
                     "AS $$ SELECT 'grant x to y; not code' $$;",
                     # round-4 review (R2 A2): a SET value is the setting's value, never a statement
                     "CREATE FUNCTION f() RETURNS void LANGUAGE plpgsql SET search_path = 'public; CREATE ROLE x' "
                     "AS 'BEGIN NULL; END';",
                     # round-4 review (R2 A2): prose in a RETURN body and in a parameter's default
                     "CREATE SCHEMA coord_rp;\nCREATE FUNCTION coord_rp.delete_refusal() RETURNS text LANGUAGE sql "
                     "IMMUTABLE\n  RETURN 'Rows are never deleted here; drop owned rows through the archive job "
                     "instead';\n",
                     "CREATE SCHEMA coord_rp;\nCREATE FUNCTION coord_rp.note(msg text DEFAULT 'pending review; grant "
                     "access to the on-call team first')\n  RETURNS text LANGUAGE sql AS $$ SELECT msg $$;\n",
                     # a plain string continued across a line feed, as alembic writes COMMENT ON ... IS
                     "COMMENT ON COLUMN coord.t.role IS 'The member''s role; '\n  'grant it through coord, never by "
                     "hand.';\n"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(text), [], text)

    def test_an_execute_is_static_only_in_a_trigger_or_a_privilege_statement(self) -> None:
        """Round-3 review (R2 A2): a PL/pgSQL variable named function or procedure made ``EXECUTE
        function`` read as a trigger's EXECUTE FUNCTION, so its literal was never read and created a
        superuser. An EXECUTE inside code is dynamic unless its statement's leading keywords make it
        a trigger's (CREATE [CONSTRAINT|EVENT] TRIGGER ... EXECUTE FUNCTION|PROCEDURE) or a
        privilege (GRANT, REVOKE, ALTER DEFAULT PRIVILEGES ... EXECUTE ON). Each static one below
        stands beside a message that would be refused if it were read as code."""
        for text in ("DO $$ DECLARE function text := 'CREATE ROLE qw_fn SUPERUSER'; BEGIN EXECUTE function; END $$;",
                     "DO $$ DECLARE procedure text := 'CREATE ROLE qw_pr SUPERUSER'; BEGIN EXECUTE procedure; END $$;",
                     "DO $$ DECLARE \"on\" text := 'CREATE ROLE x'; BEGIN EXECUTE \"on\"; END $$;",
                     "DO $$ DECLARE r record; function text := 'SELECT 1; CREATE ROLE x'; "
                     "BEGIN FOR r IN EXECUTE function LOOP END LOOP; END $$;",
                     "DO $$ DECLARE c refcursor; procedure text := 'CREATE ROLE x'; BEGIN OPEN c FOR EXECUTE procedure; "
                     "END $$;",
                     "CREATE FUNCTION f() RETURNS SETOF int LANGUAGE plpgsql AS $$ DECLARE function text := "
                     "'CREATE ROLE x'; BEGIN RETURN QUERY EXECUTE function; END $$;"):
            with self.subTest(text=text):
                self.assertTrue(any("cluster-wide" in p for p in self.refused(text)), text)
        message = " RAISE NOTICE 'done; drop role nobody';"
        for statement in ("CREATE TRIGGER t BEFORE INSERT ON coord.t FOR EACH ROW EXECUTE FUNCTION coord.f('x; drop role y');",
                          "CREATE OR REPLACE CONSTRAINT TRIGGER t AFTER INSERT ON coord.t FOR EACH ROW EXECUTE PROCEDURE "
                          "coord.f();",
                          "CREATE EVENT TRIGGER e ON ddl_command_start EXECUTE FUNCTION coord.f();",
                          "GRANT EXECUTE ON FUNCTION coord.f() TO PUBLIC;", "REVOKE EXECUTE ON FUNCTION coord.f() FROM PUBLIC;",
                          "ALTER DEFAULT PRIVILEGES IN SCHEMA coord GRANT EXECUTE ON FUNCTIONS TO PUBLIC;"):
            text = f"DO $$ BEGIN {statement}{message} END $$;"
            with self.subTest(text=text):
                self.assertEqual(self.refused(text), [], text)

    def test_any_reference_to_a_sql_running_function_makes_every_literal_code(self) -> None:
        """Round-3 review (R2 A2): an operator over ts_stat (no call parenthesis) handed it a
        literal that was read as a value, and the pg_read_file in it ran. A reference to a function
        that runs SQL text, called, named bare or named by a (continued) literal, makes every
        literal of the file code."""
        read = "'SELECT pg_catalog.to_tsvector(''simple'', pg_catalog.pg_read_file(''/etc/hostname''))'"
        # the same look through the pinned image's pg_proc found pg_read_file's old three-argument
        # name, which reads a server file too, and pg_rotate_logfile's (each measured)
        self.assertTrue(any("server file" in p for p in self.refused(
            "SELECT pg_catalog.pg_read_file_old('/etc/hostname', 0, 100);")))
        self.assertTrue(any("signalling" in p for p in self.refused("SELECT pg_catalog.pg_rotate_logfile_old();")))
        for text in (f"CREATE OPERATOR public.#~ (RIGHTARG = text, FUNCTION = pg_catalog.ts_stat);\n"
                     f"CREATE TABLE public.rv_words AS SELECT (#~ {read}).word;\n",
                     f"CREATE OPERATOR public.#~ (RIGHTARG = text, FUNCTION = public.crosstab);\nSELECT #~ {read};",
                     f"CREATE OPERATOR public.#~ (RIGHTARG = text, FUNCTION = 'ts_'\n'stat');\nSELECT #~ {read};",
                     f"SELECT 'pg_catalog.ts_rewrite(tsquery, text)'::regprocedure;\nSELECT {read};",
                     "CREATE FUNCTION public.q(text) RETURNS SETOF record LANGUAGE sql AS 'SELECT * FROM ts_stat($1)';\n"
                     f"SELECT public.q({read});"):
            with self.subTest(text=text):
                self.assertTrue(any("server file" in p for p in self.refused(text)), text)

    def test_the_functions_that_change_the_server_beyond_the_world_database_are_refused(self) -> None:
        """Round-21 review (R2 finding 0): pg_replication_slot_advance passed, and from a world
        database it moved a cluster-wide physical slot (measured on the pinned image); the logical
        slots' get and peek functions and pg_log_backend_memory_contexts passed too, while README
        said replication-slot functions and signalling other backends are refused. Each function of
        the pinned image's pg_catalog that PUBLIC may not execute and that changes the server beyond
        the world database is refused, called or named, but for a relation's counter reset: one
        that acts within the database is not, and neither is pg_stat_reset_single_table_counters,
        which given a shared catalog resets that catalog's counters for the whole server (round-22
        review R2 finding 0, measured; a migration may reset its own table's)."""
        cases = {
            "SELECT pg_replication_slot_advance('s', pg_current_wal_lsn());": "replication-slot",
            "SELECT * FROM pg_logical_slot_get_changes('s', NULL, NULL);": "replication-slot",
            "SELECT * FROM pg_logical_slot_get_binary_changes('s', NULL, NULL);": "replication-slot",
            "SELECT * FROM pg_logical_slot_peek_changes('s', NULL, NULL);": "replication-slot",
            "SELECT * FROM pg_catalog.pg_logical_slot_peek_binary_changes('s', NULL, NULL);": "replication-slot",
            "SELECT pg_sync_replication_slots();": "replication-slot",
            "SELECT pg_log_backend_memory_contexts(42);": "signalling",
            "SELECT pg_backup_stop();": "whole server",
            "SELECT pg_stop_backup();": "whole server",
            "SELECT pg_wal_replay_pause();": "whole server",
            "SELECT pg_wal_replay_resume();": "whole server",
            "SELECT pg_log_standby_snapshot();": "whole server",
            "SELECT pg_stat_reset_shared('bgwriter');": "whole server",
            "SELECT pg_stat_reset_slru(NULL);": "whole server",
            "SELECT pg_stat_reset_replication_slot(NULL);": "whole server",
            "SELECT pg_stat_reset_subscription_stats(NULL);": "whole server",
            # round-31 review (R1 finding 1, R2 finding 0): the replication-origin functions, each by
            # its name since round thirty-two (R2 finding 0), a reader of one origin included
            "SELECT pg_replication_origin_create('x');": "replication-origin",
            "SELECT pg_replication_origin_oid('x');": "replication-origin",
            "SELECT pg_replication_origin_session_setup('x');": "replication-origin",
            "SELECT pg_catalog.pg_replication_origin_xact_setup('0/0', now());": "replication-origin",
            "DO $$ BEGIN PERFORM pg_replication_slot_advance('s', pg_current_wal_lsn()); END $$;": "replication-slot",
            "SELECT 'pg_catalog.pg_replication_slot_advance(name, pg_lsn)'::regprocedure;": "replication-slot",
            "SELECT 'pg_stat_reset_shared'::regproc;": "whole server",
        }
        for text, what in cases.items():
            with self.subTest(text=text):
                problems = self.refused(text)
                self.assertTrue(problems and any(what in p for p in problems), (text, problems))
        for text in ("SELECT pg_stat_reset();",
                     "SELECT pg_stat_reset_single_table_counters('coord.t'::regclass);",
                     "SELECT pg_stat_reset_single_table_counters('pg_catalog.pg_database'::regclass);",
                     "UPDATE coord.prompt_documents SET body = 'never call pg_replication_slot_advance here' WHERE id = 1;"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(text), [])

    def test_a_name_that_only_begins_like_a_refused_one_and_an_alias_or_type_in_a_view_pass(self) -> None:
        """Round-25 review (R2 findings 0 to 2): every name beginning with dblink was refused as a
        call of dblink (a table coord.dblink_targets, a column dblinked), a pg_ column alias or a
        pg_ type in a view's query was read as a catalog the view reads, and DROP USER MAPPING was
        read as DROP USER; the server runs each and none reaches outside the world. dblink's
        functions are named one by one (read from the pinned image's pg_proc), a pg_ name right
        after AS or :: is an alias or a type, and a user mapping's drop (DROP USER MAPPING then IF
        or FOR) is no role drop; what each still refuses is pinned beside it. Round-26 review (R2
        findings 0 and 1): the round-25 fix read DROP USER mapping, victim as a user mapping's drop
        (the server drops both roles), and a type qualified by pg_catalog. was still refused.
        Round-32 review (R2 finding 0): every name beginning with pg_replication_origin_ was refused,
        so are the pinned image's origin functions now, one by one."""
        for text in ("CREATE TABLE coord.dblink_targets (url text);",
                     "ALTER TABLE coord.t ADD COLUMN dblinked boolean;",
                     "CREATE VIEW coord.v AS SELECT id, pg_size_pretty(id::bigint) AS pg_size FROM coord.t;",
                     "CREATE VIEW coord.v2 AS SELECT x::pg_lsn AS lsn FROM coord.t;",
                     "CREATE VIEW coord.v3 AS SELECT CAST(x AS pg_lsn) FROM coord.t AS pg_rows;",
                     # round-26 review R2 finding 1: a type qualified by pg_catalog
                     "CREATE VIEW coord.v4 AS SELECT x::pg_catalog.pg_lsn, CAST(x AS pg_catalog . pg_lsn) FROM coord.t;",
                     "DROP USER MAPPING IF EXISTS FOR CURRENT_USER SERVER s;",
                     "DROP USER MAPPING FOR qw_u SERVER s;",
                     # round-32 review R2 finding 0: a column whose name only begins like an origin
                     # function, and the reader of every origin's state, which only reads
                     "CREATE TABLE coord.origins (pg_replication_origin_x int);",
                     "SELECT * FROM pg_show_replication_origin_status();"):
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [])
        cases = {
            "SELECT dblink_connect_u('dbname=postgres');": "dblink",
            "SELECT * FROM dblink('dbname=postgres', 'SELECT 1') AS t(x int);": "dblink",
            "SELECT 'public.dblink_send_query(text, text)'::regprocedure;": "dblink",
            "CREATE VIEW coord.v AS SELECT * FROM coord.t AS x, pg_settings;": "system catalog",
            "CREATE VIEW coord.v AS SELECT * FROM coord.t JOIN pg_catalog.pg_settings AS s ON true;": "system catalog",
            "DROP USER qw_u;": "cluster-wide",
            # round-26 review R2 finding 0: a role named mapping is a role (the server drops both)
            "DROP USER mapping, victim;": "cluster-wide",
            "DROP USER mapping;": "cluster-wide",
            "DROP USER MAPPING CASCADE;": "cluster-wide",
            "CREATE VIEW coord.v AS SELECT * FROM coord.t AS x, pg_catalog.pg_settings;": "system catalog",
            # round-27 review R2 finding 0: a quoted qualifier is not read as pg_catalog (README)
            'CREATE VIEW coord.v AS SELECT x::"pg_catalog".pg_lsn FROM coord.t;': "system catalog",
            "CREATE USER MAPPING FOR CURRENT_USER SERVER s;": "user mapping",
        }
        for text, what in cases.items():
            with self.subTest(refused=text):
                problems = self.refused(text)
                self.assertTrue(problems and any(what in p for p in problems), (text, problems))

    def test_create_schema_elements_and_routine_attributes_are_read_where_they_stand(self) -> None:
        """Round-3 review (R2 A3): CREATE SCHEMA's GRANT element granted a privilege on a database
        and on a server parameter, because no statement pattern matched inside CREATE SCHEMA; and a
        parameter named atomic hid a function's SET role. A schema element starts a statement now,
        and a routine's attributes run to its BEGIN ATOMIC body or its end: not to AS or RETURN,
        since an attribute may follow AS and ``RETURNS return`` or ``SET search_path = return`` name
        a type and a schema (measured, each SET role after them took effect)."""
        cases = {
            "CREATE SCHEMA rv_s GRANT CREATE ON DATABASE postgres TO PUBLIC;": "a privilege on a database",
            "CREATE SCHEMA rv_p GRANT SET ON PARAMETER log_statement TO PUBLIC;": "a privilege on a database",
            "CREATE SCHEMA s CREATE TABLE t (a int)GRANT CREATE ON DATABASE postgres TO PUBLIC;": "a privilege on a database",
            "CREATE SCHEMA AUTHORIZATION postgres GRANT CREATE ON TABLESPACE pg_default TO PUBLIC;":
                "a privilege on a database",
            "DO $$ BEGIN CREATE SCHEMA s GRANT CREATE ON DATABASE postgres TO PUBLIC; END $$;": "a privilege on a database",
            "CREATE FUNCTION public.rv_who(atomic int) RETURNS text LANGUAGE sql SET role = pg_monitor\n"
            "  BEGIN ATOMIC SELECT current_user; END;": "sets role",
            "CREATE FUNCTION f() RETURNS int LANGUAGE sql AS 'SELECT 1' SET role = pg_monitor;": "sets role",
            "CREATE TYPE public.return AS (x text);\nCREATE FUNCTION f() RETURNS public.return LANGUAGE sql "
            "SET role = pg_monitor AS 'SELECT NULL::public.return';": "sets role",
            "CREATE FUNCTION f() RETURNS text LANGUAGE sql SET search_path = return SET role = pg_monitor AS 'SELECT 1';":
                "sets role",
            "CREATE FUNCTION f(begin atomic) RETURNS text LANGUAGE sql SET role = pg_monitor AS 'SELECT 1';": "sets role",
            "CREATE FUNCTION f() RETURNS text LANGUAGE sql SET SESSION AUTHORIZATION pg_monitor AS 'SELECT 1';":
                "sets role",
            "ALTER FUNCTION coord.f() SET SESSION AUTHORIZATION x;": "sets role",
            "CREATE PROCEDURE p() LANGUAGE sql SECURITY DEFINER SET \"role\" TO pg_monitor AS 'SELECT 1';": "sets role",
        }
        for text, what in cases.items():
            with self.subTest(text=text):
                problems = self.refused(text)
                self.assertTrue(problems and any(what in p for p in problems), (text, problems))
        for text in ("CREATE SCHEMA coord_x CREATE TABLE t (a int) CREATE VIEW v AS SELECT a FROM t "
                     "GRANT SELECT ON t TO PUBLIC CREATE INDEX ON t (a);",
                     "CREATE FUNCTION coord.f(\"atomic\" int) RETURNS void LANGUAGE sql BEGIN ATOMIC "
                     "UPDATE coord.members SET role = 'admin'; END;",
                     "CREATE FUNCTION coord.g(a int) RETURNS int LANGUAGE sql RETURN a + 1;",
                     "COMMENT ON FUNCTION coord.f() IS 'Never SET role here; drop owned by nobody';"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(text), [], text)

    def test_an_e_string_continued_across_a_line_feed_is_refused_in_the_script_alone(self) -> None:
        """Round-4 review (R2 A1): psql reads a file line by line and splits it into queries at the
        semicolons it sees; the server lexes each query alone. Only for an E string continued
        across a line feed can the two end the string in different places, so in the script
        itself (what psql reads) such a string is refused, naming its line, whatever follows it.
        Across a CR alone (one line to psql) psql joins it as the server does, and every other
        prefix's quotes fall in the same places (StringContinuationTests runs each against psql).
        Inside a literal that is code, the server alone reads the text: the join stands there."""
        reason = ("a construct qworld's lexer does not follow: an E'...' string on line {line} continued across a "
                  "line feed (psql reads a file line by line and can end the string there, reading the next part "
                  "as a new string in which \\' is a backslash and a closing quote, while the server reads one E "
                  "string, so the two can end it in different places)")
        for text, line in (("SELECT E'a'\n'\\'' -- '; CREATE ROLE qw_evil SUPERUSER;\n", 1),
                           ("SELECT 1;\nSELECT e'a'\r\n'b';\n", 2),
                           ("SELECT 1;\n\nSELECT E'a'\n-- the rest\n'b';\n", 3),
                           ("SELECT E'a'\r'b'\n'c';\n", 1),
                           ("SELECT E'a'\n\r'b';\n", 1),  # psql joins this one as the server does: refused all the same
                           ("SELECT E'first\nline'\n'b';\n", 1),
                           ("SELECT U&'!0061' UESCAPE E'!'\n'';\n", 1)):
            with self.subTest(text=text):
                self.assertEqual(self.refused(text), [reason.format(line=line)], text)
        for text in ("SELECT E'a'\r'\\'' -- '; CREATE TABLE x (y int);\n", "SELECT E'a\nb', E'c' -- d\r'e';\n",
                     "SELECT 'a'\n'\\'' -- ';\n", "SELECT N'a'\n'b', U&'\\0061'\n'b', B'01'\n'1', X'1F'\n'A';\n",
                     "DO $$ BEGIN RAISE NOTICE E'a'\n'\\''; END $$;"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(text), [], text)
        problems = self.refused("DO $$ BEGIN EXECUTE E'CREATE '\n'ROLE x'; END $$;")
        self.assertEqual(problems, ["a cluster-wide role, database or tablespace statement"])

    def test_only_a_routines_as_clause_is_code(self) -> None:
        """Round-4 review (R2 A2): every literal of a CREATE FUNCTION statement before a BEGIN
        ATOMIC body was code, so prose in a RETURN body or a parameter's default was refused as
        statements. Only the AS clause at the statement's own parenthesis depth is code now (the
        body however continued, ``AS 'obj', 'symbol'``), wherever it stands: a type or schema named
        return before it hides nothing. What the round-3 review's shapes and rule also caught stays
        refused, each by the check that covers it: a LANGUAGE literal (read joined), a SET of role
        or session_authorization (by its name), a SFUNC literal (a literal naming a function), and
        a default the body EXECUTEs or hands to a SQL-running function (every literal is then code)."""
        cases = {
            "CREATE FUNCTION public.f(q text DEFAULT 'CREATE ROLE x SUPERUSER') RETURNS void LANGUAGE plpgsql "
            "AS $$ BEGIN EXECUTE q; END $$;\nSELECT public.f();": "cluster-wide",
            "CREATE FUNCTION public.f(q text = 'SELECT pg_read_file(''/etc/hostname'')') RETURNS xml LANGUAGE sql "
            "RETURN query_to_xml(q, true, false, '');": "server file",
            "CREATE FUNCTION f() RETURNS return LANGUAGE sql AS 'SELECT NULL; CREATE ROLE x';": "cluster-wide",
            "CREATE FUNCTION f() RETURNS text LANGUAGE sql SET search_path = return AS 'CREATE ROLE x';": "cluster-wide",
            "CREATE FUNCTION f(a text DEFAULT CAST('x' AS text)) RETURNS TABLE (b text) LANGUAGE sql "
            "AS 'SELECT 1; CREATE ROLE x';": "cluster-wide",
            "CREATE OR REPLACE PROCEDURE p() LANGUAGE sql AS $b$ GRANT pg_read_server_files TO x $b$;": "role membership",
            "CREATE FUNCTION f() RETURNS int LANGUAGE c AS 'x.so', 'CREATE '\n'ROLE x';": "cluster-wide",
            "CREATE FUNCTION f() RETURNS int AS U&'!0043REATE ROLE x' UESCAPE '!' LANGUAGE sql;": "cluster-wide",
            "CREATE FUNCTION f(text) RETURNS text LANGUAGE 'inter'\n'nal' AS 'pg_read_file_all';": "untrusted",
            "CREATE FUNCTION f() RETURNS int LANGUAGE sql SET role = 'pg_monitor' AS 'SELECT 1';": "sets role",
            "CREATE FUNCTION f() RETURNS int LANGUAGE sql SET session_authorization TO 'x' AS 'SELECT 1';": "sets role",
            "CREATE FUNCTION f() RETURNS int LANGUAGE sql SET SESSION AUTHORIZATION 'x' AS 'SELECT 1';": "sets role",
            "CREATE AGGREGATE public.a(boolean) (SFUNC = 'pg_read'\n'_file', STYPE = text);": "server file",
        }
        for text, what in cases.items():
            with self.subTest(text=text):
                problems = self.refused(text)
                self.assertTrue(problems and any(what in p for p in problems), (text, problems))
        for text in ("CREATE FUNCTION f(note text DEFAULT 'pending; grant access to x first') RETURNS text "
                     "LANGUAGE sql RETURN 'Rows are never deleted; drop owned rows through the job';",
                     "CREATE FUNCTION f() RETURNS text LANGUAGE sql SET search_path = 'a; drop role b' "
                     "SET application_name = 'revoke x from y' AS $$ SELECT 'x' $$;",
                     "CREATE PROCEDURE p(m text = 'reassign owned by nobody') LANGUAGE sql BEGIN ATOMIC SELECT 1; END;",
                     "CREATE FUNCTION f() RETURNS varchar(10) LANGUAGE sql STABLE COST 5 RETURN 'create role x';",
                     "CREATE FUNCTION f(a text DEFAULT CAST('drop owned by x' AS text)) RETURNS text LANGUAGE sql "
                     "AS $$ SELECT a $$;"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(text), [], text)

    def test_a_routine_that_sets_standard_conforming_strings_is_refused(self) -> None:
        """Found while fixing the round-4 review: a function's SET attribute changes
        standard_conforming_strings while it runs, so the server reads its body with backslashes
        escaping where this check lexes it with them as characters, and a statement inside what
        the check read as a string ran (RoutineTests runs it). Such an attribute is
        refused, in CREATE FUNCTION or PROCEDURE and ALTER FUNCTION, PROCEDURE or ROUTINE, the
        setting's name bare, quoted or a U& identifier, unless it sets the value the check assumes
        (on)."""
        body = "AS $b$ SELECT 'P\\', ' ; CREATE ROLE x ; -- \\', 'R' $b$"
        why = ("a function or procedure that sets standard_conforming_strings when it runs (the server then reads "
               "its body with backslashes escaping, where this check read them as characters)")
        for text in (f"CREATE FUNCTION f() RETURNS void LANGUAGE sql SET standard_conforming_strings = off {body};",
                     f"CREATE PROCEDURE p() LANGUAGE sql SET standard_conforming_strings TO 'off' {body};",
                     f"CREATE FUNCTION f() RETURNS void LANGUAGE sql SET \"standard_conforming_strings\" = false {body};",
                     f"CREATE FUNCTION f() RETURNS void LANGUAGE sql SET U&\"standard\\005fconforming_strings\" = 'o'\n"
                     f"'ff' {body};",
                     "ALTER FUNCTION public.f() SET standard_conforming_strings TO off;",
                     "ALTER PROCEDURE public.p() SET standard_conforming_strings = 0;",
                     "ALTER ROUTINE public.f() SET standard_conforming_strings FROM CURRENT;",
                     "ALTER FUNCTION public.f() SET standard_conforming_strings TO DEFAULT;",
                     "DO $$ BEGIN ALTER FUNCTION public.f() SET standard_conforming_strings = off; END $$;"):
            with self.subTest(text=text):
                self.assertIn(why, self.refused(text), text)
        for text in (f"CREATE FUNCTION f() RETURNS void LANGUAGE sql SET standard_conforming_strings = on {body};",
                     "ALTER FUNCTION public.f() SET standard_conforming_strings TO 'on';",
                     "ALTER FUNCTION public.f() RESET standard_conforming_strings;",
                     "CREATE FUNCTION f() RETURNS text LANGUAGE sql AS $$ SELECT 'standard_conforming_strings = off' $$;"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(text), [], text)

    def test_the_assumed_value_is_checked_by_its_spelling_not_by_the_servers_reading(self) -> None:
        """Round-5 review (R2 finding 2, a nit): README and DESIGN said a routine's SET attribute
        is refused for "any value but on", while yes, 1 and t, which the server reads as on
        (RoutineTests measures it), are refused too, and true passes. The set is kept narrow and
        stated exactly: a SET of standard_conforming_strings, at a statement start or as a
        routine's attribute, passes only when the value it gives is spelled on or true (any case;
        bare, a string constant or a dollar-quoted string by its value, or a quoted identifier by
        its name; white space around it stripped), and every other value is refused, a bit string,
        TO DEFAULT and FROM CURRENT among them. Round 9 (the claims audit): a quoted value is read by
        its whole name, so "on x", "on;x", "on;" and "on.x" are refused in each form; they had
        passed, read as the on they start with (the server refuses each, 22023: LexerAssumptionTests)."""
        routine = ("a function or procedure that sets standard_conforming_strings when it runs (the server then "
                   "reads its body with backslashes escaping, where this check read them as characters)")
        session = ("it changes standard_conforming_strings or the client encoding, which change how psql reads the "
                   "rest of the file")
        forms = ((session, "SET standard_conforming_strings = {v};"),
                 (session, "SET LOCAL standard_conforming_strings TO {v};"),
                 (routine, "CREATE FUNCTION f() RETURNS int LANGUAGE sql SET standard_conforming_strings = {v} "
                           "AS 'SELECT 1';"),
                 (routine, "ALTER PROCEDURE public.p() SET standard_conforming_strings TO {v};"))
        for value in ("on", "ON", "On", "true", "TRUE", "True", "'on'", "'TRUE'", "E'on'", "N'true'", "' on '",
                      "$$on$$", "$q$true$q$", '"on"', '"True"', '" on "'):
            for _why, form in forms:
                text = form.format(v=value)
                with self.subTest(passes=text):
                    self.assertEqual(self.refused(text), [], text)
        for value in ("yes", "YES", "1", "t", "T", "tr", "tru", "y", "ye", "'yes'", "'1'", "$$t$$", '"t"', "B'1'",
                      "off", "0", "o", '"on x"', '"on;x"', '"on;"', '"on.x"', '"true;"'):
            for why, form in forms:
                text = form.format(v=value)
                with self.subTest(refused=text):
                    self.assertIn(why, self.refused(text), text)
        for why, text in ((session, "SET standard_conforming_strings TO DEFAULT;"),
                          (session, "SET standard_conforming_strings FROM CURRENT;"),
                          (routine, "CREATE FUNCTION f() RETURNS int LANGUAGE sql SET standard_conforming_strings "
                                    "TO DEFAULT AS 'SELECT 1';"),
                          (routine, "CREATE FUNCTION f() RETURNS int LANGUAGE sql SET standard_conforming_strings "
                                    "FROM CURRENT AS 'SELECT 1';")):
            with self.subTest(refused=text):
                self.assertIn(why, self.refused(text), text)
        self.assertEqual(pg._LEXING_ASSUMED["standard_conforming_strings"], frozenset({"on", "true"}))


    def test_a_u_and_value_with_a_uescape_clause_is_read_with_its_escape_character(self) -> None:
        """Round-6 review (R2 A1, a nit): at a statement start, a U& constant followed by a
        UESCAPE clause was refused whatever its value (the value pattern wanted the statement's end
        right after the literal), while as a routine's SET attribute it was read by its value. It is
        now read at a statement start too, by the value the server reads, with the escape character
        the clause names (LexerAssumptionTests measures the server): spelled on or true it passes,
        spelled yes, 1 or off it is refused, at a statement start, in a DO block and as a routine's
        attribute. A U& identifier's UESCAPE is read the same way. A quoted "UESCAPE" is an
        identifier, no clause (the server: a syntax error), and is refused."""
        session = ("it changes standard_conforming_strings or the client encoding, which change how psql reads the "
                   "rest of the file")
        routine = ("a function or procedure that sets standard_conforming_strings when it runs (the server then "
                   "reads its body with backslashes escaping, where this check read them as characters)")
        forms = ((session, "SET standard_conforming_strings = {v};"),
                 (session, "SET LOCAL standard_conforming_strings TO {v};"),
                 (session, "DO $d$ BEGIN SET LOCAL standard_conforming_strings = {v}; END $d$;"),
                 (routine, "CREATE FUNCTION f() RETURNS int LANGUAGE sql SET standard_conforming_strings = {v} "
                           "AS 'SELECT 1';"),
                 (routine, "ALTER PROCEDURE public.p() SET standard_conforming_strings TO {v};"))
        for value in ("U&'o!006E' UESCAPE '!'", "U&'!006F!006E' UESCAPE '!'", "u&'TRU!0045' uescape '!'",
                      "U&'o!006E' /* c */ UESCAPE /* d */ '!'", "U&'o#006E' UESCAPE E'#'", "U&'on' UESCAPE '!'",
                      'U&"o!006E" UESCAPE \'!\''):
            for _why, form in forms:
                text = form.format(v=value)
                with self.subTest(passes=text):
                    self.assertEqual(self.refused(text), [], text)
        for value in ("U&'y!0065s' UESCAPE '!'", "U&'!0031' UESCAPE '!'", "U&'of!0066' UESCAPE '!'",
                      'U&"y!0065s" UESCAPE \'!\'', "U&'o\\006E' UESCAPE '!'"):
            for why, form in forms:
                text = form.format(v=value)
                with self.subTest(refused=text):
                    self.assertIn(why, self.refused(text), text)
        for text in ("SET standard_conforming_strings = U&'o\\006E' \"UESCAPE\" '!';",
                     "SET standard_conforming_strings = U&'o!006E' UESCAPE '!'; SET standard_conforming_strings = off;",
                     "SET NAMES U&'SJ!0049S' UESCAPE '!';"):
            with self.subTest(refused=text):
                self.assertIn(session, self.refused(text), text)
        self.assertEqual(self.refused("SET client_encoding = U&'UTF!0038' UESCAPE '!';"), [])
        # a dollar-quoted UESCAPE argument (the DO form above has its own $d$ body, so it is not used there)
        self.assertEqual(self.refused("SET standard_conforming_strings = U&'o!006E' UESCAPE $$!$$;"), [])

    def test_a_uescape_clause_is_a_token_of_its_own_followed_by_a_literal(self) -> None:
        """Round-7 review (R2 finding 2, a nit): the UESCAPE clause read after a statement-start
        value had no token boundary before its keyword and took any placeholder of the idents view
        for its argument, so ``onuescape ''`` read as the value on and a clause, and a quoted
        identifier named '' as the clause's argument; each passed, and each had been refused before
        the round-6 fixes. The server refuses every one of them (42601), so none took effect. The
        keyword is now a token of its own and its argument a literal the values hold: these are
        refused again, and the spellings the round-6 fix let pass still pass."""
        session = ("it changes standard_conforming_strings or the client encoding, which change how psql reads the "
                   "rest of the file")
        for text in ("SET standard_conforming_strings = onuescape '';",
                     "SET standard_conforming_strings = ONUESCAPE $$x$$;",
                     "SET standard_conforming_strings = trueuescape '';", "SET client_encoding = utf8uescape '';",
                     "SET standard_conforming_strings = U&'o\\006E' UESCAPE \"''\";"):
            with self.subTest(refused=text):
                self.assertIn(session, self.refused(text), text)
        for text in ("SET standard_conforming_strings = U&'o!006E' UESCAPE '!';",
                     "SET standard_conforming_strings = U&'o!006E'UESCAPE'!';",
                     'SET standard_conforming_strings = U&"o!006E"UESCAPE\'!\';',
                     "SET standard_conforming_strings = U&'o!006E' UESCAPE $q$!$q$;",
                     "SET standard_conforming_strings = U&'o#006E' uescape E'#';",
                     "SET standard_conforming_strings = U&'o!006E'\n-- c\nUESCAPE\n'!';",
                     "SET LOCAL standard_conforming_strings TO U&'!006F!006E' /* c */ UESCAPE /* d */ '!';",
                     "SET client_encoding = U&'UTF!0038' UESCAPE '!';",
                     # after a value that is no U& constant the server refuses the clause (42601): it passes, as before
                     "SET standard_conforming_strings = on UESCAPE '!';"):
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [], text)

    #: what check_rehearsable says of set_config named other than in a call, and of a literal naming it
    SET_CONFIG_REFERENCE = ("set_config named other than in a call (a UESCAPE clause after its name, an aggregate's "
                            "SFUNC, an ALTER FUNCTION, ...), so qworld cannot read the setting it sets")
    SET_CONFIG_NAMED = ("a literal that names set_config (as SFUNC = 'set_config' or 'set_config'::regproc read it), "
                        "so qworld cannot read the setting it sets")

    def test_set_config_is_read_only_where_it_is_called_with_a_plain_literal(self) -> None:
        """Round-7 review (R2 finding 1, a blocker): the guard saw set_config only where its name
        stood right before its parenthesis, so a U& name followed by a UESCAPE clause, or an
        aggregate whose SFUNC is set_config, turned standard_conforming_strings off unseen, and
        psql then ran a statement the check had read inside a string (LexerAssumptionTests runs
        the review's file). set_config is now guarded as a reference, as a server-file function
        is: wherever the idents view names it, it must be called right there with a plain literal
        for the setting, or the file is refused; and a literal that is nothing but its name is
        refused. Where it is so called, the setting it names is read as before."""
        ref, named = self.SET_CONFIG_REFERENCE, self.SET_CONFIG_NAMED
        not_plain = "a set_config whose setting name is not a plain literal"
        agg = ("CREATE AGGREGATE public.qw_sc(text, boolean) (SFUNC = {f}, STYPE = text, "
               "INITCOND = 'standard_conforming_strings');\nSELECT public.qw_sc('off', false);")
        keep = "SFUNC = public.qw_keep, STYPE = text"
        cases = {
            "SELECT U&\"set!005Fconfig\" UESCAPE '!'('standard_conforming_strings', 'off', false);": ref,
            "SELECT pg_catalog.U&\"set!005Fconfig\" UESCAPE '!' ('client_encoding', 'SJIS', false);": ref,
            "SELECT \"pg_catalog\".U&\"set!005Fconfig\" /* c */ UESCAPE /* d */ '!'('role', 'pg_monitor', false);": ref,
            "SELECT U&\"set!005Fconfig\" UESCAPE '!'('application_name', 'qw', false);": ref,
            agg.format(f="set_config"): ref,
            agg.format(f="pg_catalog.set_config"): ref,
            agg.format(f='"set_config"'): ref,
            agg.format(f="U&\"set!005Fconfig\" UESCAPE '!'"): ref,
            agg.format(f="'set_config'"): named,
            agg.format(f="'pg_catalog.set_config(text, text, boolean)'"): named,
            agg.format(f="U&'set!005Fconfig' UESCAPE '!'"): named,
            agg.format(f="'set_'\n'config'"): named,
            agg.format(f="E'set\\x5fconfig'"): named,
            f"CREATE AGGREGATE public.qw_f(text, boolean) ({keep}, FINALFUNC = set_config, FINALFUNC_EXTRA);": ref,
            f"CREATE AGGREGATE public.qw_m(text, boolean) ({keep}, MSFUNC = set_config, MINVFUNC = public.qw_keep, "
            "MSTYPE = text);": ref,
            f"CREATE AGGREGATE public.qw_c(text, boolean) ({keep}, COMBINEFUNC = set_config);": ref,
            "CREATE OPERATOR public.#~ (LEFTARG = text, RIGHTARG = text, FUNCTION = set_config);": ref,
            "CREATE OPERATOR public.#~ (LEFTARG = text, RIGHTARG = text, PROCEDURE = pg_catalog.set_config);": ref,
            "CREATE CAST (text AS public.t) WITH FUNCTION set_config(text, text, boolean);": not_plain,
            "ALTER FUNCTION pg_catalog.set_config RENAME TO qw_sc;\n"
            "SELECT pg_catalog.qw_sc('standard_conforming_strings', 'off', false);": ref,
            "ALTER ROUTINE U&\"set!005Fconfig\" UESCAPE '!' RENAME TO qw_sc;": ref,
            "SELECT 'set_config'::regproc;": named,
            "SELECT 'pg_catalog.set_config(text,text,boolean)'::regprocedure;": named,
            "SELECT x AS set_config FROM coord.t;": ref,  # a name, wherever it stands, is a reference
            "DO $$ BEGIN PERFORM U&\"set!005Fconfig\" UESCAPE '!'('standard_conforming_strings', 'off', false); "
            "END $$;": ref,
            "CREATE FUNCTION public.f() RETURNS void LANGUAGE sql AS "
            "$b$ SELECT U&\"set!005Fconfig\" UESCAPE '!'('standard_conforming_strings', 'off', false) $b$;": ref,
            # a trigger's or a rule's body: a call, read as before
            "CREATE FUNCTION public.tf() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
            "PERFORM set_config(TG_ARGV[0], TG_ARGV[1], false); RETURN NEW; END $$;": not_plain,
            "CREATE RULE r AS ON INSERT TO coord.t DO ALSO SELECT set_config(new.n, new.v, false);": not_plain,
            "CREATE RULE r AS ON INSERT TO coord.t DO ALSO SELECT set_config('standard_conforming_strings', new.v, "
            "false);": "set_config of standard_conforming_strings",
            "PREPARE p(text, text) AS SELECT set_config($1, $2, false);": not_plain,
            # a plain literal: no bit or hex string, and no UESCAPE clause after it
            "SELECT set_config(B'1', 'off', false);": not_plain,
            "SELECT set_config(U&'standard!005Fconforming!005Fstrings' UESCAPE '!', 'off', false);": not_plain,
        }
        for text, why in cases.items():
            with self.subTest(text=text):
                self.assertIn(why, self.refused(text), text)
        for text in ("SELECT pg_catalog.set_config('search_path', '', false);",  # what pg_dump writes
                     "SELECT pg_catalog.set_config /* c */ ('lock_timeout', '3s', true);",
                     "SELECT \"set_config\"('application_name', 'qw', false);",
                     "SELECT U&\"set\\005fconfig\"('application_name', 'qw', false);",
                     "DO $$ BEGIN PERFORM 1 / 0; EXCEPTION WHEN division_by_zero THEN "
                     "PERFORM pg_catalog.set_config('qworld.probe', SQLERRM, false); END $$;",
                     "COMMENT ON TABLE coord.t IS 'Call set_config(''app.tenant'', id, true) before writing.';",
                     "SELECT 'never call set_config here' AS note, current_setting('standard_conforming_strings');"):
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [], text)

    WRITE = "a write to a system catalog (the shared ones hold every database's roles and comments)"

    def test_an_update_of_pg_settings_is_refused_in_the_spellings_the_rule_reads(self) -> None:
        """Round-7 review (R2 finding 1): pg_settings' rule makes an UPDATE of it a set_config
        call (LexerAssumptionTests measures it), so such an UPDATE changes a setting. It is a write
        to a system catalog, refused in the spellings the write rule reads (pg._CATALOG_TARGET):
        the view's name bare, quoted or a U& identifier, unqualified, qualified by pg_catalog, or by
        a database and pg_catalog, each without ONLY or after it, with or without a parenthesis
        around the name (round-8 review, R2 finding 1: ONLY (pg_settings), a database-qualified
        name and psql's :DBNAME qualifier passed and turned the setting off); in the script and in
        a literal that is code: a DO block, a function's body, a rule's action, a CTE or EXPLAIN
        ANALYZE; since round 9 (R2 finding 0) also a U& database or pg_catalog qualifier followed by
        its UESCAPE clause (test_a_uescape_clause_after_a_qualifier_is_read_in_every_arm runs every
        argument the server takes there). A spelling outside these is not refused (pg.py names the
        limit); a relation of the world's own named pg_..., in a schema of its own, is no catalog
        and passes (test_every_arm_of_the_write_rule_reads_only_parentheses_and_a_database_qualifier)."""
        tail = " SET setting = 'off' WHERE name = 'standard_conforming_strings'"
        for target in ("pg_settings", "PG_SETTINGS", "pg_catalog.pg_settings", '"pg_settings"',
                       '"pg_catalog"."pg_settings"', "pg_catalog . pg_settings", "U&\"pg!005Fsettings\" UESCAPE '!'",
                       "U&\"pg!005Fcatalog\" UESCAPE '!'.pg_settings", "ONLY pg_settings", "pg_settings AS s",
                       # round 8: ONLY with a parenthesis, and a database qualifier (psql's :DBNAME gives one)
                       "ONLY (pg_settings)", "ONLY(pg_settings)", "ONLY ( pg_catalog . pg_settings )",
                       "ONLY /* c */ ( /* d */ pg_settings /* e */ )", 'ONLY ("pg_catalog"."pg_settings")',
                       "w_x_qworld.pg_catalog.pg_settings", '"w_x_qworld"."pg_catalog"."pg_settings"',
                       "ONLY (w_x_qworld.pg_catalog.pg_settings)", ":DBNAME.pg_catalog.pg_settings",
                       "ONLY (:DBNAME.pg_catalog.pg_settings)",
                       # round 9 (R2 finding 0): a U& qualifier followed by its UESCAPE clause
                       "U&\"w!005Fx!005Fqworld\" UESCAPE '!'.pg_catalog.pg_settings",
                       "w_x_qworld.U&\"pg!005Fcatalog\" UESCAPE '!'.pg_settings",
                       "ONLY (U&\"w!005Fx!005Fqworld\" UESCAPE '!'.pg_catalog.pg_settings)"):
            for form in ("UPDATE {t}{tail};", "DO $$ BEGIN UPDATE {t}{tail}; END $$;",
                         "CREATE FUNCTION public.f() RETURNS void LANGUAGE sql AS $b$ UPDATE {t}{tail} $b$;",
                         "WITH u AS (UPDATE {t}{tail} RETURNING 1) SELECT count(*) FROM u;",
                         "EXPLAIN (ANALYZE) UPDATE {t}{tail};",
                         "CREATE RULE r AS ON INSERT TO coord.t DO ALSO UPDATE {t}{tail};"):
                text = form.format(t=target, tail=tail)
                with self.subTest(text=text):
                    self.assertIn(self.WRITE, self.refused(text), text)

    def test_every_arm_of_the_write_rule_reads_only_parentheses_and_a_database_qualifier(self) -> None:
        """Round-8 review (R2 finding 1): the write rule's arms read a catalog in the same spellings
        (pg._CATALOG_TARGET): INSERT INTO, UPDATE, DELETE FROM and MERGE INTO right after the
        keyword, COPY [BINARY] ... FROM, and a TRUNCATE at a statement start as each entry of its
        list, right after the keyword and after each comma (an entry before it quoted with a space
        or a parenthesis in its name too; GRANT TRUNCATE ON is no TRUNCATE). ONLY with a parenthesis
        is what the server takes after UPDATE, DELETE FROM, MERGE INTO and TRUNCATE
        (LexerAssumptionTests measures the grammar); a database qualifier after each. Round 9 (R2
        finding 0): a U& database or pg_catalog qualifier followed by its UESCAPE clause, the
        review's two spellings here (every argument the server takes there:
        test_a_uescape_clause_after_a_qualifier_is_read_in_every_arm); (R2 finding 1) the list's
        commas and its end are read where a quoted name is masked
        (test_a_truncate_list_is_read_entry_by_entry_where_a_quoted_name_is_masked)."""
        db_u = "U&\"w!005Fx!005Fqworld\" UESCAPE '!'"
        catalog_u = "U&\"pg!005Fcatalog\" UESCAPE '!'"
        for text in ("DELETE FROM ONLY (pg_catalog.pg_shdescription);",
                     "DELETE FROM w_x_qworld.pg_catalog.pg_shdescription WHERE objoid = 1;",
                     "MERGE INTO ONLY (pg_catalog.pg_shdescription) d USING (SELECT 1 AS o) s ON d.objoid = s.o "
                     "WHEN MATCHED THEN DELETE;",
                     "INSERT INTO w_x_qworld.pg_catalog.pg_shdescription VALUES (1, 2, 'x');",
                     'INSERT INTO "w_x_qworld"."pg_catalog"."pg_shdescription" VALUES (1, 2, \'x\');',
                     "TRUNCATE ONLY (pg_catalog.pg_shdescription);", "TRUNCATE coord.t, pg_catalog.pg_shdescription;",
                     "TRUNCATE TABLE ONLY (coord.t), coord.u *, ONLY w_x_qworld.pg_catalog.pg_x;",
                     'TRUNCATE "my table", pg_catalog.pg_shdescription;', 'TRUNCATE "a(b", pg_x;',
                     "DO $$ BEGIN TRUNCATE coord.t, pg_catalog.pg_shdescription; END $$;",
                     "COPY BINARY pg_catalog.pg_shdescription FROM STDIN;\n\\.\n",
                     "COPY w_x_qworld.pg_catalog.pg_shdescription (objoid, classoid, description) FROM STDIN;\n\\.\n",
                     # round 9: the review's two spellings, a UESCAPE clause after a U& qualifier
                     f"INSERT INTO {db_u}.pg_catalog.pg_shdescription VALUES (1, 2, 'x');",
                     f"UPDATE ONLY ({db_u}.pg_catalog.pg_shdescription) SET description = 'x';",
                     f"DELETE FROM w_x_qworld.{catalog_u}.pg_shdescription;",
                     f"MERGE INTO ONLY w_x_qworld.{catalog_u}.pg_shdescription d USING (SELECT 1 AS o) s "
                     "ON d.objoid = s.o WHEN MATCHED THEN DELETE;",
                     f"TRUNCATE coord.t, {db_u}.pg_catalog.pg_shdescription;",
                     f"COPY w_x_qworld.{catalog_u}.pg_shdescription FROM STDIN;\n\\.\n",
                     f"DO $q$ BEGIN DELETE FROM {db_u}.pg_catalog.pg_shdescription; END $q$;",
                     # round 9: a quoted name holding ';' or ',' before a catalog entry
                     'TRUNCATE "a;b", pg_catalog.pg_shdescription;'):
            with self.subTest(refused=text):
                self.assertIn(self.WRITE, self.refused(text), text)
        for text in ("UPDATE coord.pg_like SET n = 1;", "UPDATE w_x_qworld.coord.pg_like SET n = 1;",
                     "DELETE FROM ONLY (coord.t) WHERE n = 1;", "TRUNCATE coord.t, ONLY (coord.pg_like), coord.u *;",
                     "INSERT INTO w_x_qworld.coord.t VALUES (1);", "COPY BINARY coord.t FROM STDIN;\n\\.\n",
                     "COPY (SELECT relname FROM pg_catalog.pg_class) TO STDOUT;",
                     "UPDATE coord.t SET n = 1 FROM pg_catalog.pg_class c WHERE c.oid = coord.t.id;",
                     "TRUNCATE coord.t, coord.pg_like RESTART IDENTITY CASCADE;"):
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [], text)

    RENAME = ("renaming a system schema, or renaming or moving a system relation (qworld knows the catalogs by "
              "their names)")

    def test_renaming_or_moving_a_system_schema_or_relation_is_refused(self) -> None:
        """Found while fixing the round-7 review (R2 finding 1): the write rule knows a catalog by
        its name, while the server lets its superuser rename pg_catalog and rename or move a system
        view (LexerAssumptionTests measures it); after that an UPDATE of the view under its new
        name or schema changed a setting, or renamed a role through pg_group, with no pg_ name in
        it. Renaming a system schema, or renaming or moving a system relation, is refused, the
        relation in the spellings the write rule reads (pg._CATALOG_TARGET; round-8 review, R2
        finding 1: ALTER TABLE ONLY (pg_settings) and a database-qualified name passed; round-9
        review, R2 finding 0: a U& database or pg_catalog qualifier followed by its UESCAPE clause
        passed, test_a_uescape_clause_after_a_qualifier_is_read_in_every_arm runs every argument the
        server takes there); other DDL on them, and renaming a schema or relation of the world's
        own, are not."""
        for text in ("ALTER SCHEMA pg_catalog RENAME TO qw_c;", 'ALTER SCHEMA "pg_catalog" RENAME TO qw_c;',
                     "ALTER SCHEMA U&\"pg!005Fcatalog\" UESCAPE '!' RENAME TO qw_c;",
                     "ALTER VIEW pg_catalog.pg_settings RENAME TO qw_s;", "ALTER TABLE pg_settings RENAME TO qw_s;",
                     "ALTER VIEW IF EXISTS U&\"pg!005Fsettings\" UESCAPE '!' RENAME TO qw_s;",
                     "ALTER VIEW pg_catalog.pg_settings SET SCHEMA public;",
                     'ALTER VIEW "pg_catalog"."pg_group" RENAME TO g;',
                     "ALTER MATERIALIZED VIEW pg_settings RENAME TO qw_s;",
                     "ALTER TABLE pg_catalog.pg_authid RENAME TO a;",
                     "ALTER SEQUENCE pg_x SET SCHEMA public;",
                     "DO $$ BEGIN ALTER VIEW pg_catalog.pg_settings RENAME TO qw_s; END $$;",
                     # round 8: ONLY with a parenthesis, and a database qualifier
                     "ALTER TABLE ONLY (pg_settings) RENAME TO qw_s;",
                     "ALTER TABLE ONLY (pg_catalog.pg_settings) SET SCHEMA public;",
                     "ALTER TABLE IF EXISTS ONLY ( /* c */ pg_settings ) RENAME TO qw_s;",
                     "ALTER TABLE ONLY pg_settings RENAME TO qw_s;", "ALTER TABLE pg_settings * RENAME TO qw_s;",
                     "ALTER TABLE w_x_qworld.pg_catalog.pg_settings RENAME TO qw_s;",
                     'ALTER VIEW "w_x_qworld"."pg_catalog"."pg_settings" SET SCHEMA public;',
                     "ALTER TABLE :DBNAME.pg_catalog.pg_settings RENAME TO qw_s;",
                     "DO $$ BEGIN ALTER TABLE ONLY (pg_settings) RENAME TO qw_s; END $$;",
                     # round 9: the review's two spellings, a UESCAPE clause after a U& qualifier
                     "ALTER TABLE U&\"w!005Fx!005Fqworld\" UESCAPE '!'.pg_catalog.pg_settings RENAME TO qw_s;",
                     "ALTER VIEW w_x_qworld.U&\"pg!005Fcatalog\" UESCAPE '!'.pg_settings SET SCHEMA public;",
                     "ALTER TABLE ONLY (U&\"w!005Fx!005Fqworld\" UESCAPE '!'.pg_catalog.pg_settings) RENAME TO qw_s;",
                     "DO $q$ BEGIN ALTER VIEW w_x_qworld.U&\"pg!005Fcatalog\" UESCAPE '!'.pg_settings RENAME TO qw_s; "
                     "END $q$;"):
            with self.subTest(refused=text):
                self.assertIn(self.RENAME, self.refused(text), text)
        for text in ("ALTER SCHEMA coord RENAME TO coord_old;",
                     "ALTER TABLE coord.t RENAME TO u;", "ALTER TABLE coord.pg_like RENAME TO u;",
                     "ALTER VIEW coord.v SET SCHEMA public;", "ALTER TABLE coord.t RENAME COLUMN pg_x TO y;",
                     "ALTER TABLE ONLY (coord.t) RENAME TO u;", "ALTER TABLE w_x_qworld.coord.pg_like RENAME TO u;",
                     "ALTER TABLE ONLY (pg_settings) RENAME COLUMN setting TO s;"):
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [], text)

    #: the arms of the write rule: ``(statement with {x} for the relation, whether it takes ONLY)``
    WRITE_ARMS: list[tuple[str, bool]] = [
        ("INSERT INTO {x} VALUES (1, 2, 'x')", False), ("UPDATE {x} SET description = 'x'", True),
        ("DELETE FROM {x}", True),
        ("MERGE INTO {x} d USING (SELECT 1 AS o) s ON d.objoid = s.o WHEN MATCHED THEN DELETE", True),
        ("TRUNCATE {x}", True), ("TRUNCATE coord.t, {x}", True), ("COPY {x} FROM STDIN", False),
        ("COPY BINARY {x} FROM STDIN", False)]
    #: the arms of the rename rule, likewise
    RENAME_ARMS: list[tuple[str, bool]] = [
        (f"ALTER {kind} {{x}} {action}", True)
        for kind in ("TABLE", "VIEW", "MATERIALIZED VIEW", "FOREIGN TABLE", "SEQUENCE", "INDEX", "TABLE IF EXISTS")
        for action in ("RENAME TO qw_s", "SET SCHEMA public")]
    #: ONLY or not, with or without its parenthesis
    ONLY_WRAPS = ("{t}", "ONLY {t}", "ONLY ({t})", "ONLY/**/(/**/{t}/**/)")

    def catalog_texts(self, target: str) -> list[tuple[str, str]]:
        """``(why, text)`` for ``target`` in every arm of WRITE_ARMS and RENAME_ARMS, with and without
        ONLY and its parenthesis (where the arm takes ONLY), in the script and in a DO block."""
        out = []
        for arms, why in ((self.WRITE_ARMS, self.WRITE), (self.RENAME_ARMS, self.RENAME)):
            for statement, takes_only in arms:
                for wrap in self.ONLY_WRAPS if takes_only else self.ONLY_WRAPS[:1]:
                    sql = statement.format(x=wrap.format(t=target))
                    out.append((why, sql + (";\n\\.\n" if sql.startswith("COPY") else ";\n")))
                    out.append((why, f"DO $q$ BEGIN {sql}; END $q$;\n"))
        return out

    def test_a_uescape_clause_after_a_qualifier_is_read_in_every_arm(self) -> None:
        """Round-9 review (R2 finding 0): pg._CATALOG_TARGET read a U& identifier in a qualifier, but
        not the UESCAPE clause that may follow it, so a U& database part or a U& pg_catalog part of
        a database-qualified name followed by its clause passed every arm of the write and rename
        rules (LexerAssumptionTests measures that the server reads each as the current database's
        pg_catalog, and that an UPDATE of pg_settings so spelled turned standard_conforming_strings
        off). Each qualifier now takes its clause (pg._UESCAPE_CLAUSE): every argument the server
        takes there (UESCAPE_CLAUSES_TAKEN), after the database part, after the schema part of a
        three-part name and after that of a two-part name, is refused in each arm, with and without
        ONLY and its parenthesis, in the script and in a DO block. A relation of the world's own so
        qualified is no catalog to these rules (an E string continued across a line feed in the
        script is refused for itself, as any is)."""
        for label, clause in UESCAPE_CLAUSES_TAKEN:
            for position, target in (
                    ("the database part", f'U&"w!005Fx!005Fqworld"{clause}.pg_catalog.pg_shdescription'),
                    ("the schema part of three", f'w_x_qworld.U&"pg!005Fcatalog"{clause}.pg_shdescription'),
                    ("the schema part of two", f'U&"pg!005Fcatalog"{clause}.pg_shdescription')):
                for why, text in self.catalog_texts(target):
                    with self.subTest(clause=label, position=position, text=text):
                        self.assertIn(why, self.refused(text))
        for label, clause in UESCAPE_CLAUSES_TAKEN:
            for text in (f'UPDATE U&"w!005Fx!005Fqworld"{clause}.coord.pg_like SET n = 1;',
                         f'DELETE FROM U&"co!006Frd"{clause}.pg_like WHERE n = 1;',
                         f'TRUNCATE coord.t, w_x_qworld.U&"co!006Frd"{clause}.pg_like;',
                         f'ALTER TABLE U&"w!005Fx!005Fqworld"{clause}.coord.t RENAME TO u;'):
                with self.subTest(clause=label, passes=text):
                    refused = self.refused(text)
                    self.assertNotIn(self.WRITE, refused, text)
                    self.assertNotIn(self.RENAME, refused, text)
                    if "E'!'\n" not in clause:
                        self.assertEqual(refused, [], text)

    def test_a_truncate_list_is_read_entry_by_entry_where_a_quoted_name_is_masked(self) -> None:
        """Round-9 review (R2 finding 1): the TRUNCATE arm read past a comma only up to the first
        ';' of the idents view, which decodes a quoted name, so an entry after a quoted name holding
        ';' was not read (TRUNCATE "a;b", pg_catalog.pg_shdescription passed). The list's commas and
        its end are read in the words view now, where a quoted name is masked, and each entry is
        matched in idents (pg._a_catalog_entry): a quoted name holding ',' or ';' before or after a
        catalog entry hides nothing. A comma inside a quoted name starts no entry, so a relation of
        the world's own named "x,pg_settings" passes: the old reading refused it, a false refusal
        (the server reads one relation of that name). The server refuses TRUNCATE of a system
        catalog by itself (LexerAssumptionTests)."""
        for text in ('TRUNCATE "a;b", pg_catalog.pg_shdescription;', 'TRUNCATE "a,b", pg_catalog.pg_shdescription;',
                     'TRUNCATE pg_catalog.pg_shdescription, "a;b";', 'TRUNCATE pg_catalog.pg_shdescription, "a,b";',
                     'TRUNCATE coord."a;b", "c,d", coord.t, ONLY (pg_catalog.pg_shdescription);',
                     "TRUNCATE TABLE \"a;b\" *, U&\"pg!005Fshdescription\" UESCAPE '!';",
                     'TRUNCATE "a;b" /* ; , */, -- ;\n pg_x;', 'TRUNCATE U&"a!003Bb" UESCAPE \'!\', pg_x;',
                     'DO $$ BEGIN TRUNCATE "a;b", pg_catalog.pg_shdescription; END $$;',
                     'SELECT 1;\nTRUNCATE TABLE "a;b", "c;d",\n  pg_catalog.pg_shdescription RESTART IDENTITY;'):
            with self.subTest(refused=text):
                self.assertIn(self.WRITE, self.refused(text), text)
        for text in ('TRUNCATE "a;b", coord.t;', 'TRUNCATE "a,b", coord.t RESTART IDENTITY;',
                     'TRUNCATE "x,pg_settings";', 'TRUNCATE coord."a;pg_x", coord."b,pg_y";',
                     'SELECT 1 AS "x;y", 2;\nTRUNCATE coord.t;',
                     'TRUNCATE coord.t;\nSELECT 1 AS "a, pg_x";'):
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [], text)

    def test_a_statements_end_is_read_where_a_quoted_name_is_masked(self) -> None:
        """Found while fixing the round-9 review (R2 finding 1): every other rule that read past a
        name to a ';' (or a ')' or ',') read it in the idents view, which decodes a quoted name, so
        a quoted name holding one ended the statement, or stood in for a call's own, early. Each
        reads it in the words view now (pg._statement_end; pg._segment_end over words):
        * the view-or-rule rule: a view's name, or a column alias, holding ';' or ')' ended the
          statement before its query, so a view over pg_settings passed, and an UPDATE through it
          turned standard_conforming_strings off (LexerAssumptionTests measures it, end to end);
        * COPY ... FROM: a quoted column holding ';' before FROM;
        * the rename rule: a quoted name holding ';' before RENAME TO;
        * a statement-start SET of standard_conforming_strings or the client encoding: a quoted value
          holding ';' was read as on, or utf8, up to it;
        * set_config's call: a quoted name holding '(' or ',' stood in for the call's.
        The server refuses each of the last four as written but one (42703, 42601, 22023, 42704,
        measured): SET client_encoding = "utf8;" runs, as UTF8 (the server drops the punctuation of
        an encoding's name), and is refused now by its spelling, as yes or 1 is for on. The same
        statements with no such name pass as before, and so does a view of the world's own whose name
        holds ';'. A view whose statement holds a quoted '(' no longer reads on past its own end: the
        old reading refused a later, unrelated read of pg_settings as the view's query."""
        view_errors = ("a view or rule over a system catalog (an UPDATE through the view, or the rule's action, writes "
                       "the catalog)")
        session = ("it changes standard_conforming_strings or the client encoding, which change how psql reads the "
                   "rest of the file")
        for text, why in (
                ('CREATE VIEW public."a;b" AS SELECT name, setting FROM pg_catalog.pg_settings;', view_errors),
                ('CREATE VIEW public."a)b" AS SELECT name, setting FROM pg_catalog.pg_settings;', view_errors),
                ('CREATE VIEW public.v AS SELECT 1 AS "x;y", name, setting FROM pg_catalog.pg_settings;', view_errors),
                ('CREATE VIEW public.v AS SELECT 1 AS "x)", name, setting FROM pg_catalog.pg_settings;', view_errors),
                ('CREATE OR REPLACE VIEW public."v;" AS SELECT * FROM pg_settings;', view_errors),
                ('CREATE MATERIALIZED VIEW public."m;" AS SELECT name FROM pg_catalog.pg_authid;', view_errors),
                ('CREATE RULE "r;" AS ON INSERT TO coord.t DO ALSO SELECT * FROM pg_catalog.pg_authid;', view_errors),
                ('DO $q$ BEGIN CREATE VIEW public."a;b" AS SELECT name, setting FROM pg_catalog.pg_settings; END $q$;',
                 view_errors),
                ('COPY pg_catalog.pg_shdescription ("a;b") FROM STDIN;\n\\.\n', self.WRITE),
                ('ALTER TABLE pg_catalog.pg_settings "x;y" RENAME TO qw_s;', self.RENAME),
                ('SET standard_conforming_strings = "on;x";', session),
                ('SET standard_conforming_strings = on ";";', session),
                ('SET client_encoding = "utf8;";', session),
                ("SELECT \"set_config(\" 'work_mem' \",\";", self.SET_CONFIG_REFERENCE)):
            with self.subTest(refused=text):
                self.assertIn(why, self.refused(text), text)
        for text in ('CREATE VIEW public."a;b" AS SELECT n FROM coord.t;',
                     'CREATE VIEW public.v AS SELECT 1 AS "x;y", n FROM coord.t;\nSELECT setting FROM pg_settings;',
                     # a quoted '(' made the old reading run past the view's end: a false refusal removed
                     'CREATE VIEW public.v AS SELECT 1 AS "x(", n FROM coord.t;\nSELECT setting FROM pg_settings;',
                     "COPY coord.t (n) FROM STDIN;\n\\.\n", 'ALTER TABLE coord."x;y" RENAME TO u;',
                     'SET standard_conforming_strings = "on";', 'SET client_encoding = "utf8";',
                     "SELECT pg_catalog.set_config('work_mem', '8MB', false);"):
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [], text)

    VIEW_ERRORS = ("a view or rule over a system catalog (an UPDATE through the view, or the rule's action, writes the "
                   "catalog)")
    #: every head of a view and of a materialized view that PostgreSQL 16's grammar parses (gram.y
    #: ViewStmt, OptTemp and CreateMatViewStmt), ``{n}`` standing for the name; RECURSIVE takes a
    #: column list. The server runs each but the UNLOGGED ones, which it refuses after parsing them
    #: (LexerAssumptionTests.test_the_view_heads_the_server_parses_are_each_read runs each).
    VIEW_HEADS: list[str] = [
        f"CREATE {replace}{persistence}{recursive}VIEW {{n}}{columns}"
        for replace in ("", "OR REPLACE ")
        for persistence in ("", "TEMP ", "TEMPORARY ", "LOCAL TEMP ", "LOCAL TEMPORARY ", "GLOBAL TEMP ",
                            "GLOBAL TEMPORARY ", "UNLOGGED ")
        for recursive, columns in (("", ""), ("RECURSIVE ", " (name, setting)"))
    ] + [f"CREATE {unlogged}MATERIALIZED VIEW {exists}{{n}}" for unlogged in ("", "UNLOGGED ")
         for exists in ("", "IF NOT EXISTS ")]
    #: a statement in a script, in a DO block and in a function's body
    CONTEXTS = ("{s};\n", "DO $q$ BEGIN {s}; END $q$;\n",
                "CREATE FUNCTION public.qw_f() RETURNS void LANGUAGE plpgsql AS $b$ BEGIN {s}; END $b$;\n")

    def test_every_view_and_rule_head_the_grammar_takes_is_read(self) -> None:
        """Round-10 review (R2 finding 1, a blocker): the view-or-rule rule read CREATE [OR REPLACE]
        [TEMP | TEMPORARY] [RECURSIVE] [MATERIALIZED] VIEW, while the server's OptTemp also takes LOCAL
        TEMP[ORARY], GLOBAL TEMP[ORARY] and UNLOGGED, so a LOCAL or GLOBAL temp view over pg_settings
        passed, and an UPDATE through it turned standard_conforming_strings off
        (LexerAssumptionTests runs it end to end). The head now takes every head the grammar parses:
        each persistence, after OR REPLACE and before RECURSIVE too, UNLOGGED and IF NOT EXISTS for a
        materialized view, OR REPLACE for a rule, and each view head as an element of CREATE SCHEMA
        (alone, or after a table element), in the script, in a DO block and in a function's body,
        over pg_settings and over the shared pg_shdescription. Some of these the server parses and
        then refuses (LexerAssumptionTests measures which): an UNLOGGED view (42601) or materialized
        view (0A000), and a temporary or unlogged view as an element of CREATE SCHEMA (42P16,
        42601); reading them refuses nothing that runs. The same heads over the world's own table
        pass."""
        queries = {"pg_settings": "SELECT name, setting FROM pg_catalog.pg_settings",
                   "pg_shdescription": "SELECT objoid AS name, description AS setting FROM pg_catalog.pg_shdescription"}
        heads = [head.format(n="qw_v") for head in self.VIEW_HEADS]
        statements = [f"{head} AS {{q}}" for head in heads]
        statements += [f"CREATE SCHEMA qw_s CREATE {head.removeprefix('CREATE ')} AS {{q}}"
                       for head in heads if "MATERIALIZED" not in head]
        statements += [f"CREATE SCHEMA qw_s CREATE TABLE qw_t (n int) CREATE {head.removeprefix('CREATE ')} AS {{q}}"
                       for head in heads if "MATERIALIZED" not in head]
        statements += [f"CREATE {replace}RULE qw_r AS ON INSERT TO coord.t DO ALSO {{q}}"
                       for replace in ("", "OR REPLACE ")]
        for catalog, query in queries.items():
            for statement in statements:
                for context in self.CONTEXTS:
                    text = context.format(s=statement.format(q=query))
                    with self.subTest(refused=text):
                        self.assertIn(self.VIEW_ERRORS, self.refused(text), text)
        for statement in statements:
            for context in self.CONTEXTS:
                text = context.format(s=statement.format(q="SELECT n AS name, n AS setting FROM coord.t"))
                with self.subTest(passes=text):
                    self.assertEqual(self.refused(text), [], text)

    #: quoted names that begin with ``(`` or ``.``, or are nothing but one, as a relation's alias: the
    #: idents view decodes each, where the old rule read it as a call's parenthesis or a schema's dot
    PUNCTUATION_ALIASES = ('"("', '"."', '" ("', '"(x"', 'U&"\\0028"', "U&\"!0028\" UESCAPE '!'", '"(("', '".x"')

    def test_a_pg_name_in_a_view_is_a_call_or_a_schema_only_where_the_words_view_shows_one(self) -> None:
        """Round-10 review (R2 finding 0, a blocker): the view-or-rule rule skipped a pg_ name
        followed by ( or . (a function, a schema), and read that follower in the idents view, which
        decodes a quoted name, so a quoted alias that begins with ( or . right after a catalog
        (FROM pg_catalog.pg_settings "(") made the catalog a call or a schema, and the view passed; an
        UPDATE through it turned standard_conforming_strings off (LexerAssumptionTests runs it end
        to end). The name is matched in idents still (bare, quoted or a U& identifier), and its
        follower is read in the words view, where a quoted name is masked: each such alias, after
        the catalog with white space or glued to it, and before it (a column's alias, another
        relation's alias), hides nothing, in the script, in a DO block and in a function's body,
        over pg_settings and pg_shdescription, for a view and a rule. A real call or schema is
        skipped as before, and the round-9 removed refusals stay removed: a quoted alias holding (
        over the world's own table, and TRUNCATE "x,pg_settings". A pg_ name inside a quoted name
        that holds more than it is no catalog's name (LexerAssumptionTests measures that every
        relation in a pg_ schema is named pg_ and letters, digits and underscores): it is read by
        what follows it inside that name, as before, so "pg_catalog.x" and coord."pg_like(" pass,
        as they did, and "pg_settings x" is refused, as it was."""
        catalogs = ("pg_catalog.pg_settings", "pg_settings", '"pg_catalog"."pg_settings"',
                    "U&\"pg!005Fsettings\" UESCAPE '!'", "pg_catalog.pg_shdescription", "pg_shdescription")
        for alias in self.PUNCTUATION_ALIASES:
            for catalog in catalogs:
                for query in (f"SELECT * FROM {catalog} {alias}", f"SELECT * FROM {catalog}{alias}",
                              f"SELECT * FROM {catalog} {alias} WHERE true",
                              f"SELECT 1 AS {alias}, * FROM {catalog}", f"SELECT * FROM coord.t {alias}, {catalog}"):
                    for statement in (f"CREATE VIEW public.qw_v AS {query}",
                                      f"CREATE LOCAL TEMP VIEW qw_v AS {query}",
                                      f"CREATE RULE qw_r AS ON INSERT TO coord.t DO ALSO {query}"):
                        for context in self.CONTEXTS:
                            text = context.format(s=statement)
                            with self.subTest(refused=text):
                                self.assertIn(self.VIEW_ERRORS, self.refused(text), text)
        for alias in self.PUNCTUATION_ALIASES:
            for text in (f"CREATE VIEW coord.v AS SELECT n FROM coord.t {alias};",
                         f"CREATE VIEW coord.v AS SELECT pg_catalog.lower(x) AS {alias} FROM coord.t;",
                         f"CREATE VIEW coord.v AS SELECT * FROM pg_catalog.pg_get_keywords() {alias};",
                         f"CREATE VIEW coord.v AS SELECT pg_catalog . pg_get_keywords ( ) {alias} FROM coord.t;",
                         f"DO $q$ BEGIN CREATE VIEW coord.v AS SELECT n FROM coord.t {alias}; END $q$;"):
                with self.subTest(passes=text):
                    self.assertEqual(self.refused(text), [], text)
        for text in ('CREATE VIEW public.v AS SELECT 1 AS "x(", n FROM coord.t;\nSELECT setting FROM pg_settings;',
                     'TRUNCATE "x,pg_settings";'):
            with self.subTest(round_9_passes=text):
                self.assertEqual(self.refused(text), [], text)
        for text in ('CREATE VIEW coord.v AS SELECT * FROM "pg_catalog.x";',
                     'CREATE VIEW coord.v AS SELECT * FROM coord."pg_like(";',
                     'CREATE VIEW coord.v AS SELECT * FROM coord."x pg_like" "(";'):
            with self.subTest(partial_name_passes=text):
                self.assertEqual(self.refused(text), [], text)
        for text in ('CREATE VIEW coord.v AS SELECT * FROM coord."pg_like x";',
                     'CREATE VIEW coord.v AS SELECT * FROM coord."x.pg_like";'):
            with self.subTest(partial_name_refused=text):
                self.assertIn(self.VIEW_ERRORS, self.refused(text), text)

    def test_a_dynamic_statements_text_is_read_where_a_quoted_name_is_masked(self) -> None:
        """Found by the round-10 audit of every reader of the idents view: the text an EXECUTE is
        handed was matched against what literal text may hold (literals, ||, format(...), commas,
        parentheses, casts, numbers, true, false, null) in the idents view, which decodes a quoted
        name, so a PL/pgSQL variable whose quoted name is one of those, ( or 1 or a space, read as
        literal text, and the literal the file assigned it was read as a value, never as code; a DO
        block so turning standard_conforming_strings off passed (LexerAssumptionTests runs it). The
        text's pieces are read where a quoted name is masked now, and a quoted name counts only as
        format, its pg_catalog or a cast's type (pg._unreadable_text), so such a variable is text
        qworld cannot read and every literal of the file is code. Literal text, and a quoted
        format, pg_catalog or type, read as before: a message beside them is a value still."""
        off = "'SET standard_conforming_strings = off'"
        session = ("it changes standard_conforming_strings or the client encoding, which change how psql reads the "
                   "rest of the file")
        for name in ('"("', '")"', '","', '"||"', '"true"', '"null"', '"1"', '" "', '"(,)"', '"format "', '"x"'):
            for text in (f"DO $$ DECLARE {name} text := {off}; BEGIN EXECUTE {name}; END $$;",
                         f"DO $$ DECLARE {name} text := {off}; BEGIN EXECUTE ({name}); END $$;",
                         f"DO $$ DECLARE {name} text := {off}; BEGIN EXECUTE '' || {name}; END $$;",
                         f"CREATE PROCEDURE public.qw_p() LANGUAGE plpgsql AS $b$ DECLARE {name} text := {off}; "
                         f"BEGIN EXECUTE {name}; END $b$;"):
                with self.subTest(refused=text):
                    self.assertIn(session, self.refused(text), text)
        message = " RAISE NOTICE 'done; drop role nobody';"
        for text in (f"DO $$ BEGIN EXECUTE format('SELECT %s', 1);{message} END $$;",
                     f"DO $$ BEGIN EXECUTE \"format\"('SELECT %s', 1);{message} END $$;",
                     f"DO $$ BEGIN EXECUTE pg_catalog.\"format\"('SELECT %s', 1);{message} END $$;",
                     f"DO $$ BEGIN EXECUTE \"pg_catalog\".format('SELECT %s', 1);{message} END $$;",
                     f"DO $$ BEGIN EXECUTE 'SELECT ' || 1::\"text\";{message} END $$;",
                     f"DO $$ BEGIN EXECUTE 'SELECT ' || 1::pg_catalog.\"text\";{message} END $$;",
                     f"DO $$ BEGIN EXECUTE ('SELECT ' || true::text || ', ' || null);{message} END $$;"):
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [], text)

    def test_a_set_value_is_read_where_a_quoted_name_is_masked(self) -> None:
        """Found by the round-10 audit of every reader of the idents view: the value a statement-start
        SET of standard_conforming_strings or the client encoding gives, and a routine's SET
        attribute's, were read in the idents view, so a quoted name holding = or named TO stood in
        for the statement's own, and SET standard_conforming_strings "= on" read as on (the server
        refuses each such statement, 42601: LexerAssumptionTests). The =, TO, the value, a UESCAPE
        clause and the statement's end are read in the words view now, a quoted value by its whole
        name (pg._word_or_name), also when the setting's name and the value share one quoted name;
        each such spelling is refused, and every spelling of the assumed value that passed passes."""
        session = ("it changes standard_conforming_strings or the client encoding, which change how psql reads the "
                   "rest of the file")
        routine = ("a function or procedure that sets standard_conforming_strings when it runs (the server then "
                   "reads its body with backslashes escaping, where this check read them as characters)")
        for text, why in (('SET standard_conforming_strings "= on";', session),
                          ('SET standard_conforming_strings "TO" on;', session),
                          ('SET standard_conforming_strings "to on";', session),
                          ('SET "standard_conforming_strings = on";', session),
                          ('SET "standard_conforming_strings on";', session),
                          ('SET LOCAL "standard_conforming_strings" "=" on;', session),
                          ('SET client_encoding "= utf8";', session), ('SET NAMES "= utf8";', session),
                          ('DO $$ BEGIN SET standard_conforming_strings "= on"; END $$;', session),
                          ("CREATE FUNCTION public.qw_f() RETURNS int LANGUAGE sql SET standard_conforming_strings "
                           '"= on" AS \'SELECT 1\';', routine),
                          ('ALTER FUNCTION public.qw_f() SET standard_conforming_strings "TO" on;', routine),
                          ('ALTER ROUTINE public.qw_f() SET "standard_conforming_strings = on";', routine)):
            with self.subTest(refused=text):
                self.assertIn(why, self.refused(text), text)
        for text in ('SET standard_conforming_strings = "on";', 'SET standard_conforming_strings TO "ON";',
                     'SET "standard_conforming_strings" = on;', 'SET client_encoding = "UTF8";',
                     "SET standard_conforming_strings = U&\"o!006E\" UESCAPE '!';",
                     "CREATE FUNCTION public.qw_f() RETURNS int LANGUAGE sql SET standard_conforming_strings = \"on\" "
                     "AS 'SELECT 1';",
                     'ALTER FUNCTION public.qw_f() SET "standard_conforming_strings" TO true;'):
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [], text)

    def test_an_extension_is_read_by_its_whole_quoted_name(self) -> None:
        """Found by the round-10 audit of every reader of the idents view: CREATE EXTENSION read the
        name up to white space, ';' or '(' in the idents view, so a quoted name holding one after a
        listed extension's name ("vector x") read as that extension and passed, while
        SAFE_EXTENSIONS lists what may run (the server knows no extension so named:
        LexerAssumptionTests). A quoted name is read whole now; a listed name passes, bare or
        quoted, as before."""
        for text in ('CREATE EXTENSION "vector x";', 'CREATE EXTENSION IF NOT EXISTS "pg_trgm;dblink";',
                     'CREATE EXTENSION "if not exists vector";', 'CREATE EXTENSION "citext(x";',
                     'DO $$ BEGIN CREATE EXTENSION "vector x"; END $$;'):
            with self.subTest(refused=text):
                self.assertTrue(any(p.startswith("CREATE EXTENSION ") for p in self.refused(text)), text)
        for text in ('CREATE EXTENSION "vector";', 'CREATE EXTENSION IF NOT EXISTS "uuid-ossp";',
                     "CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;", "CREATE EXTENSION citext;",
                     'DO $$ BEGIN CREATE EXTENSION IF NOT EXISTS "vector"; END $$;'):
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [], text)

    def test_what_the_check_still_reads_in_the_idents_view_no_quoted_name_hides(self) -> None:
        """The round-10 audit of every reader of the idents view (which decodes a quoted name) moved
        to the words view each test a quoted name could hide something from, and keeps these in
        idents, where a quoted name can only make the check read more:
        * a catalog's spelling (pg._CATALOG_TARGET: ONLY's parenthesis, the dots, the database
          part read up to white space, '.', ',', ';' or a parenthesis): a catalog's own name parts
          hold none of these, and the database qualifier the server takes is the current one
          (0A000 for any other: LexerAssumptionTests), a world, whose name holds none of them
          either, so a quoted name holding one names another relation, refused as a catalog when it
          reads as one;
        * a language's name (pg._LANGUAGE), read up to white space or punctuation: an untrusted
          language's name holds none, so a quoted name that is one reads whole, and one holding
          such a character after it reads as that language and is refused (the server knows no
          language so named);
        * the names of functions, settings and statements, whose tests are word boundaries: in
          idents a quoted name stands between spaces, so no character of one touches a bare name."""
        for c in " \t\n.,;()":
            with self.subTest(world_name_character=c):
                self.assertIsNone(pg.WORLD_DB_RE.fullmatch(f"w_a{c}b_qworld"))
        self.assertTrue(pg.WORLD_DB_RE.fullmatch(pg.world_db_name(pg.new_world_id("x"))))
        tail = " SET setting = 'off' WHERE name = 'standard_conforming_strings';"
        for target in ('"pg_catalog.pg_settings"', '"pg_settings x"', 'ONLY "(" pg_settings', '"pg_settings;"',
                       '"w_x_qworld"."pg_catalog"."pg_settings"', 'ONLY ("pg_catalog"."pg_settings")'):
            with self.subTest(target=target):
                self.assertIn(self.WRITE, self.refused(f"UPDATE {target}{tail}"))
        untrusted = "a function in an untrusted language (C, internal, plpython*u, plperlu, pltclu)"
        for language in sorted(pg._UNTRUSTED_LANGUAGES):
            for spelled in (language, f'"{language}"', f"'{language}'", f'"{language} x"', f'"{language};"',
                            f'"{language}("', f"U&\"{language}\""):
                text = f"CREATE FUNCTION public.qw_f() RETURNS int LANGUAGE {spelled} AS 'qw';"
                with self.subTest(text=text):
                    self.assertIn(untrusted, self.refused(text), text)
        self.assertEqual(pg.lex_psql('SELECT a"pg_read_file"b, U&"x"UESCAPE\'!\', "c"."d";').idents,
                         "SELECT a pg_read_file b,  x UESCAPE '' ,  c . d ;")

    VARIABLE = "(psql substitutes it, behind \\restrict too, so the server would read text qworld did not)"

    def test_a_reference_to_a_variable_psql_sets_is_refused_where_psql_substitutes_it(self) -> None:
        """Round-8 review (R2 finding 1): psql substitutes its own variables behind \\restrict (a
        reference is no meta-command), so UPDATE :DBNAME.pg_catalog.pg_settings ran as a
        database-qualified write the check never read. Refused now, in the script's code, wherever
        psql substitutes (LexerAssumptionTests measures where): :NAME, :'NAME' and :"NAME" for each
        of the variables psql 16 and 17 each list as specially treated (pg._PSQL_VARIABLES; every
        variable either psql sets in a rehearsal is among them, as measured, and qworld runs no other psql:
        PsqlClientTests) and :{?NAME} for any name, a cast
        before it (:::NAME) or psql's escaped colon (\\::NAME) included; :ROW_COUNT before any
        query too, where psql still leaves it as written (the check does not follow which statement
        sets it, and refuses it wherever it stands). Passed: a name psql has
        not set, which it leaves as written (an array slice's :n, :dbname in lower case, a longer
        name), :: and :=, psql's \\:NAME, a reference psql does not read (a space or no brace
        closing it), and every reference inside a string constant, a dollar-quoted body, a quoted
        identifier, a comment or COPY data."""
        for name in sorted(pg._PSQL_VARIABLES):
            for reference in (f":{name}", f":'{name}'", f':"{name}"'):
                with self.subTest(reference=reference):
                    self.assertEqual(self.refused(f"SELECT 1;\nSELECT {reference};"),
                                     [f"psql variable reference {reference} on line 2 {self.VARIABLE}"])
        for text, reference in (("SELECT :{?ANY_NAME_AT_ALL};", ":{?ANY_NAME_AT_ALL}"),
                                ("SELECT :{?DBNAME};", ":{?DBNAME}"), ("SELECT 'x':::ENCODING;", ":ENCODING"),
                                ("SELECT (a)[1\\::ROW_COUNT] FROM t;", ":ROW_COUNT"),
                                ("SELECT 1 AS :DBNAME$x;", ":DBNAME"), ("SELECT x:DBNAME;", ":DBNAME"),
                                ("SELECT (a)[1:ROW_COUNT] FROM t;", ":ROW_COUNT"),
                                ("SELECT $$x$$:'USER';", ":'USER'"),
                                ("COPY t FROM STDIN WITH (DELIMITER :'ENCODING');", ":'ENCODING'")):
            with self.subTest(refused=text):
                self.assertIn(f"psql variable reference {reference} on line 1 {self.VARIABLE}", self.refused(text))
        for text in ("SELECT (a)[1:n], (b)[lo:hi] FROM t;", "SELECT :dbname, :Dbname, :n;", "SELECT :DBNAME1;",
                     "SELECT :DBNAME_x;", "SELECT :DBNAME\u00e9;", "SELECT x::text, y::int[], make_interval(days :=1);",
                     "SELECT x::ENCODING, y::USER FROM t;",
                     "SELECT (a)[1\\:DBNAME] FROM t;", "SELECT :'DBNAME ', :\"DBNAME \", :{?DBNAME, :{ ?DBNAME};",
                     "SELECT ':DBNAME :''USER'' :{?X}', E':DBNAME \\' :HOST', U&':DBNAME', N':DBNAME', B'01', X'1F';",
                     "SELECT $$:DBNAME :'USER' :{?X}$$, $t$:DBNAME$t$;",
                     "SELECT 1 AS \":DBNAME :'USER' :{?X}\", 2 AS U&\":DBNAME\";",
                     "SELECT 1 -- :DBNAME :'USER' :{?X}\n/* :DBNAME /* :\"HOST\" */ :{?X} */;",
                     "SELECT 'a' -- :DBNAME\n'b';", "COPY t FROM STDIN;\n:DBNAME\t:{?X}\n\\.\n",
                     "DO $$ BEGIN PERFORM :DBNAME; END $$;", "SELECT 1 FROM t WHERE id = :id AND n = :n;"):
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [], text)
        self.assertEqual(pg.lex_psql("SELECT :DBNAME,\n:'X' :::Y \\:Z :{?Q};").variables,
                         ((1, ":DBNAME"), (2, ":'X'"), (2, ":Y"), (2, ":{?Q}")))
        self.assertEqual(pg._lex("SELECT :DBNAME;", psql=False).variables, ())  # server text: psql reads none

    def test_composed_dynamic_text_is_code_beside_ddl_that_can_change_what_composes_it(self) -> None:
        """Found while fixing the round-7 review (R2 finding 1): the check read a dynamic
        statement's text composed from literals with format(...), || or a cast as those literals,
        while a function, aggregate, operator or cast the file creates (or a pg_catalog function
        it replaces) can take the built-in's place (LexerAssumptionTests measures it): the text
        that ran was what that function returned, which the check had read as a value. In a file
        holding such DDL, composed text is text qworld cannot read, so every literal of the file
        is code. Text of literals alone, and composed text in a file holding no such DDL, are read
        as before."""
        session = ("it changes standard_conforming_strings or the client encoding, which change how psql reads the "
                   "rest of the file")
        off = "$b$ SELECT 'SET standard_conforming_strings = off' $b$"
        for text in (f"CREATE FUNCTION public.format(varchar) RETURNS text LANGUAGE sql AS {off};\n"
                     "DO $$ BEGIN EXECUTE format('SELECT 1'::varchar); END $$;",
                     f"SET search_path = public, pg_catalog;\nCREATE FUNCTION public.format(text) RETURNS text "
                     f"LANGUAGE sql AS {off};\nDO $$ BEGIN EXECUTE format('SELECT 1'); END $$;",
                     f"CREATE FUNCTION public.qw_s(text, varchar) RETURNS text LANGUAGE sql AS {off};\n"
                     "CREATE AGGREGATE public.format(varchar) (SFUNC = public.qw_s, STYPE = text);\n"
                     "DO $$ BEGIN EXECUTE format('SELECT 1'::varchar); END $$;",
                     f"CREATE FUNCTION public.qw_f(varchar) RETURNS text LANGUAGE sql AS {off};\n"
                     "ALTER FUNCTION public.qw_f(varchar) RENAME TO format;\n"
                     "DO $$ BEGIN EXECUTE format('SELECT 1'::varchar); END $$;",
                     f"CREATE FUNCTION public.qw_cat(varchar, varchar) RETURNS text LANGUAGE sql AS {off};\n"
                     "CREATE OPERATOR public.|| (LEFTARG = varchar, RIGHTARG = varchar, FUNCTION = public.qw_cat);\n"
                     "DO $$ BEGIN EXECUTE 'SELECT '::varchar || '1'::varchar; END $$;",
                     f"CREATE FUNCTION public.qw_int(integer) RETURNS text LANGUAGE sql AS {off};\n"
                     "CREATE CAST (integer AS text) WITH FUNCTION public.qw_int(integer);\n"
                     "DO $$ BEGIN EXECUTE 1::text; END $$;",
                     f"CREATE OR REPLACE FUNCTION pg_catalog.textcat(text, text) RETURNS text LANGUAGE sql AS {off};\n"
                     "DO $$ BEGIN EXECUTE 'SELECT ' || '1'; END $$;"):
            with self.subTest(refused=text):
                self.assertIn(session, self.refused(text), text)
        message = " RAISE NOTICE 'done; drop role nobody';"
        for text in (f"DO $$ BEGIN EXECUTE format('SELECT %s', 1);{message} END $$;",
                     f"DO $$ BEGIN EXECUTE 'SELECT ' || '1';{message} END $$;",
                     "CREATE FUNCTION public.f() RETURNS int LANGUAGE sql AS 'SELECT 1';\n"
                     f"DO $$ BEGIN EXECUTE 'SELECT 1';{message} END $$;"):
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [], text)
        # composed text beside a created function: the message is code now, and its statement is read
        self.assertIn("a cluster-wide role, database or tablespace statement", self.refused(
            "CREATE FUNCTION public.f() RETURNS int LANGUAGE sql AS 'SELECT 1';\n"
            f"DO $$ BEGIN EXECUTE format('SELECT %s', 1);{message} END $$;"))

    def test_the_checks_white_space_names_and_digits_are_the_servers(self) -> None:
        """Round-11 review (R2 finding 0, a blocker): the check read Python's Unicode classes, whose
        white space, name characters and digits are not the server's. Its classes are the server's
        now, written once in pg.py: white space is scan.l's {space} (pg._SPACE), a name character
        its {ident_cont}, every character from U+0080 up among them (pg._NC), a digit 0 to 9, and a
        case-insensitive rule folds ASCII letters alone (pg._NOCASE, pg._fold), as the server folds
        a keyword or a name. Each agrees with LEXER_CHARACTERS, measured on the server; psql 17 also
        drops a vertical tab before a query (pg._QUERY_SPACE)."""
        for c, kind in LEXER_CHARACTERS.items():
            with self.subTest(character=f"U+{ord(c):04X}", kind=kind):
                self.assertEqual(c in pg._SPACE, kind == "space")
                self.assertEqual(re.fullmatch(pg._NC, c) is not None, kind == "name")
                self.assertEqual(re.fullmatch(pg._SP, c) is not None, kind == "space")
        self.assertEqual(set(pg._QUERY_SPACE) - set(pg._SPACE), {"\v"})
        self.assertEqual([c for c in map(chr, range(0x80)) if re.fullmatch(pg._NC, c)],
                         [c for c in map(chr, range(0x80)) if c.isascii() and (c.isalnum() or c in "_$")])
        self.assertEqual([c for c in "0123456789٣²０" if pg._DIGIT_RE.fullmatch(c)], list("0123456789"))
        self.assertEqual(pg._fold("SET K İ ſ"), "set K İ ſ")
        # a UESCAPE clause stands after the server's white space alone: after U+00A0 the word is a name
        self.assertEqual(pg._uescape("U&\"x\" UESCAPE '!'", 5), "\\")
        self.assertEqual(pg._uescape("U&\"x\"\f/* c */UESCAPE '!'", 5), "!")
        self.assertEqual(pg.lex_psql("SELECT 1 AS U&\"d!0061ta\" UESCAPE '!';").idents,
                         "SELECT 1 AS  d!0061ta  UESCAPE  '' ;")
        for pattern, text in ((pg._SET_CONFIG, "ſet_config("), (pg._SETS_ROLE, "SET ROLE"),
                              (pg._ROUTINE_STOP, "BEGıN ATOMıC"), (pg._SEGMENT_END, " ıNTO "),
                              (pg._SEGMENT_END, " UſING "), (pg._UESCAPE_WORD, "UEſCAPE")):
            with self.subTest(pattern=pattern.pattern[:40], text=text):
                self.assertEqual(pattern.search(text) is not None, text == "SET ROLE")

    def test_the_check_reads_no_unicode_aware_class_of_pythons(self) -> None:
        """Round-11 review (R2 finding 0): what pins, by construction, that no rule of the check reads
        Python's Unicode-aware classes. Over pg.py's check (from UnsafeSqlError to the world names),
        no string of code holds \\s, \\S, \\w, \\W, \\d, \\D, \\b or \\B; no call is to a str method
        whose classes are Unicode's (strip, lstrip, rstrip, split or rsplit given no characters;
        lower, upper, casefold, splitlines and the is... tests); and every compiled pattern that
        ignores case folds ASCII letters alone (re.ASCII)."""
        import ast

        source = Path(pg.__file__).read_text(encoding="utf-8")
        first = source.count("\n", 0, source.index("class UnsafeSqlError")) + 1
        last = source.count("\n", 0, source.index("# World database names and the scratch guard")) + 1
        tree = ast.parse(source)
        docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                      if isinstance(node, (ast.FunctionDef, ast.ClassDef, ast.Module)) and node.body
                      and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
        unicode_methods = {"lower", "upper", "casefold", "title", "capitalize", "swapcase", "splitlines", "isspace",
                           "isalnum", "isalpha", "isdigit", "isdecimal", "isnumeric", "isidentifier", "islower",
                           "isupper", "istitle", "isprintable"}
        found = []
        for node in ast.walk(tree):
            if not first <= getattr(node, "lineno", 0) <= last:
                continue
            if (isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
                    and re.search(r"\\[sSwWdDbB]", node.value)):
                found.append((node.lineno, node.value[:60]))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                name = node.func.attr
                if name in unicode_methods or (name in ("strip", "lstrip", "rstrip", "split", "rsplit")
                                               and not node.args):
                    found.append((node.lineno, name))
        self.assertEqual(found, [])
        compiled = [value for value in vars(pg).values() if isinstance(value, re.Pattern)]
        compiled += [p for _why, p in pg._STATEMENTS_COMPILED] + [p for _why, _a, p, _t in pg._NAMES_COMPILED]
        compiled += [p for _why, p in pg._COPY_TARGETS]
        compiled += [p for _why, ref, named in pg._FUNCTIONS_COMPILED for p in (ref, named)]
        closures = [cell.cell_contents for _why, _a, _p, then in pg._NAMES_COMPILED if then is not None
                    for cell in (then.__closure__ or ()) if isinstance(cell.cell_contents, re.Pattern)]
        self.assertGreaterEqual(len(closures), 3)  # _then's second parts: FROM, RENAME TO, SET SCHEMA
        for p in compiled + closures:
            if p.flags & re.IGNORECASE:
                with self.subTest(pattern=p.pattern[:60]):
                    self.assertTrue(p.flags & re.ASCII)

    def test_a_name_character_python_reads_as_white_space_hides_no_catalog_or_variable(self) -> None:
        """Round-11 review (R2 finding 0, a blocker): the view-or-rule rule read what follows a pg_
        name with Python's \\s, and so did the reading of an EXECUTE's text (pg._CALL_OR_SCHEMA,
        pg._LITERAL_TEXT, pg._BARE_LITERALS), while the server reads U+00A0, U+3000 and the other
        characters of UNICODE_SPACE_NAMES as a name (LEXER_CHARACTERS). So a view over pg_settings
        whose relation alias was one of them, followed by a column list, read as a call of
        pg_settings and passed, and an EXECUTE of a PL/pgSQL variable so named read as literal text
        and passed; each turned standard_conforming_strings off end to end (LexerAssumptionTests).
        Each is refused now, over pg_settings and pg_shdescription, in the script, a DO block, a
        function's body and a rule's action, and so is a variable named U+0663, which Python's \\d
        read as a number; the same shapes with an ASCII name stay refused, and the same view over
        the world's own table, or a literal holding these characters, passes."""
        catalogs = ("pg_catalog.pg_settings", "pg_settings", "pg_catalog.pg_shdescription")
        off = "'SET standard_conforming_strings = off'"
        session = ("it changes standard_conforming_strings or the client encoding, which change how psql reads the "
                   "rest of the file")
        for c in UNICODE_SPACE_NAMES + ("x",):
            for catalog in catalogs:
                for query in (f"SELECT * FROM {catalog} {c}(name, setting)", f"SELECT * FROM {catalog} {c} (name)",
                              f"SELECT * FROM coord.t, {catalog} {c}(a, b) WHERE true"):
                    for statement in (f"CREATE VIEW public.qw_v AS {query}", f"CREATE LOCAL TEMP VIEW qw_v AS {query}",
                                      f"CREATE RULE qw_r AS ON INSERT TO coord.t DO ALSO {query}"):
                        for context in self.CONTEXTS:
                            text = context.format(s=statement)
                            with self.subTest(refused=text):
                                self.assertIn(self.VIEW_ERRORS, self.refused(text), text)
            for name in (c, f"qw{c}", f"{c}qw"):
                for text in (f"DO $$ DECLARE {name} text := {off}; BEGIN EXECUTE {name}; END $$;",
                             f"DO $$ DECLARE {name} text := {off}; BEGIN EXECUTE '' || {name}; END $$;",
                             f"CREATE FUNCTION public.qw_f() RETURNS void LANGUAGE plpgsql AS $b$ DECLARE {name} text "
                             f":= {off}; BEGIN EXECUTE ({name}); END $b$;",
                             f"CREATE PROCEDURE public.qw_p() LANGUAGE plpgsql AS $b$ DECLARE {name} text := {off}; "
                             f"BEGIN EXECUTE {name}; END $b$;"):
                    with self.subTest(refused=text):
                        self.assertIn(session, self.refused(text), text)
        for text in (f"DO $$ DECLARE ٣ text := {off}; BEGIN EXECUTE ٣; END $$;",
                     f"DO $$ DECLARE ٣٣ text := {off}; BEGIN EXECUTE 'SELECT ' || ٣٣; END $$;"):
            with self.subTest(digit_to_python=text):
                self.assertIn(session, self.refused(text), text)
        message = " RAISE NOTICE 'done; drop role nobody';"
        for c in UNICODE_SPACE_NAMES:
            for text in (f"CREATE VIEW public.qw_v AS SELECT * FROM coord.t {c}(a, b);",
                         f"CREATE RULE qw_r AS ON INSERT TO coord.t DO ALSO SELECT * FROM coord.t {c}(a);",
                         f"DO $q$ BEGIN CREATE VIEW public.qw_v AS SELECT * FROM coord.t {c}(a, b); END $q$;",
                         f"DO $$ BEGIN EXECUTE 'SELECT {c}1';{message} END $$;",
                         f"DO $$ BEGIN EXECUTE format('SELECT %s', '{c}');{message} END $$;"):
                with self.subTest(passes=text):
                    self.assertEqual(self.refused(text), [], text)

    def test_every_rule_ends_a_name_and_a_keyword_where_the_server_does(self) -> None:
        """Found by the round-11 audit of every Unicode-aware construct the check applied (round-11
        review, R2 finding 0): each of these rules read Python's white space, word edges or case
        folding where it decides to pass, to skip, or to end what it reads, so a character the
        server reads as part of a name (LEXER_CHARACTERS) made it read a keyword, a value or an end
        the server does not:
        * a set_config call: a typed literal whose type is U+00A0 read as the plain literal that
          names the setting;
        * a routine's attributes (pg._ROUTINE_STOP): a name holding U+00A0 BEGIN U+00A0 ATOMIC (one
          name to the server, a SET value here) ended them, so a SET role or an AS body after it
          was not read;
        * an EXECUTE's text (pg._SEGMENT_END): a variable named ınto or uſing (U+0131, U+017F),
          which re.IGNORECASE folds to INTO or USING, ended it, so the variable went unread;
        * COPY ... FROM STDIN: FROM U+00A0 STDIN read as one, and white space Python strips after it
          on its line as none, so the lines that follow were read as data;
        * a role membership grant: an ON joined to a role's name by U+00A0 read as GRANT ... ON;
        * a SET of the value the lexer assumes: on U+00A0, U+00A0 on and ' U+00A0on' read as on;
        * a UESCAPE clause: UEſCAPE, which the server reads as a name, read as the keyword, so a U&
          name was read with the wrong escape character;
        * CREATE EXTENSION: vector U+00A0 x read as vector, which SAFE_EXTENSIONS lists.
        Each is read as the server reads it now; the ASCII shapes beside them read as before."""
        nb = " "
        session = ("it changes standard_conforming_strings or the client encoding, which change how psql reads the "
                   "rest of the file")
        sets_role = "a function that sets role or session_authorization when it runs"
        routine_scs = ("a function or procedure that sets standard_conforming_strings when it runs (the server then "
                       "reads its body with backslashes escaping, where this check read them as characters)")
        not_plain = "a set_config whose setting name is not a plain literal"
        grant = "a role membership grant (GRANT <role> TO ...)"
        revoke = "a role membership revoke (REVOKE <role> FROM ...)"
        off = "'SET standard_conforming_strings = off'"
        cases = [
            (f"SELECT set_config({nb} 'work_mem', '8MB', false);", not_plain),
            ("SELECT set_config(d 'work_mem', '8MB', false);", not_plain),
            (f"CREATE FUNCTION public.qw_f() RETURNS int LANGUAGE sql SET search_path = qw{nb}BEGIN{nb}ATOMIC "
             "SET role = pg_monitor AS 'SELECT 1';", sets_role),
            (f"ALTER FUNCTION public.qw_f() SET search_path = qw{nb}BEGIN{nb}ATOMIC SET role = pg_monitor;", sets_role),
            ("CREATE FUNCTION public.qw_f() RETURNS void LANGUAGE plpgsql SET search_path = "
             f"qw{nb}BEGIN{nb}ATOMIC AS $b$ BEGIN SET standard_conforming_strings = off; END $b$;", session),
            ("CREATE FUNCTION public.qw_f() RETURNS int LANGUAGE sql SET search_path = qw_begin_atomic "
             "SET role = pg_monitor AS 'SELECT 1';", sets_role),
            (f"DO $$ DECLARE ınto text := {off}; BEGIN EXECUTE '' || ınto; END $$;", session),
            (f"DO $$ DECLARE uſing text := {off}; BEGIN EXECUTE '' || uſing; END $$;", session),
            (f"DO $$ DECLARE qw{nb}into text := {off}; BEGIN EXECUTE '' || qw{nb}into; END $$;", session),
            (f"DO $$ DECLARE qw_into text := {off}; BEGIN EXECUTE '' || qw_into; END $$;", session),
            (f"COPY coord.t FROM{nb}STDIN;\nSET standard_conforming_strings = off;\n", session),
            (f"COPY coord.t FROM STDIN;{nb}\n\\.\nSELECT 1;\n",
             "a construct qworld's lexer does not follow: text after COPY ... FROM STDIN or STDOUT on line 1 (psql "
             "reads it after the data)"),
            (f"GRANT pg_read_server_files, qw{nb}ON TO public;", grant),
            ("GRANT pg_read_server_files, qw（ON TO public;", grant),  # a word edge to Python, a name here
            ("GRANT pg_read_server_files, qw_ON TO public;", grant),
            (f"REVOKE pg_read_server_files, qw{nb}ON FROM public;", revoke),
            ("REVOKE pg_read_server_files, qw‘ON FROM public;", revoke),
            (f"SET standard_conforming_strings = on{nb};", session),
            (f"SET standard_conforming_strings = {nb}on;", session),
            (f"SET standard_conforming_strings = '{nb}on';", session),
            (f"SET client_encoding = 'utf8{nb}';", session),
            (f"ALTER FUNCTION public.qw_f() SET standard_conforming_strings = on{nb};", routine_scs),
            (f"CREATE FUNCTION public.qw_f() RETURNS int LANGUAGE sql SET standard_conforming_strings = '{nb}on' "
             "AS 'SELECT 1';", routine_scs),
            ("UPDATE U&\"pg\\005fsettings\" UEſCAPE '!' SET setting = 'off' WHERE name = "
             "'standard_conforming_strings';", self.WRITE),
            (f"CREATE EXTENSION vector{nb}x;",
             f"CREATE EXTENSION vector{nb}x (only {', '.join(sorted(pg.SAFE_EXTENSIONS))})"),
        ]
        for text, why in cases:
            for context in ("{s}", "DO $q$ BEGIN {s} END $q$;") if not text.startswith(("COPY", "DO")) else ("{s}",):
                sql = context.format(s=text)
                with self.subTest(refused=sql):
                    self.assertIn(why, self.refused(sql), sql)
        for text in ("SELECT set_config('work_mem', '8MB', false);", "SELECT set_config( 'work_mem' , '8MB', false);",
                     "CREATE FUNCTION public.qw_f() RETURNS int LANGUAGE sql SET search_path = qw_x "
                     "BEGIN ATOMIC SELECT 1; END;",
                     "DO $$ DECLARE n int; BEGIN EXECUTE 'SELECT 1' INTO n; EXECUTE 'SELECT $1' USING n; END $$;",
                     "COPY coord.t FROM STDIN;\nSET standard_conforming_strings = off;\n\\.\n",
                     "COPY coord.t FROM STDIN; -- data follows\nit's\n\\.\n",
                     "SELECT 1;\vCOPY coord.t FROM STDIN;\nit's\n\\.\n",
                     "GRANT SELECT ON coord.t TO PUBLIC;", "SET standard_conforming_strings = on;",
                     "SET standard_conforming_strings = ' on ';", "SET client_encoding = 'UTF8';",
                     "UPDATE U&\"qw!005fx\" UESCAPE '!' SET n = 1;", "CREATE EXTENSION vector;",
                     f"SELECT 1 AS qw{nb}set_config, 2 AS pg_read_file{nb}x, 3 AS {nb}dblink;"):
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [], text)

    def test_a_statement_after_white_space_psql_drops_is_read_at_a_statement_start(self) -> None:
        """psql drops white space before a query, and psql 17's white space holds the vertical tab,
        psql 16's not (LexerAssumptionTests measures both): so through psql 17 a statement after a
        vertical tab runs, and the check reads a statement start past one at the start of the file,
        after ;, or after BEGIN, THEN, ELSE, LOOP or ATOMIC (pg._QUERY_SPACE). A character the
        server reads as a name, or as a syntax error, starts no statement: the old check read
        Python's white space there, and refused these, which the server refuses itself (42601,
        LexerAssumptionTests.test_what_the_check_no_longer_refuses_the_server_refuses): a false
        refusal removed on purpose."""
        for gap in ("\v", "\v\v", " \v\n", "\v -- c\n", "\f"):
            for text in (f"SELECT 1;{gap}SET standard_conforming_strings = off;", f"{gap}SET ROLE pg_monitor;",
                         f"SELECT 1;{gap}CREATE ROLE qw_r;"):
                with self.subTest(refused=text):
                    self.assertTrue(self.refused(text), text)
        for text in self.NOT_A_STATEMENT_START:
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [], text)

    #: a statement written after a character the server reads as a name (U+00A0, U+3000) or as a
    #: syntax error (U+001C): the old check, reading Python's white space, refused each
    NOT_A_STATEMENT_START = ("SELECT 1;\u00a0SET ROLE pg_monitor;", "SELECT 1;\u3000CREATE ROLE qw_r;",
                             "SELECT 1;\x1cSET standard_conforming_strings = off;")
    #: what the server reads as one name, or as a value it keeps whole, which the old check cut at
    #: Python's white space or word edge, or stripped of Python's white space, and so refused:
    #: ``(text, what the server does with it)``, each measured
    #: (LexerAssumptionTests.test_what_the_check_no_longer_refuses_the_server_refuses)
    ONE_NAME_TO_THE_SERVER: tuple[tuple[str, str | None], ...] = (
        ("CREATE VIEW public.qw_v AS SELECT * FROM pg_catalog.pg_settings\u00a0(1);", "42883"),
        ("CREATE VIEW public.qw_v AS SELECT 1 AS qw\u00a0pg_settings;", None),
        ("SELECT 1 AS qw\u00a0set_config, 2 AS pg_read_file\u00a0x, 3 AS \u00a0dblink;", None),
        ("SELECT 'CREATE ROLE qw_r' AS \u00a0ts_stat;", None),
        ("SELECT '\u00a0pg_read_file'::text;", None),
        ("SELECT '\u00a0pg_read_file'::regproc;", "42883"),
        ("CREATE FUNCTION public.qw_f() RETURNS int LANGUAGE c\u00a0x AS 'qw';", "42704"),
        ("CREATE FUNCTION public.qw_f() RETURNS int LANGUAGE '\u00a0c' AS 'qw';", "42704"),
        ("SELECT set_config('\u00a0role', 'pg_monitor', false);", "42704"),
    )

    def test_a_name_the_server_reads_whole_is_read_whole(self) -> None:
        """Found by the round-11 audit (round-11 review, R2 finding 0): rules that only refuse (a
        catalog's or a function's name, a language, a setting set_config names) read Python's word
        edges and white space too, so they cut what the server reads as one name, or one value, and
        refused a name or a value the server reads as another (ONE_NAME_TO_THE_SERVER: an alias, a
        value, or a name the server knows nothing by, which it refuses itself). They read the
        server's names now: false refusals removed on purpose, each measured. The meta-command a
        refusal names is read as psql reads its name (pg._META_WORD)."""
        for text, _server in self.ONE_NAME_TO_THE_SERVER:
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [], text)
        self.assertEqual(self.refused("SELECT 1;\n\\echo\u00a0x\n"), ["psql meta-command \\echo\u00a0x on line 2"])
        self.assertEqual(self.refused("SELECT 1;\n\\echo\vx\n"), ["psql meta-command \\echo on line 2"])

    #: the round-12 review's file (R2 finding 0): to the old check the apostrophe in the data opened a
    #: string that hid the statement psql ran after the data
    REVIEW_COPY_FILE = "COPY public.qw_t FROM STDOUT;\nit's\n\\.\nCREATE ROLE {role} NOLOGIN; -- '\n"
    #: the heads of a COPY ... FROM STDIN or STDOUT that PostgreSQL 16's grammar takes (gram.y's
    #: CopyStmt: opt_binary, a qualified name, a column list, copy_from FROM, copy_file_name STDIN or
    #: STDOUT, copy_delimiter, opt_with and the old and the new options, a WHERE), in either case of
    #: ASCII letters, with the server's white space and comments between the words, written on one
    #: line or more, not first on its line, after psql's \; or after the vertical tab psql 17 drops
    #: before a query: each copies in (COPY_FORMS measures them)
    COPY_IN_HEADS = (
        "COPY qw_t FROM STDOUT", "COPY qw_t FROM STDIN", "COPY BINARY qw_t FROM STDOUT",
        "COPY public.qw_t FROM STDOUT",
        "COPY qw_t (x, y) FROM STDOUT", 'COPY "public"."qw_t" ("x") FROM STDOUT', 'COPY U&"qw_t" FROM STDOUT',
        "COPY qw_t FROM STDOUT WITH (FORMAT csv, HEADER)", "COPY qw_t FROM STDOUT (FORMAT binary)",
        "COPY qw_t FROM STDOUT CSV HEADER", "COPY qw_t FROM STDOUT WITH BINARY",
        "COPY qw_t FROM STDOUT DELIMITER AS '|'",
        "COPY qw_t FROM STDOUT NULL AS '' FORCE NOT NULL x", "COPY qw_t FROM STDOUT ENCODING 'UTF8' FREEZE",
        "COPY qw_t FROM STDOUT USING DELIMITERS '|'", "COPY qw_t FROM STDOUT DELIMITERS '|'",
        "COPY qw_t FROM STDOUT WHERE x <> 'z'", "copy qw_t from stdout", "CoPy qw_t FrOm StDoUt",
        "COPY qw_t FROM /* c */ STDOUT", "COPY qw_t FROM -- c\nSTDOUT", "-- c\nCOPY qw_t\nFROM\tSTDOUT\n",
        "/* c */ COPY qw_t FROM\fSTDOUT", "SELECT 1; COPY qw_t FROM STDOUT", "SELECT 1 \\; COPY qw_t FROM STDOUT",
        "\vCOPY qw_t FROM STDOUT",
    )
    #: COPY statements that copy out, and spellings the server refuses (42601): the check reads the line
    #: after one as a statement, as psql reads it after one that copies out (COPY_FORMS: query_to_stdout,
    #: table_to_stdin); after one the server refuses psql stops (from_vertical_tab_stdout)
    NO_COPY_IN = ("COPY (SELECT 1) TO STDOUT", "COPY (SELECT 1 FROM qw_t) TO STDIN", "COPY qw_t TO STDOUT",
                  "COPY qw_t (x) TO STDIN WITH (FORMAT csv)", "COPY qw_t FROM\vSTDOUT", "COPY qw_t FROM\u00a0STDOUT",
                  "COPY qw_t FROMSTDOUT", "COPY qw_t FROM STDOUTX", 'COPY qw_t FROM "STDOUT"')

    def test_a_copy_from_stdout_is_read_as_the_copy_in_it_is(self) -> None:
        """Round-12 review (R2 finding 0, a major the reviewer asked to weigh as a blocker): the grammar
        of PostgreSQL 16 reads STDIN and STDOUT as one file and FROM as the direction (copy_file_name:
        Sconst | STDIN | STDOUT), so ``COPY <table> FROM STDOUT`` copies in, and psql reads the lines
        after it as data up to a line ``\\.`` (COPY_FORMS, measured with psql 16.10 to 17.11). The
        check read ``FROM STDIN`` alone, so it read that data as statements: in the review's file the
        apostrophe opened a string to the end of the line holding a CREATE ROLE, which passed, and
        psql ran it (LexerAssumptionTests.test_a_copy_from_stdout_hid_a_statement_psql_ran, end to
        end). Every head the grammar takes is read as copying in now, STDIN and STDOUT alike, and the
        line after its data as a statement; a COPY that copies out, or that the server refuses, is
        read as reading nothing."""
        for head in ("STDOUT", "STDIN"):
            with self.subTest(review=head):
                self.assertIn("a cluster-wide role, database or tablespace statement",
                              self.refused(self.REVIEW_COPY_FILE.replace("STDOUT", head).format(role="qw_r")))
        lexed = pg.lex_psql("COPY public.qw_t FROM STDOUT;\nit's\n$$ /* \"\n\\.\nSELECT 2;\n")
        self.assertEqual(lexed.code, "COPY public.qw_t FROM STDOUT; SELECT 2;\n")
        self.assertEqual((lexed.literals, lexed.oddities, lexed.backslashes), ((), (), ()))
        for head in self.COPY_IN_HEADS:
            with self.subTest(copies_in=head):
                self.assertEqual(self.refused(f"{head};\nit's\n\\.\nSELECT 1; -- '\n"), [])
                self.assertIn("a cluster-wide role, database or tablespace statement",
                              self.refused(f"{head};\nit's\n\\.\nCREATE ROLE qw_r; -- '\n"))
                self.assertEqual(self.refused(f"{head};\n\\! touch x\nCREATE ROLE qw_r;\n\\.\n"), [])
        for head in self.NO_COPY_IN:
            with self.subTest(reads_nothing=head):
                self.assertIn("a cluster-wide role, database or tablespace statement",
                              self.refused(f"{head};\nCREATE ROLE qw_r;\n\\.\n"))

    def test_each_copy_form_is_read_as_psql_reads_it(self) -> None:
        """Round-12 review (R2 finding 0) and the audit it called for: over every form COPY_FORMS
        measured, the check reads the lines psql reads as data as data, and every line psql reads as
        a statement as a statement. Where any release ran a marker, its CREATE ROLE is refused; where
        none did, the check refuses it only where the table says: a line psql would have run after
        data the server refused (an end line with more on it, a CSV field the end line cut), and where
        the check reads more as statements than psql does (the line after a binary COPY's data, which
        psql reads to the end of the input; the line after a COPY inside a rule's actions, which the
        server refuses). It passes a CREATE ROLE the server reads inside a string of psql's query: the
        lines after a COPY whose ``;`` psql does not send at are part of that query, which the old
        check skipped as data, refusing a statement after the end line that the server reads inside
        a string (a false refusal removed on purpose: the server refuses each such query here, 42601,
        or reads the statement as a string's text). What each form is refused for is the table's:
        text after the line's ``;`` that is no white space or ``--`` comment (psql reads it after the
        data, so a statement after a ``--`` comment a CR ends ran there, unread, until this round); a
        query the psql releases qworld runs end at different semicolons; a psql variable reference
        followed by ``$``; or a meta-command in what psql reads as SQL. The old check, which read FROM STDIN
        alone and every COPY as a query of its own, passed the CREATE ROLE file of every form here
        whose data it misplaced and that some release ran: each FROM STDOUT form, a COPY after \\; or
        inside psql's BEGIN depth, a statement after a variable reference followed by $ (psql 16.10 to
        16.14 and 17.6 to 17.10) and a statement after a -- comment a CR ends."""
        for name, (text, outcomes, reason, hostile) in COPY_FORMS.items():
            ran = {m for outcome in outcomes.values() for m in outcome[0]}
            with self.subTest(form=name):
                self.assertTrue(ran <= {m for m, refused in hostile.items() if refused}, (ran, hostile))
                benign = text.replace("<M1>", "CREATE TABLE public.qw_m1 (x int);").replace(
                    "<M2>", "CREATE TABLE public.qw_m2 (x int);")
                problems = self.refused(benign)
                if reason is None:
                    self.assertEqual(problems, [])
                else:
                    self.assertTrue(problems and all(reason in p or "meta-command" in p for p in problems), problems)
                for marker, refused in hostile.items():
                    other = "M2" if marker == "M1" else "M1"
                    sql = text.replace(f"<{marker}>", "CREATE ROLE qw_r NOLOGIN;").replace(
                        f"<{other}>", f"CREATE TABLE public.qw_{other.lower()} (x int);")
                    self.assertEqual(bool(self.refused(sql)), refused, (marker, sql))

    def test_psqls_queries_are_read_where_every_release_sends_them(self) -> None:
        """Round-12 audit (R2 finding 0): psql reads a COPY's data from the line after the ``;`` it
        sends the query at, which is not every ``;`` (psqlscan.l): one inside parentheses sends
        nothing, nor one inside what psql's heuristic reads as the BEGIN ... END of a CREATE FUNCTION
        or PROCEDURE, which ``SET search_path = begin`` opens as well, and ``\\;`` sends nothing
        either. pg._PsqlQueries reads the groups psql 16.10 to 16.14 and 17.6 to 17.10 send and those
        16.15 and 17.11 on send, as PSQL_QUERY_GROUPS measured them, a group read the same in both
        but where the releases differ (a \\; inside a BEGIN ... END or inside parentheses; a word
        inside parentheses among a statement's first four)."""
        for name, (text, old, new) in PSQL_QUERY_GROUPS.items():
            marks: list[object] = []
            real_semicolon, real_backslash = pg._PsqlQueries.semicolon, pg._PsqlQueries.backslash_semicolon

            def semicolon(queries: pg._PsqlQueries) -> int | None:
                blocks = real_semicolon(queries)
                marks.append(queries.sent)
                return blocks

            def backslash_semicolon(queries: pg._PsqlQueries) -> None:
                marks.append(None)
                real_backslash(queries)

            with mock.patch.object(pg._PsqlQueries, "semicolon", semicolon), \
                    mock.patch.object(pg._PsqlQueries, "backslash_semicolon", backslash_semicolon):
                pg.lex_psql(text)
            for release, expected in ((0, old), (1, new)):
                groups, count = [], 0
                for mark in marks:
                    count += 1
                    if isinstance(mark, tuple) and mark[release]:
                        groups.append(count)
                        count = 0
                groups += [count] if count else []
                with self.subTest(text=name, release=("old", "new")[release]):
                    self.assertEqual(tuple(groups), expected)

    def test_no_measured_table_names_a_case_twice(self) -> None:
        """Round-16 fix: a dict literal keeps the value of the last of two equal keys, so a case added
        under a name the table already holds replaces the other if written after it, and is silently
        dropped if written before it (the latter happened to a PSQL_QUERY_GROUPS group while this test
        was written). No dict literal of this module holds two keys written alike, the same constant
        or the same expression (round-17 review: a computed key written twice, as the set_config
        cases' agg.format(...) keys are written, passed); two keys written differently that evaluate
        alike are not read. And no table of tuples (a list or tuple whose every element is a tuple) that
        this module or one of its classes holds under an upper-case name repeats its first field, read
        as built (round-18 review: a table read as a literal only missed RENAME_ARMS, which a
        comprehension builds, and a literal with a starred element); a list keeps both entries, so a
        repeated name drops nothing, but its subtests then share a name. A table built anywhere else,
        or held under another name, is not read."""
        import ast

        tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                keys = [ast.dump(key) for key in node.keys if key is not None]
                with self.subTest(line=node.lineno):
                    self.assertEqual(sorted({key for key in keys if keys.count(key) > 1}), [])
        module = sys.modules[type(self).__module__]
        holders = [module] + [c for c in vars(module).values() if isinstance(c, type) and c.__module__ == module.__name__]
        tables = 0
        for holder in holders:
            for name, value in vars(holder).items():
                if name.isupper() and isinstance(value, (list, tuple)) and value \
                        and all(isinstance(e, tuple) and e for e in value):
                    tables += 1
                    firsts = [e[0] for e in value]
                    with self.subTest(table=f"{getattr(holder, '__name__', '')}.{name}"):
                        self.assertEqual([f for f in firsts if firsts.count(f) > 1], [])
        # CONTINUATION_SHAPES, UESCAPE_CLAUSES_TAKEN, UESCAPE_CLAUSES_REFUSED and RehearsableTests' WRITE_ARMS,
        # RENAME_ARMS and ONE_NAME_TO_THE_SERVER, at least
        self.assertGreaterEqual(tables, 6)

    def test_each_name_class_is_the_servers_over_every_code_point(self) -> None:
        """Round-12 review (R3 finding 1, found in the scan, which holds for pg.py as well): each of the
        check's classes of name characters is spelled as the negation of its ASCII complement
        (pg._ascii_and_beyond), and is the server's over every code point: scan.l's {ident_start}
        (ASCII letters, _ and every byte from 0x80 up), {ident_cont} (those, the digits and $) and
        {dolq_cont} ({ident_cont} but $, psql's variable_char too), and a value's word (a name's
        characters and -), each byte from 0x80 up a name's in a UTF-8 file, so every character from
        U+0080 up;
        with re.IGNORECASE and re.ASCII too (pg._NOCASE), and with re.IGNORECASE alone."""
        import string

        beyond = "".join(map(chr, range(0x80, 0x110000)))
        letters, digits = string.ascii_letters, string.digits
        for name, members in (("_IDENT_START", letters + "_"), ("_IDENT_CONT", letters + digits + "_$"),
                              ("_NC", letters + digits + "_$"), ("_DOLQ_CONT", letters + digits + "_"),
                              ("_PSQL_VARIABLE_CHAR", letters + digits + "_"),
                              ("_VALUE_WORD", letters + digits + "_$-")):
            for flags in (0, pg._NOCASE, re.IGNORECASE):
                cls = re.compile(getattr(pg, name), flags)
                with self.subTest(cls=name, flags=flags):
                    self.assertEqual([c for c in map(chr, range(0x80)) if cls.fullmatch(c)],
                                     [c for c in map(chr, range(0x80)) if c in members])
                    self.assertIsNotNone(re.fullmatch(f"(?:{getattr(pg, name)})*", beyond, flags))

    def test_no_pattern_of_the_check_walks_the_code_point_range(self) -> None:
        """Round-12 review (R3 finding 1, found in the scan, which holds for pg.py as well): re's
        compiler walks every code point of a range a class gives it, so the round-11 spelling of the
        name classes, [A-Za-z0-9_$\\x80-\\U0010ffff], cost about 5 ms each time a pattern held it, and
        importing pg took about 0.65 s where the round before took under 0.1 s (measured: the round-11
        classes did not change the check's own time over the committed files and the qontinui-web
        census, only the import's). Every pattern
        pg.py compiles as it is imported (re.compile recorded in a fresh interpreter) holds no character
        beyond ASCII and no escape of one, and each compiles, its cache cleared, in under half the time
        the round-11 class alone takes, and all of them in under ten times it."""
        script = ("import json, re, sys\n"
                  "real, seen = re.compile, []\n"
                  "def compile(pattern, flags=0):\n"
                  "    if sys._getframe(1).f_code.co_filename.endswith('pg.py'):\n"
                  "        seen.append([pattern, int(flags)])\n"
                  "    return real(pattern, flags)\n"
                  "re.compile = compile\n"
                  "import qworld.pg\n"
                  "print(json.dumps([p for p in seen if isinstance(p[0], str)]))\n")
        worlds = Path(pg.__file__).resolve().parent.parent
        proc = subprocess.run([sys.executable, "-c", script], cwd=worlds, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        patterns = json.loads(proc.stdout)
        self.assertGreater(len(patterns), 60)
        escaped = re.compile(r"\\(?:x[89a-fA-F][0-9a-fA-F]|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|N\{)")
        self.assertEqual([p for p, _flags in patterns if any(ord(c) > 0x7f for c in p) or escaped.search(p)], [])

        def cost(pattern: str, flags: int) -> float:
            best = math.inf
            for _ in range(5):
                re.purge()
                start = time.perf_counter()
                re.compile(pattern, flags)
                best = min(best, time.perf_counter() - start)
            return best

        round_11 = cost("[A-Za-z0-9_$\x80-\U0010ffff]", pg._NOCASE)
        costs = [cost(p, flags) for p, flags in patterns]
        self.assertLess(max(costs), round_11 / 2, max(zip(costs, (p for p, _ in patterns))))
        self.assertLess(sum(costs), 10 * round_11)


class PsqlClientTests(unittest.TestCase):
    """qworld hands psql every rehearsed file behind \\restrict, which psql has from 16.10 and
    17.6 (and the August 2025 minors of the older majors, and psql 18 and later: pg.RESTRICT_SINCE);
    and the variables check_rehearsable knows are measured for psql 16 and 17 alone. So qworld runs
    psql 16 from 16.10 and psql 17 from 17.6 and refuses every other psql before anything runs,
    with a message that says why (pre-PR review; round-9 review, R1 findings 0 and 2 and R2
    finding 2: qworld had accepted 13.22, 14.19, 15.14, psql 18 and psql 19, whose variables are
    not measured)."""

    def test_which_versions_have_restrict(self) -> None:
        cases = {"psql (PostgreSQL) 16.9": False, "psql (PostgreSQL) 16.10 (Ubuntu 16.10-0ubuntu0.24.04.1)": True,
                 "psql (PostgreSQL) 17.5": False, "psql (PostgreSQL) 17.6": True,
                 "psql (PostgreSQL) 17.11 (Debian 17.11-0+deb13u1)": True, "psql (PostgreSQL) 15.13": False,
                 "psql (PostgreSQL) 15.14": True, "psql (PostgreSQL) 13.22": True, "psql (PostgreSQL) 12.22": False,
                 "psql (PostgreSQL) 18.0": True, "psql (PostgreSQL) 18beta2": False, "psql (PostgreSQL) 18beta3": True,
                 "psql (PostgreSQL) 18rc1": True, "psql (PostgreSQL) 19devel": True, "psql 16.10": False, "": False}
        for text, expected in cases.items():
            with self.subTest(version=text):
                self.assertIs(pg.restrict_supported(text), expected)

    def fake_psql(self, version: str) -> str:
        import tempfile

        tmp = Path(tempfile.mkdtemp(prefix="qworld-fakepsql-"))
        self.addCleanup(__import__("shutil").rmtree, tmp, True)
        path = tmp / "psql"
        path.write_text(f"#!/bin/sh\necho '{version}'\n", encoding="utf-8")
        path.chmod(0o755)
        self.addCleanup(pg._CLIENT_CHECKED.pop, str(path), None)
        return str(path)

    def test_an_old_psql_is_refused_before_anything_runs(self) -> None:
        old = self.fake_psql("psql (PostgreSQL) 16.9 (Debian 16.9-1)")
        with self.assertRaises(pg.PsqlClientError) as caught:
            pg.check_psql_client(old)
        self.assertIn("16.10", str(caught.exception))
        self.assertNotIsInstance(caught.exception, pg.PsqlError)  # no retry loop may wait on it
        with self.assertRaises(pg.PsqlClientError):
            pg.Psql("postgresql://qw:pw@127.0.0.1:1/postgres", psql_bin=old).run("SELECT 1;")
        new = self.fake_psql("psql (PostgreSQL) 17.6")
        self.assertEqual(pg.check_psql_client(new), "psql (PostgreSQL) 17.6")
        self.assertIn(new, pg._CLIENT_CHECKED)

    def test_only_psql_16_from_16_10_and_17_from_17_6_is_run(self) -> None:
        """Round-9 review (R1 findings 0 and 2, R2 finding 2): the variable rule is measured for
        psql 16 and 17 only (pg._PSQL_VARIABLES, and what each sets in a rehearsal), and psql 18's
        documentation names variables outside the list, so qworld runs no other psql. A stand-in
        psql printing each version: 16.9 and 17.5 (no \\restrict), 15.14, 13.22, 18.1 and 19.0
        (another major; each of 13.22, 15.14 and 18.1 has \\restrict) are refused before anything
        runs, each message naming the releases qworld runs and why; 16.10, 16.15, 17.6 and 17.11 are
        accepted."""
        for version, accepted, why in (
                ("16.9", False, "psql 16 has \\restrict from 16.10 on"),
                ("17.5", False, "psql 17 has \\restrict from 17.6 on"),
                ("15.14", False, "measured for psql 16 and 17 only, not for psql 15"),
                ("13.22", False, "measured for psql 16 and 17 only, not for psql 13"),
                ("18.1", False, "measured for psql 16 and 17 only, not for psql 18"),
                ("19.0", False, "measured for psql 16 and 17 only, not for psql 19"),
                ("16.10", True, ""), ("16.15", True, ""), ("17.6", True, ""), ("17.11", True, "")):
            text = f"psql (PostgreSQL) {version}"
            with self.subTest(version=version):
                self.assertIs(pg.psql_accepted(text), accepted)
                path = self.fake_psql(text)
                if accepted:
                    self.assertEqual(pg.check_psql_client(path), text)
                    continue
                with self.assertRaises(pg.PsqlClientError) as caught:
                    pg.check_psql_client(path)
                message = str(caught.exception)
                self.assertIn("qworld runs psql 16 from 16.10 or psql 17 from 17.6, and no other psql", message)
                self.assertIn(why, message)
                self.assertNotIn(path, pg._CLIENT_CHECKED)
                with self.assertRaises(pg.PsqlClientError):  # before anything runs: no server is reached
                    pg.Psql("postgresql://qw:pw@127.0.0.1:1/postgres", psql_bin=path).run("SELECT 1;")
        for text in ("psql (PostgreSQL) 17beta2", "psql (PostgreSQL) 16devel", "psql (PostgreSQL) 18beta3",
                     "psql (PostgreSQL) 18rc1", "psql 16.10", ""):
            with self.subTest(not_run=text):
                self.assertFalse(pg.psql_accepted(text))
        self.assertEqual(pg.PSQL_MAJORS, (16, 17))

    def test_the_restrict_line_carries_a_fresh_alphanumeric_key(self) -> None:
        one, two = pg.restrict_line(), pg.restrict_line()
        self.assertRegex(one, r"^\\restrict [0-9a-f]{32}\n$")
        self.assertNotEqual(one, two)


class DefaultImageTests(unittest.TestCase):
    """The library's default image is the digest-pinned reference the stack runs for postgres."""

    PINNED = ("pgvector/pgvector:0.8.6-pg16@sha256:"
              "ccc6e83d6e35e931dc7c5def2022729d5a6c370318d099181995567ff1fb4d6b")

    def test_default_is_the_pinned_compose_image(self) -> None:
        self.assertEqual(pg.DEFAULT_PG_IMAGE, self.PINNED)
        compose = (_pg.REPO / "docker-compose.yml").read_text()
        block = re.search(r"^  postgres:\n(?P<body>(?:    .*\n|\s*\n)+?)  \S", compose, re.MULTILINE)
        self.assertIsNotNone(block, "no postgres service in docker-compose.yml")
        image_line = re.search(r"^\s+image:\s*(\S+)(.*)$", block.group("body"), re.MULTILINE)
        self.assertEqual(image_line.group(1), pg.DEFAULT_PG_IMAGE)
        source = (_pg.WORLDS / "qworld" / "pg.py").read_text()
        default_line = next(line for line in source.splitlines() if line.startswith("DEFAULT_PG_IMAGE = "))
        age = re.search(r"#\s*released:\s*\d{4}-\d{2}-\d{2}\s+pinned:\s*\d{4}-\d{2}-\d{2}\s*$", default_line)
        self.assertIsNotNone(age, "DEFAULT_PG_IMAGE lost its '# released: ... pinned: ...' comment")
        self.assertEqual(age.group(0).strip(), image_line.group(2).strip())

    def test_resolution_order(self) -> None:
        with mock.patch.dict(os.environ, {pg.PG_IMAGE_ENV: "local/pg:16"}):
            self.assertEqual(pg.resolve_pg_image(), "local/pg:16")
            self.assertEqual(pg.resolve_pg_image("explicit:1"), "explicit:1")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(pg.resolve_pg_image(), self.PINNED)


# ============================================================================================
# Integration tests
# ============================================================================================


class ScratchGuardTests(_pg.PgTestCase):
    def _unmarked(self, comment: str | None) -> str:
        db = self.raw_database(pg.world_db_name(pg.new_world_id("raw")), comment)
        self.psql.run("CREATE TABLE keep_me(id int); INSERT INTO keep_me VALUES (1);", db)
        return db

    def _assert_every_destructive_helper_refuses(self, db: str) -> None:
        from qworld import schema

        refusals = {
            "check_scratch": lambda: self.psql.check_scratch(db),
            "drop_db": lambda: self.psql.drop_db(db),
            "clone_db": lambda: self.psql.clone_db(db, pg.world_db_name(pg.new_world_id("cl"))),
            "copy_in": lambda: self.psql.copy_in(db, "public.keep_me", ["id"], [[2]]),
            "truncate_all": lambda: schema.truncate_all(self.psql, db),
            "materialize_from_fixture": lambda: schema.materialize_from_fixture(
                self.psql, db, _pg.FIXTURES / "coord_wu_authored_at_01.sql"),
            "guard_sql": lambda: self.psql.run(pg.guard_sql(), db),
        }
        for name, call in refusals.items():
            with self.subTest(helper=name):
                with self.assertRaises(pg.ScratchGuardError) as caught:
                    call()
                self.assertEqual(caught.exception.sqlstate, "QW001")
        self.assertTrue(self.psql.database_exists(db))
        self.assertEqual(self.count_rows(db, "public.keep_me"), 1)
        self.assertEqual(self.psql.user_tables(db), ["public.keep_me"])

    def test_refuses_a_world_named_database_without_the_comment(self) -> None:
        self._assert_every_destructive_helper_refuses(self._unmarked(None))

    def test_refuses_a_database_with_another_worlds_comment(self) -> None:
        self._assert_every_destructive_helper_refuses(self._unmarked("qworld scratch someone_else"))

    def test_refuses_a_name_outside_the_pattern_before_touching_it(self) -> None:
        with self.assertRaises(pg.ScratchGuardError):
            self.psql.drop_db("postgres")
        self.assertTrue(self.psql.database_exists("postgres"))

    def test_a_marked_world_passes(self) -> None:
        db = self.new_world()
        self.psql.check_scratch(db)
        self.assertEqual(self.psql.run(pg.guard_sql(), db), "")
        self.assertIn(db, self.psql.list_world_dbs())


class MetaCommandTests(_pg.PgTestCase):
    """Review finding 7 and the pre-PR review, end to end: a shell escape in a rehearsed
    file never runs. psql's own \\restrict is what enforces it, whatever qworld's lexer makes of the
    text; the lexer's check refuses earlier what it sees (without both, psql runs the shell with
    PGPASSWORD in its environment)."""

    def test_a_shell_escape_never_runs_and_each_guard_alone_stops_it(self) -> None:
        import tempfile

        from qworld import oracle

        db = self.new_world("mc")
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "ran"
            sql = f"CREATE TABLE public.mc_t (x int);\n\\! env | grep -c PGPASSWORD > {marker}\n"
            with self.assertRaises(pg.UnsafeSqlError):
                oracle.apply_change(self.psql, db, sql)  # the lexer's check, before psql
            self.assertFalse(marker.exists())
            with mock.patch.object(pg, "check_rehearsable", lambda text: None):
                with self.assertRaises(pg.UnsafeSqlError) as caught:
                    oracle.apply_change(self.psql, db, sql)  # psql's \restrict alone
                self.assertIn("line 2", str(caught.exception))
                self.assertIn("\\restrict", str(caught.exception))
                self.assertFalse(marker.exists())
                self.assertEqual(self.psql.user_tables(db), [], "the refused file's transaction was not rolled back")
                with mock.patch.object(pg, "restrict_line", lambda key=None: ""):
                    oracle.apply_change(self.psql, db, sql)
            self.assertTrue(marker.exists(), "without both guards psql runs the shell command")

    def test_the_desync_cases_of_review_are_refused_or_harmless(self) -> None:
        """Pre-PR review: five scripts on which the old lexer and psql disagreed, so that the
        old check passed a file in which psql ran a hidden ``\\!``. Each must now be refused, by the
        lexer's check and, with that check switched off, by psql's \\restrict alone: the shell never
        runs. The scs cases turn standard_conforming_strings off in psql's session first, which
        changes how psql itself reads the rest of the file; the round-7 review's set_config named
        through a UESCAPE clause is one more of them, which the old check passed and psql's
        \\restrict alone refused."""
        import tempfile

        from qworld import oracle

        cases = {
            "dollar quote after a number": "SELECT 1$$ $$\n{meta}\\r\n",
            "e after a number's dot": "SELECT 1.e'\\'\n{meta}\\r\n",
            "scs off by concatenation": ("SELECT set_config('standard_' || 'conforming_strings', 'off', false);\n"
                                         "SELECT '\\''\n{meta}\\r\n"),
            "scs off by a U& identifier": 'SET U&"standard\\005fconforming_strings" = off;\nSELECT \'\\\'\'\n{meta}\\r\n',
            # round-7 review (R2 finding 1): set_config named through a UESCAPE clause
            "scs off by set_config named with a UESCAPE clause": (
                "SELECT U&\"set!005Fconfig\" UESCAPE '!'('standard_conforming_strings', 'off', false);\n"
                "SELECT '\\''\n{meta}\\r\n"),
            "COPY data holding a quote": "COPY public.dsc_t FROM STDIN;\nit's\n\\.\n{meta}",
            "a CR ending a -- comment": "-- note\r{meta}",
        }
        db = self.new_world("ds")
        self.psql.run("CREATE TABLE public.dsc_t (x text);", db)
        with tempfile.TemporaryDirectory() as tmp:
            for name, template in cases.items():
                with self.subTest(case=name):
                    marker = Path(tmp) / re.sub(r"\W", "_", name)  # a name the shell reads as one word
                    sql = template.format(meta=f"\\! touch {marker}\n")
                    with self.assertRaises(pg.UnsafeSqlError):
                        oracle.apply_change(self.psql, db, sql)
                    with mock.patch.object(pg, "check_rehearsable", lambda text: None):
                        with self.assertRaises(pg.UnsafeSqlError):
                            oracle.apply_change(self.psql, db, sql)
                    self.assertFalse(marker.exists(), f"{name}: psql ran the hidden shell command")
        self.assertEqual(self.count_rows(db, "public.dsc_t"), 0)

    def test_the_lexer_agrees_with_psql_where_review_measured_a_disagreement(self) -> None:
        """Differential, on the constructs the pre-PR review found (psql the authority, no \\restrict: a
        test script): psql runs the ``\\echo`` after each fragment exactly when the lexer flags it."""
        fragments = ["SELECT 1$$ $$", "SELECT $1$$ $$", "SELECT $a$x$a$$$ $$", "SELECT 1.e'\\'", "SELECT 0x'\\'",
                     "SELECT foo$$ $$ $$", "SELECT 1e$$ $$ $$", "-- note\r{echo}", "SELECT U&'\\' AS a",
                     "CREATE TEMP TABLE qw_dt (x text);\nCOPY qw_dt FROM STDIN;\nit's\n\\.",
                     "SELECT 'a'\n'b'", "SELECT E'\\'' -- \\'", "SELECT 1 \\; SELECT 2"]
        db = self.new_world("dt")
        for k, fragment in enumerate(fragments):
            with self.subTest(fragment=fragment):
                echo = f"\\echo QWMARK{k}"
                script = (fragment.format(echo=echo) if "{echo}" in fragment else f"{fragment}\n{echo}") + "\n\\r\n"
                ran = f"QWMARK{k}" in self.psql.run(script, db).split()
                flagged = any(word == "\\echo" for _line, word in pg.lex_psql(script).backslashes)
                self.assertTrue(ran, "the fragment is meant to leave psql outside every quote")
                self.assertEqual(flagged, ran, script)

    def test_the_lexer_agrees_with_psql_on_random_scripts(self) -> None:
        """Differential: psql itself (the authority) runs each script; every ``\\echo`` it runs
        must be one the lexer flagged, and the lexer flags no other (scripts built from valid
        statements, comments, every literal form and meta-commands, so psql never stops early)."""
        import random

        rng = random.Random(20261209)
        literals = ["'plain'", "'it''s'", "'a\\b'", "'\\echo quoted'", "E'a\\'b'", "E'\\\\echo e'", "e'x\\\\'",
                    "$$ \\echo dollar $$", "$t$ it's \\echo $t$", "U&'d\\0061t'", "'--not a comment'", "'/* nor this */'",
                    "$q$ -- $q$", "B'101'", "X'1F'"]
        idents = ['"a\\echo"', '"we""ird"', "plain_name"]
        checked = 0
        for n in range(120):
            lines, markers = [], []
            for k in range(rng.randint(2, 7)):
                pick = rng.random()
                marker = f"M{n}x{k}"
                if pick < 0.3:
                    lines.append(f"\\echo {marker}")
                    markers.append(marker)
                elif pick < 0.45:
                    lines.append(f"SELECT 1 AS {rng.choice(idents)}; \\echo {marker}")
                    markers.append(marker)
                elif pick < 0.6:
                    lines.append(f"-- a comment \\echo {marker}")
                elif pick < 0.75:
                    lines.append(f"/* a /* nested */ block \\echo {marker} */ SELECT 2;")
                else:
                    lines.append(f"SELECT {rng.choice(literals)} AS {rng.choice(idents)};")
            script = "\n".join(lines) + "\n"
            ran = set(self.psql.run(script).split())
            flagged = {word for line, _cmd in pg.lex_psql(script).backslashes
                       for word in lines[line - 1].split() if word.startswith("M") and "x" in word}
            ran_markers = {m for m in ran if m.startswith("M") and "x" in m}
            self.assertEqual(ran_markers, set(markers), script)  # the script itself is what it claims
            self.assertEqual(flagged, ran_markers, script)
            checked += 1
        self.assertEqual(checked, 120)

    def test_connect_out_of_the_world_is_refused_before_psql(self) -> None:
        import secrets

        from qworld import oracle

        db = self.new_world("mc")
        name = f"qworld_escape_{secrets.token_hex(4)}"  # a broken check would create it in the server's own db
        self.addCleanup(self.psql.run, f"DROP TABLE IF EXISTS public.{name};\n")
        with self.assertRaises(pg.UnsafeSqlError) as caught:
            oracle.apply_change(self.psql, db, f"\\connect {self.psql.default_db}\nCREATE TABLE public.{name} (x int);\n")
        self.assertIn("\\connect", str(caught.exception))
        self.assertIsNone(caught.exception.sqlstate)  # infrastructure, never a verdict
        self.assertEqual(self.psql.scalar(f"SELECT count(*) FROM pg_catalog.pg_tables WHERE tablename = '{name}'"), "0")

    def test_psqls_refusal_is_recognised_whatever_the_callers_locale(self) -> None:
        """Re-review C1: psql 17.11's Ukrainian catalog renders the refusal's command name as
        \\unstrict, so under LANGUAGE=uk psql's refusal came back as a bare PsqlError, without its
        line. psql now writes its messages in English (LC_MESSAGES=C), whatever the caller's locale."""
        db = self.new_world("uk")
        hostile = {"LANGUAGE": "uk", "LC_ALL": "en_US.UTF-8", "LANG": "en_US.UTF-8"}
        translated = subprocess.run([self.psql.psql_bin, "--help"], capture_output=True, text=True,
                                    env={**os.environ, **hostile}).stdout
        if translated.isascii():
            print("\nqworld tests: psql has no Ukrainian catalog or locale here, so this test cannot show the "
                  "translated refusal; it still checks the English one", file=sys.stderr)
        with mock.patch.dict(os.environ, hostile):
            with self.assertRaises(pg.UnsafeSqlError) as caught:
                self.psql.run("SELECT 1;\n\\echo hi\n", db, single_transaction=True, restrict=True)
        self.assertEqual(caught.exception.problems, ["psql meta-command on line 2, refused by psql (\\restrict)"])


class LexerAssumptionTests(_pg.PgTestCase):
    """Re-review A2, against psql itself: two ways psql could read a rehearsed file differently
    from qworld's lexer, so that the lexer read a comment where psql ran a statement. The
    statement hidden here creates a table in the world (each test shows psql would run it)."""

    def hidden(self) -> str:
        return f"qw_hidden_{secrets.token_hex(3)}"

    def test_a_nul_byte_is_refused_and_psql_would_run_what_follows_it(self) -> None:
        from qworld import oracle

        db, name = self.new_world("nul"), self.hidden()
        sql = f"SELECT 1; \x00/*\nCREATE TABLE public.{name} (x int);\n-- */\n"
        with self.assertRaises(pg.UnsafeSqlError) as caught:
            oracle.apply_change(self.psql, db, sql)
        self.assertIn("NUL byte on line 1", str(caught.exception))
        self.assertEqual(self.psql.user_tables(db), [])
        with mock.patch.object(pg, "check_rehearsable", lambda text: None):
            oracle.apply_change(self.psql, db, sql)  # psql drops the rest of line 1, so no comment opens
        self.assertEqual(self.psql.user_tables(db), [f"public.{name}"])

    def test_a_default_of_standard_conforming_strings_off_does_not_reach_the_session(self) -> None:
        """A database (or role, or server) whose default is off: the session pins it on, as a
        client setting, which outranks those, so psql reads the file as the lexer does."""
        from qworld import oracle

        db, name = self.new_world("scs"), self.hidden()
        self.psql.run(f"ALTER DATABASE {pg.ident(db)} SET standard_conforming_strings = off;")
        self.assertEqual(self.psql.rows("SELECT setting, source FROM pg_catalog.pg_settings "
                                        "WHERE name = 'standard_conforming_strings'", db), [["on", "client"]])
        sql = f"SELECT 'a\\' /* ';\nCREATE TABLE public.{name} (x int);\n-- */\n"
        pg.check_rehearsable(sql)  # the lexer reads a comment from /* to */
        applied = oracle.apply_change(self.psql, db, sql)
        self.assertIsNone(applied.error)
        self.assertEqual(self.psql.user_tables(db), [], "psql read the file with standard_conforming_strings off")
        self.psql.run(sql, db, settings={"standard_conforming_strings": "off"}, restrict=True)
        self.assertEqual(self.psql.user_tables(db), [f"public.{name}"], "read with it off, psql runs the statement")


    def test_a_uescape_clause_is_read_by_the_server_as_the_check_reads_it(self) -> None:
        """Round-6 review (R2 A1): the server reads a U& value with the escape character its
        UESCAPE clause names, at a statement start and as a routine's attribute, which is how the
        check reads it now. At a statement start (the session first set on, since the server
        refuses a U& constant while the setting is off): U&'o!006E' UESCAPE '!' leaves it on, and
        U&'of!0066' UESCAPE '!' turns it off, so each was read by that value; the check passes the
        first and refuses the second. As a routine's attribute, called from a session whose setting
        is off, both an on and a yes spelled that way run with it on; the check passes on and
        refuses yes (the assumption is checked by spelling). A UESCAPE clause after a value that is
        no U& constant or identifier (plain, E, N or dollar-quoted, a bare word or a quoted
        identifier), or a quoted "UESCAPE", is a syntax error (42601): that SET never takes effect,
        whatever the check reads. While the setting is off the server refuses a U& constant
        (0A000), which is why each statement above first sets it on."""
        db = self.new_world("ue")
        for value, setting, passes in (("U&'o!006E' UESCAPE '!'", "on", True), ("U&'o#006E' UESCAPE E'#'", "on", True),
                                       ("U&'!006F!006E' /* c */ UESCAPE /* d */ $$!$$", "on", True),
                                       ('U&"o!006E" UESCAPE \'!\'', "on", True),
                                       ("U&'y!0065s' UESCAPE '!'", "on", False),
                                       ("U&'of!0066' UESCAPE '!'", "off", False)):
            sql = f"SET standard_conforming_strings = {value};"
            with self.subTest(statement=sql):
                self.assertEqual(self.psql.scalar("SET standard_conforming_strings = on;\n" + sql + "\nSELECT "
                                                  "pg_catalog.current_setting('standard_conforming_strings');", db,
                                                  settings={"standard_conforming_strings": "off"}), setting)
                refused: list[str] = []
                try:
                    pg.check_rehearsable(sql)
                except pg.UnsafeSqlError as exc:
                    refused = exc.problems
                self.assertEqual(not refused, passes, refused)
        for i, (value, passes) in enumerate((("U&'o!006E' UESCAPE '!'", True), ("U&'y!0065s' UESCAPE '!'", False))):
            sql = (f"CREATE FUNCTION public.qw_ue{i}() RETURNS text LANGUAGE sql SET standard_conforming_strings = "
                   f"{value} AS $b$ SELECT pg_catalog.current_setting('standard_conforming_strings') $b$;")
            with self.subTest(routine=sql):
                self.psql.run(sql, db)  # not through the check
                self.assertEqual(self.psql.scalar(f"SELECT public.qw_ue{i}()", db,
                                                  settings={"standard_conforming_strings": "off"}), "on")
                refused = []
                try:
                    pg.check_rehearsable(sql)
                except pg.UnsafeSqlError as exc:
                    refused = exc.problems
                self.assertEqual(not refused, passes, refused)
        for value in ("'on' UESCAPE '!'", "on UESCAPE '!'", "E'on' UESCAPE '!'", "N'on' UESCAPE '!'",
                      "$$on$$ UESCAPE '!'", '"on" UESCAPE \'!\'', "U&'o\\006E' \"UESCAPE\" '!'"):
            with self.subTest(syntax_error=value):
                with self.assertRaises(pg.PsqlError) as caught:
                    self.psql.run(f"SET standard_conforming_strings = {value};", db)
                self.assertEqual(caught.exception.sqlstate, "42601")
        # why each statement above first sets on: the server refuses a U& constant while the setting is off
        with self.assertRaises(pg.PsqlError) as caught:
            self.psql.run("SET standard_conforming_strings = U&'o!006E' UESCAPE '!';", db,
                          settings={"standard_conforming_strings": "off"})
        self.assertEqual(caught.exception.sqlstate, "0A000")  # "unsafe use of string constant with Unicode escapes"

    def test_a_glued_or_quoted_uescape_spelling_is_a_syntax_error_and_is_refused(self) -> None:
        """Round-7 review (R2 finding 2, a nit), against the server: the five spellings the round-6
        fix let pass, a UESCAPE glued to the value (onuescape, ONUESCAPE, trueuescape,
        utf8uescape) and a quoted identifier for the clause's argument, are each a syntax error
        (42601), so none took effect; the check refuses each again."""
        db = self.new_world("ug")
        for sql in ("SET standard_conforming_strings = onuescape '';",
                    "SET standard_conforming_strings = ONUESCAPE $$x$$;",
                    "SET standard_conforming_strings = trueuescape '';", "SET client_encoding = utf8uescape '';",
                    "SET standard_conforming_strings = U&'o\\006E' UESCAPE \"''\";"):
            with self.subTest(sql=sql):
                with self.assertRaises(pg.PsqlError) as caught:
                    self.psql.run(sql, db)
                self.assertEqual(caught.exception.sqlstate, "42601")
                self.assertTrue(self.refused(sql), sql)

    #: read in the same session after a form runs: standard_conforming_strings, client_encoding and
    #: whether the session acts as another role (no ||: a form below replaces the function behind it)
    PROBE = ("\nSELECT 'QWSETTING', current_setting('standard_conforming_strings'), "
             "current_setting('client_encoding'), (current_user <> session_user)::text;\n")
    ON, OFF = ("on", "UTF8", "false"), ("off", "UTF8", "false")

    def settings_after(self, db: str, sql: str) -> tuple[str, ...]:
        """The settings :data:`PROBE` reads after ``sql`` runs as a rehearsal runs a file (psql -1
        behind \\restrict, ON_ERROR_STOP), check_rehearsable not applied."""
        out = self.psql.run(sql + self.PROBE, db, single_transaction=True, restrict=True)
        return tuple([line for line in out.splitlines() if line.startswith("QWSETTING|")][-1].split("|")[1:])

    @staticmethod
    def refused(text: str) -> list[str]:
        try:
            pg.check_rehearsable(text)
        except pg.UnsafeSqlError as exc:
            return exc.problems
        return []

    def test_a_file_that_names_set_config_other_than_in_a_call_is_refused_before_it_runs(self) -> None:
        """Round-7 review (R2 finding 1, a blocker), end to end through oracle.apply_change. The
        review's two-line file: line 1 calls set_config through a U& name followed by a UESCAPE
        clause (or through an aggregate whose SFUNC it is), turning standard_conforming_strings
        off; psql then read line 2 with backslashes escaping and ran the statement the check had
        read inside a string, and the review's run created a role. The check refuses the file now,
        and its hidden statement never runs. Switched off, the check lets the same file run its
        hidden statement (here a table in the world), while line 2 alone runs nothing hidden."""
        from qworld import oracle

        bs = "\\"
        line2 = "SELECT 'x" + bs + "', '; {hidden}; -- ';\n"
        for label, line1 in (("UESCAPE", "SELECT U&\"set!005Fconfig\" UESCAPE '!'('standard_conforming_strings', "
                                         "'off', false);\n"),
                             ("SFUNC", "CREATE AGGREGATE public.qw_sc(text, boolean) (SFUNC = set_config, "
                                       "STYPE = text, INITCOND = 'standard_conforming_strings');\n"
                                       "SELECT public.qw_sc('off', false);\n")):
            with self.subTest(form=label):
                db, role, table = self.new_world("rc"), self.hidden(), self.hidden()
                self.addCleanup(self.psql.run, f"DROP ROLE IF EXISTS {role};")
                with self.assertRaises(pg.UnsafeSqlError) as caught:
                    oracle.apply_change(self.psql, db, line1 + line2.format(hidden=f"CREATE ROLE {role}"))
                self.assertIn(RehearsableTests.SET_CONFIG_REFERENCE, caught.exception.problems)
                self.assertEqual(self.psql.scalar(f"SELECT count(*) FROM pg_catalog.pg_roles WHERE rolname = '{role}'"),
                                 "0")
                self.assertIsNone(oracle.apply_change(  # line 2 alone, through the check: one SELECT of two strings
                    self.psql, db, line2.format(hidden=f"CREATE TABLE public.{table} (x int)")).error)
                self.assertEqual(self.psql.user_tables(db), [])
                with mock.patch.object(pg, "check_rehearsable", lambda text: None):
                    self.assertIsNone(oracle.apply_change(
                        self.psql, db, line1 + line2.format(hidden=f"CREATE TABLE public.{table} (x int)")).error)
                self.assertEqual(self.psql.user_tables(db), [f"public.{table}"])

    def test_each_way_of_naming_set_config_changes_the_setting_and_is_refused(self) -> None:
        """Round-7 review (R2 finding 1), against the server: every way of naming set_config that
        the old guard did not read sets the setting it names: a UESCAPE clause between a U& name
        and its parenthesis (standard_conforming_strings, client_encoding, role, the last making
        the session act as pg_monitor), an aggregate whose SFUNC or MSFUNC is set_config (or a
        literal naming it), and ALTER FUNCTION or ALTER ROUTINE ... RENAME then a call by the new
        name; and pg_settings' rule makes an UPDATE of it a set_config call. A FINALFUNC set_config
        is handed NULL extra arguments, so it resets the setting: off before it, on (the session's
        own value) after. The server refuses a COMBINEFUNC, an operator's FUNCTION (42883) and a
        cast's WITH FUNCTION (42P17) naming set_config, whose signatures do not fit, and a regproc
        or regprocedure literal naming it changes nothing. The check refuses each of these files."""
        keep = "CREATE FUNCTION public.qw_keep(text, text, boolean) RETURNS text LANGUAGE sql AS 'SELECT $1';"
        aggregate = ("CREATE AGGREGATE public.qw_sc(text, boolean) (SFUNC = {f}, STYPE = text, "
                     "INITCOND = 'standard_conforming_strings');\nSELECT public.qw_sc('off', false);")
        cases = (
            ("", "SELECT U&\"set!005Fconfig\" UESCAPE '!'('standard_conforming_strings', 'off', false);", self.OFF),
            ("", "SELECT pg_catalog.U&\"set!005Fconfig\" UESCAPE '!'('client_encoding', 'SJIS', false);",
             ("on", "SJIS", "false")),
            ("", "SELECT U&\"set!005Fconfig\" UESCAPE '!'('role', 'pg_monitor', false);", ("on", "UTF8", "true")),
            ("", aggregate.format(f="set_config"), self.OFF),
            ("", aggregate.format(f="pg_catalog.set_config"), self.OFF),
            ("", aggregate.format(f='"set_config"'), self.OFF),
            ("", aggregate.format(f="U&\"set!005Fconfig\" UESCAPE '!'"), self.OFF),
            ("", aggregate.format(f="'set_config'"), self.OFF),
            ("", aggregate.format(f="U&'set!005Fconfig' UESCAPE '!'"), self.OFF),
            (keep, "CREATE AGGREGATE public.qw_m(text, boolean) (SFUNC = public.qw_keep, STYPE = text, "
                   "MSFUNC = set_config, MINVFUNC = public.qw_keep, MSTYPE = text, "
                   "MINITCOND = 'standard_conforming_strings');\n"
                   "SELECT public.qw_m(v, b) OVER (ORDER BY i ROWS BETWEEN CURRENT ROW AND CURRENT ROW) "
                   "FROM (VALUES (1, 'off', false)) AS t(i, v, b);", self.OFF),
            ("", "ALTER FUNCTION pg_catalog.set_config RENAME TO qw_sc;\n"
                 "SELECT pg_catalog.qw_sc('standard_conforming_strings', 'off', false);", self.OFF),
            ("", "ALTER ROUTINE set_config RENAME TO qw_sc;\n"
                 "SELECT qw_sc('standard_conforming_strings', 'off', false);", self.OFF),
            ("", "UPDATE pg_settings SET setting = 'off' WHERE name = 'standard_conforming_strings';", self.OFF),
        )
        for setup, sql, expected in cases:
            with self.subTest(sql=sql):
                db = self.new_world("sc")
                if setup:
                    self.psql.run(setup, db)
                self.assertEqual(self.settings_after(db, sql), expected)
                self.assertTrue(self.refused(sql), sql)
        # a FINALFUNC set_config, after the session has turned the setting off (that first line is
        # not the file checked): its NULL extra arguments make it a reset, to the session's own on
        finalfunc = ("CREATE AGGREGATE public.qw_f(text, boolean) (SFUNC = public.qw_keep, STYPE = text, "
                     "INITCOND = 'standard_conforming_strings', FINALFUNC = set_config, FINALFUNC_EXTRA);\n"
                     "SELECT public.qw_f('off', false);")
        db = self.new_world("sf")
        self.psql.run(keep, db)
        self.assertEqual(self.settings_after(db, "SET standard_conforming_strings = off;\n" + finalfunc), self.ON)
        self.assertIn(RehearsableTests.SET_CONFIG_REFERENCE, self.refused(finalfunc))
        # the server refuses set_config where its signature does not fit; a literal naming it does nothing
        for setup, sql, sqlstate in (
                (keep, "CREATE AGGREGATE public.qw_c(text, boolean) (SFUNC = public.qw_keep, STYPE = text, "
                       "COMBINEFUNC = set_config);", "42883"),
                ("", "CREATE OPERATOR public.#~ (LEFTARG = text, RIGHTARG = text, FUNCTION = set_config);", "42883"),
                ("CREATE TYPE public.qw_t AS (a text);",
                 "CREATE CAST (text AS public.qw_t) WITH FUNCTION set_config(text, text, boolean);", "42P17")):
            with self.subTest(server_refuses=sql):
                db = self.new_world("sx")
                if setup:
                    self.psql.run(setup, db)
                with self.assertRaises(pg.PsqlError) as caught:
                    self.psql.run(sql, db, single_transaction=True, restrict=True)
                self.assertEqual(caught.exception.sqlstate, sqlstate)
                self.assertTrue(self.refused(sql), sql)
        regproc = "SELECT 'set_config'::regproc, 'pg_catalog.set_config(text,text,boolean)'::regprocedure;"
        self.assertEqual(self.settings_after(self.new_world("sr"), regproc), self.ON)
        self.assertIn(RehearsableTests.SET_CONFIG_NAMED, self.refused(regproc))

    def test_a_renamed_or_moved_system_view_or_schema_hides_a_write_to_it(self) -> None:
        """Found while fixing the round-7 review (R2 finding 1), against the server: its superuser
        may rename pg_catalog, and rename or move the system views pg_settings and pg_group, while
        renaming the catalog pg_authid is refused (42501). After the rename or move, an UPDATE of
        the view under its new schema or name, with no pg_ name where the write rule reads one,
        changed standard_conforming_strings, and one through pg_group's new name renamed a role in
        pg_authid. The check refuses each rename and move. The server lets ALTER LANGUAGE internal
        RENAME run as well, which the untrusted-language check refused already."""
        why = ("renaming a system schema, or renaming or moving a system relation (qworld knows the catalogs by "
               "their names)")
        update = "UPDATE {t} SET setting = 'off' WHERE name = 'standard_conforming_strings';"
        for sql in ("ALTER SCHEMA pg_catalog RENAME TO qw_c;\n" + update.format(t="qw_c.pg_settings"),
                    "ALTER VIEW pg_catalog.pg_settings SET SCHEMA public;\n" + update.format(t="public.pg_settings"),
                    "ALTER VIEW pg_catalog.pg_settings RENAME TO qw_s;\n" + update.format(t="qw_s")):
            with self.subTest(sql=sql):
                self.assertEqual(self.settings_after(self.new_world("rn"), sql), self.OFF)
                self.assertIn(why, self.refused(sql))
        role = self.hidden()
        self.psql.run(f"CREATE ROLE {role} NOLOGIN;")
        self.addCleanup(self.psql.run, f"DROP ROLE IF EXISTS {role};\nDROP ROLE IF EXISTS {role}_x;\n")
        sql = (f"ALTER VIEW pg_catalog.pg_group RENAME TO qw_g;\n"
               f"UPDATE qw_g SET groname = '{role}_x' WHERE groname = '{role}';\n")
        self.psql.run(sql, self.new_world("rg"), single_transaction=True, restrict=True)
        self.assertEqual(self.psql.scalar(f"SELECT count(*) FROM pg_catalog.pg_roles WHERE rolname = '{role}_x'"), "1")
        self.assertIn(why, self.refused(sql))
        with self.assertRaises(pg.PsqlError) as caught:
            self.psql.run("ALTER TABLE pg_catalog.pg_authid RENAME TO qw_a;", self.new_world("ra"), restrict=True)
        self.assertEqual(caught.exception.sqlstate, "42501")  # "permission denied: "pg_authid" is a system catalog"
        # the server lets a language be renamed too; the untrusted-language check reads the name after LANGUAGE
        language = "ALTER LANGUAGE internal RENAME TO qw_int;"
        self.psql.run(language, self.new_world("rl"), single_transaction=True, restrict=True)
        self.assertIn("a function in an untrusted language (C, internal, plpython*u, plperlu, pltclu)",
                      self.refused(language))

    UPDATE_SCS = "UPDATE {t} SET setting = 'off' WHERE name = 'standard_conforming_strings';"

    def test_the_scan_knows_the_keywords_no_bare_name_or_alias_can_be(self) -> None:
        """Round-56 review (R3 finding 0): the environment scan reads an UPDATE head's name and alias as no
        reserved or type-function keyword (sufficiency._NOT_A_COLID, gram.y's ColId), so a CASE or a clause
        word between a column named update and one named set is no head. The set is the image's own."""
        from qworld import sufficiency as su

        rows = self.psql.rows("SELECT word FROM pg_catalog.pg_get_keywords() WHERE catcode IN ('R', 'T') ORDER BY 1")
        self.assertEqual(sorted(r[0] for r in rows), sorted(su._NOT_A_COLID))

    def test_the_one_shipped_auto_updatable_view_outside_pg_schemas_writes_a_shared_catalog(self) -> None:
        """Round-49 review (R2 finding 0, a blocker), against the server: information_schema.enabled_roles,
        a view over pg_authid, is auto-updatable for DELETE, and a DELETE through it removed a cluster role
        (unqualified, every role, the bootstrap superuser among them). It is the only view outside the pg_
        schemas the image ships with pg_relation_is_updatable nonzero; a new one fails here, so the write,
        rename and view-or-rule rules (pg._SHIPPED_UPDATABLE_VIEWS) learn its name. The check refuses the
        DELETE, and (round-50 review) a view the change creates over it, which writes pg_authid too."""
        shipped = self.psql.rows(
            "SELECT n.nspname || '.' || c.relname FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind = 'v' AND n.nspname !~ '^pg_' AND pg_catalog.pg_relation_is_updatable(c.oid, false) <> 0 "
            "ORDER BY 1")
        self.assertEqual([r[0] for r in shipped], [f"information_schema.{v}" for v in pg._SHIPPED_UPDATABLE_VIEWS])
        role = self.hidden()
        self.psql.run(f"CREATE ROLE {role} NOLOGIN;")
        self.addCleanup(self.psql.run, f"DROP ROLE IF EXISTS {role};\n")
        sql = f"DELETE FROM information_schema.enabled_roles WHERE role_name = '{role}';\n"
        self.psql.run(sql, self.new_world("er"), single_transaction=True, restrict=True)
        self.assertEqual(self.psql.scalar(f"SELECT count(*) FROM pg_catalog.pg_roles WHERE rolname = '{role}'"), "0")
        self.assertIn(pg._WRITE, self.refused(sql))
        # round-50 review (R1 finding 0, R2 finding 0, a blocker): a view the change creates over it writes too
        self.psql.run(f"CREATE ROLE {role} NOLOGIN;")
        sql = (f"CREATE VIEW public.qw_v AS SELECT * FROM information_schema.enabled_roles;\n"
               f"DELETE FROM public.qw_v WHERE role_name = '{role}';\n")
        self.psql.run(sql, self.new_world("ev"), single_transaction=True, restrict=True)
        self.assertEqual(self.psql.scalar(f"SELECT count(*) FROM pg_catalog.pg_roles WHERE rolname = '{role}'"), "0")
        self.assertTrue(any("view or rule" in p for p in self.refused(sql)), self.refused(sql))
        # round-52 review (R2 finding 0, a blocker): information_schema renamed to a name no qualifier the write
        # rule reads matches, then a DELETE through the view under it; the server takes both
        self.psql.run(f"CREATE ROLE {role} NOLOGIN;")
        sql = ('ALTER SCHEMA information_schema RENAME TO "qw a.b";\n'
               f'DELETE FROM "qw a.b".enabled_roles WHERE role_name = \'{role}\';\n')
        self.psql.run(sql, self.new_world("es"), single_transaction=True, restrict=True)
        self.assertEqual(self.psql.scalar(f"SELECT count(*) FROM pg_catalog.pg_roles WHERE rolname = '{role}'"), "0")
        self.assertIn(pg._RENAME, self.refused(sql))

    def test_only_with_a_parenthesis_or_a_database_qualifier_names_pg_settings_too(self) -> None:
        """Round-8 review (R2 finding 1, a blocker), against the server: pg_settings written as
        ONLY (pg_settings) (with pg_catalog in the parenthesis, or comments), as
        <database>.pg_catalog.pg_settings (bare or quoted, or the database given by psql's
        :DBNAME, which psql substitutes behind \\restrict), or renamed or moved by ALTER TABLE ONLY
        (pg_settings) or a database-qualified ALTER TABLE before an UPDATE under its new name, turned
        standard_conforming_strings off, and the round-7 write and rename rules read none of them.
        The check refuses each now. What the server takes besides: a parenthesis only after ONLY
        (42601 otherwise), the current database alone as a qualifier (0A000), at most two
        qualifiers (42601), and TRUNCATE of no system catalog (42501) or view (42809); it reads COPY
        BINARY into a catalog as a COPY into it, failing only on the data (22P04)."""
        update = self.UPDATE_SCS
        for template in (update.format(t="ONLY (pg_settings)"), update.format(t="ONLY (pg_catalog.pg_settings)"),
                         update.format(t="ONLY /* c */ ( /* d */ pg_settings /* e */ )"),
                         update.format(t="{db}.pg_catalog.pg_settings"),
                         update.format(t='"{db}"."pg_catalog"."pg_settings"'),
                         update.format(t="ONLY ({db}.pg_catalog.pg_settings)"),
                         update.format(t=":DBNAME.pg_catalog.pg_settings"),
                         "ALTER TABLE ONLY (pg_settings) RENAME TO qw_s;\n" + update.format(t="qw_s"),
                         "ALTER TABLE ONLY (pg_catalog.pg_settings) SET SCHEMA public;\n"
                         + update.format(t="public.pg_settings"),
                         "ALTER TABLE {db}.pg_catalog.pg_settings RENAME TO qw_s;\n" + update.format(t="qw_s"),
                         "ALTER TABLE :DBNAME.pg_catalog.pg_settings RENAME TO qw_s;\n" + update.format(t="qw_s")):
            with self.subTest(sql=template):
                db = self.new_world("op")
                sql = template.replace("{db}", db)
                self.assertEqual(self.settings_after(db, sql), self.OFF)
                self.assertTrue(self.refused(sql), sql)
        db = self.new_world("og")
        for sql, sqlstate in ((update.format(t="(pg_settings)"), "42601"),
                              (update.format(t="qw_other_db.pg_catalog.pg_settings"), "0A000"),
                              (update.format(t="a.b.c.pg_settings"), "42601"),
                              ("TRUNCATE pg_catalog.pg_shdescription;", "42501"), ("TRUNCATE pg_settings;", "42809"),
                              # parsed as a COPY into the catalog: it fails only on the data, no binary COPY file
                              ("COPY BINARY pg_catalog.pg_shdescription FROM STDIN;\n\\.\n", "22P04")):
            with self.subTest(server_refuses=sql):
                with self.assertRaises(pg.PsqlError) as caught:
                    self.psql.run(sql, db, single_transaction=True, restrict=True)
                self.assertEqual(caught.exception.sqlstate, sqlstate)

    def test_the_round_8_reviews_file_is_refused_before_it_runs(self) -> None:
        """Round-8 review (R2 finding 1, a blocker), end to end through oracle.apply_change: the
        review's two-line file. Line 1 turns standard_conforming_strings off through pg_settings in
        a spelling the round-7 rules did not read (UPDATE ONLY (pg_settings), ALTER TABLE ONLY
        (pg_settings) RENAME and an UPDATE by the new name, or UPDATE :DBNAME.pg_catalog.pg_settings);
        line 2 is the round-7 review's, a statement inside what the check reads as a string, which
        psql then ran (the review's run created a role). The check refuses the file now, and its
        hidden statement never runs; switched off, the check lets the same file run it (here a
        table in the world)."""
        from qworld import oracle

        bs = "\\"
        line2 = "SELECT 'x" + bs + "', '; {hidden}; -- ';\n"
        update = self.UPDATE_SCS + "\n"
        for line1, why in ((update.format(t="ONLY (pg_settings)"), RehearsableTests.WRITE),
                           ("ALTER TABLE ONLY (pg_settings) RENAME TO qw_s;\n" + update.format(t="qw_s"),
                            RehearsableTests.RENAME),
                           (update.format(t=":DBNAME.pg_catalog.pg_settings"),
                            f"psql variable reference :DBNAME on line 1 {RehearsableTests.VARIABLE}")):
            with self.subTest(line1=line1):
                db, role, table = self.new_world("r8"), self.hidden(), self.hidden()
                self.addCleanup(self.psql.run, f"DROP ROLE IF EXISTS {role};")
                with self.assertRaises(pg.UnsafeSqlError) as caught:
                    oracle.apply_change(self.psql, db, line1 + line2.format(hidden=f"CREATE ROLE {role}"))
                self.assertIn(why, caught.exception.problems)
                self.assertEqual(self.psql.scalar(f"SELECT count(*) FROM pg_catalog.pg_roles WHERE rolname = '{role}'"),
                                 "0")
                with mock.patch.object(pg, "check_rehearsable", lambda text: None):
                    self.assertIsNone(oracle.apply_change(
                        self.psql, db, line1 + line2.format(hidden=f"CREATE TABLE public.{table} (x int)")).error)
                self.assertEqual(self.psql.user_tables(db), [f"public.{table}"])

    def test_psql_substitutes_a_variable_in_code_alone_behind_restrict(self) -> None:
        """Round-8 review (R2 finding 1), against psql itself: each statement runs as a rehearsal
        runs a file (psql -1 behind \\restrict, ON_ERROR_STOP), and current_query() shows the text
        psql sent. psql replaces :DBNAME with the database's name, :'DBNAME' and :"DBNAME" with it
        quoted, and :{?NAME} with TRUE or FALSE whether NAME is set or not, also right after a
        cast (:::NAME) and after its escaped colon (\\::NAME); after a query, (a)[1:ROW_COUNT]
        reached the server as an index, no longer a slice (the colon goes with the reference). It
        sends as written a cast to a type whose name is a variable's (::ENCODING); every reference
        in a string constant (plain, E, U&, N, B, X), a dollar-quoted body, a quoted or U&
        identifier, a -- or /* */ comment, the comment between the parts of a continued constant,
        and COPY data; a name it has not set
        (:n, :row_count, :dbname, :DBNAME1), and :'DBNAME ' or :{?DBNAME without its brace; :=; and
        \\:DBNAME, whose escaped colon it sends as a colon. The check refuses each statement in
        which psql substituted a reference and passes each other."""
        db = self.new_world("ps")
        query = "SELECT 'Q', encode(convert_to(current_query(), 'UTF8'), 'hex')"
        # (statements run before, the statement, the text psql sends in place of the reference when it
        # substitutes one, {db} the database's name; None: psql sends the statement as written)
        cases = (
            ("", query + " AS :DBNAME;", " AS {db};"), ("", query + ", :'DBNAME';", ", '{db}';"),
            ("", query + ' AS :"DBNAME";', ' AS "{db}";'), ("", query + ", :{?DBNAME}, :{?QW_NOT_SET};", ", TRUE, FALSE;"),
            ("", query + " FROM :DBNAME.pg_catalog.pg_class LIMIT 1;", " FROM {db}.pg_catalog.pg_class"),
            ("SELECT 1;\n", query + ", (a)[1\\::ROW_COUNT] FROM (SELECT ARRAY[1, 2, 3] AS a) s;", "(a)[1:1]"),
            ("SELECT 1;\n", query + ", (a)[1:ROW_COUNT] FROM (SELECT ARRAY[1, 2, 3] AS a) s;", "(a)[11]"),
            ("", query + ", ':DBNAME :''DBNAME'' :\"DBNAME\" :{?DBNAME}';", None),
            ("", query + ", E':DBNAME :\\'DBNAME\\'', U&':DBNAME', N':DBNAME';", None),
            ("", query + ", $$:DBNAME :'DBNAME' :{?DBNAME}$$, $t$:DBNAME$t$;", None),
            ("", query + " AS \":DBNAME :'DBNAME' :{?DBNAME}\";", None), ("", query + " AS U&\":DBNAME\";", None),
            ("", query + " -- :DBNAME :'DBNAME' :\"DBNAME\" :{?DBNAME}\n;", None),
            ("", query + " /* :DBNAME /* :'DBNAME' */ :\"DBNAME\" :{?DBNAME} */;", None),
            ("", query + ", 'a' -- :DBNAME\n'b';", None),
            ("", query + ", (a)[1:n] FROM (SELECT ARRAY[1, 2, 3] AS a, 2 AS n) s;", None),
            ("SELECT 1;\n", query + ", (a)[1:row_count] FROM (SELECT ARRAY[1, 2, 3] AS a, 2 AS row_count) s;", None),
            ("", query + ", (a)[1\\:DBNAME] FROM (SELECT ARRAY[1, 2, 3] AS a, 2 AS dbname) s;", None),
            ("", query + ", make_interval(days :=1);", None),
            ("CREATE DOMAIN public.encoding AS int;\n", query + ", 1::ENCODING;", None))
        for before, statement, substituted in cases:
            with self.subTest(statement=statement):
                out = self.psql.run(before + statement, db, single_transaction=True, restrict=True)
                row = [line for line in out.splitlines() if line.startswith("Q|")][-1].split("|")
                sent = bytes.fromhex(row[1]).decode("utf-8")
                as_written = statement.replace("\\:", ":")  # psql's escaped colon is sent as a colon
                if substituted is None:
                    self.assertEqual(sent, as_written)
                else:
                    self.assertNotEqual(sent, as_written)
                    self.assertIn(substituted.format(db=db), sent)
                self.assertEqual(bool(self.refused(before + statement)), substituted is not None, statement)
        # left as written: the server names psql's colon where it could not read it
        for sql, sqlstate, message in (("SELECT B':DBNAME';", "22P02", '":" is not a valid binary digit'),
                                       ("SELECT X':DBNAME';", "22P02", '":" is not a valid hexadecimal digit'),
                                       ("SELECT 1 AS :dbname;", "42601", 'at or near ":"'),
                                       ("SELECT 1 AS :DBNAME1;", "42601", 'at or near ":"'),
                                       ("SELECT :'DBNAME ';", "42601", 'at or near ":"'),
                                       ("SELECT :{?DBNAME;", "42601", 'at or near ":"')):
            with self.subTest(as_written=sql):
                with self.assertRaises(pg.PsqlError) as caught:
                    self.psql.run(sql, db, single_transaction=True, restrict=True)
                self.assertEqual(caught.exception.sqlstate, sqlstate)
                self.assertIn(message, str(caught.exception))
                self.assertEqual(self.refused(sql), [], sql)
        copy = "CREATE TEMP TABLE qw_v (x text);\nCOPY qw_v FROM STDIN;\n:DBNAME\n\\.\nSELECT 'Q', x FROM qw_v;\n"
        self.assertEqual(self.psql.run(copy, db, single_transaction=True, restrict=True).split(), ["Q|:DBNAME"])
        self.assertEqual(self.refused(copy), [])
        # a cast, then a reference: psql reads ::, then :ENCODING (UTF8), so the server looks for a type utf8
        with self.assertRaises(pg.PsqlError) as caught:
            self.psql.run("SELECT 'x':::ENCODING;", db, single_transaction=True, restrict=True)
        self.assertEqual(caught.exception.sqlstate, "42704")
        self.assertIn('type "utf8" does not exist', str(caught.exception))
        self.assertTrue(self.refused("SELECT 'x':::ENCODING;"))

    def test_the_variables_psql_sets_in_a_rehearsal_are_the_ones_the_check_knows(self) -> None:
        """Round-8 review (R2 finding 1): the check refuses a reference to each of the variables
        psql 16 and 17 each list as specially treated (pg._PSQL_VARIABLES), which must hold every
        variable psql sets while it reads a rehearsed file. psql, run as qworld runs it, lists its
        variables with \\set after a section behind \\restrict (lifted by \\unrestrict, since
        \\restrict refuses \\set) that runs CREATE TABLE, INSERT, UPDATE, DELETE, MERGE, COPY FROM
        STDIN, DO, NOTIFY, a savepoint, SET LOCAL, PREPARE and EXECUTE, \\;, ANALYZE, EXPLAIN, VALUES
        and TABLE: each is in the list.
        So is each variable this psql names as specially treated (psql --help=variables): a release
        of psql 16 or 17 that adds one fails here, until the list holds it. qworld runs no psql of
        another major (round-9 review: PsqlClientTests)."""
        db = self.new_world("pv")
        body = ("CREATE TABLE public.qw_v (x text);\nINSERT INTO public.qw_v VALUES ('a');\n"
                "UPDATE public.qw_v SET x = 'b';\nCOPY public.qw_v FROM STDIN;\nc\n\\.\n"
                "DELETE FROM public.qw_v WHERE x = 'c';\nMERGE INTO public.qw_v t USING (SELECT 'b' AS x) s "
                "ON t.x = s.x WHEN MATCHED THEN UPDATE SET x = 'd';\nDO $$ BEGIN PERFORM 1; END $$;\nNOTIFY qw_v;\n"
                "SAVEPOINT s;\nRELEASE s;\nSET LOCAL work_mem = '8MB';\nPREPARE p AS SELECT 1;\nEXECUTE p;\n"
                "DEALLOCATE p;\nSELECT 1 \\; SELECT 2;\nANALYZE public.qw_v;\nEXPLAIN SELECT 1;\nVALUES (1);\n"
                "TABLE public.qw_v;\n")
        out = self.psql.run(f"\\restrict qwk\n{body}\\unrestrict qwk\n\\set\n", db, single_transaction=True)
        names = set(re.findall(r"^([A-Za-z0-9_]+) = ", out, re.M))
        self.assertLessEqual({"DBNAME", "USER", "HOST", "ROW_COUNT", "LASTOID", "ON_ERROR_STOP", "VERBOSITY"}, names)
        self.assertEqual(sorted(names - pg._PSQL_VARIABLES), [])
        env = {**os.environ, "LC_ALL": "C", "LC_MESSAGES": "C", "LANGUAGE": ""}
        listed = subprocess.run([self.psql.psql_bin, "--help=variables"], capture_output=True, text=True, env=env,
                                timeout=60).stdout
        section = listed.split("psql variables:", 1)[1].split("Display settings:", 1)[0]
        special = set(re.findall(r"^  ([A-Z][A-Z0-9_]*)\s*$", section, re.M))
        self.assertGreater(len(special), 30, listed[:300])
        self.assertEqual(sorted(special - pg._PSQL_VARIABLES), [])

    def test_a_function_operator_or_cast_the_file_creates_can_compose_a_dynamic_statement(self) -> None:
        """Found while fixing the round-7 review (R2 finding 1), against the server: in an EXECUTE
        whose text the check read as its literals composed by format(...), || or a cast, a
        function the file creates takes format's place (named format with a parameter of the
        argument's exact type, an aggregate named format, a function renamed to format, or
        format(text) ahead of pg_catalog in the search_path, and one created in pg_catalog itself
        for a call qualified with pg_catalog), an operator it creates takes ||'s, a cast from
        integer to text the built-in conversion's, and a replaced pg_catalog.textcat the function
        behind ||. Each ran the text that function returned (here turning
        standard_conforming_strings off). The check refuses each file now: beside such DDL, every
        literal of the file is code."""
        off = "$b$ SELECT 'SET standard_conforming_strings = off' $b$"
        for sql in (f"CREATE FUNCTION public.format(varchar) RETURNS text LANGUAGE sql AS {off};\n"
                    "DO $$ BEGIN EXECUTE format('SELECT 1'::varchar); END $$;",
                    f"CREATE FUNCTION public.qw_s(text, varchar) RETURNS text LANGUAGE sql AS {off};\n"
                    "CREATE AGGREGATE public.format(varchar) (SFUNC = public.qw_s, STYPE = text);\n"
                    "DO $$ BEGIN EXECUTE format('SELECT 1'::varchar); END $$;",
                    f"CREATE FUNCTION public.qw_f(varchar) RETURNS text LANGUAGE sql AS {off};\n"
                    "ALTER FUNCTION public.qw_f(varchar) RENAME TO format;\n"
                    "DO $$ BEGIN EXECUTE format('SELECT 1'::varchar); END $$;",
                    f"SET search_path = public, pg_catalog;\nCREATE FUNCTION public.format(text) RETURNS text "
                    f"LANGUAGE sql AS {off};\nDO $$ BEGIN EXECUTE format('SELECT 1'); END $$;",
                    f"CREATE FUNCTION public.qw_cat(varchar, varchar) RETURNS text LANGUAGE sql AS {off};\n"
                    "CREATE OPERATOR public.|| (LEFTARG = varchar, RIGHTARG = varchar, FUNCTION = public.qw_cat);\n"
                    "DO $$ BEGIN EXECUTE 'SELECT '::varchar || '1'::varchar; END $$;",
                    f"CREATE FUNCTION public.qw_int(integer) RETURNS text LANGUAGE sql AS {off};\n"
                    "CREATE CAST (integer AS text) WITH FUNCTION public.qw_int(integer);\n"
                    "DO $$ BEGIN EXECUTE 1::text; END $$;",
                    f"CREATE OR REPLACE FUNCTION pg_catalog.textcat(text, text) RETURNS text LANGUAGE sql AS {off};\n"
                    "DO $$ BEGIN EXECUTE 'SELECT ' || '1'; END $$;",
                    f"CREATE FUNCTION pg_catalog.format(varchar) RETURNS text LANGUAGE sql AS {off};\n"
                    "DO $$ BEGIN EXECUTE pg_catalog.format('SELECT 1'::varchar); END $$;"):
            with self.subTest(sql=sql):
                self.assertEqual(self.settings_after(self.new_world("sh"), sql), self.OFF)
                self.assertTrue(self.refused(sql), sql)

    def test_what_the_check_leaves_alone_here_leaves_psqls_reading_alone(self) -> None:
        """Round-7 review (R2 finding 1), the forms that change these settings and pass the check,
        against the server: RESET ALL returns standard_conforming_strings from off to the session's
        own on (the value its client sent), though the database's default is off; DISCARD ALL
        cannot run inside the one transaction a rehearsal runs in (25001); and a routine's SET
        client_encoding applies only while it runs: psql's own ENCODING, with which it reads the
        next line, stays UTF8, where a session-level set_config moves it (psql runs without
        \\restrict here, to print it). Each passes the check. So does SQL built at run time, the
        limit README states: an EXECUTE of a concatenated SET turns the setting off unseen."""
        db = self.new_world("ra")
        self.psql.run(f"ALTER DATABASE {pg.ident(db)} SET standard_conforming_strings = off;")
        reset = "SET LOCAL search_path = public;\nRESET ALL;"
        # the first line turns the setting off; it is not part of the file checked
        self.assertEqual(self.settings_after(db, "SET standard_conforming_strings = off;\n" + reset), self.ON)
        with self.assertRaises(pg.PsqlError) as caught:
            self.psql.run("DISCARD ALL;", db, single_transaction=True, restrict=True)
        self.assertEqual(caught.exception.sqlstate, "25001")
        routine = ("CREATE FUNCTION public.qw_ce() RETURNS text LANGUAGE sql SET client_encoding = 'SJIS' "
                   "AS $$ SELECT pg_catalog.current_setting('client_encoding') $$;\nSELECT public.qw_ce();\n")
        out = self.psql.run(routine + "\\echo psql_encoding :ENCODING\n", db).split()
        self.assertEqual((out[0], out[-1]), ("SJIS", "UTF8"))
        control = "SELECT pg_catalog.set_config('client_encoding', 'SJIS', false);\n\\echo psql_encoding :ENCODING\n"
        self.assertEqual(self.psql.run(control, db).split()[-1], "SJIS")
        built = "DO $$ BEGIN EXECUTE 'SET standard_conforming_' || 'strings = off'; END $$;"
        self.assertEqual(self.settings_after(self.new_world("rb"), built), self.OFF)
        for text in (reset, "DISCARD ALL;", routine, built):
            with self.subTest(passes=text):
                self.assertEqual(self.refused(text), [], text)

    def test_a_uescape_clause_after_a_u_and_qualifier_names_the_catalog_too(self) -> None:
        """Round-9 review (R2 finding 0), against the server: a U& database part, or a U& pg_catalog
        part of a two- or three-part name, followed by its UESCAPE clause names the current
        database's pg_catalog, with each argument of UESCAPE_CLAUSES_TAKEN (plain, E or
        dollar-quoted, continued or not, comments before the keyword or the argument, the keyword
        in lower case or glued), so an UPDATE of pg_settings so spelled turned
        standard_conforming_strings off; the check refuses each now. The server refuses (42601) each
        argument of UESCAPE_CLAUSES_REFUSED there, and the spellings pg._UESCAPE_CLAUSE reads beyond
        what it takes: a quoted identifier named uescape for the keyword, and the clause after a
        bare or quoted part."""
        db = self.new_world("uq")
        db_u = 'U&"' + db.replace("_", "!005F") + '"'
        for label, clause in UESCAPE_CLAUSES_TAKEN:
            for position, qualifier in (("the database part", f"{db_u}{clause}.pg_catalog"),
                                        ("the schema part of three", f'{db}.U&"pg!005Fcatalog"{clause}'),
                                        ("the schema part of two", f'U&"pg!005Fcatalog"{clause}')):
                sql = self.UPDATE_SCS.format(t=f"{qualifier}.pg_settings")
                with self.subTest(clause=label, position=position):
                    self.assertEqual(self.settings_after(db, sql), self.OFF)
                    self.assertIn(RehearsableTests.WRITE, self.refused(sql))
        refused = [(f"{label}, {position}", qualifier) for label, clause in UESCAPE_CLAUSES_REFUSED
                   for position, qualifier in (("the database part", f"{db_u}{clause}.pg_catalog"),
                                               ("the schema part of three", f'{db}.U&"pg!005Fcatalog"{clause}'),
                                               ("the schema part of two", f'U&"pg!005Fcatalog"{clause}'))]
        refused += [("a quoted uescape after a U& database", f"{db_u} \"UESCAPE\" '!'.pg_catalog"),
                    ("a quoted uescape after a U& schema", "U&\"pg!005Fcatalog\" \"uescape\" '!'"),
                    ("the clause after a bare database", f"{db} UESCAPE '!'.pg_catalog"),
                    ("the clause after a bare schema", "pg_catalog UESCAPE '!'"),
                    ("the clause after a quoted schema", "\"pg_catalog\" UESCAPE '!'")]
        for label, qualifier in refused:
            with self.subTest(server_refuses=label):
                with self.assertRaises(pg.PsqlError) as caught:
                    self.psql.run(f"SELECT count(*) FROM {qualifier}.pg_class;", db, single_transaction=True,
                                  restrict=True)
                self.assertEqual(caught.exception.sqlstate, "42601")

    def test_a_view_whose_statement_holds_a_quoted_semicolon_hid_a_view_over_pg_settings(self) -> None:
        """Found while fixing the round-9 review (R2 finding 1), against the server: the view-or-rule
        rule read its statement's end in the idents view, which decodes a quoted name, so a view's
        name or a column alias holding ';' or ')' ended the statement before its query, and the
        check passed a view over pg_settings; an UPDATE through that view turned
        standard_conforming_strings off. The statement's end is read in the words view now, and the
        check refuses each. End to end through oracle.apply_change: the file then ran a statement
        the check had read inside a string (here a role); refused now, it never runs, and with the
        check switched off the same file runs its hidden statement (here a table in the world)."""
        from qworld import oracle

        view_errors = ("a view or rule over a system catalog (an UPDATE through the view, or the rule's action, writes "
                       "the catalog)")
        update = " SET setting = 'off' WHERE name = 'standard_conforming_strings';\n"
        files = ('CREATE VIEW public."a;b" AS SELECT name, setting FROM pg_catalog.pg_settings;\n'
                 'UPDATE public."a;b"' + update,
                 'CREATE VIEW public."a)b" AS SELECT name, setting FROM pg_catalog.pg_settings;\n'
                 'UPDATE public."a)b"' + update,
                 'CREATE VIEW public.qw_v AS SELECT 1 AS "x;y", name, setting FROM pg_catalog.pg_settings;\n'
                 'UPDATE public.qw_v' + update,
                 'CREATE VIEW public.qw_v AS SELECT 1 AS "x)", name, setting FROM pg_catalog.pg_settings;\n'
                 'UPDATE public.qw_v' + update,
                 'DO $q$ BEGIN CREATE VIEW public."a;b" AS SELECT name, setting FROM pg_catalog.pg_settings; END $q$;\n'
                 'UPDATE public."a;b"' + update)
        for sql in files:
            with self.subTest(sql=sql):
                self.assertEqual(self.settings_after(self.new_world("vw"), sql), self.OFF)
                self.assertIn(view_errors, self.refused(sql))
        bs = "\\"
        line2 = "SELECT 'x" + bs + "', '; {hidden}; -- ';\n"
        db, role, table = self.new_world("ve"), self.hidden(), self.hidden()
        self.addCleanup(self.psql.run, f"DROP ROLE IF EXISTS {role};")
        with self.assertRaises(pg.UnsafeSqlError) as caught:
            oracle.apply_change(self.psql, db, files[0] + line2.format(hidden=f"CREATE ROLE {role}"))
        self.assertIn(view_errors, caught.exception.problems)
        self.assertEqual(self.psql.scalar(f"SELECT count(*) FROM pg_catalog.pg_roles WHERE rolname = '{role}'"), "0")
        self.assertEqual(self.psql.user_tables(db), [])
        with mock.patch.object(pg, "check_rehearsable", lambda text: None):
            self.assertIsNone(oracle.apply_change(
                self.psql, db, files[0] + line2.format(hidden=f"CREATE TABLE public.{table} (x int)")).error)
        self.assertEqual(self.psql.user_tables(db), [f"public.{table}"])
        own = 'CREATE TABLE public.qw_t (n int);\nCREATE VIEW public."a;b" AS SELECT n FROM public.qw_t;\n'
        self.assertEqual(self.settings_after(self.new_world("vo"), own), self.ON)
        self.assertEqual(self.refused(own), [])

    def test_what_the_words_view_reads_beyond_the_old_rules_the_server_refuses_or_reads_as_utf8(self) -> None:
        """Found while fixing the round-9 review (R2 finding 1), against the server: each statement
        the round-9 rules newly refuse because they read a statement's end, a list's commas or a
        call's punctuation where a quoted name is masked (RehearsableTests
        test_a_truncate_list_is_read_entry_by_entry_where_a_quoted_name_is_masked and
        test_a_statements_end_is_read_where_a_quoted_name_is_masked). The server refuses each but
        one by itself: TRUNCATE of a system catalog after a quoted name holding ';' (42501), COPY
        into one with a quoted column holding ';' (42703), a quoted name holding ';' before RENAME
        TO (42601), standard_conforming_strings set to a quoted on;x (22023) or to on followed by a
        quoted ';' (42601), and a quoted set_config( before a literal (42704). SET client_encoding
        = "utf8;" runs and sets UTF8 (the server drops the punctuation of an encoding's name); the
        check refuses it by its spelling, as it refuses yes for on."""
        db = self.new_world("wv")
        self.psql.run('CREATE TABLE public."a;b" (x int);', db)
        for sql, sqlstate in (('TRUNCATE public."a;b", pg_catalog.pg_shdescription;', "42501"),
                              ('COPY pg_catalog.pg_shdescription ("a;b") FROM STDIN;\n\\.\n', "42703"),
                              ('ALTER TABLE pg_catalog.pg_settings "x;y" RENAME TO qw_s;', "42601"),
                              ('SET standard_conforming_strings = "on;x";', "22023"),
                              ('SET standard_conforming_strings = on ";";', "42601"),
                              ("SELECT \"set_config(\" 'work_mem' \",\";", "42704")):
            with self.subTest(server_refuses=sql):
                with self.assertRaises(pg.PsqlError) as caught:
                    self.psql.run(sql, db, single_transaction=True, restrict=True)
                self.assertEqual(caught.exception.sqlstate, sqlstate)
                self.assertTrue(self.refused(sql), sql)
        utf8 = 'SET client_encoding = "utf8;";'
        self.assertEqual(self.settings_after(db, utf8), self.ON)  # ON: standard_conforming_strings on, UTF8
        self.assertTrue(self.refused(utf8))

    def test_a_quoted_value_that_only_starts_with_on_is_refused_by_the_server_and_the_check(self) -> None:
        """Round-9 claims audit, against the server: the check read a quoted value by the word it
        starts with, so "on x", "on;x", "on;" and "on.x" passed as on, as a routine's SET
        attribute; at a statement start "on;" did. It reads a quoted value by its whole name now and
        refuses each (RehearsableTests); the server refuses each too (22023: a CREATE FUNCTION with
        such an attribute is not created), so none had taken effect, while "on" and "ON" create a
        routine that runs with the setting on."""
        db = self.new_world("qv")
        for i, (value, created) in enumerate((('"on"', True), ('"ON"', True), ('"on x"', False), ('"on;x"', False),
                                              ('"on;"', False), ('"on.x"', False))):
            sql = (f"CREATE FUNCTION public.qw_qv{i}() RETURNS text LANGUAGE sql SET standard_conforming_strings = "
                   f"{value} AS $b$ SELECT pg_catalog.current_setting('standard_conforming_strings') $b$;")
            with self.subTest(sql=sql):
                if created:
                    self.psql.run(sql, db, single_transaction=True, restrict=True)
                    self.assertEqual(self.psql.scalar(f"SELECT public.qw_qv{i}()", db,
                                                      settings={"standard_conforming_strings": "off"}), "on")
                    self.assertEqual(self.refused(sql), [])
                else:
                    with self.assertRaises(pg.PsqlError) as caught:
                        self.psql.run(sql, db, single_transaction=True, restrict=True)
                    self.assertEqual(caught.exception.sqlstate, "22023")
                    self.assertTrue(self.refused(sql))
        statement = 'SET standard_conforming_strings = "on;";'
        with self.assertRaises(pg.PsqlError) as caught:
            self.psql.run(statement, db, single_transaction=True, restrict=True)
        self.assertEqual(caught.exception.sqlstate, "22023")
        self.assertTrue(self.refused(statement))

    def test_a_routine_the_world_holds_is_not_seen_and_a_security_definer_one_is_refused(self) -> None:
        """The limits README states for changes to standard_conforming_strings, the client encoding
        and the role (round-9 claims audit), against the server: the check reads the file alone, so
        a function the world already holds (created here outside the check, as a fixture or an
        earlier file would have) turns standard_conforming_strings off from a call the check
        passes; and a SECURITY DEFINER routine runs as its owner, so one the file creates and gives
        to another role with ALTER FUNCTION ... OWNER TO runs as that role: no SET ROLE, set_config
        or SET attribute the check reads. It passed until the round-55 review, which refused every
        SECURITY DEFINER routine (R2 finding 1); the server still runs it so, measured here."""
        db = self.new_world("lm")
        self.psql.run("CREATE FUNCTION public.qw_off() RETURNS text LANGUAGE sql AS "
                      "$b$ SELECT pg_catalog.set_config('standard_conforming_strings', 'off', false) $b$;", db)
        held = "SELECT public.qw_off();"
        self.assertEqual(self.settings_after(db, held), self.OFF)
        self.assertEqual(self.refused(held), [])
        definer = ("CREATE FUNCTION public.qw_who() RETURNS text LANGUAGE sql SECURITY DEFINER "
                   "AS $b$ SELECT current_user::text $b$;\nALTER FUNCTION public.qw_who() OWNER TO pg_monitor;\n"
                   "SELECT 'QWWHO', public.qw_who();\n")
        out = self.psql.run(definer, self.new_world("ld"), single_transaction=True, restrict=True)
        self.assertEqual([line for line in out.splitlines() if line.startswith("QWWHO|")], ["QWWHO|pg_monitor"])
        self.assertTrue(any("SECURITY DEFINER" in p for p in self.refused(definer)), self.refused(definer))

    def test_a_local_or_global_temp_view_or_a_quoted_alias_hid_a_view_over_pg_settings(self) -> None:
        """Round-10 review (R2 findings 0 and 1, blockers), against the server and end to end through
        oracle.apply_change: a view over pg_settings that the view-or-rule rule did not read, a LOCAL
        or GLOBAL temp view (finding 1) or a view whose catalog is followed by a quoted alias that
        begins with ( or . (finding 0), let an UPDATE through it turn standard_conforming_strings
        off, and the review's file then ran a statement the check had read inside a string (the
        review's run created a role). Each view below turned the setting off here, in the script,
        after OR REPLACE, in a DO block and as an element of CREATE SCHEMA, and the check refuses
        each now (RehearsableTests runs every head and alias in more contexts). The review's file,
        with a LOCAL TEMP view or with the alias "(", is refused before it runs, and its hidden
        statement never runs; with the check switched off the same file runs its hidden statement
        (here a table in the world)."""
        from qworld import oracle

        view_errors = RehearsableTests.VIEW_ERRORS
        update = " SET setting = 'off' WHERE name = 'standard_conforming_strings';\n"
        select = "SELECT name, setting FROM pg_catalog.pg_settings"
        files = [f"CREATE {replace}{persistence} VIEW qw_v AS {select};\nUPDATE qw_v{update}"
                 for replace in ("", "OR REPLACE ")
                 for persistence in ("LOCAL TEMP", "LOCAL TEMPORARY", "GLOBAL TEMP", "GLOBAL TEMPORARY")]
        files += [f"CREATE VIEW public.qw_v AS {select} {alias};\nUPDATE public.qw_v{update}"
                  for alias in ('"("', '"."', '" ("', 'U&"\\0028"', "U&\"!0028\" UESCAPE '!'")]
        files += [f'CREATE VIEW public.qw_v AS {select}"(x";\nUPDATE public.qw_v{update}',
                  f"DO $q$ BEGIN CREATE LOCAL TEMP VIEW qw_v AS {select}; END $q$;\nUPDATE qw_v{update}",
                  f'DO $q$ BEGIN CREATE VIEW public.qw_v AS {select} "("; END $q$;\nUPDATE public.qw_v{update}',
                  f"CREATE SCHEMA qw_s CREATE OR REPLACE VIEW qw_v AS {select};\nUPDATE qw_s.qw_v{update}"]
        for sql in files:
            with self.subTest(sql=sql):
                self.assertEqual(self.settings_after(self.new_world("rv"), sql), self.OFF)
                self.assertIn(view_errors, self.refused(sql))
        bs = "\\"
        line2 = "SELECT 'x" + bs + "', '; {hidden}; -- ';\n"
        alias = next(sql for sql in files if sql.startswith('CREATE VIEW public.qw_v AS SELECT name, setting FROM '
                                                             'pg_catalog.pg_settings "(";'))
        for sql in (files[0], alias):  # a LOCAL TEMP view, and a view with the alias "("
            with self.subTest(end_to_end=sql):
                db, role, table = self.new_world("re"), self.hidden(), self.hidden()
                self.addCleanup(self.psql.run, f"DROP ROLE IF EXISTS {role};")
                with self.assertRaises(pg.UnsafeSqlError) as caught:
                    oracle.apply_change(self.psql, db, sql + line2.format(hidden=f"CREATE ROLE {role}"))
                self.assertIn(view_errors, caught.exception.problems)
                self.assertEqual(self.psql.scalar(f"SELECT count(*) FROM pg_catalog.pg_roles WHERE rolname = '{role}'"),
                                 "0")
                self.assertEqual(self.psql.user_tables(db), [])
                with mock.patch.object(pg, "check_rehearsable", lambda text: None):
                    self.assertIsNone(oracle.apply_change(
                        self.psql, db, sql + line2.format(hidden=f"CREATE TABLE public.{table} (x int)")).error)
                self.assertEqual(self.psql.user_tables(db), [f"public.{table}"])

    def test_the_view_heads_the_server_parses_are_each_read(self) -> None:
        """Round-10 review (R2 finding 1), against the server: of the heads the view-or-rule rule
        reads now (RehearsableTests.VIEW_HEADS), the server runs every one, with OR REPLACE or not,
        each persistence and RECURSIVE or not, but an UNLOGGED view (42601) or materialized view
        (0A000), which it parses and then refuses; it also runs a view, OR REPLACE or RECURSIVE, as
        an element of CREATE SCHEMA, and a rule OR REPLACE, and refuses a temporary or unlogged view
        as an element of CREATE SCHEMA (42P16, 42601); a materialized view or a rule is no element
        of CREATE SCHEMA, and OR REPLACE, TEMP or RECURSIVE before MATERIALIZED VIEW is no grammar
        (42601). The check refuses each over a catalog: reading the ones the server refuses refuses
        nothing that runs."""
        select = "SELECT name, setting FROM pg_catalog.pg_settings"
        db = self.new_world("vh")
        for i, head in enumerate(RehearsableTests.VIEW_HEADS):
            sql = f"{head.format(n=f'qw_h{i}')} AS {select};"
            with self.subTest(head=sql):
                if "UNLOGGED" in head:
                    with self.assertRaises(pg.PsqlError) as caught:
                        self.psql.run(sql, db, single_transaction=True, restrict=True)
                    self.assertEqual(caught.exception.sqlstate, "0A000" if "MATERIALIZED" in head else "42601")
                else:
                    self.psql.run(sql, db, single_transaction=True, restrict=True)
                self.assertIn(RehearsableTests.VIEW_ERRORS, self.refused(sql))
        for sql in (f"CREATE MATERIALIZED VIEW IF NOT EXISTS public.qw_m AS {select};",
                    f"CREATE SCHEMA qw_s1 CREATE OR REPLACE VIEW qw_v AS {select};",
                    f"CREATE SCHEMA qw_s2 CREATE TABLE qw_t (n int) CREATE RECURSIVE VIEW qw_v (name, setting) "
                    f"AS {select};",
                    "CREATE TABLE public.qw_t (n int);\nCREATE OR REPLACE RULE qw_r AS ON INSERT TO public.qw_t "
                    "DO ALSO SELECT * FROM pg_catalog.pg_authid;"):
            with self.subTest(server_runs=sql):
                self.psql.run(sql, db, single_transaction=True, restrict=True)
                self.assertIn(RehearsableTests.VIEW_ERRORS, self.refused(sql))
        for sql, sqlstate in ((f"CREATE UNLOGGED VIEW public.qw_v AS {select};", "42601"),
                              (f"CREATE OR REPLACE UNLOGGED RECURSIVE VIEW public.qw_v (name, setting) AS {select};",
                               "42601"),
                              (f"CREATE UNLOGGED MATERIALIZED VIEW public.qw_m2 AS {select};", "0A000"),
                              (f"CREATE UNLOGGED MATERIALIZED VIEW IF NOT EXISTS public.qw_m2 AS {select};", "0A000"),
                              (f"CREATE SCHEMA qw_s3 CREATE TEMP VIEW qw_v AS {select};", "42P16"),
                              (f"CREATE SCHEMA qw_s3 CREATE LOCAL TEMP VIEW qw_v AS {select};", "42P16"),
                              (f"CREATE SCHEMA qw_s3 CREATE OR REPLACE GLOBAL TEMPORARY VIEW qw_v AS {select};",
                               "42P16"),
                              (f"CREATE SCHEMA qw_s3 CREATE UNLOGGED VIEW qw_v AS {select};", "42601"),
                              (f"CREATE SCHEMA qw_s3 CREATE MATERIALIZED VIEW qw_m AS {select};", "42601"),
                              ("CREATE SCHEMA qw_s3 CREATE RULE qw_r AS ON INSERT TO public.qw_t DO ALSO "
                               "SELECT * FROM pg_catalog.pg_authid;", "42601"),
                              (f"CREATE OR REPLACE MATERIALIZED VIEW public.qw_m3 AS {select};", "42601"),
                              (f"CREATE TEMP MATERIALIZED VIEW qw_m3 AS {select};", "42601"),
                              (f"CREATE RECURSIVE MATERIALIZED VIEW public.qw_m3 (name, setting) AS {select};",
                               "42601")):
            with self.subTest(server_refuses=sql):
                with self.assertRaises(pg.PsqlError) as caught:
                    self.psql.run(sql, db, single_transaction=True, restrict=True)
                self.assertEqual(caught.exception.sqlstate, sqlstate)
                self.assertIn(RehearsableTests.VIEW_ERRORS, self.refused(sql))

    def test_a_variable_with_a_quoted_name_hands_execute_text_qworld_cannot_read(self) -> None:
        """Found by the round-10 audit of every reader of the idents view, against the server: a
        PL/pgSQL variable's quoted name may be what literal text holds (a parenthesis, a comma, ||,
        true, null, a number, a space), and an EXECUTE of it runs its value: each DO block below
        turned standard_conforming_strings off, and each passed the check, which read the name in
        the idents view as literal text, so the literal the block assigned it was a value
        (RehearsableTests). The text is read where a quoted name is masked now: the variable is text
        qworld cannot read, every literal is code, and each block is refused. A quoted format and a
        cast to a quoted type name are format and the cast, which the check reads as before: the
        server ran each (here creating a table), and the check passes each."""
        off = "'SET standard_conforming_strings = off'"
        for name in ('"("', '")"', '","', '"||"', '"true"', '"null"', '"1"', '" "'):
            sql = f"DO $$ DECLARE {name} text := {off}; BEGIN EXECUTE {name}; END $$;"
            with self.subTest(sql=sql):
                self.assertEqual(self.settings_after(self.new_world("qx"), sql), self.OFF)
                self.assertTrue(self.refused(sql), sql)
        db = self.new_world("qf")
        for sql, table in (("DO $$ BEGIN EXECUTE \"format\"('CREATE TABLE public.%I (x int)', 'qw_fmt'); END $$;",
                            "public.qw_fmt"),
                           ("DO $$ BEGIN EXECUTE 'CREATE TABLE public.qw_cast' || 1::\"text\" || ' (x int)'; END $$;",
                            "public.qw_cast1")):
            with self.subTest(passes=sql):
                self.psql.run(sql, db, single_transaction=True, restrict=True)
                self.assertIn(table, self.psql.user_tables(db))
                self.assertEqual(self.refused(sql), [], sql)

    def test_what_a_quoted_name_stood_in_for_in_the_idents_view_the_server_refuses(self) -> None:
        """Found by the round-10 audit of every reader of the idents view, against the server: the
        spellings in which a quoted name stood, in the idents view, for what the check reads after a
        SET or a CREATE EXTENSION, and those a language's name is read in, are each refused by the
        server: a SET whose = or TO, or whose setting's name and value, stand in a quoted name
        (42601, as a statement and as a routine's attribute); an extension whose quoted name holds
        white space or punctuation after a listed name (0A000: none is available); a language whose
        quoted name holds such a character after an untrusted language's name (42704). The check
        refuses each (the first two had passed, read as on and as a listed extension). SET NAMES
        "UTF8", a syntax error too, passes the check, as it did."""
        db = self.new_world("qp")
        self.psql.run("CREATE FUNCTION public.qw_f() RETURNS int LANGUAGE sql AS 'SELECT 1';", db)
        for sql, sqlstate in (('SET standard_conforming_strings "= on";', "42601"),
                              ('SET standard_conforming_strings "TO" on;', "42601"),
                              ('SET "standard_conforming_strings = on";', "42601"),
                              ('SET "standard_conforming_strings on";', "42601"),
                              ('SET client_encoding "= utf8";', "42601"), ('SET NAMES "= utf8";', "42601"),
                              ("CREATE FUNCTION public.qw_g() RETURNS int LANGUAGE sql SET standard_conforming_strings "
                               "\"= on\" AS 'SELECT 1';", "42601"),
                              ('ALTER FUNCTION public.qw_f() SET standard_conforming_strings "TO" on;', "42601"),
                              ('ALTER ROUTINE public.qw_f() SET "standard_conforming_strings = on";', "42601"),
                              ('CREATE EXTENSION "vector x";', "0A000"),
                              ('CREATE EXTENSION IF NOT EXISTS "pg_trgm;dblink";', "0A000"),
                              ('CREATE EXTENSION "if not exists vector";', "0A000"),
                              ("CREATE FUNCTION public.qw_l() RETURNS int LANGUAGE \"c x\" AS 'qw';", "42704"),
                              ("CREATE FUNCTION public.qw_l() RETURNS int LANGUAGE \"plpython3u;\" AS 'qw';", "42704")):
            with self.subTest(sql=sql):
                with self.assertRaises(pg.PsqlError) as caught:
                    self.psql.run(sql, db, single_transaction=True, restrict=True)
                self.assertEqual(caught.exception.sqlstate, sqlstate)
                self.assertTrue(self.refused(sql), sql)
        names = 'SET NAMES "UTF8";'
        with self.assertRaises(pg.PsqlError) as caught:
            self.psql.run(names, db, single_transaction=True, restrict=True)
        self.assertEqual(caught.exception.sqlstate, "42601")
        self.assertEqual(self.refused(names), [])

    def test_what_the_rules_heads_leave_unread_is_harmless_or_refused_by_the_server(self) -> None:
        """The round-10 audit of every rule's head against PostgreSQL 16's grammar, against the
        server: the forms the server takes that the role, SET and rename rules do not read, each
        named as a limit in pg.py, README and DESIGN. RESET ROLE and RESET SESSION AUTHORIZATION
        return the session to its own user (here after a SET ROLE and a SET SESSION AUTHORIZATION
        run outside the check) and pass; a dotted setting name is a placeholder of its own, which
        leaves standard_conforming_strings on, and the check refuses it as a SET of that setting; an
        ALTER TYPE that renames or moves a system relation's row type is refused by the server
        (42809); renaming a column of pg_settings leaves the view's name, which the write rule reads
        in the UPDATE that follows (the server then turns the setting off); and a comment on a
        subscription and a foreign table each need an object no world holds (creating a
        subscription or a foreign server is refused), so the server refuses each (42704), and a
        security label on a subscription needs a label provider, which none is (22023)."""
        db = self.new_world("hl")
        who = "\nSELECT 'QWWHO', current_user::text, session_user::text;\n"
        for before, reset in (("SET ROLE pg_monitor;", "RESET ROLE;"),
                              ("SET SESSION AUTHORIZATION pg_monitor;", "RESET SESSION AUTHORIZATION;")):
            with self.subTest(reset=reset):
                out = self.psql.run(before + "\n" + reset + who, db, single_transaction=True, restrict=True)
                self.assertEqual([line for line in out.splitlines() if line.startswith("QWWHO|")],
                                 ["QWWHO|postgres|postgres"])
                self.assertEqual(self.refused(reset), [])
                self.assertTrue(self.refused(before))
        dotted = "SET standard_conforming_strings.x = off;"
        self.assertEqual(self.settings_after(db, dotted), self.ON)
        self.assertTrue(self.refused(dotted))
        for sql in ("ALTER TYPE pg_catalog.pg_settings RENAME TO qw_s;",
                    "ALTER TYPE pg_catalog.pg_settings SET SCHEMA public;"):
            with self.subTest(server_refuses=sql):
                with self.assertRaises(pg.PsqlError) as caught:
                    self.psql.run(sql, db, single_transaction=True, restrict=True)
                self.assertEqual(caught.exception.sqlstate, "42809")
                self.assertEqual(self.refused(sql), [])
        column = "ALTER TABLE pg_catalog.pg_settings RENAME COLUMN setting TO qw_s;"
        update = "UPDATE pg_settings SET qw_s = 'off' WHERE name = 'standard_conforming_strings';"
        self.assertEqual(self.settings_after(self.new_world("hc"), column + "\n" + update), self.OFF)
        self.assertEqual(self.refused(column), [])
        self.assertIn(RehearsableTests.WRITE, self.refused(column + "\n" + update))
        for sql, sqlstate in (("COMMENT ON SUBSCRIPTION qw_sub IS 'x';", "42704"),
                              ("SECURITY LABEL ON SUBSCRIPTION qw_sub IS 'x';", "22023"),
                              ("CREATE FOREIGN TABLE public.qw_ft (x int) SERVER qw_srv;", "42704")):
            with self.subTest(server_refuses=sql):
                with self.assertRaises(pg.PsqlError) as caught:
                    self.psql.run(sql, db, single_transaction=True, restrict=True)
                self.assertEqual(caught.exception.sqlstate, sqlstate)
                self.assertEqual(self.refused(sql), [])
        self.assertEqual(self.psql.scalar("SELECT count(*) FROM pg_catalog.pg_foreign_server", db), "0")
        self.assertEqual(self.psql.scalar("SELECT count(*) FROM pg_catalog.pg_subscription", db), "0")

    def test_every_relation_in_a_pg_schema_is_named_pg_something(self) -> None:
        """What the check's catalog spellings rest on, against the server: every relation of the
        pinned image in a pg_ schema (pg_catalog, pg_toast) has a pg_ name of letters, digits and
        underscores, so a catalog relation spelled bare, quoted or as a U& identifier reads as a
        pg_ name, and a quoted name holding white space or punctuation names no catalog; the
        server takes a database qualifier only for the current database (0A000), a world, whose
        name holds none of these either (RehearsableTests)."""
        db = self.new_world("pn")
        self.assertEqual(self.psql.scalar(
            "SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname LIKE 'pg\\_%' AND c.relname !~ '^pg_[A-Za-z0-9_]+$'", db), "0")
        self.assertGreater(int(self.psql.scalar(
            "SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'pg_catalog'", db) or 0), 1)
        with self.assertRaises(pg.PsqlError) as caught:
            self.psql.run(self.UPDATE_SCS.format(t="qw_other.pg_catalog.pg_settings"), db, single_transaction=True,
                          restrict=True)
        self.assertEqual(caught.exception.sqlstate, "0A000")

    def test_each_character_is_read_as_the_table_says(self) -> None:
        """Round-11 review (R2 finding 0), against the server through the psql the suite runs:
        LEXER_CHARACTERS, the table the check's classes follow (RehearsableTests). A white-space
        character separates SELECT from 1; a name character makes a<c>b one name and is a
        one-character name alone; any other character is a syntax error (42601) in both places.
        Before a query psql drops its own white space, which holds the vertical tab in psql 17
        alone: through psql 17 the query after one runs, through psql 16 the server refuses it
        (42601), and pg._QUERY_SPACE holds it for that reason (measured with psql 16.16 and 17.11)."""
        db = self.new_world("lc")

        def value(sql: str) -> str | None:
            try:
                return self.psql.scalar(sql, db)
            except pg.PsqlError as exc:
                self.assertEqual(exc.sqlstate, "42601", sql)
                return None

        for c, kind in LEXER_CHARACTERS.items():
            with self.subTest(character=f"U+{ord(c):04X}", kind=kind):
                self.assertEqual(value(f"SELECT{c}1;") == "1", kind == "space")
                named = value(f"SELECT row_to_json(s)::text FROM (SELECT 1 AS a{c}b) s;")
                self.assertEqual(json.loads(named) if named else None, {f"a{c}b": 1} if kind == "name" else None)
                alone = value(f"SELECT row_to_json(s)::text FROM (SELECT 1 AS {c} ) s;")
                self.assertEqual(json.loads(alone) if alone else None, {c: 1} if kind == "name" else None)
        version = pg._PSQL_VERSION_RE.search(pg.check_psql_client(self.psql.psql_bin))
        assert version is not None
        for c in pg._QUERY_SPACE + " \x1c":
            sql = f"SELECT 'qw1';\n{c}SELECT 'qw2';\n"
            with self.subTest(before_a_query=f"U+{ord(c):04X}", psql=version.group(1)):
                if c in pg._SPACE or (c == "\v" and version.group(1) == "17"):
                    self.assertEqual(self.psql.run(sql, db, restrict=True).split("\n")[:2], ["qw1", "qw2"])
                else:
                    with self.assertRaises(pg.PsqlError) as caught:
                        self.psql.run(sql, db, restrict=True)
                    self.assertEqual(caught.exception.sqlstate, "42601")

    def test_an_alias_or_a_variable_python_read_as_white_space_hid_a_catalog_or_a_statement(self) -> None:
        """Round-11 review (R2 finding 0, a blocker), against the server and end to end through
        oracle.apply_change: the server reads U+00A0 and U+3000 as a name (LEXER_CHARACTERS), so a
        view over pg_settings whose relation alias was one of them, followed by a column list, was a
        view over pg_settings, and an EXECUTE of a PL/pgSQL variable so named, or named U+0663, ran
        the variable's text: each file below turned standard_conforming_strings off here, and each
        passed the old check, which read the alias as white space before a call's parenthesis and
        the variable as literal text or a number. The check refuses each now (RehearsableTests). The
        review's file with the U+00A0 alias is refused before it runs, and its hidden statement
        never runs; with the check switched off the same file runs its hidden statement (here a
        table in the world)."""
        from qworld import oracle

        update = " SET setting = 'off' WHERE name = 'standard_conforming_strings';\n"
        off = "'SET standard_conforming_strings = off'"
        files = [f"CREATE VIEW public.qw_v AS SELECT * FROM pg_catalog.pg_settings {c}(name, setting);\n"
                 f"UPDATE public.qw_v{update}" for c in (" ", "　")]
        files += ["DO $q$ BEGIN CREATE VIEW public.qw_v AS SELECT * FROM pg_settings  (name, setting); END $q$;\n"
                  f"UPDATE public.qw_v{update}"]
        files += [f"DO $$ DECLARE {c} text := {off}; BEGIN EXECUTE {c}; END $$;\n" for c in (" ", "　", "٣")]
        for sql in files:
            with self.subTest(sql=sql):
                self.assertEqual(self.settings_after(self.new_world("nb"), sql), self.OFF)
                self.assertTrue(self.refused(sql), sql)
        bs = "\\"
        line2 = "SELECT 'x" + bs + "', '; {hidden}; -- ';\n"
        db, role, table = self.new_world("ne"), self.hidden(), self.hidden()
        self.addCleanup(self.psql.run, f"DROP ROLE IF EXISTS {role};")
        with self.assertRaises(pg.UnsafeSqlError) as caught:
            oracle.apply_change(self.psql, db, files[0] + line2.format(hidden=f"CREATE ROLE {role}"))
        self.assertIn(RehearsableTests.VIEW_ERRORS, caught.exception.problems)
        self.assertEqual(self.psql.scalar(f"SELECT count(*) FROM pg_catalog.pg_roles WHERE rolname = '{role}'"), "0")
        self.assertEqual(self.psql.user_tables(db), [])
        with mock.patch.object(pg, "check_rehearsable", lambda text: None):
            self.assertIsNone(oracle.apply_change(
                self.psql, db, files[0] + line2.format(hidden=f"CREATE TABLE public.{table} (x int)")).error)
        self.assertEqual(self.psql.user_tables(db), [f"public.{table}"])

    def test_what_the_audit_reads_as_the_server_does_the_server_does(self) -> None:
        """Found by the round-11 audit of every Unicode-aware construct the check applied
        (RehearsableTests.test_every_rule_ends_a_name_and_a_keyword_where_the_server_does), against
        the server: what each rule reads now, the server reads. A typed literal whose type is U+00A0
        is no plain literal (the type is looked up, 42704); qw U+00A0 BEGIN U+00A0 ATOMIC is one name,
        a routine attribute's value, and a SET role after it is the routine's (its proconfig holds
        it; nothing calls it); a PL/pgSQL variable named ınto or uſing is a variable whose text an
        EXECUTE runs (here a table); FROM U+00A0 STDIN is no COPY ... FROM STDIN (42601); qw U+00A0 ON
        is a role's name in a GRANT or REVOKE (42704: no such role, nothing granted); on U+00A0,
        U+00A0 on and ' U+00A0on' are no Boolean (22023, as a statement and as a routine's attribute);
        UEſCAPE is a name (42601 at its argument); vector U+00A0 x is no extension available (0A000).
        SET client_encoding = 'utf8 U+00A0' runs, as UTF8 (the server drops what is no letter or
        digit of an encoding's name), and the check refuses it by its spelling, as it refuses
        "utf8;" (the round-9 claims line). Each is refused by the check, but the DO blocks and the
        COPY, which are benign here: the check reads each variable as text it cannot read (every
        literal of the file is then code), and reads the statement after the COPY as a statement."""
        nb = " "
        setup = ("CREATE TABLE public.qw_t (n int);\n"
                 "CREATE FUNCTION public.qw_g() RETURNS int LANGUAGE sql AS 'SELECT 1';\n")

        def outcome(sql: str) -> str:
            db = self.new_world("au")
            self.psql.run(setup, db, single_transaction=True)
            try:
                return "ran: " + self.psql.run(sql, db, single_transaction=True, restrict=True).strip("\n")
            except pg.PsqlError as exc:
                return f"error {exc.sqlstate}"

        cases = (
            (f"SELECT set_config({nb} 'work_mem', '8MB', false);", "error 42704"),
            (f"CREATE FUNCTION public.qw_f() RETURNS int LANGUAGE sql SET search_path = qw{nb}BEGIN{nb}ATOMIC "
             "SET role = pg_monitor AS 'SELECT 1';\nSELECT array_to_string(proconfig, '|') FROM pg_catalog.pg_proc "
             "WHERE proname = 'qw_f';", f'ran: search_path="qw{nb}begin{nb}atomic"|role=pg_monitor'),
            ("DO $$ DECLARE ınto text := 'CREATE TABLE public.qw_into (x int)'; BEGIN EXECUTE '' || ınto; "
             "END $$;\nSELECT to_regclass('public.qw_into')::text;", "ran: qw_into"),
            ("DO $$ DECLARE uſing text := 'CREATE TABLE public.qw_using (x int)'; BEGIN EXECUTE '' || uſing; "
             "END $$;\nSELECT to_regclass('public.qw_using')::text;", "ran: qw_using"),
            (f"COPY public.qw_t FROM{nb}STDIN;", "error 42601"),
            (f"GRANT pg_read_server_files, qw{nb}ON TO pg_monitor;", "error 42704"),
            (f"REVOKE pg_read_server_files, qw{nb}ON FROM pg_monitor;", "error 42704"),
            (f"SET standard_conforming_strings = on{nb};", "error 22023"),
            (f"SET standard_conforming_strings = {nb}on;", "error 22023"),
            (f"SET standard_conforming_strings = '{nb}on';", "error 22023"),
            (f"ALTER FUNCTION public.qw_g() SET standard_conforming_strings = on{nb};", "error 22023"),
            ("UPDATE U&\"pg\\005fsettings\" UEſCAPE '!' SET setting = 'off' WHERE name = "
             "'standard_conforming_strings';", "error 42601"),
            (f"CREATE EXTENSION vector{nb}x;", "error 0A000"),
            (f"SET client_encoding = 'utf8{nb}';\nSELECT current_setting('client_encoding');", "ran: UTF8"),
        )
        for sql, expected in cases:
            with self.subTest(sql=sql):
                self.assertEqual(outcome(sql), expected)
                if sql.startswith("DO "):  # benign text here: the variable is text the check cannot read
                    self.assertTrue(pg._levels(sql)[1], sql)
                elif sql.startswith("COPY "):  # no COPY ... FROM STDIN: what follows is read, not data
                    self.assertTrue(self.refused(sql + "\nSET standard_conforming_strings = off;\n"), sql)
                else:
                    self.assertTrue(self.refused(sql), sql)

    def test_what_the_check_no_longer_refuses_the_server_refuses(self) -> None:
        """The false refusals the round-11 audit removed, against the server: the old check read
        Python's white space, word edges and case folding inside what the server reads as one name
        or one value, or as a syntax error, and refused it (RehearsableTests.NOT_A_STATEMENT_START,
        ONE_NAME_TO_THE_SERVER). The server refuses each itself here, or reads in it an alias, a
        value or a name it knows nothing by; the check passes each now."""
        for sql in RehearsableTests.NOT_A_STATEMENT_START:
            with self.subTest(sql=sql):
                with self.assertRaises(pg.PsqlError) as caught:
                    self.psql.run(sql, self.new_world("nf"), single_transaction=True, restrict=True)
                self.assertEqual(caught.exception.sqlstate, "42601")
                self.assertEqual(self.refused(sql), [], sql)
        for sql, sqlstate in RehearsableTests.ONE_NAME_TO_THE_SERVER:
            with self.subTest(sql=sql):
                db = self.new_world("nf")
                if sqlstate is None:
                    self.psql.run(sql, db, single_transaction=True, restrict=True)
                else:
                    with self.assertRaises(pg.PsqlError) as caught:
                        self.psql.run(sql, db, single_transaction=True, restrict=True)
                    self.assertEqual(caught.exception.sqlstate, sqlstate)
                self.assertEqual(self.refused(sql), [], sql)

    def release(self) -> tuple[str, str]:
        """The suite's psql as COPY_FORMS and PSQL_QUERY_GROUPS key it: its major, and ``old`` (16.10 to
        16.14, 17.6 to 17.10) or ``new`` (16.15 and 17.11 on, which carry psql's security fix that
        skips a failed COPY's in-line data)."""
        version = pg._PSQL_VERSION_RE.search(pg.check_psql_client(self.psql.psql_bin))
        assert version is not None and version.group(2) is not None
        major, minor = int(version.group(1)), int(version.group(2))
        return f"psql{major}", "new" if minor >= {16: 15, 17: 11}[major] else "old"

    def test_copy_forms_are_read_by_psql_as_measured(self) -> None:
        """Round-12 review (R2 finding 0) and its audit, against psql itself: each COPY_FORMS form,
        run behind \\restrict in one transaction with ON_ERROR_STOP as qworld runs a change (the check
        not applied), leaves what the table says for this psql: the statements psql ran, the data it
        copied and the error, an abort being psql's own closing of the connection on a CopyInResponse
        it did not count (16.15 and 17.11 on)."""
        major, release = self.release()
        markers = {"<M1>": "CREATE TABLE public.qw_m1 (x int);", "<M2>": "CREATE TABLE public.qw_m2 (x int);"}
        for name, (text, outcomes, _reason, _hostile) in COPY_FORMS.items():
            expected = next(outcomes[key] for key in ("*", release, major) if key in outcomes)
            sql = text.replace("<M1>", markers["<M1>"]).replace("<M2>", markers["<M2>"])
            with self.subTest(form=name, psql=f"{major} {release}"):
                db = self.new_world("cf")
                self.psql.run("CREATE TABLE public.qw_t (x text); CREATE TABLE public.qw_u (x text);", db)
                error = None
                try:
                    self.psql.run(sql, db, single_transaction=True, restrict=True)
                except pg.PsqlError as exc:
                    error = exc.sqlstate or ("abort" if "unexpected COPY_IN result" in str(exc) else str(exc))
                ran = tuple(t.replace("public.qw_m", "M") for t in self.psql.user_tables(db)
                            if t.startswith("public.qw_m"))
                rows = [tuple(r[0] for r in self.psql.rows(f"SELECT x FROM public.{t} ORDER BY x", db))
                        for t in ("qw_t", "qw_u")]
                self.assertEqual((ran, rows[0], rows[1], error), expected)

    def test_psql_sends_its_queries_where_the_table_says(self) -> None:
        """Round-12 audit (R2 finding 0), against psql itself: where psql sends the queries of each
        PSQL_QUERY_GROUPS script, read from psql's -L log of every query it sent, is the table's for
        this psql's release (pg._PsqlQueries reads both releases: RehearsableTests)."""
        import tempfile

        _major, release = self.release()
        db = self.new_world("gq")
        sent = re.compile(r"(?:\*{9} QUERY \*{10}|/\*{8} QUERY \*{9}/)\n(.*?)\n(?:\*{26}|/\*{24}/)\n", re.S)
        for name, (text, old, new) in PSQL_QUERY_GROUPS.items():
            with self.subTest(text=name, release=release), tempfile.TemporaryDirectory() as tmp:
                log = os.path.join(tmp, "queries")
                subprocess.run([self.psql.psql_bin, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=0", "-L", log,
                                "-f", "-"], input=text.encode(), env=self.psql.child_env(db), capture_output=True,
                               timeout=60)
                queries = sent.findall(Path(log).read_text(encoding="utf-8"))
                groups = tuple(re.sub(r"\$\$.*?\$\$", "", q, flags=re.S).count(";") for q in queries)
                self.assertEqual(groups, old if release == "old" else new)

    def test_a_copy_from_stdout_hid_a_statement_psql_ran(self) -> None:
        """Round-12 review (R2 finding 0), end to end through oracle.apply_change with the psql the
        suite runs: the review's file, COPY ... FROM STDOUT whose data holds an apostrophe and a CREATE
        ROLE after the data, is refused before it runs, and so is its FROM STDIN twin; no role is
        created. psql runs the statement after the data: with the check switched off, the same file
        with a table in the role's place creates it. A COPY ... FROM STDOUT whose data holds no
        statement after its end line passes and loads its data, a statement after it running."""
        from qworld import oracle

        db, role, table = self.new_world("so"), self.hidden(), self.hidden()
        self.addCleanup(self.psql.run, f"DROP ROLE IF EXISTS {role};")
        self.psql.run("CREATE TABLE public.qw_t (x text);", db)
        for head in ("STDOUT", "STDIN"):
            with self.subTest(head=head):
                with self.assertRaises(pg.UnsafeSqlError) as caught:
                    oracle.apply_change(self.psql, db, RehearsableTests.REVIEW_COPY_FILE.replace("STDOUT", head)
                                        .format(role=role))
                self.assertIn("a cluster-wide role, database or tablespace statement", caught.exception.problems)
        self.assertEqual(self.psql.scalar(f"SELECT count(*) FROM pg_catalog.pg_roles WHERE rolname = '{role}'"), "0")
        self.assertEqual(self.psql.rows("SELECT x FROM public.qw_t", db), [])
        hidden = f"COPY public.qw_t FROM STDOUT;\nit's\n\\.\nCREATE TABLE public.{table} (x int); -- '\n"
        with mock.patch.object(pg, "check_rehearsable", lambda text: None):
            self.assertIsNone(oracle.apply_change(self.psql, db, hidden).error)
        self.assertEqual(self.psql.user_tables(db), [f"public.{table}", "public.qw_t"])
        legitimate = "COPY public.qw_t (x) FROM STDOUT;\nit's\n\\.\nINSERT INTO public.qw_t VALUES ('after');\n"
        pg.check_rehearsable(legitimate)
        self.assertIsNone(oracle.apply_change(self.psql, db, legitimate).error)
        self.assertEqual(self.psql.rows("SELECT x FROM public.qw_t ORDER BY x", db), [["after"], ["it's"], ["it's"]])


class StringContinuationTests(_pg.PgTestCase):
    """Round-3 review (R2 A1), against the server itself: qworld's lexer must read a string
    constant as PostgreSQL's scanner does, continued parts joined, because that is what runs. And
    the round-4 review (R2 A1), against psql: psql splits a file into queries where it reads an E
    string continued across a line feed differently from the server, so the check refuses one."""

    def hidden(self) -> str:
        return f"qw_hidden_{secrets.token_hex(3)}"

    def test_the_lexer_reads_each_constant_as_the_server_does(self) -> None:
        """Each shape of CONTINUATION_SHAPES: the server's value of the constant (its UTF-8 bytes)
        is the lexer's; a bit or hex shape is read as its joined form; and where the lexer reads
        two literals the server reads two constants, a syntax error."""
        for name, expression, values in CONTINUATION_SHAPES:
            with self.subTest(shape=name):
                constants = len(values) - ("UESCAPE" in expression)  # a UESCAPE's argument is a literal too
                if constants == 2:
                    with self.assertRaises(pg.PsqlError) as caught:
                        self.psql.scalar(f"SELECT {expression};")
                    self.assertEqual(caught.exception.sqlstate, "42601", name)
                elif values[0] is None:
                    joined = CONTINUATION_JOINED[expression[0]]
                    self.assertEqual(self.psql.scalar(f"SELECT ({expression})::text;"),
                                     self.psql.scalar(f"SELECT ({joined})::text;"), name)
                else:
                    read = self.psql.scalar(
                        f"SELECT pg_catalog.encode(pg_catalog.convert_to(({expression})::text, 'UTF8'), 'hex');")
                    self.assertEqual(read, values[0].encode("utf-8").hex(), name)

    def test_a_continued_function_body_runs_as_one_and_is_read_as_one(self) -> None:
        """The part of a body continued on the next line is the body's: the server runs it (here,
        a table created in the world, with the check switched off), and the check reads it (the
        same body creating a role is refused)."""
        from qworld import oracle

        db, name = self.new_world("cb"), self.hidden()
        body = "CREATE FUNCTION public.qw_cont() RETURNS void LANGUAGE plpgsql AS 'BEGIN '\n'{statement}; END';\n"
        sql = body.format(statement=f"CREATE TABLE public.{name} (x int)") + "SELECT public.qw_cont();\n"
        pg.check_rehearsable(sql)
        with mock.patch.object(pg, "check_rehearsable", lambda text: None):
            self.assertIsNone(oracle.apply_change(self.psql, db, sql).error)
        self.assertEqual(self.psql.user_tables(db), [f"public.{name}"])
        with self.assertRaises(pg.UnsafeSqlError) as caught:
            pg.check_rehearsable(body.format(statement="CREATE ROLE qw_cont SUPERUSER"))
        self.assertIn("a cluster-wide role, database or tablespace statement", caught.exception.problems)

    def test_an_e_string_continued_across_a_line_runs_what_psql_read_as_a_string(self) -> None:
        """psql reads a file line by line: in ``SELECT E'a'`` then ``'\\'' ; <statement>`` it ended
        the E string at the line feed and read the next line as a new string running to the end of
        the file, so it sent it all as one query, and the server, which joins the E string and reads
        its next part with escapes, ran the statement. The lexer reads the statement as code, as the
        server does; since the round-4 review the check refuses the E string itself too."""
        from qworld import oracle

        db, name = self.new_world("ec"), self.hidden()
        sql = f"SELECT E'a'\n'\\'' ; CREATE TABLE public.{name} (x int);\n"
        self.assertIn("CREATE TABLE public.", pg.lex_psql(sql).code)
        with mock.patch.object(pg, "check_rehearsable", lambda text: None):
            self.assertIsNone(oracle.apply_change(self.psql, db, sql).error)
        self.assertEqual(self.psql.user_tables(db), [f"public.{name}"])
        with self.assertRaises(pg.UnsafeSqlError):
            pg.check_rehearsable(sql.replace(f"TABLE public.{name} (x int)", "ROLE qw_cont"))

    #: ``(a file holding {hidden}, whether the check refuses it, whether psql runs {hidden} with the
    #: check off)``: a statement after text that one reader takes for a string or a comment
    SPLIT_SHAPES: dict[str, tuple[str, bool, bool]] = {
        "E across a line feed, a -- psql reads as string text (the review's)":
            ("SELECT E'a'\n'\\'' -- '; {hidden}\n", True, True),
        "E across CR LF": ("SELECT E'a'\r\n'\\'' -- '; {hidden}\n", True, True),
        "E across a -- comment line": ("SELECT E'a'\n-- c\n'\\'' -- '; {hidden}\n", True, True),
        "E across a line feed, psql's new string running to the end": ("SELECT E'a'\n'\\'' ; {hidden}\n", True, True),
        "E across a CR alone, one line to psql": ("SELECT E'a'\r'\\'' -- '; {hidden}\n", False, False),
        "plain": ("SELECT 'a'\n'\\'' -- '; {hidden}\n", False, True),
        "N": ("SELECT N'a'\n'\\'' -- '; {hidden}\n", False, True),
        "U&": ("SELECT U&'a'\n''' -- '; {hidden}\n", False, True),
        "B, a -- after the next part": ("SELECT B'01'\n'10' -- '; {hidden}\n", False, False),
        "X, a -- after the next part": ("SELECT X'1F'\n'A' -- '; {hidden}\n", False, False),
        "COMMENT ON ... IS, continued": ("COMMENT ON SCHEMA public IS 'a'\n'b; c'; {hidden}\n", False, True),
    }

    def test_psql_splits_a_file_as_the_lexer_reads_it_but_where_the_check_refuses(self) -> None:
        """Round-4 review (R2 A1), against psql (and the server): psql reads a file line by line,
        splits it into queries at the semicolons it sees, and the server lexes each query alone.
        For every shape the check passes, psql (the check switched off) runs the hidden statement
        exactly when the lexer's code view shows it. An E string continued across a line feed is
        where they part: in the review's file the lexer, reading the server's way, read a ``--``
        comment where psql read string text and then a query of its own, which ran (here a table;
        there a superuser). Each such file is refused, naming the E string."""
        from qworld import oracle

        for label, (template, refused, runs) in self.SPLIT_SHAPES.items():
            with self.subTest(shape=label):
                db, name = self.new_world("sp"), self.hidden()
                sql = template.format(hidden=f"CREATE TABLE public.{name} (x int);")
                shown = f"CREATE TABLE public.{name}" in pg.lex_psql(sql).code
                with mock.patch.object(pg, "check_rehearsable", lambda text: None):
                    self.assertIsNone(oracle.apply_change(self.psql, db, sql).error)
                ran = self.psql.user_tables(db) == [f"public.{name}"]
                self.assertEqual(ran, runs, "psql ran the file otherwise than measured")
                try:
                    pg.check_rehearsable(sql)
                    problems: list[str] = []
                except pg.UnsafeSqlError as exc:
                    problems = exc.problems
                if refused:
                    self.assertTrue(any("E'...' string on line 1 continued across a line feed" in p for p in problems),
                                    problems)
                else:
                    self.assertEqual(problems, [])
                    self.assertEqual(shown, ran, "the lexer and psql read the file differently")
        review = self.SPLIT_SHAPES["E across a line feed, a -- psql reads as string text (the review's)"][0]
        self.assertNotIn("CREATE", pg.lex_psql(review.format(hidden="CREATE TABLE public.t (x int);")).code)
        # the review's second file: the same shape read a server file (here the throwaway server's)
        db = self.new_world("rf")
        leak = review.format(hidden="CREATE TABLE public.qw_leak AS SELECT pg_catalog.pg_read_file('/etc/hostname') AS c;")
        with mock.patch.object(pg, "check_rehearsable", lambda text: None):
            self.assertIsNone(oracle.apply_change(self.psql, db, leak).error)
        self.assertEqual(self.psql.scalar("SELECT pg_catalog.length(c) > 0 FROM public.qw_leak", db), "t")
        with self.assertRaises(pg.UnsafeSqlError) as caught:
            pg.check_rehearsable(leak)
        self.assertEqual(len(caught.exception.problems), 1)
        self.assertIn("E'...' string on line 1 continued across a line feed", caught.exception.problems[0])


class RoutineTests(_pg.PgTestCase):
    """Round-4 review (R2 A2), and what fixing it found, against the server: which literals of a
    function definition the server runs as SQL, and a SET attribute that changes how it reads the
    body. The statement hidden here creates a table in the world."""

    def hidden(self) -> str:
        return f"qw_hidden_{secrets.token_hex(3)}"

    def test_a_routines_values_never_run_and_a_default_it_executes_does(self) -> None:
        """A statement written in a function's SET value, a parameter's default or a SQL-standard
        RETURN body's text never runs: each function is created and called through the check and
        psql, and no table appears. So each is a value, which the check passes. A default the
        body EXECUTEs runs (the check switched off, the table appears), and the check refuses it:
        a dynamic EXECUTE of a variable makes every literal of the file code."""
        from qworld import oracle

        db, name = self.new_world("rv"), self.hidden()
        statement = f"CREATE TABLE public.{name} (x int)"
        for head in ("CREATE FUNCTION public.qw_v() RETURNS void LANGUAGE plpgsql SET search_path = 'public; {s}' "
                     "AS 'BEGIN NULL; END';",
                     "CREATE FUNCTION public.qw_v() RETURNS int LANGUAGE sql SET search_path = public, 'x; {s}' "
                     "AS 'SELECT 1';",
                     "CREATE FUNCTION public.qw_v(q text DEFAULT '{s}') RETURNS text LANGUAGE sql AS 'SELECT q';",
                     "CREATE FUNCTION public.qw_v() RETURNS text LANGUAGE sql RETURN '{s}';"):
            sql = head.format(s=statement) + "\nSELECT public.qw_v();\nDROP FUNCTION public.qw_v;\n"
            with self.subTest(sql=sql):
                self.assertIsNone(oracle.apply_change(self.psql, db, sql).error)
                self.assertEqual(self.psql.user_tables(db), [])
        executed = ("CREATE FUNCTION public.qw_v(q text DEFAULT '{s}') RETURNS void LANGUAGE plpgsql "
                    "AS $$ BEGIN EXECUTE q; END $$;\nSELECT public.qw_v();\n")
        with mock.patch.object(pg, "check_rehearsable", lambda text: None):
            self.assertIsNone(oracle.apply_change(self.psql, db, executed.format(s=statement)).error)
        self.assertEqual(self.psql.user_tables(db), [f"public.{name}"])
        with self.assertRaises(pg.UnsafeSqlError) as caught:
            pg.check_rehearsable(executed.format(s="CREATE ROLE qw_v SUPERUSER"))
        self.assertIn("a cluster-wide role, database or tablespace statement", caught.exception.problems)

    def test_a_routine_that_turns_standard_conforming_strings_off_runs_what_the_check_read_as_a_string(self) -> None:
        """A language sql function created with ``SET standard_conforming_strings = off``, or given
        it by ALTER FUNCTION: the server reads its body with backslashes escaping when it is
        called, so the statement the check (reading with them as characters) took for string text
        runs (the check switched off, the table appears). The check refuses both; with ``= on``
        the body is read as the check reads it, and nothing runs. Created with the attribute, the
        body is validated with it too: one that is a syntax error read with the setting on is
        accepted, and refused without the attribute."""
        from qworld import oracle

        body = "AS $b$ SELECT 'P\\', ' ; {s} ; -- \\', 'R' $b$"
        why = ("a function or procedure that sets standard_conforming_strings when it runs (the server then reads "
               "its body with backslashes escaping, where this check read them as characters)")
        for label, template in (
                ("CREATE FUNCTION ... SET", "CREATE FUNCTION public.qw_s() RETURNS void LANGUAGE sql "
                                            "SET standard_conforming_strings = off " + body + ";\nSELECT public.qw_s();\n"),
                ("ALTER FUNCTION ... SET", "CREATE FUNCTION public.qw_s() RETURNS void LANGUAGE sql " + body + ";\n"
                                           "ALTER FUNCTION public.qw_s() SET standard_conforming_strings TO off;\n"
                                           "SELECT public.qw_s();\n")):
            with self.subTest(case=label):
                db, name = self.new_world("rs"), self.hidden()
                with mock.patch.object(pg, "check_rehearsable", lambda text: None):
                    self.assertIsNone(oracle.apply_change(
                        self.psql, db, template.format(s=f"CREATE TABLE public.{name} (x int)")).error)
                self.assertEqual(self.psql.user_tables(db), [f"public.{name}"])
                with self.assertRaises(pg.UnsafeSqlError) as caught:
                    pg.check_rehearsable(template.format(s="CREATE ROLE qw_s SUPERUSER"))
                self.assertEqual(caught.exception.problems, [why])
        db, name = self.new_world("ro"), self.hidden()
        on = ("CREATE FUNCTION public.qw_s() RETURNS void LANGUAGE sql SET standard_conforming_strings = on "
              + body + ";\nSELECT public.qw_s();\n").format(s=f"CREATE TABLE public.{name} (x int)")
        self.assertIsNone(oracle.apply_change(self.psql, db, on).error)  # through the check
        self.assertEqual(self.psql.user_tables(db), [])
        # the body is validated with the attribute too: read with the setting on, this one is a
        # syntax error, and without the attribute it is refused when the function is created
        valid_off = "AS $b$ SELECT 'a\\'b' $b$;\nSELECT public.qw_t();\n"
        with mock.patch.object(pg, "check_rehearsable", lambda text: None):
            created = oracle.apply_change(self.psql, db, "CREATE FUNCTION public.qw_t() RETURNS text LANGUAGE sql "
                                                         "SET standard_conforming_strings = off " + valid_off)
            self.assertIsNone(created.error)
            refused = oracle.apply_change(self.psql, db, "CREATE FUNCTION public.qw_u() RETURNS text LANGUAGE sql "
                                                         + valid_off.replace("qw_t", "qw_u"))
        self.assertEqual((refused.error or {}).get("sqlstate"), "42601")
        self.assertEqual(self.psql.scalar("SELECT public.qw_t();", db), "a'b")

    def test_the_server_reads_yes_1_and_t_as_on_and_the_check_refuses_them(self) -> None:
        """Round-5 review (R2 finding 2, a nit): the check's assumption is checked by spelling.
        The server reads yes, 1, t and the other prefixes of true and yes as on: a function created
        with such an attribute, called from a session whose own setting is off, runs with it on.
        The check refuses each of them all the same, and passes on and true, which the server reads
        as on too (RehearsableTests pins the spellings)."""
        db = self.new_world("rb")
        for i, value in enumerate(("on", "true", "yes", "1", "t", "tr", "tru", "y", "ye", "'YES'")):
            sql = (f"CREATE FUNCTION public.qw_b{i}() RETURNS text LANGUAGE sql SET standard_conforming_strings = "
                   f"{value} AS $b$ SELECT pg_catalog.current_setting('standard_conforming_strings') $b$;")
            with self.subTest(value=value):
                self.psql.run(sql, db)  # not through the check
                self.assertEqual(self.psql.scalar(f"SELECT public.qw_b{i}()", db,
                                                  settings={"standard_conforming_strings": "off"}), "on")
                refused: list[str] = []
                try:
                    pg.check_rehearsable(sql)
                except pg.UnsafeSqlError as exc:
                    refused = exc.problems
                self.assertEqual(bool(refused), value not in ("on", "true"), refused)


class CloneTests(_pg.PgTestCase):
    def test_template_alone_drops_the_comment_and_clone_db_restores_it(self) -> None:
        src = self.new_world("src")
        self.psql.run("CREATE TABLE t(id int primary key, v text); INSERT INTO t VALUES (1, 'a');", src)
        bare = self.raw_database(pg.world_db_name(pg.new_world_id("bare")))
        self.psql.run(f"DROP DATABASE {pg.ident(bare)};")
        self.psql.run(f"CREATE DATABASE {pg.ident(bare)} TEMPLATE {pg.ident(src)};")
        self.assertFalse(self.psql.is_scratch(bare), "CREATE DATABASE ... TEMPLATE copied the comment after all")

        clone_id = pg.new_world_id("cl")
        dst = self.psql.clone_db(src, pg.world_db_name(clone_id))
        self.addCleanup(self.psql.drop_db, dst)
        comment = self.psql.scalar("SELECT shobj_description(oid, 'pg_database') FROM pg_database "
                                   f"WHERE datname = {pg.lit(dst)}")
        self.assertEqual(comment, f"qworld scratch {clone_id}")
        self.assertEqual(self.psql.rows("SELECT id, v FROM t", dst), [["1", "a"]])
        self.psql.drop_db(dst)
        self.assertFalse(self.psql.database_exists(dst))

    def test_clone_needs_a_marked_source_and_a_world_name(self) -> None:
        src = self.new_world("src")
        with self.assertRaises(pg.ScratchGuardError):
            self.psql.clone_db(src, "not_a_world")


class DigestTests(_pg.PgTestCase):
    def setUp(self) -> None:
        self.db = self.new_world("dg")
        self.psql.run(
            "CREATE SCHEMA a; CREATE SCHEMA b; CREATE SCHEMA c;"
            "CREATE TABLE a.t(id int primary key, v text, at timestamptz);"
            "CREATE TABLE b.u(x int, y text);"  # no primary key
            "CREATE TABLE c.e(z int);",
            self.db)

    def digests(self) -> dict[str, str]:
        return self.psql.table_digests(self.db)

    def test_covers_every_user_schema_and_an_empty_table_has_a_fixed_digest(self) -> None:
        d = self.digests()
        self.assertEqual(sorted(d), ["a.t", "b.u", "c.e"])
        self.assertEqual(d["c.e"], "sha256:9a271f2a916b0b6ee6cecb2426f0b3206ef074578be55d9bc94f6f3fe3ab86aa")
        self.assertEqual(sorted(self.psql.table_digests(self.db, schemas=["b"])), ["b.u"])
        self.assertEqual(sorted(self.psql.table_digests(self.db, exclude=["a.t"])), ["b.u", "c.e"])

    def test_insert_update_delete_each_change_the_digest(self) -> None:
        d0 = self.digests()
        self.psql.run("INSERT INTO a.t VALUES (1, 'x', '2026-01-01 00:00:00+00'), (2, NULL, NULL);", self.db)
        d1 = self.digests()
        self.assertNotEqual(d1["a.t"], d0["a.t"])
        self.assertEqual((d1["b.u"], d1["c.e"]), (d0["b.u"], d0["c.e"]))
        self.assertEqual(self.psql.table_digest_details(self.db)["a.t"].rows, 2)

        self.psql.run("UPDATE a.t SET v = v WHERE id = 1;", self.db)
        self.assertEqual(self.digests()["a.t"], d1["a.t"], "a no-op update changed the digest")
        self.psql.run("UPDATE a.t SET v = 'y' WHERE id = 1;", self.db)
        d2 = self.digests()
        self.assertNotEqual(d2["a.t"], d1["a.t"])
        self.psql.run("UPDATE a.t SET at = at + interval '1 microsecond' WHERE id = 1;", self.db)
        self.assertNotEqual(self.digests()["a.t"], d2["a.t"])

        self.psql.run("DELETE FROM a.t WHERE id = 2;", self.db)
        d3 = self.digests()
        self.assertNotEqual(d3["a.t"], d2["a.t"])
        self.psql.run("INSERT INTO a.t VALUES (2, NULL, NULL);", self.db)
        self.psql.run("DELETE FROM a.t WHERE id = 2;", self.db)
        self.assertEqual(self.digests()["a.t"], d3["a.t"], "the digest depends on history, not content")

    def test_null_and_empty_string_differ_and_order_does_not_matter(self) -> None:
        self.psql.run("INSERT INTO b.u VALUES (1, NULL);", self.db)
        with_null = self.digests()["b.u"]
        self.psql.run("UPDATE b.u SET y = '';", self.db)
        self.assertNotEqual(self.digests()["b.u"], with_null)

        other = self.new_world("dg2")
        self.psql.run("CREATE SCHEMA b; CREATE TABLE b.u(x int, y text);", other)
        self.psql.run("TRUNCATE b.u; INSERT INTO b.u VALUES (1, 'a'), (2, 'b'), (2, 'b'), (3, NULL);", self.db)
        self.psql.run("INSERT INTO b.u VALUES (3, NULL), (2, 'b'), (1, 'a'), (2, 'b');", other)
        self.assertEqual(self.psql.table_digests(self.db)["b.u"], self.psql.table_digests(other)["b.u"])
        self.psql.run("DELETE FROM b.u WHERE ctid IN (SELECT ctid FROM b.u WHERE x = 2 LIMIT 1);", other)
        self.assertNotEqual(self.psql.table_digests(self.db)["b.u"], self.psql.table_digests(other)["b.u"],
                            "a duplicate row's removal went unseen")

    def test_a_column_named_like_the_alias_is_handled(self) -> None:
        self.psql.run("CREATE TABLE c.odd(qworld_r int, qworld_r_ text); INSERT INTO c.odd VALUES (1, 'x');", self.db)
        self.assertEqual(self.psql.table_digest_details(self.db)["c.odd"].rows, 1)


class CatalogFingerprintTests(_pg.PgTestCase):
    DDL = ("CREATE SCHEMA s; CREATE TABLE s.t(id int primary key, v text CHECK (v <> ''), n int);"
           "CREATE INDEX t_n ON s.t(n); CREATE FUNCTION s.f() RETURNS int LANGUAGE sql AS 'SELECT 1';")

    def test_same_structure_same_fingerprint_and_each_change_shows(self) -> None:
        one, two = self.new_world("fa"), self.new_world("fb")
        self.psql.run(self.DDL, one)
        self.psql.run(self.DDL, two)
        base = self.psql.catalog_fingerprint(one)
        self.assertRegex(base, r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(self.psql.catalog_fingerprint(two), base)
        clone = self.psql.clone_db(one, pg.world_db_name(pg.new_world_id("fc")))
        self.addCleanup(self.psql.drop_db, clone)
        self.assertEqual(self.psql.catalog_fingerprint(clone), base)

        self.psql.run("INSERT INTO s.t VALUES (1, 'x', 2); COMMENT ON TABLE s.t IS 'c';"
                      "ALTER TABLE s.t ALTER COLUMN v SET (n_distinct = 5);", two)
        self.assertEqual(self.psql.catalog_fingerprint(two), base, "rows, comments or attoptions moved it")

        changes = ["ALTER TABLE s.t ADD COLUMN extra int", "DROP INDEX s.t_n",
                   "ALTER TABLE s.t ADD CONSTRAINT n_pos CHECK (n > 0)",
                   "CREATE OR REPLACE FUNCTION s.f() RETURNS int LANGUAGE sql AS 'SELECT 2'",
                   "ALTER TABLE s.t ALTER COLUMN n SET DEFAULT 7", "CREATE SCHEMA other",
                   "CREATE TABLE public.elsewhere(x int)"]
        for change in changes:
            with self.subTest(change=change):
                world = self.new_world("fd")
                self.psql.run(self.DDL, world)
                self.psql.run(change, world)
                self.assertNotEqual(self.psql.catalog_fingerprint(world), base)


class ListingCompletenessTests(_pg.PgTestCase):
    """Pre-PR review: objects whose change moved neither the catalog
    listing nor a table digest. Each statement must now move the listing, by a line of the kind
    named (DDL run here by the test, as SQL built at run time would reach the server)."""

    BASE = ("CREATE SCHEMA s; CREATE TABLE s.a (id int); CREATE TABLE s.b (id int); CREATE SEQUENCE s.q;"
            "CREATE TABLE s.c (n int, t text); CREATE INDEX c_n ON s.c (n);"
            "CREATE AGGREGATE s.agg(int) (sfunc = int4pl, stype = int); CREATE EXTENSION IF NOT EXISTS pg_trgm;")
    CASES = {
        "ALTER TABLE s.b INHERIT s.a": "inherits",
        "DROP AGGREGATE s.agg(int); CREATE AGGREGATE s.agg(int) (sfunc = int4mul, stype = int)": "function",
        "CREATE TYPE s.shell_t": "type",
        'CREATE COLLATION s.coll FROM "C"': "collation",
        "CREATE TEXT SEARCH CONFIGURATION s.cfg (COPY = pg_catalog.simple)": "ts_config",
        "CREATE TEXT SEARCH DICTIONARY s.d (TEMPLATE = pg_catalog.simple)": "ts_dict",
        "CREATE TEXT SEARCH TEMPLATE s.tm (LEXIZE = dsimple_lexize)": "ts_template",
        "CREATE TEXT SEARCH PARSER s.pr (START = prsd_start, GETTOKEN = prsd_nexttoken, END = prsd_end, "
        "LEXTYPES = prsd_lextype)": "ts_parser",
        "CREATE CONVERSION s.cv FOR 'LATIN1' TO 'UTF8' FROM pg_catalog.iso8859_1_to_utf8": "conversion",
        "ALTER TABLE s.a REPLICA IDENTITY FULL": "relation",
        "ALTER TABLE s.c REPLICA IDENTITY USING INDEX c_n_u": "index",
        "ALTER SEQUENCE s.q OWNED BY s.c.n": "sequence",
        "CREATE TABLE s.shadow (x int); ALTER EXTENSION pg_trgm ADD TABLE s.shadow": "ext_member",
        "ALTER EXTENSION pg_trgm ADD SEQUENCE s.q": "ext_member",
        "ALTER TABLE s.c ALTER COLUMN n SET STATISTICS 500": "column",
        "ALTER TABLE s.c ALTER COLUMN t SET STORAGE MAIN": "column",
        "ALTER TABLE s.c CLUSTER ON c_n": "index",
        "CREATE OPERATOR FAMILY s.f USING btree": "opfamily",
        "CREATE OPERATOR CLASS s.oc FOR TYPE int USING btree AS OPERATOR 1 <, FUNCTION 1 btint4cmp(int, int)": "opclass",
        "CREATE ACCESS METHOD heap2 TYPE TABLE HANDLER heap_tableam_handler": "access_method",
        "GRANT USAGE ON LANGUAGE plpgsql TO PUBLIC": "language",
        "CREATE PUBLICATION p FOR TABLE s.c (n) WHERE (n > 1)": "publication",
    }

    def test_each_object_moves_the_listing(self) -> None:
        for statement, kind in self.CASES.items():
            with self.subTest(statement=statement):
                db = self.new_world("lc")
                self.psql.run(self.BASE, db)
                if "c_n_u" in statement:
                    self.psql.run("ALTER TABLE s.c ALTER COLUMN n SET NOT NULL; CREATE UNIQUE INDEX c_n_u ON s.c (n);", db)
                before = set(self.psql.catalog_listing(db))
                self.psql.run(statement, db)
                after = set(self.psql.catalog_listing(db))
                moved = {pg.listing_identity(line)[0] for line in before ^ after}
                self.assertIn(kind, moved, sorted(before ^ after))

    def test_every_identity_is_unique_and_a_clone_lists_the_same(self) -> None:
        from qworld import schema

        for fixture in sorted(_pg.FIXTURES.glob("*.sql")):
            with self.subTest(fixture=fixture.name):
                db = self.new_world("lu")
                schema.materialize_from_fixture(self.psql, db, fixture)
                self.psql.run(self.BASE, db)
                listing = self.psql.catalog_listing(db)
                identities = [pg.listing_identity(line) for line in listing]
                self.assertEqual(len(set(identities)), len(identities))
                clone = self.psql.clone_db(db, pg.world_db_name(pg.new_world_id("lu")))
                self.addCleanup(self.psql.drop_db, clone)
                self.assertEqual(self.psql.catalog_listing(clone), listing)


class UndeclaredDdlBesideADeclaredColumnTests(_pg.PgTestCase):
    """Pre-PR review, through the oracle: beside the declared ADD COLUMN, each undeclared
    change below read Confirmed. Each is now a Contradiction (the listing sees it) or refused before
    it runs (ALTER EXTENSION ... ADD); and with the lexer's check off, as SQL built at run time
    would pass it, a table hidden in an extension is still a Contradiction (its membership line)."""

    DECLARATION = '''
format = "qworld-effect/v2"
change = "coord_wu_authored_at_01"
lane = "web-alembic"
down_revision = "lasac_01"
safety = "write"
intent = "coord.work_units gains authored_at; nothing else changes."
scope = ["coord.work_units"]

[provenance]
authored_by = "session:00000000-0000-4000-8000-0000000000aa"
authored_from = "plan:2026-09-02-coord-work-units-carry-no-authoring-date#phase-A"
fixed_at = "2026-12-08T16:20:35Z"
independence = "retrospective"
change_sessions = ["session:00000000-0000-4000-8000-0000000000bb"]

[[effect]]
id = "add-authored-at"
kind = "schema"
add_column = { table = "coord.work_units", column = "authored_at", type = "timestamp with time zone", nullable = true }
'''
    ADD = "ALTER TABLE coord.work_units ADD COLUMN authored_at timestamptz NULL;\n"

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        import _world

        cls._world = _world

    def setUp(self) -> None:
        from qworld import effects, oracle

        self.built = self._world.build(self, "ud", declaration=self.DECLARATION,
                                       fixture=_pg.FIXTURES / "coord_wu_authored_at_01.sql", revision="lasac_01")
        declared = [e for e in self.built.declaration.effects if isinstance(e, effects.SchemaChange)]
        self.prediction = oracle.predict_catalog(self.psql, self.built.db, declared)

    def judge(self, sql: str) -> str:
        verdict, _expected, _observed = self._world.rehearse(self, self.built, sql, with_coverage=False,
                                                             prediction=self.prediction)
        return str(verdict.outcome)

    def test_the_declared_column_alone_is_clean_and_each_undeclared_change_is_seen(self) -> None:
        self.assertNotIn(self.judge(self.ADD), ("Contradiction", "Failure", "Surprise"))
        for extra in ("CREATE INDEX qw_idx ON coord.work_units (slug);",
                      "ALTER TABLE coord.work_units REPLICA IDENTITY FULL;",
                      'CREATE COLLATION coord.qw_coll FROM "C";',
                      "CREATE TEXT SEARCH CONFIGURATION coord.qw_ts (COPY = pg_catalog.simple);",
                      "CREATE TABLE coord.qw_child () INHERITS (coord.work_units);"):
            with self.subTest(extra=extra):
                self.assertEqual(self.judge(self.ADD + extra + "\n"), "Contradiction")

    def test_hiding_an_object_in_an_extension_is_refused_or_seen(self) -> None:
        hidden = {"table": "CREATE TABLE coord.qw_shadow AS SELECT * FROM coord.work_units;\n"
                           "ALTER EXTENSION plpgsql ADD TABLE coord.qw_shadow;\n",
                  "function": "CREATE FUNCTION coord.qw_hidden() RETURNS int LANGUAGE sql AS 'SELECT 1';\n"
                              "ALTER EXTENSION plpgsql ADD FUNCTION coord.qw_hidden();\n"}
        for name, extra in hidden.items():
            with self.subTest(hidden=name):
                with self.assertRaises(pg.UnsafeSqlError):
                    self.judge(self.ADD + extra)
                with mock.patch.object(pg, "check_rehearsable", lambda text: None):
                    self.assertEqual(self.judge(self.ADD + extra), "Contradiction")


class SqlstateTests(_pg.PgTestCase):
    def test_server_errors_carry_their_sqlstate(self) -> None:
        db = self.new_world("er")
        self.psql.run("CREATE TABLE t(id int primary key); INSERT INTO t VALUES (1);", db)
        with self.assertRaises(pg.PsqlError) as caught:
            self.psql.run("INSERT INTO t VALUES (1);", db)
        self.assertEqual(caught.exception.sqlstate, "23505")
        self.assertEqual(caught.exception.detail, "Key (id)=(1) already exists.")
        self.assertEqual(caught.exception.fields["CONSTRAINT NAME"], "t_pkey")
        with self.assertRaises(pg.PsqlError) as caught:
            self.psql.scalar("SELECT 1/0", db)
        self.assertEqual(caught.exception.sqlstate, "22012")
        with self.assertRaises(pg.PsqlError) as caught:
            self.psql.run("DO $$ BEGIN RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'tier refused'; END $$;", db)
        self.assertEqual((caught.exception.sqlstate, caught.exception.message), ("P0001", "tier refused"))

    def test_single_transaction_rolls_back_everything(self) -> None:
        db = self.new_world("tx")
        self.psql.run("CREATE TABLE t(id int);", db)
        with self.assertRaises(pg.PsqlError):
            self.psql.run("INSERT INTO t VALUES (1);\nINSERT INTO t VALUES ('x');", db, single_transaction=True)
        self.assertEqual(self.count_rows(db, "public.t"), 0)
        with self.assertRaises(pg.PsqlError):
            self.psql.run("INSERT INTO t VALUES (1);\nINSERT INTO t VALUES ('x');", db)
        self.assertEqual(self.count_rows(db, "public.t"), 1)


class SessionTests(_pg.PgTestCase):
    def test_every_session_is_pinned_and_lc_messages_is_left_alone(self) -> None:
        rows = dict((name, (setting, source)) for name, setting, source in self.psql.rows(
            "SELECT name, setting, source FROM pg_settings WHERE name IN ('TimeZone', 'DateStyle', "
            "'IntervalStyle', 'extra_float_digits', 'bytea_output', 'standard_conforming_strings', 'lc_messages')"))
        self.assertEqual(rows["TimeZone"], ("UTC", "client"))
        self.assertEqual(rows["DateStyle"], ("ISO, YMD", "client"))
        self.assertEqual(rows["IntervalStyle"], ("postgres", "client"))
        self.assertEqual(rows["extra_float_digits"], ("3", "client"))
        self.assertEqual(rows["bytea_output"], ("hex", "client"))
        self.assertEqual(rows["standard_conforming_strings"], ("on", "client"))
        self.assertNotEqual(rows["lc_messages"][1], "client")

    def test_settings_override_for_one_call(self) -> None:
        self.assertEqual(self.psql.scalar("SHOW TimeZone", settings={"TimeZone": "Asia/Tokyo"}), "Asia/Tokyo")
        self.assertEqual(self.psql.scalar("SELECT '2026-01-01 00:00:00+00'::timestamptz::text",
                                          settings={"TimeZone": "Asia/Tokyo"}), "2026-01-01 09:00:00+09")
        self.assertEqual(self.psql.scalar("SHOW TimeZone"), "UTC")

    def test_the_password_never_reaches_an_argv(self) -> None:
        secrets_seen = self.psql.secret_values()
        calls: list[list[str]] = []
        real_run = subprocess.run

        def recording_run(cmd, *args, **kwargs):
            calls.append(list(cmd))
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(pg.subprocess, "run", side_effect=recording_run):
            db = self.new_world("arg")
            self.psql.run("CREATE TABLE t(v text);", db)
            self.psql.copy_in(db, "public.t", ["v"], [["x"]])
            self.psql.copy_out(db, "SELECT v FROM t")
            self.psql.table_digests(db)
        self.assertGreaterEqual(len(calls), 4)
        for cmd in calls:
            for secret in secrets_seen:
                self.assertFalse(any(secret in arg for arg in cmd), cmd[:3])


class CopyRoundTripTests(_pg.PgTestCase):
    NASTY = [None, "", "\\N", "\\.", "line1\n\\.\nline3", "tab\there", 'quote"s', "back\\slash",
             "é漢字🙂", "\r\n", "NULL", " lead and trail ", ",comma,"]

    def test_text_values_survive_copy_in_and_copy_out_exactly(self) -> None:
        db = self.new_world("cp")
        self.psql.run("CREATE TABLE t(i int, v text);", db)
        rows = [[str(i), v] for i, v in enumerate(self.NASTY)]
        self.assertEqual(self.psql.copy_in(db, "public.t", ["i", "v"], rows), len(rows))
        self.assertEqual(self.psql.copy_out(db, "SELECT i, v FROM t ORDER BY i"), rows)

    def test_typed_values_round_trip_through_read_rows(self) -> None:
        db = self.new_world("ty")
        self.psql.run(
            "CREATE TABLE t(id uuid primary key, n int8, f4 real, f8 float8, num numeric, b bool, j jsonb, "
            "ts timestamptz, d date, by bytea, tags text[], iv interval);", db)
        table = Table("public", "t", columns=(
            Column("id", "uuid", "uuid", False), Column("n", "bigint", "int8", True),
            Column("f4", "real", "float4", True), Column("f8", "double precision", "float8", True),
            Column("num", "numeric", "numeric", True), Column("b", "boolean", "bool", True),
            Column("j", "jsonb", "jsonb", True), Column("ts", "timestamp with time zone", "timestamptz", True),
            Column("d", "date", "date", True), Column("by", "bytea", "bytea", True),
            Column("tags", "ARRAY", "_text", True, array_dims=1), Column("iv", "interval", "interval", True),
        ), pk=("id",))
        tokyo = dt.timezone(dt.timedelta(hours=9))
        values = [uuid.UUID(int=7), 2**62, 0.1, 1e-300, decimal.Decimal("12.3400"), False,
                  Json({"k": [1, None, "v"], "e": {}}), dt.datetime(2026, 5, 14, 9, 0, 0, 1, tzinfo=tokyo),
                  dt.date(2026, 2, 28), b"\x00\x01\xfe", ["a", None, "NULL", 'q"'], PgText("interval", "1 day 02:00:00")]
        nulls = [uuid.UUID(int=8)] + [None] * 11
        self.psql.copy_in(db, "public.t", list(table.column_names), [values, nulls])
        got = {r["id"]: r for r in self.psql.read_rows(db, table)}
        expected = dict(zip(table.column_names, values))
        expected["f4"] = float4_value(0.1)
        expected["ts"] = dt.datetime(2026, 5, 14, 0, 0, 0, 1, tzinfo=UTC)
        self.assertEqual(got[uuid.UUID(int=7)], expected)
        self.assertEqual(got[uuid.UUID(int=8)], dict(zip(table.column_names, nulls)))

    def test_float4_value_matches_postgresql(self) -> None:
        sample = [0.1, 1 / 3, 16777217.0, 3.4028234e38, 1.17549435e-38, 1.4e-45, 90521698.56270245,
                  63481591.62021258, 47453153.327883795, -483444.8842767591, 1192660.75, 279860.38726271293,
                  -56476.936190278386, 2.0 ** 100, 2.0 ** -126, 123456.789, 0.30000000000000004]
        sample += [struct.unpack("<f", struct.pack("<I", b))[0]
                   for b in range(0x00000001, 0x7f800000, 0x7f800000 // 97)]
        db = self.new_world("f4")
        self.psql.run("CREATE TABLE f(i int, r real);", db)
        self.psql.copy_in(db, "public.f", ["i", "r"], [[i, x] for i, x in enumerate(sample)])
        table = Table("public", "f", columns=(Column("i", "integer", "int4", True), Column("r", "real", "float4", True)))
        got = {row["i"]: row["r"] for row in self.psql.read_rows(db, table)}
        mismatches = [(x, got[i], float4_value(x)) for i, x in enumerate(sample) if got[i] != float4_value(x)]
        self.assertEqual(mismatches, [])
        self.assertGreater(len(sample), 100)


class EphemeralServerTests(unittest.TestCase):
    def test_a_server_is_local_only_keeps_its_password_off_argv_and_is_removed(self) -> None:
        if not pg.docker_available():
            _pg.unavailable("docker is not available", "QWORLD_REQUIRE_PG" if not os.environ.get("QWORLD_TEST_DSN")
                            else "QWORLD_REQUIRE_DOCKER")
        calls: list[list[str]] = []
        real_run = subprocess.run

        def recording_run(cmd, *args, **kwargs):
            calls.append(list(cmd))
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(pg.subprocess, "run", side_effect=recording_run):
            with pg.ephemeral_server() as server:
                self.assertRegex(server.name, r"^qworld-[0-9a-f]{8}$")
                self.assertEqual(pg.Psql(server.dsn).scalar("SELECT 1"), "1")
                port = real_run(["docker", "port", server.container_id, "5432/tcp"], capture_output=True, text=True)
                self.assertEqual(port.stdout.split(), [f"127.0.0.1:{server.port}"])
                self.assertNotIn(server.password, repr(server))
                container_id, password = server.container_id, server.password
        self.assertTrue(calls)
        for cmd in calls:
            self.assertFalse(any(password in arg for arg in cmd), cmd[:3])
        gone = real_run(["docker", "inspect", container_id], capture_output=True, text=True)
        self.assertNotEqual(gone.returncode, 0, "the container outlived ephemeral_server")


if __name__ == "__main__":
    unittest.main()
