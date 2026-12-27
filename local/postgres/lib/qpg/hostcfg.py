"""Rendering and checking the host files the installer manages (D4, D15, D16).

``install.sh`` drives packages, the cluster and systemd; everything it WRITES
is rendered here, from the installed config, so the same code produces the
files and judges them in ``--check``. Every managed file starts with
:data:`MARKER`, which is how ``--uninstall`` recognises its own files.

The D4 isolation rule, as ``check_hba`` enforces it (re-vet 2026-10-16):

* coord connects with tokio-postgres ``NoTls``, so the APPLICATION ROLE may log
  in without TLS — but only to its database and only from a tailnet address,
  where WireGuard encrypts the connection;
* every other TCP client must use ``hostssl``, also only from the tailnet;
* everything else is ``reject``; ``trust`` appears nowhere;
* the server listens on its tailnet address and the unix socket only.
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import subprocess
from dataclasses import dataclass

from .config import DEFAULT_PATH, PLACEHOLDER, Config, ConfigError

# 2.59.0 to 2.60.1 end an asynchronous archive-push run at the first error, so one
# unreachable repository keeps WAL from all of them; 2.60.2 fixed it. install.sh
# reads this line.
PGBACKREST_MIN = "2.60.2"
MARKER = "# managed-by: qontinui-stack/local/postgres/install.sh"
HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATES = os.path.join(os.path.dirname(os.path.dirname(HERE)), "templates")


@dataclass
class Managed:
    path: str  # absolute, as on the host
    content: str
    mode: int


def _cidrs(cfg: Config) -> list[str]:
    raw = cfg.get("cluster", "tailnet_cidrs", fallback="100.64.0.0/10, fd7a:115c:a1e0::/48") or ""
    cidrs = [c.strip() for c in raw.split(",") if c.strip()]
    for c in cidrs:
        ipaddress.ip_network(c, strict=False)
    return cidrs


def _value(cfg: Config, section: str, key: str, allow_placeholders: bool, default: str | None = None) -> str:
    value = cfg.get(section, key, fallback=default)
    if value is None or not value.strip():
        raise ConfigError(f"[{section}] {key} is required")
    value = value.strip()
    if "\n" in value:  # a continuation line would inject lines into a rendered file
        raise ConfigError(f"[{section}] {key} is one line")
    if PLACEHOLDER in value and not allow_placeholders:
        raise ConfigError(f"[{section}] {key} still holds the {PLACEHOLDER} placeholder")
    return value


def cluster(cfg: Config) -> tuple[str, str]:
    version = cfg.get("cluster", "version", fallback="16") or "16"
    return version, cfg.get("cluster", "name", fallback="qontinui") or "qontinui"


def _template(name: str) -> str:
    with open(os.path.join(TEMPLATES, name), encoding="utf-8") as fh:
        return fh.read()


def _positive_int(section: str, key: str, value: str) -> str:
    """ASCII digits only: ``str.isdigit()`` also accepts ``²`` and ``٣``, which
    ``int()`` then refuses (or reads) where nothing catches it."""
    if not re.fullmatch(r"[0-9]+", value) or int(value) < 1:
        raise ConfigError(f"[{section}] {key} = {value} is not a positive integer")
    return value


STANZA_RE = r"[A-Za-z0-9_-]+"


def pgbackrest_stanza(cfg: Config) -> str:
    """The stanza reaches archive_command, the [stanza] header of pgbackrest.conf
    and every backup unit's ExecStart, so it is one word: a newline or a space
    in it would inject a line or an argument into each of them."""
    stanza = (cfg.get("pgbackrest", "stanza", fallback="qontinui") or "").strip() or "qontinui"
    if not re.fullmatch(STANZA_RE, stanza):
        raise ConfigError(f"[pgbackrest] stanza = {stanza!r}: only letters, digits, _ and -")
    return stanza


def render(cfg: Config, allow_placeholders: bool = False) -> list[Managed]:
    v = lambda s, k, d=None: _value(cfg, s, k, allow_placeholders, d)  # noqa: E731
    version, name = cluster(cfg)
    pgb = cfg.getbool("pgbackrest", "enabled", False)
    stanza = pgbackrest_stanza(cfg)
    values = {
        "marker": MARKER,
        "version": version,
        "cluster": name,
        "tailnet_address": v("cluster", "tailnet_address"),
        "port": v("cluster", "port", "5432"),
        "database": v("cluster", "database", "qontinui_db"),
        "app_role": cfg.app_role,
        "data_directory": v("cluster", "data_directory"),
        "ssl_cert_file": v("cluster", "ssl_cert_file"),
        "ssl_key_file": v("cluster", "ssl_key_file"),
        "archive_mode": "on" if pgb else "off",
        "archive_command": f"pgbackrest --stanza={stanza} archive-push %p" if pgb else "",
        "stanza": stanza,
        # Units always read the INSTALLED config, whichever file was rendered from.
        "config_path": DEFAULT_PATH,
        "partitions_oncalendar": cfg.get("partitions", "on_calendar", fallback="hourly") or "hourly",
    }
    cidrs = _cidrs(cfg)
    app_lines = "\n".join(
        f"host    {values['database']}  {values['app_role']}  {c}  scram-sha-256" for c in cidrs)
    ssl_lines = "\n".join(f"hostssl all  all  {c}  scram-sha-256" for c in cidrs)
    repl_users = (cfg.get("cluster", "replication_users") or "").strip()
    repl_lines = "\n".join(
        f"hostssl replication  {repl_users}  {c}  scram-sha-256" for c in cidrs) if repl_users else \
        "# (no physical replication users configured: [cluster] replication_users)"
    values.update(app_lines=app_lines, ssl_lines=ssl_lines, repl_lines=repl_lines)

    conf_dir = f"/etc/postgresql/{version}/{name}"
    files = [
        Managed(f"{conf_dir}/conf.d/50-qontinui.conf", _template("postgresql.conf.tmpl").format(**values), 0o644),
        Managed(f"{conf_dir}/pg_hba.conf", _template("pg_hba.conf.tmpl").format(**values), 0o640),
        Managed("/etc/postgresql-common/createcluster.d/50-qontinui.conf",
                _template("createcluster.conf.tmpl").format(**values), 0o644),
    ]
    units = ["follower.service", "seqsync.service", "seqsync.timer", "watchdog.service", "watchdog.timer",
             "partitions.service", "partitions.timer"]
    for unit in units:
        files.append(Managed(f"/etc/systemd/system/qontinui-pg-{unit}",
                             _template(f"systemd/qontinui-pg-{unit}").format(**values), 0o644))
    if pgb:
        repos = pgbackrest_repos(cfg, allow_placeholders)
        files.append(Managed(PGBACKREST_CONF,
                             render_pgbackrest(cfg, values, repos, allow_placeholders), 0o640))
        for repo in repos:
            files += _backup_units(repo, values)
    return files


# ----------------------------------------------------------------- pgBackRest
# D15 / D7 (2026-12-15 plan): any number of repositories, each a
# [pgbackrest.repoN] section, each encrypted with its OWN passphrase.
REPO_MAX = 4
REPO_TYPES = ("posix", "sftp", "s3", "azure", "gcs", "cifs")
# Keys of a [pgbackrest.repoN] section that steer the renderer instead of being
# emitted as repoN-<key>.
REPO_RESERVED = ("enabled", "type", "path", "process_max", "full_on_calendar", "diff_on_calendar",
                 "retention_full_days")
# Emitted by the renderer for every repository; a section may not override them,
# so no repository can be rendered unencrypted or with another retention.
REPO_MANAGED = ("cipher-type", "cipher-pass", "retention-full", "retention-full-type", "retention-diff",
                "retention-archive", "retention-archive-type", "bundle", "block")
# Secrets: never in pgbackrest.conf (which the repo's example and the installed
# config both feed); they live in the repository's conf.d secrets files.
REPO_SECRET_KEYS = ("s3-key", "s3-key-secret", "s3-token", "s3-sse-customer-key", "azure-key",
                    "sftp-private-key-passphrase")
# Option families that belong to one repository type.
REPO_FAMILIES = ("sftp", "s3", "azure", "gcs")
REQUIRED_BY_TYPE = {
    "sftp": ("sftp-host", "sftp-host-user", "sftp-private-key-file"),
    "s3": ("s3-endpoint", "s3-bucket", "s3-region"),
}
# TLS certificate checking for an object-store repository: every spelling
# pgBackRest accepts (the current name and its deprecated aliases) must be `y`.
VERIFY_TLS_KEYS = ("storage-verify-tls", "s3-verify-tls", "s3-verify-ssl", "azure-verify-tls")
# Host-key checking an SFTP repository may use: never `none`, and never
# `accept-new` (trust on first use) -- the operator seeds known_hosts.
SFTP_CHECK_TYPES = ("strict", "fingerprint")
# Backups to different repositories of one stanza run one at a time: every
# backup unit takes this lock (flock waits) before it starts pgBackRest. It lives
# in the units' own RuntimeDirectory (postgres-owned, 0700), not in the
# world-writable /run/lock, where any local user could create or hold it first.
BACKUP_LOCK_DIR = "qontinui-pg-backup"
BACKUP_LOCK = f"/run/{BACKUP_LOCK_DIR}/backup.lock"
# How long a backup waits for a sibling repository's run before its unit fails:
# above the longest measured full backup (repo2 over Tailscale, 10 h 27 min, in
# the 2026-12-17 cutover rehearsal: qontinui-dev-notes runbook
# 2026-12-15-production-off-aws-onto-nilan, window checklist), so a slow run
# queues the next one rather than failing it.
BACKUP_LOCK_WAIT_SECS = 43200
# How long a backup waits on a slow repository. pgBackRest's own defaults
# (io-timeout 60 s, protocol-timeout 1860 s, archive-timeout 60 s) fail a whole
# backup when one file sync or WAL arrival on a busy off-site disk takes longer:
# repo2 lost two diffs to "[052] timeout syncing file" on 2026-12-25, one after
# 5 h, and the next one passed with these values. A diff cannot be resumed, so
# each failure costs the entire run. pgBackRest needs protocol-timeout above
# db-timeout (1800 s). They go on the backup command only, never in
# pgbackrest.conf: archive-push tries every repository in one run, so a longer
# timeout there would let a stalled repository hold WAL back from the healthy ones.
BACKUP_TIMEOUTS = "--io-timeout=900 --protocol-timeout=3600 --archive-timeout=1800"
CONF_D = "/etc/pgbackrest/conf.d"
PGBACKREST_CONF = "/etc/pgbackrest/pgbackrest.conf"


@dataclass
class Repo:
    index: int
    type: str
    path: str
    options: list[tuple[str, str]]  # free-form, rendered as repoN-<key>=<value>
    process_max: str
    full_on_calendar: str
    diff_on_calendar: str
    retention_full_days: str

    @property
    def cipher_file(self) -> str:
        return f"{CONF_D}/qontinui-repo{self.index}-cipher.conf"

    @property
    def s3_file(self) -> str | None:
        return f"{CONF_D}/qontinui-repo{self.index}-s3.conf" if self.type == "s3" else None


def _repo_sections(cfg: Config) -> dict[int, str]:
    found: dict[int, str] = {}
    for section in cfg.p.sections():
        if not section.startswith("pgbackrest."):
            continue
        m = re.fullmatch(r"pgbackrest\.repo([1-9][0-9]*)", section)
        if not m or not 1 <= int(m.group(1)) <= REPO_MAX:
            raise ConfigError(f"[{section}] is not a repository section ([pgbackrest.repo1] .. "
                              f"[pgbackrest.repo{REPO_MAX}])")
        found[int(m.group(1))] = section
    return found


def pgbackrest_repos(cfg: Config, allow_placeholders: bool = False) -> list[Repo]:
    """The ENABLED repositories, validated. A disabled section is not rendered at
    all -- an indexed option of a repository pgBackRest knows of makes
    archive-push push to it -- so its placeholders are never an error."""
    repos: list[Repo] = []
    for index, section in sorted(_repo_sections(cfg).items()):
        for key, value in cfg.p.items(section):
            # Keys are case-sensitive here (optionxform=str): `Enabled` or `S3-Key`
            # would slip past every refusal below. A line break would inject lines.
            if key != key.lower():
                raise ConfigError(f"[{section}] {key}: keys are lower-case")
            if "\n" in value:
                raise ConfigError(f"[{section}] {key}: a value is one line")
        if cfg.get(section, "enabled") is None:
            raise ConfigError(f"[{section}] enabled is required (true or false)")
        if not cfg.getbool(section, "enabled", False):
            continue
        v = lambda k, d=None, s=section: _value(cfg, s, k, allow_placeholders, d)  # noqa: E731
        rtype = v("type")
        if rtype not in REPO_TYPES:
            raise ConfigError(f"[{section}] type = {rtype} is not one of {', '.join(REPO_TYPES)}")
        options: list[tuple[str, str]] = []
        for key, value in cfg.p.items(section):
            if key in REPO_RESERVED:
                continue
            value = value.strip()
            if key.startswith("repo") or key.startswith("pg") or "_" in key:
                raise ConfigError(f"[{section}] {key}: write pgBackRest's own option name without the repo "
                                  f"prefix (e.g. sftp-host), or one of {', '.join(REPO_RESERVED)}")
            if key in REPO_MANAGED:
                raise ConfigError(f"[{section}] {key} is set by the installer for every repository "
                                  "(aes-256-cbc, time retention, bundle, block) and may not be overridden")
            if key in REPO_SECRET_KEYS:
                raise ConfigError(f"[{section}] {key} is a secret: put it in the repository's conf.d file "
                                  f"({CONF_D}/qontinui-repo{index}-*.conf), never in this config")
            family = key.split("-", 1)[0]
            if family in REPO_FAMILIES and family != rtype:
                raise ConfigError(f"[{section}] {key} belongs to a {family} repository, not type = {rtype}")
            if not value:
                raise ConfigError(f"[{section}] {key} is empty")
            if PLACEHOLDER in value and not allow_placeholders:
                raise ConfigError(f"[{section}] {key} still holds the {PLACEHOLDER} placeholder")
            options.append((key, value))
        keys = dict(options)
        for key in REQUIRED_BY_TYPE.get(rtype, ()):
            if key not in keys:
                raise ConfigError(f"[{section}] {key} is required for a {rtype} repository")
        # TLS certificate checks for an object-store repository (s3, azure, gcs) stay on,
        # under the current option name and every deprecated alias.
        for key in VERIFY_TLS_KEYS:
            if key in keys and keys[key] != "y":
                raise ConfigError(f"[{section}] {key} = {keys[key]}: only y (the store's "
                                  "TLS certificate is always verified)")
        if rtype == "sftp":
            check = keys.get("sftp-host-key-check-type", "strict")
            if check not in SFTP_CHECK_TYPES:
                raise ConfigError(f"[{section}] sftp-host-key-check-type = {check}: only "
                                  f"{' or '.join(SFTP_CHECK_TYPES)} (the host key is pinned, never trusted on use)")
            if check == "fingerprint" and "sftp-host-fingerprint" not in keys:
                raise ConfigError(f"[{section}] sftp-host-key-check-type = fingerprint needs sftp-host-fingerprint")
        process_max = _positive_int(section, "process_max", v(
            "process_max", cfg.get("pgbackrest", "process_max", fallback="4") or "4"))
        retention = _positive_int(section, "retention_full_days", v(
            "retention_full_days", cfg.get("pgbackrest", "retention_full_days", fallback="35") or "35"))
        repos.append(Repo(
            index=index, type=rtype, path=v("path"), options=options, process_max=process_max,
            full_on_calendar=v("full_on_calendar", cfg.get("pgbackrest", "full_on_calendar",
                                                           fallback="Sun *-*-* 02:00:00")),
            diff_on_calendar=v("diff_on_calendar", cfg.get("pgbackrest", "diff_on_calendar",
                                                           fallback="Mon..Sat *-*-* 02:00:00")),
            retention_full_days=retention,
        ))
    if not repos:
        raise ConfigError("[pgbackrest] enabled = true needs at least one enabled [pgbackrest.repoN] section")
    return repos


def render_pgbackrest(cfg: Config, values: dict, repos: list[Repo], allow_placeholders: bool) -> str:
    v = lambda k, d=None: _value(cfg, "pgbackrest", k, allow_placeholders, d)  # noqa: E731
    lines = [MARKER,
             "# D15/D7: pgBackRest. Every repository is encrypted with its own passphrase, which is NOT",
             f"# here: it lives in {CONF_D}/qontinui-repoN-cipher.conf, generated on this host.",
             "# S3 credentials live in qontinui-repoN-s3.conf beside it, written by the operator.",
             "[global]"]
    for r in repos:
        p = f"repo{r.index}"
        lines += [f"{p}-type={r.type}", f"{p}-path={r.path}"]
        lines += [f"{p}-{k}={val}" for k, val in r.options]
        lines += [f"{p}-cipher-type=aes-256-cbc", f"{p}-retention-full-type=time",
                  f"{p}-retention-full={r.retention_full_days}", f"{p}-bundle=y", f"{p}-block=y"]
    lines += [
        # archive-push pushes every WAL segment to EVERY repository above. With
        # archive-async and pgBackRest >= PGBACKREST_MIN the healthy ones keep
        # receiving WAL while one is down; archive-push-queue-max bounds pg_wal
        # (D4), and a drop leaves a gap in every repository.
        "archive-async=y",
        f"archive-push-queue-max={v('archive_push_queue_max', '20GiB')}",
        "spool-path=/var/spool/pgbackrest",
        f"process-max={_positive_int('pgbackrest', 'process_max', v('process_max', '4'))}",
        "compress-type=zst",
        "start-fast=y",
        "log-level-file=detail",
        "",
        f"[{values['stanza']}]",
        f"pg1-path={values['data_directory']}",
        f"pg1-port={values['port']}",
        "pg1-socket-path=/var/run/postgresql",
        "",
    ]
    return "\n".join(lines)


def _backup_units(repo: Repo, values: dict) -> list[Managed]:
    out = []
    for kind in ("full", "diff"):
        unit_values = dict(values, repo=repo.index, repo_type=repo.type, process_max=repo.process_max,
                           backup_lock=BACKUP_LOCK, backup_lock_dir=BACKUP_LOCK_DIR,
                           backup_lock_wait=BACKUP_LOCK_WAIT_SECS, backup_timeouts=BACKUP_TIMEOUTS,
                           oncalendar=repo.full_on_calendar if kind == "full" else repo.diff_on_calendar)
        for ext in ("service", "timer"):
            out.append(Managed(f"/etc/systemd/system/qontinui-pg-backup-{kind}-repo{repo.index}.{ext}",
                               _template(f"systemd/qontinui-pg-backup-{kind}.{ext}").format(**unit_values),
                               0o644))
    return out


def _secret_file_checks(path: str, want_keys: list[str], root: str) -> list[tuple[bool, str]]:
    """Existence, mode, owner and non-empty keys of a secrets file; never its values."""
    full = os.path.join(root, path.lstrip("/")) if root else path
    if not os.path.exists(full):
        return [(False, f"{path}: exists")]
    st = os.stat(full)
    mode = st.st_mode & 0o777
    # pgBackRest runs as postgres (group postgres): 0600 root would pass a
    # "no wider" test and still be unreadable to it.
    out = [((mode & ~0o640) == 0 and bool(mode & 0o040), f"{path}: mode {oct(mode)} is 0o640 (group-readable, "
                                                          "no other access)")]
    if not root:
        import grp
        import pwd
        owner = pwd.getpwuid(st.st_uid).pw_name
        group = grp.getgrgid(st.st_gid).gr_name
        out.append((owner == "root" and group == "postgres", f"{path}: owner root:postgres [{owner}:{group}]"))
    try:
        with open(full, encoding="utf-8") as fh:
            present = {}
            for raw in fh:
                m = re.match(r"^\s*([A-Za-z0-9-]+)\s*=\s*(.*?)\s*$", raw)
                if m:
                    present[m.group(1)] = m.group(2)
    except OSError as exc:
        return out + [(False, f"{path}: readable ({exc.strerror})")]
    for key in want_keys:
        val = present.get(key, "")
        out.append((bool(val) and PLACEHOLDER not in val, f"{path}: {key} is set (value not shown)"))
    return out


def _postgres_has(st: os.stat_result, bits: int) -> bool:
    """Whether the mode gives the postgres user all of ``bits`` (an rwx digit)."""
    shift = 0
    try:
        import grp
        import pwd

        if st.st_uid == pwd.getpwnam("postgres").pw_uid:
            shift = 6
        elif st.st_gid == grp.getgrnam("postgres").gr_gid:
            shift = 3
    except (ImportError, KeyError):
        pass  # no postgres account: only the bits for others could admit it
    return st.st_mode & (bits << shift) == bits << shift


def _postgres_group_check(path: str, listed_as: str) -> tuple[bool, str]:
    """Real hosts only: a --root staging tree has no real owners."""
    import grp

    group = grp.getgrgid(os.stat(path).st_gid).gr_name
    return group == "postgres", f"{listed_as}: group postgres [{group}]"


def _postgres_dir_check(path: str, root: str, listed: bool) -> list[tuple[bool, str]]:
    """Whether pgBackRest, running as postgres, can enter ``path`` (and, with
    ``listed``, list it). Read as the mode bits: --check runs as root. A missing
    one is left to the file checks."""
    full = os.path.join(root, path.lstrip("/")) if root else path
    try:
        st = os.stat(full)
    except OSError:
        return []
    need = 0o5 if listed else 0o1
    ok = _postgres_has(st, need)
    fix = "" if ok else " (chown root:postgres and chmod 0750)"
    return [(ok, f"{path}: postgres can {'read and enter' if listed else 'enter'} it "
                 f"[{oct(st.st_mode & 0o777)}]{fix}")]


def _indexed_repo_options(text: str) -> list[tuple[int, str, str]]:
    """(index, full option name, value) for every repoN-* line of a pgBackRest
    file. An un-indexed ``repo-*`` name (pgBackRest's deprecated spelling, still
    read as repo1) counts as index 1."""
    found = []
    for raw in text.splitlines():
        m = re.match(r"^\s*(repo([0-9]*)-[A-Za-z0-9-]+)\s*=\s*(.*?)\s*$", raw)
        if m:
            found.append((int(m.group(2) or 1), m.group(1), m.group(3)))
    return found


def _weakened(name: str, value: str) -> str | None:
    """Why a repoN-* option turns a certificate or host-key check off, or None.
    The validator's rule, applied to what pgBackRest will actually read."""
    key = name.split("-", 1)[1]
    if key in VERIFY_TLS_KEYS and value != "y":
        return f"{name}={value} (only y: the store's TLS certificate is always verified)"
    if key == "sftp-host-key-check-type" and value not in SFTP_CHECK_TYPES:
        return f"{name}={value} (only {' or '.join(SFTP_CHECK_TYPES)}: the host key is pinned)"
    return None


def check_pgbackrest_version(text: str) -> tuple[bool, str]:
    """Judge the output of ``pgbackrest version`` against PGBACKREST_MIN."""
    m = re.fullmatch(r"pgBackRest ([0-9]+(?:\.[0-9]+)+)(\S*)", text.strip())
    if not m:
        return False, f"pgBackRest version is UNKNOWN (`pgbackrest version` said {text.strip()!r}; need {PGBACKREST_MIN})"
    have = tuple(int(n) for n in m.group(1).split("."))
    need = tuple(int(n) for n in PGBACKREST_MIN.split("."))
    # A suffix (2.60.2dev) is a build from before that release.
    ok = have > need or (have == need and not m.group(2))
    return ok, (f"pgBackRest {m.group(1)}{m.group(2)} (need {PGBACKREST_MIN} or newer: 2.59.0 to 2.60.1 stop "
                "pushing WAL to every repository when one is down)")


def _pgbackrest_version_text() -> str:
    try:
        return subprocess.run(["pgbackrest", "version"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def check_pgbackrest(cfg: Config, root: str, allow_placeholders: bool) -> list[tuple[bool, str]]:
    out: list[tuple[bool, str]] = []
    repos = pgbackrest_repos(cfg, allow_placeholders)
    enabled = {r.index for r in repos}
    path = os.path.join(root, "etc/pgbackrest/pgbackrest.conf") if root else "/etc/pgbackrest/pgbackrest.conf"
    try:
        with open(path, encoding="utf-8") as fh:
            pgb = fh.read()
    except OSError as exc:
        return [(False, f"cannot read pgbackrest.conf: {exc}")]
    queue = cfg.get("pgbackrest", "archive_push_queue_max", fallback="20GiB") or "20GiB"
    out.append((f"archive-push-queue-max={queue}" in pgb, f"pgBackRest archive-push-queue-max={queue} (D4)"))
    out.append(("archive-async=y" in pgb.splitlines(), "pgBackRest archive-async=y (with >= "
                                                         f"{PGBACKREST_MIN}, a down repository does not hold "
                                                         "WAL back from the others until the queue limit)"))
    if not root:
        out.append(check_pgbackrest_version(_pgbackrest_version_text()))
    out += _postgres_dir_check(os.path.dirname(CONF_D), root, listed=False)
    out += _postgres_dir_check(CONF_D, root, listed=True)
    for r in repos:
        out.append((f"repo{r.index}-cipher-type=aes-256-cbc" in pgb.splitlines(),
                    f"pgBackRest repo{r.index} ({r.type}) is encrypted (aes-256-cbc)"))
        out += _secret_file_checks(r.cipher_file, [f"repo{r.index}-cipher-pass"], root)
        if r.s3_file:
            out += _secret_file_checks(r.s3_file, [f"repo{r.index}-s3-key", f"repo{r.index}-s3-key-secret"], root)
    # Every repo-indexed option pgBackRest will read: from the main file and
    # every conf.d file. One for a repository that is not enabled makes
    # pgBackRest configure (or refuse) that repository; one set twice is an error.
    sources = [("pgbackrest.conf", pgb)]
    conf_d = os.path.join(root, CONF_D.lstrip("/")) if root else CONF_D
    if os.path.isdir(conf_d):
        for name in sorted(os.listdir(conf_d)):
            if name.endswith(".conf"):
                try:
                    # 0600 root reads fine here and not as postgres.
                    st = os.stat(os.path.join(conf_d, name))
                    # A --root staging tree has no real owners: group-read will do there.
                    if not (_postgres_has(st, 0o4) or (root and st.st_mode & 0o040)):
                        out.append((False, f"{CONF_D}/{name}: postgres can read it [{oct(st.st_mode & 0o777)}]"
                                           " (chown root:postgres and chmod 0640)"))
                    with open(os.path.join(conf_d, name), encoding="utf-8") as fh:
                        sources.append((f"conf.d/{name}", fh.read()))
                except OSError as exc:
                    out.append((False, f"{CONF_D}/{name}: readable ({exc.strerror})"))
    seen: dict[str, tuple[str, str]] = {}
    stray: list[str] = []
    twice: list[str] = []
    weak: list[str] = []
    for label, text in sources:
        for index, key, value in _indexed_repo_options(text):
            if index not in enabled:
                stray.append(f"{key} in {label}")
            canonical = f"repo{index}-{key.split('-', 1)[1]}"  # repo-path and repo1-path are one option
            if canonical in seen:
                first_key, first_label = seen[canonical]
                twice.append(f"{first_key} in {first_label} and {key} in {label}")
            seen[canonical] = (key, label)
            why = _weakened(key, value)
            if why:
                weak.append(f"{why} in {label}")
    out.append((not stray, "no pgBackRest option names a repository that is not enabled"
                + (f" — {', '.join(stray)} (move a retired repository's files out of {CONF_D})" if stray else "")))
    out.append((not twice, "no pgBackRest repository option is set twice" + (f" — {', '.join(twice)}" if twice else "")))
    # Whoever wrote the file: a conf.d file the installer does not render is read
    # by pgBackRest exactly like pgbackrest.conf.
    out.append((not weak, "no pgBackRest file turns TLS verification or SFTP host-key checking off"
                + (f" — {', '.join(weak)}" if weak else "")))
    return out


def sha256_tree(path: str) -> str:
    h = hashlib.sha256()
    for root, dirs, files in sorted(os.walk(path)):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for f in sorted(files):
            if f.endswith(".pyc"):
                continue
            full = os.path.join(root, f)
            h.update(os.path.relpath(full, path).encode())
            with open(full, "rb") as fh:
                h.update(hashlib.sha256(fh.read()).digest())
    return h.hexdigest()


# --------------------------------------------------------------------- checks
def _in_tailnet(address: str, cidrs: list[str]) -> bool:
    try:
        net = ipaddress.ip_network(address, strict=False)
    except ValueError:
        return False
    for c in cidrs:
        tn = ipaddress.ip_network(c, strict=False)
        if net.version == tn.version and net.subnet_of(tn):
            return True
    return False


@dataclass
class HbaRule:
    type: str
    database: str
    user: str
    address: str
    method: str
    raw: str


def hba_cidr(address: str, netmask: str) -> str:
    """An address + netmask pair (pg_hba's two-column form, and what
    pg_hba_file_rules reports for every rule) as CIDR, for either family.
    ipaddress parses a dotted netmask for IPv4 only: an IPv6 rule comes back
    from Postgres as e.g. fd7a:115c:a1e0:: + ffff:ffff:ffff::, which
    ip_network refuses, so the prefix length is counted from the mask's bits.
    A non-contiguous mask raises ValueError."""
    mask = ipaddress.ip_address(netmask)
    if mask.version != ipaddress.ip_address(address).version:
        raise ValueError(f"address {address!r} and netmask {netmask!r} are different families")
    bits = format(int(mask), f"0{mask.max_prefixlen}b")
    prefix = bits.count("1")
    if "01" in bits:
        raise ValueError(f"netmask {netmask!r} is not contiguous")
    return str(ipaddress.ip_network(f"{address}/{prefix}", strict=False))


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def parse_hba(text: str) -> list[HbaRule]:
    rules = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if parts[0] == "local":
            rules.append(HbaRule("local", parts[1], parts[2], "", parts[3] if len(parts) > 3 else "", raw))
            continue
        if len(parts) >= 6 and "/" not in parts[3] and _is_ip(parts[3]) and _is_ip(parts[4]):  # address + netmask form
            address = hba_cidr(parts[3], parts[4])
            method = parts[5]
        else:
            address, method = parts[3], parts[4] if len(parts) > 4 else ""
        rules.append(HbaRule(parts[0], parts[1], parts[2], address, method, raw))
    return rules


def check_hba_rules(rules: list[HbaRule], cfg: Config) -> list[tuple[bool, str]]:
    cidrs = _cidrs(cfg)
    database = cfg.get("cluster", "database", fallback="qontinui_db") or "qontinui_db"
    app = cfg.app_role
    out: list[tuple[bool, str]] = []
    app_nontls = 0
    tls = 0
    for r in rules:
        if r.method == "trust":
            out.append((False, f"pg_hba: trust is forbidden: {r.raw.strip()}"))
            continue
        if r.type == "local" or r.method == "reject":
            continue
        if r.type in ("host", "hostnossl"):
            ok = r.database == database and r.user == app and _in_tailnet(r.address, cidrs)
            out.append((ok, f"pg_hba: non-TLS admitted only for {app} on {database} from the tailnet: {r.raw.strip()}"))
            app_nontls += ok
        elif r.type == "hostssl":
            ok = _in_tailnet(r.address, cidrs) and r.method in ("scram-sha-256", "cert")
            out.append((ok, f"pg_hba: TLS client from the tailnet with scram/cert: {r.raw.strip()}"))
            tls += ok
        else:
            out.append((False, f"pg_hba: connection type {r.type} is not allowed: {r.raw.strip()}"))
    out.append((app_nontls > 0,
                f"pg_hba: the application role's non-TLS tailnet login exists (coord is NoTls) [{app_nontls}]"))
    out.append((tls > 0, f"pg_hba: every other client is hostssl [{tls} hostssl rule(s)]"))
    return out


def check_listen(listen: str, ssl: str, cfg: Config) -> list[tuple[bool, str]]:
    cidrs = _cidrs(cfg)
    addrs = [a.strip() for a in listen.split(",") if a.strip()]
    ok = bool(addrs) and all(_in_tailnet(a, cidrs) for a in addrs)
    return [
        (ok, f"listen_addresses holds tailnet addresses only (plus the unix socket) [{listen}]"),
        (ssl.lower() in ("on", "true"), f"ssl = on [{ssl}]"),
    ]


def conf_value(text: str, key: str) -> str | None:
    found = None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        m = re.match(rf"^{re.escape(key)}\s*=\s*(.*)$", line)
        if m:
            found = m.group(1).strip().strip("'")
    return found


def preload_list(value: str | None) -> list[str]:
    """The library names in a shared_preload_libraries value, one entry per name."""
    return [n.strip().strip('"') for n in (value or "").split(",") if n.strip()]


def check_preload(value: str | None) -> tuple[bool, str]:
    return ("pg_stat_statements" in preload_list(value),
            f"shared_preload_libraries includes pg_stat_statements (coord's db-scope pre-flight) [{value or ''}]")


def check_files(cfg: Config, root: str, allow_placeholders: bool = False) -> list[tuple[bool, str]]:
    out: list[tuple[bool, str]] = []
    rendered = render(cfg, allow_placeholders)
    for m in rendered:
        path = os.path.join(root, m.path.lstrip("/")) if root else m.path
        try:
            with open(path, encoding="utf-8") as fh:
                current = fh.read()
        except OSError as exc:
            out.append((False, f"{m.path}: missing ({exc.strerror})"))
            continue
        out.append((current == m.content, f"{m.path}: matches the rendered content"))
        mode = os.stat(path).st_mode & 0o777
        out.append(((mode & ~m.mode) == 0, f"{m.path}: mode {oct(mode)} no wider than {oct(m.mode)}"))
        if m.path == PGBACKREST_CONF:
            # pgBackRest reads it as postgres, so "no wider" is not enough.
            out.append((bool(mode & 0o040), f"{m.path}: group-readable [{oct(mode)}]"))
            if not root:
                out.append(_postgres_group_check(path, m.path))
    version, name = cluster(cfg)
    hba_path = os.path.join(root, f"etc/postgresql/{version}/{name}/pg_hba.conf") if root else \
        f"/etc/postgresql/{version}/{name}/pg_hba.conf"
    conf_path = os.path.join(root, f"etc/postgresql/{version}/{name}/conf.d/50-qontinui.conf") if root else \
        f"/etc/postgresql/{version}/{name}/conf.d/50-qontinui.conf"
    try:
        with open(hba_path, encoding="utf-8") as fh:
            out += check_hba_rules(parse_hba(fh.read()), cfg)
        with open(conf_path, encoding="utf-8") as fh:
            conf = fh.read()
        out += check_listen(conf_value(conf, "listen_addresses") or "", conf_value(conf, "ssl") or "", cfg)
        out.append((conf_value(conf, "wal_level") == "logical", "wal_level = logical"))
        out.append((conf_value(conf, "password_encryption") == "scram-sha-256", "password_encryption = scram-sha-256"))
        out.append(("jsonlog" in (conf_value(conf, "log_destination") or ""),
                    "log_destination includes jsonlog (the follower reads apply errors there)"))
        out.append((conf_value(conf, "max_sync_workers_per_subscription") == "1",
                    "max_sync_workers_per_subscription = 1 (D3)"))
        out.append(check_preload(conf_value(conf, "shared_preload_libraries")))
    except OSError as exc:
        out.append((False, f"cannot read the cluster config: {exc}"))
    if cfg.getbool("pgbackrest", "enabled", False):
        out += check_pgbackrest(cfg, root, allow_placeholders)
    cfg_path = cfg.path
    if os.path.exists(cfg_path):
        mode = os.stat(cfg_path).st_mode & 0o777
        out.append(((mode & 0o007) == 0, f"{cfg_path} is not world-readable (it names DSNs) [{oct(mode)}]"))
    a4 = cfg.a4_violations()
    out.append((not a4, "A4: no coord source in the follower config after Phase 8" + (f" — {a4}" if a4 else "")))
    return out
