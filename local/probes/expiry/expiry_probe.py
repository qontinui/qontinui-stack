#!/usr/bin/env python3
"""expiry_probe.py -- read every public name's certificate expiry (TLS) and its
registrable domain's expiry (RDAP), credential-free.

Plan 2026-12-06-in-house-services-beyond-aws-and-github, Phase 6 (now-list item
6; DECISIONS §2 row 10: Gatus's own domain-expiry check is UNVERIFIED, so RDAP is
read here instead). Run by substrate-probe-expiry.timer, installed by
local/probes/install.sh.

WHAT IT READS
  * TLS: the leaf certificate each name serves on :443 with SNI, read with
    `openssl s_client` WITHOUT verification, so an already-expired certificate
    is still read (and reported as expired) rather than becoming an error.
  * RDAP: https://rdap.org/domain/<registrable domain>, which redirects to the
    registry's own RDAP server; the `expiration` event is the domain's expiry.
    A TLD missing from IANA's RDAP bootstrap (rdap.org answers 404 for it) is read
    from the registry server named in RDAP_SERVERS instead: .io is a ccTLD that
    IANA's bootstrap does not list, and its registry (Identity Digital) serves
    RDAP at the address below (read 2026-12-07: 200, with an expiration event).
    The registrable domain is the last two labels (every public name today sits
    under .io, .com or .cloud; a multi-label suffix would need a suffix list).

WHAT IT WRITES
  * --state FILE: one JSON document, replaced atomically:
      {"schema": "qontinui-expiry-probe/v1", "ran_at": <iso>,
       "vm_import": "ok" | "failed: <why>" | "not configured", "names": [
         {"name", "domain", "cert_not_after"|null, "cert_error"|null,
          "domain_expires"|null, "domain_error"|null}, ...]}
    A field it could not read is null WITH its error; never a default date.
  * --vm URL (optional): the same facts as Prometheus samples, POSTed to
    VictoriaMetrics' /api/v1/import/prometheus, so vmalert's expiry rules
    (../vmalert/expiry.rules.yml) evaluate them:
      qontinui_probe_cert_expiry_timestamp_seconds{name}
      qontinui_probe_domain_expiry_timestamp_seconds{name,domain}
      qontinui_probe_expiry_read_ok{name,kind="cert"|"domain"}  1 read, 0 not
      qontinui_probe_expiry_last_run_timestamp_seconds
    A value it could not read is OMITTED (only read_ok=0 is sent), so this run
    adds no comparable sample for it. The rules read `last_over_time(...[7h])`,
    so for up to an hour after a failed read they still compare the PREVIOUS
    run's value, alongside QontinuiExpiryNotRead firing for the same name.

EXIT: 0 every name fully read | 1 something was not read (the state file still
records what was: an UNKNOWN, not a failure) | 2 usage / unreadable names file /
state not writable | 3 --vm given and the VictoriaMetrics import failed (the state
file records `vm_import`, and the reading turns it into `expiry unknown`).
Stdlib only; run it with `python3 -I`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

UA = "qontinui-expiry-probe/1"

# Registry RDAP bases for TLDs IANA's bootstrap (data.iana.org/rdap/dns.json)
# does not list, so rdap.org cannot redirect for them.
RDAP_SERVERS = {"io": "https://rdap.identitydigital.services/rdap"}


def read_names(path: str) -> list[str]:
    names: list[str] = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.split("#", 1)[0].strip()
            if line and line not in names:
                names.append(line)
    return names


def registrable(name: str) -> str:
    parts = name.rstrip(".").split(".")
    return ".".join(parts[-2:])


def iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cert_not_after(name: str, timeout: float = 15.0) -> float:
    """Epoch seconds of the served leaf certificate's notAfter. Raises on failure."""
    sc = subprocess.run(
        ["openssl", "s_client", "-connect", f"{name}:443", "-servername", name],
        input=b"", capture_output=True, timeout=timeout, check=False,
    )
    if b"BEGIN CERTIFICATE" not in sc.stdout:
        err = sc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError(f"no certificate served ({err[-1] if err else 'openssl s_client gave no certificate'})")
    x = subprocess.run(["openssl", "x509", "-noout", "-enddate"], input=sc.stdout,
                       capture_output=True, timeout=timeout, check=False)
    out = x.stdout.decode("ascii", "replace").strip()
    if x.returncode != 0 or not out.startswith("notAfter="):
        raise RuntimeError(f"openssl x509 could not read notAfter ({out or x.returncode})")
    return float(ssl.cert_time_to_seconds(out.split("=", 1)[1]))


def domain_expires(domain: str, base: str, timeout: float = 20.0) -> float:
    """Epoch seconds of the domain's RDAP `expiration` event. Raises on failure."""
    base = RDAP_SERVERS.get(domain.rsplit(".", 1)[-1], base)
    req = urllib.request.Request(f"{base.rstrip('/')}/domain/{domain}",
                                 headers={"Accept": "application/rdap+json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 -- fixed https base
        doc = json.loads(resp.read().decode("utf-8"))
    for ev in doc.get("events", []):
        if ev.get("eventAction") == "expiration" and ev.get("eventDate"):
            return dt.datetime.fromisoformat(ev["eventDate"].replace("Z", "+00:00")).timestamp()
    raise RuntimeError("RDAP answer carries no expiration event")


def prom_lines(rows: list[dict], ran_at: float) -> str:
    def lbl(v: str) -> str:
        return v.replace("\\", "\\\\").replace('"', '\\"')
    out = [f"qontinui_probe_expiry_last_run_timestamp_seconds {ran_at:.0f}"]
    for r in rows:
        n, d = lbl(r["name"]), lbl(r["domain"])
        ok_c = r["_cert_ts"] is not None
        ok_d = r["_dom_ts"] is not None
        out.append(f'qontinui_probe_expiry_read_ok{{name="{n}",kind="cert"}} {int(ok_c)}')
        out.append(f'qontinui_probe_expiry_read_ok{{name="{n}",kind="domain"}} {int(ok_d)}')
        if ok_c:
            out.append(f'qontinui_probe_cert_expiry_timestamp_seconds{{name="{n}"}} {r["_cert_ts"]:.0f}')
        if ok_d:
            out.append(f'qontinui_probe_domain_expiry_timestamp_seconds{{name="{n}",domain="{d}"}} {r["_dom_ts"]:.0f}')
    return "\n".join(out) + "\n"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    ap.add_argument("--names", required=True)
    ap.add_argument("--state", required=True)
    ap.add_argument("--vm", default="")
    ap.add_argument("--rdap", default="https://rdap.org")
    a = ap.parse_args(argv)
    try:
        names = read_names(a.names)
    except OSError as e:
        print(f"expiry-probe: cannot read {a.names}: {e}", file=sys.stderr)
        return 2
    if not names:
        print(f"expiry-probe: {a.names} names no public name", file=sys.stderr)
        return 2
    ran_at = dt.datetime.now(dt.timezone.utc).timestamp()
    dom_cache: dict[str, tuple[float | None, str | None]] = {}
    rows: list[dict] = []
    for n in names:
        d = registrable(n)
        r: dict = {"name": n, "domain": d, "_cert_ts": None, "_dom_ts": None,
                   "cert_not_after": None, "cert_error": None,
                   "domain_expires": None, "domain_error": None}
        try:
            r["_cert_ts"] = cert_not_after(n)
            r["cert_not_after"] = iso(r["_cert_ts"])
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as e:
            r["cert_error"] = str(e)[:300]
        if d not in dom_cache:
            try:
                dom_cache[d] = (domain_expires(d, a.rdap), None)
            except (urllib.error.URLError, OSError, ValueError, RuntimeError, json.JSONDecodeError) as e:
                dom_cache[d] = (None, str(e)[:300])
        r["_dom_ts"], r["domain_error"] = dom_cache[d]
        if r["_dom_ts"] is not None:
            r["domain_expires"] = iso(r["_dom_ts"])
        rows.append(r)

    vm_import = "not configured"
    if a.vm:
        body = prom_lines(rows, ran_at).encode("utf-8")
        req = urllib.request.Request(f"{a.vm.rstrip('/')}/api/v1/import/prometheus", data=body,
                                     method="POST", headers={"Content-Type": "text/plain", "User-Agent": UA})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=10) as resp:  # noqa: S310 -- loopback VM
                vm_import = "ok" if resp.status < 300 else f"failed: HTTP {resp.status}"
        except (urllib.error.URLError, OSError) as e:
            vm_import = f"failed: {e}"[:300]
        if vm_import != "ok":
            print(f"expiry-probe: VictoriaMetrics import {vm_import}", file=sys.stderr)

    doc = {"schema": "qontinui-expiry-probe/v1", "ran_at": iso(ran_at), "vm_import": vm_import,
           "names": [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]}
    try:
        os.makedirs(os.path.dirname(os.path.abspath(a.state)), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(a.state)), prefix=".expiry.")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
            fh.write("\n")
        os.replace(tmp, a.state)
    except OSError as e:
        print(f"expiry-probe: cannot write {a.state}: {e}", file=sys.stderr)
        return 2

    unread = [r["name"] for r in rows if r["_cert_ts"] is None or r["_dom_ts"] is None]
    for r in rows:
        print(f"{r['name']}: cert {r['cert_not_after'] or 'UNREAD (' + str(r['cert_error']) + ')'}; "
              f"domain {r['domain']} {r['domain_expires'] or 'UNREAD (' + str(r['domain_error']) + ')'}")
    if a.vm and vm_import != "ok":
        return 3
    return 1 if unread else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
