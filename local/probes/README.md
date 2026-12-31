# local/probes — the rack probes

Plan `2026-12-06-in-house-services-beyond-aws-and-github`, Phase 6 (DECISIONS D16,
D17, D22, D33), and plan `2026-12-23-devops-all-three-outage-witnesses-were-dark-when-the-production-host-vanished`.
Five probes; three run on the rack host that runs VictoriaMetrics, two run outside it.

| Probe | Where it runs | What it reads | Where its result goes | Registry row |
|---|---|---|---|---|
| vmalert 1.155.0 | rack, `substrate-vmalert.service` | coord's 31 alert rules (`qontinui-coord` `deploy/prometheus/*.rules.yml`, 6 files, taken at a recorded commit) + `vmalert/expiry.rules.yml` | VictoriaMetrics' `ALERTS` series. **Delivery is absent** (`-notifier.blackhole`) until the alert ingest door (D20) and the pager gate `f087856b` | S-065 |
| Gatus 5.38.0 | rack, `substrate-gatus.service` | every name in `public-names.txt` over HTTPS; coord on `/health` | `<root>/state/probes/gatus.db` (SQLite, 7 days of results); read on loopback by `probes_status.py`, which judges each name over a window (below) | S-066 |
| expiry probe | rack, `substrate-probe-expiry.timer` (6 h) | each name's certificate (TLS, unverified read, so an expired one is still read) and its domain's RDAP `expiration` | `<root>/state/probes/expiry.json` + VictoriaMetrics samples for the expiry rules | S-066a |
| coord-down dead-man | GitHub hosted runner, `.github/workflows/coord-dead-man.yml` (every 15 min) | coord's `/health` from the public internet, ten tries a run (no good answer is `down`, two or more failures `degraded`), and the rack Gatus heartbeat | the run summary and the `dead-man-verdict` artifact. **Delivers nothing** until gate `f087856b` | S-066b |
| outside witness | one machine of ours that is not nilan or nawa, `outside/outside_witness.py` (every minute) | coord's `/health`, with two control sites that tell a coord outage from this machine's own network | one desktop notification for each episode of `down` or `degraded` (below), and one when it ends; its own verdict log; the `COORD_OUTSIDE_WITNESS` Actions variable every 5 min | none |

Gatus's off-rack witness (D17) is its outbound heartbeat: `probes_status.py
heartbeat`, every 5 minutes, writes `RACK_GATUS_HEARTBEAT` (an Actions variable on
this repository) with the gh credential already on the rack host. The dead-man
reads that variable from outside the rack; a heartbeat that was older than 20 minutes
when the run was CREATED reads `stale`, and one whose Gatus did not answer reads
`unknown` -- never up. Creation time, because the variable's value is taken then while
the run may wait an hour in the hosted queue; the verdict's `queued_s` says how long.

### How a verdict is reached

No verdict rests on the latest answer alone, because in a partial outage some answers
are good. The rack reading and the outside witness look at the last 30 one-minute
results of a name:

| Verdict | Rule |
|---|---|
| `down` | 3 failures in a row. It wins over `degraded` |
| `degraded` | starts at 6 failures of the last 30, ends at 1 of 30 or fewer |
| `up` | neither, over a full window |
| `unknown` | fewer than 30 recent results and none of the above, or no recent result |

Failures over 1 h and 24 h are printed as numbers beside the verdict, for a leak too
slow to be `degraded`. The heartbeat names each degraded name with its counts.

## Install, check, read

```bash
bash local/probes/install.sh --dry-run     # what it would write
bash local/probes/install.sh --install     # refuses unless VictoriaMetrics answers on
                                           # 127.0.0.1:8428 and the start rule reads a free
                                           # slot; never forced (D16)
bash local/probes/install.sh --check       # files, pins, units, health, last oneshot runs,
                                           # and the probe slice's measured memory
bash local/probes/install.sh --reading     # the kill-rule re-read's step-8 lines
bash local/probes/install.sh --uninstall   # removes only files carrying its marker
```

`--ccfg` and `--coord-repo` default to the qontinui-claude-config and
qontinui-coord checkouts beside this repository's primary checkout.

### What outlives a memory stop

The substrate's memory watcher stops `substrate.target` when the host runs short, on
some days dozens of times. Gatus and its heartbeat timer are exempt: they start with the
user manager, not with the target, so the prober keeps probing while the rest is
stopped. vmalert and the expiry timer still stop, because without VictoriaMetrics they
have nothing to read or write. `--install` works while the target is stopped: it starts
the exempt units and leaves the others to the target. `--check` then judges the exempt
units as usual and reads `unknown` (exit 4), not a fault, for the stopped ones.

## The outside witness

```bash
python3 local/probes/outside/outside_witness.py probe       # one reading, nothing written
python3 local/probes/outside/outside_witness.py install     # refuses on nilan and nawa
python3 local/probes/outside/outside_witness.py check       # fails while the last notification tried was not accepted
python3 local/probes/outside/outside_witness.py drill       # the notification path, against
                                                            # a name that never answers
python3 local/probes/outside/outside_witness.py reading     # delays over the last 7 days, failures in 1 h and 24 h
python3 local/probes/outside/outside_witness.py uninstall   # keeps the verdict log
```

On Windows it is a scheduled task of the current user, on Linux a systemd user service;
neither needs administrator rights. It stores no credential: it publishes with the `gh`
sign-in already on the machine, or not at all with `--no-publish`. A machine at the rack's
own site cannot see the whole site go dark; the slower GitHub dead-man is the reader for
that. The notification is a stopgap that reaches only somebody at that desktop: paging
waits on gate `f087856b`.

## Binds (D33)

| Listener | Bind | Auth |
|---|---|---|
| vmalert HTTP `127.0.0.1:8880` | loopback | none (loopback only) |
| Gatus HTTP `127.0.0.1:8085` | loopback | none (loopback only) |
| expiry probe, heartbeat, outside witness | no listener | — |

## Memory (D16)

The two units that outlive a memory stop are the cost of seeing an outage at all: Gatus and
a oneshot, inside the same cap.

`substrate-probes.slice` caps vmalert, Gatus and both oneshots together at
256 MiB. `--check` prints the slice's current memory: resize on that measured
value, never on the design's estimate (first measurement on nawa, 2026-12-07:
69 MiB).

## Pins

`probes.pins.toml` pins the vmutils tarball (vmalert) and the Gatus binary's
sha256; `compose.pins.yml` carries the Gatus image digest under
`scripts/tests/test_image_pins.py`. Gatus publishes no release binaries, so the
installer copies `/gatus` out of the pinned image and checks it against
`binary_sha256`. Both pins are aged past the 14-day cooldown.

## What the rules can and cannot see today

coord's 31 rules evaluate coord's own metrics, and coord's `/metrics` is not
scraped into the rack's VictoriaMetrics (it answers 403 without coord's metrics
token). So today those rules evaluate over absent series: the four rules written
as `absent(...)` backstops go pending/firing, and the rest read no data. That is
an honest reading of what the rack can see; feeding coord's series in is a
separate step (it needs the metrics token through the broker, P11).
