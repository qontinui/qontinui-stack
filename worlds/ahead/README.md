# Declarations written before their change

A declaration counts as evidence only when it landed before any version of its change did
(`../DESIGN.md` §13). So it is committed here first, on its own, while the change does not exist.
`../coord/` keeps the recorded cases, whose declarations were all written after their change shipped.

| File | When it lands |
|---|---|
| `declarations/<change>.effect.toml` | first, in a pull request that holds no version of the change |
| `mutants/<change>/<name>.sql`, `fixtures/<change>.sql` | after the declaration has landed and before the rehearsal |

The change itself never lands here. It lives in its own repository.

- **The declaration is final before its first mutant lands**, its list of mutants included. A correction is a
  new version, whose landing is counted from its own bytes. A mutant of a `.sql` change is close enough to it that
  the firewall can read it as a draft of the change, so a correction after a mutant reads as written after the
  change, for good: deleting the mutant does not take it out of the history. That is also why mutants do not land
  with the declaration.
- **A declaration stays at its path.** Its landing is read there, so moving it, to `../coord/` for example, starts
  its clock again.
- **The sessions are apart.** Whoever writes the change has written neither the fixture nor any part of qworld.
  Otherwise the rehearsal does not count. Whether they also wrote the declaration is recorded and decides nothing.
- **This repository is public.** A declaration holds no production value, count or id. Its own session id goes into
  `../coord/public-tokens.toml` in the same pull request.

To rehearse for evidence, pass `--host-landings`, `--change-repo` and `--inputs-repo`, with the change's file from its
own repository. A `web-alembic` change also needs `--alembic` and the migrator image: a file that psql ran is not that
change (`../README.md`).

`tests/test_ahead.py` reads every file here. It refuses a declaration that could not count as evidence by its own
words: one that is not `temporal`, names a commit of its change, has a `[rehearsal]` block or no source but the
revision's docstring. It also refuses one with another name than its change or the name of a recorded case, and any
file that is not in the table or that no declaration here calls for. It does not need the mutant files.
