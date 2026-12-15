#!/usr/bin/env python3
"""Turn RDS's ``pg_dumpall --roles-only --no-role-passwords`` output into SQL a
plain PostgreSQL 16 accepts and can re-run.

RDS owns roles a self-hosted server must not recreate (``rdsadmin``,
``rdsrepladmin``, ``rds_ad``; the predefined ``pg_*`` roles; ``postgres``), names
``rdsadmin`` as the grantor of memberships, and grants attributes no local role
should carry. So, statement by statement:

* ``CREATE ROLE x;`` -> created only if absent (re-runnable; ``qontinui_user`` may
  already exist from set-pg-password.sh). Reserved roles are skipped.
* ``ALTER ROLE x WITH ...;`` -> kept for non-reserved roles, with ``SUPERUSER``,
  ``REPLICATION`` and ``BYPASSRLS`` turned into their ``NO`` forms.
* ``GRANT a TO b ...;`` -> kept when neither side is RDS-internal; the
  ``GRANTED BY`` clause is dropped (its grantor does not exist here). ``a`` may be
  one of the stub roles restore.sh creates (``rds_superuser``, ...).
* everything else (SET, comments, psql meta-commands) is dropped.

Reads the file named on argv, writes SQL to stdout. Standard library only.
"""

from __future__ import annotations

import re
import sys

STUBS = {"rds_superuser", "rds_replication", "rds_iam", "rds_password"}
INTERNAL = {"rdsadmin", "rdsrepladmin", "rds_ad", "postgres"}
DANGEROUS = ("SUPERUSER", "REPLICATION", "BYPASSRLS")

_CREATE = re.compile(r'^CREATE ROLE ("?)(?P<n>[^";]+)\1;$')
_ALTER = re.compile(r'^ALTER ROLE ("?)(?P<n>[^" ]+)\1 (?P<rest>.*);$')
_GRANT = re.compile(r'^GRANT ("?)(?P<a>[^" ]+)\1 TO ("?)(?P<b>[^" ]+)\3(?P<rest>.*);$')


def reserved(name: str) -> bool:
    """A role this server must not create or alter."""
    return name in INTERNAL or name.startswith("pg_") or (name.startswith("rds") and name not in STUBS)


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _lit(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


def filter_roles(text: str) -> list[str]:
    out: list[str] = []
    for raw in text.splitlines():
        s = raw.strip()
        if m := _CREATE.match(s):
            n = m.group("n")
            if reserved(n) or n in STUBS:
                continue
            out.append(f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {_lit(n)}) "
                       f"THEN CREATE ROLE {_ident(n)}; END IF; END $$;")
        elif m := _ALTER.match(s):
            n = m.group("n")
            if reserved(n) or n in STUBS:
                continue
            rest = m.group("rest")
            for attr in DANGEROUS:
                rest = re.sub(rf"(?<![A-Z]){attr}\b", "NO" + attr, rest)
            out.append(f"ALTER ROLE {_ident(n)} {rest};")
        elif m := _GRANT.match(s):
            a, b = m.group("a"), m.group("b")
            if reserved(a) or reserved(b):
                continue
            rest = re.sub(r"\s+GRANTED BY\s+\S+", "", m.group("rest"))
            out.append(f"GRANT {_ident(a)} TO {_ident(b)}{rest};")
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: roles_filter.py roles.sql", file=sys.stderr)
        return 2
    with open(argv[1], encoding="utf-8") as f:
        print("\n".join(filter_roles(f.read())))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
