# local/probes — the rack probes

Plan `2026-12-06-in-house-services-beyond-aws-and-github`, Phase 6 (DECISIONS D16,
D17, D22, D33). Four probes; three run on the rack host that runs VictoriaMetrics,
one runs outside it.

| Probe | Where it runs | What it reads | Where its result goes | Registry row |
|---|---|---|---|---|
| vmalert 1.155.0 | rack, `substrate-vmalert.service` | coord's 31 alert rules (`qontinui-coord` `deploy/prometheus/*.rules.yml`, 6 files, taken at a recorded commit) + `vmalert/expiry.rules.yml` | VictoriaMetrics' `ALERTS` series. **Delivery is absent** (`-notifier.blackhole`) until the alert ingest door (D20) and the pager gate `f087856b` | S-065 |
| Gatus 5.38.0 | rack, `substrate-gatus.service` | every name in `public-names.txt` over HTTPS; coord on `/health` | in memory; read on loopback by `probes_status.py` | S-066 |
| expiry probe | rack, `substrate-probe-expiry.timer` (6 h) | each name's certificate (TLS, unverified read, so an expired one is still read) and its domain's RDAP `expiration` | `<root>/state/probes/expiry.json` + VictoriaMetrics samples for the expiry rules | S-066a |
| coord-down dead-man | GitHub hosted runner, `.github/workflows/coord-dead-man.yml` (every 15 min) | coord's `/health` from the public internet, and the rack Gatus heartbeat | the run summary and the `dead-man-verdict` artifact. **Delivers nothing** until gate `f087856b` | S-066b |

Gatus's off-rack witness (D17) is its outbound heartbeat: `probes_status.py
heartbeat`, every 5 minutes, writes `RACK_GATUS_HEARTBEAT` (an Actions variable on
this repository) with the gh credential already on the rack host. The dead-man
reads that variable from outside the rack; a heartbeat older than 20 minutes reads
`stale`, and one whose Gatus did not answer reads `unknown` -- never up.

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

## Binds (D33)

| Listener | Bind | Auth |
|---|---|---|
| vmalert HTTP `127.0.0.1:8880` | loopback | none (loopback only) |
| Gatus HTTP `127.0.0.1:8085` | loopback | none (loopback only) |
| expiry probe, heartbeat | no listener | — |

## Memory (D16)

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
