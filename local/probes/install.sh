#!/usr/bin/env bash
# install.sh - install (or check / read / remove) the rack PROBES in user space,
# as services of the substrate base: vmalert, Gatus, the expiry probe and Gatus's
# outbound heartbeat. The fourth probe, the coord-down dead-man, is not installed
# here: it is .github/workflows/coord-dead-man.yml in this repository, and runs
# on GitHub's hosted runners, outside the rack. Nor is the outside witness
# (outside/outside_witness.py), which installs itself on a machine off the rack.
#
# Plan: 2026-12-06-in-house-services-beyond-aws-and-github, Phase 6 (D16, D17,
#       D22, D33; [J2 M6]: the configuration lives in qontinui-stack).
#
# PRECONDITIONS (each refuses, exit 2, nothing written):
#   * Linux, systemd user manager.
#   * the substrate base: qontinui-claude-config's `install-substrate-base.sh
#     --check` exits 0. The base owns substrate.slice / substrate.target and the
#     memory watcher; SUBSTRATE_ROOT comes from its substrate.env.
#   * VictoriaMetrics answers http://127.0.0.1:8428/health with 200, or is
#     installed here (substrate-vmetrics.service) and stopped because
#     substrate.target is stopped -- the probes are installed BESIDE it
#     (install-substrate-telemetry.sh), on the host that runs it, and nowhere
#     else.
#   * the start rule (qontinui-claude-config scripts/lib/substrate-placement.sh)
#     reads a free session slot. It is NEVER forced (D16): there is no --force.
#   * every pin in probes.pins.toml has aged past its cooldown.
#
# USAGE
#   install.sh --install | --check | --dry-run | --reading | --uninstall
#     --ccfg DIR          the qontinui-claude-config checkout (default: found
#                         beside this repository's primary checkout)
#     --coord-repo DIR    the qontinui-coord checkout the alert rules are read
#                         from (same default)
#     --coord-rules-ref R install only: the coord ref to take deploy/prometheus/
#                         *.rules.yml from (default origin/main, after a fetch).
#                         The resolved commit is recorded in probes.env, and
#                         --check compares the installed rules with THAT commit.
#
# WHAT IT WRITES (no root). Units in ${XDG_CONFIG_HOME:-~/.config}/systemd/user:
#   substrate-probes.slice           MemoryMax=256M, shared by everything below
#                                    (D16: 256 MiB, resized on measured RSS --
#                                    --check prints the slice's current memory)
#   substrate-vmalert.service        vmalert 1.155.0 on 127.0.0.1:8880; rules =
#                                    coord's deploy/prometheus/*.rules.yml (31
#                                    rules, 6 files) + vmalert/expiry.rules.yml;
#                                    datasource and ALERTS remote-write =
#                                    VictoriaMetrics 127.0.0.1:8428;
#                                    -notifier.blackhole: DELIVERY IS ABSENT (D22)
#   substrate-gatus.service          Gatus 5.38.0 on 127.0.0.1:8085, gatus/config.yaml
#   substrate-probe-expiry.{service,timer}     expiry/expiry_probe.py every 6 h
#   substrate-probe-heartbeat.{service,timer}  probes_status.py heartbeat every 5 min
#   Gatus and its heartbeat are WantedBy=default.target and OUTLIVE a stop of
#   substrate.target: the base's watcher stops it many times a day, and a prober
#   that goes dark with it cannot witness an outage (plan 2026-12-23-devops-all-
#   three-outage-witnesses-were-dark-when-the-production-host-vanished, D1; it
#   amends D16 for the prober only). vmalert and the expiry probe need
#   VictoriaMetrics, so they stay PartOf= and WantedBy= substrate.target.
# Under <root>: etc/probes/{gatus.yaml,public-names.txt,probes.env,rules/*.yml},
#   libexec/probes/{expiry_probe.py,probes_status.py}, bin/{vmalert-prod,gatus},
#   bin/.probe-pins, state/probes/ (expiry.json, and Gatus's results in
#   gatus.db, which --uninstall leaves). Each written file's FIRST line is the marker
#   below; --uninstall removes only marked files (binaries: only those .probe-pins names).
#
# BINDS (D33): vmalert 127.0.0.1:8880, Gatus 127.0.0.1:8085, both loopback, no
#   authentication (loopback only). The expiry probe and the heartbeat listen on
#   nothing. Outbound: HTTPS to every public name, to RDAP servers, and (the
#   heartbeat) to api.github.com with the gh credential already on this host.
#
# WHAT IT NEVER DOES: use sudo, restart a runner or supervisor, touch the
#   telemetry services, deliver an alert, or install without a free slot.
#
# EXIT: 0 ok | 1 --check found drift / something down | 2 refused (nothing
#   written) | 3 install PARTIALLY applied (run --check, fix, re-run) |
#   4 --check UNKNOWN (something could not be read, or
#   substrate.target is stopped and what stops with it was not judged) | 64 usage.
set -u

MARK='# managed-by: qontinui-stack/local/probes/install.sh'
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
HERE="$(dirname "$SELF")"
PINS_TOML="$HERE/probes.pins.toml"
SYSTEMCTL=${SUBSTRATE_PROBES_SYSTEMCTL:-systemctl --user}
# Units that outlive substrate.target, and units that stop with it.
ALWAYS_SERVICES="substrate-gatus.service"
ALWAYS_TIMERS="substrate-probe-heartbeat.timer"
TARGET_SERVICES="substrate-vmalert.service"
TARGET_TIMERS="substrate-probe-expiry.timer"
SERVICES="$TARGET_SERVICES $ALWAYS_SERVICES"
TIMERS="$TARGET_TIMERS $ALWAYS_TIMERS"
UNITS="substrate-probes.slice $SERVICES substrate-probe-expiry.service substrate-probe-heartbeat.service $TIMERS"
VM_HEALTH=http://127.0.0.1:8428/health

say() { printf 'probes-install: %s\n' "$*"; }
refuse() { printf 'probes-install: REFUSED: %s\n' "$*" >&2; exit 2; }
sc() { $SYSTEMCTL "$@"; }
marked() { [ -f "$1" ] && [ "$(head -n 1 "$1")" = "$MARK" ]; }
regular_or_absent() { [ ! -L "$1" ] && { [ ! -e "$1" ] || [ -f "$1" ]; }; }
health_code() {
  local c; c="$(curl -s --noproxy '*' -o /dev/null --connect-timeout 2 --max-time 5 -w '%{http_code}' "$1" 2>/dev/null)" || true
  printf '%s' "${c:-000}"
}

# pin <name> <key> -> the value from probes.pins.toml (python tomllib; stdlib).
pin() {
  python3 -I - "$PINS_TOML" "$1" "$2" <<'PY'
import sys, tomllib
doc = tomllib.load(open(sys.argv[1], "rb"))
for p in doc.get("pin", []):
    if p.get("name") == sys.argv[2]:
        print(p[sys.argv[3]]); break
else:
    sys.exit(3)
PY
}
# pins_aged: every pin's pinned_at - released_at >= cooldown_days.
pins_aged() {
  python3 -I - "$PINS_TOML" <<'PY'
import sys, tomllib, datetime as dt
doc = tomllib.load(open(sys.argv[1], "rb"))
cd = int(doc["cooldown_days"]); bad = []
for p in doc["pin"]:
    gap = (dt.date.fromisoformat(p["pinned_at"]) - dt.date.fromisoformat(p["released_at"])).days
    if gap < cd: bad.append(f"{p['name']} pinned {gap} days after release (< {cd})")
print("; ".join(bad)); sys.exit(1 if bad else 0)
PY
}

# ---- locating the sibling checkouts --------------------------------------------
# The workspace root is the directory holding this repository's PRIMARY checkout
# (git's common dir is <primary>/.git, also from a linked worktree).
workspace_root() {
  local common; common="$(git -C "$HERE" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" || return 1
  dirname "$(dirname "$common")"
}

# ---- renderers -------------------------------------------------------------------
render_slice() {
  cat <<EOF
$MARK
[Unit]
Description=Qontinui rack probes (vmalert, Gatus, expiry, heartbeat): 256 MiB shared (D16)
[Slice]
MemoryMax=256M
MemorySwapMax=0
CPUWeight=20
TasksMax=512
EOF
}
# unit_lines / install_lines <target|always>: how a unit is tied to
# substrate.target, in one place, so no unit can be half in and half out.
unit_lines() { case "$1" in target) echo "PartOf=substrate.target" ;; always) ;; *) return 1 ;; esac; }
install_lines() {
  echo "[Install]"
  case "$1" in target) echo "WantedBy=substrate.target" ;; always) echo "WantedBy=default.target" ;; *) return 1 ;; esac
}
render_service() { # target|always desc execstart gomemlimit [extra Environment= lines...]
  local tie=$1 desc=$2 exec=$3 gml=$4; shift 4
  cat <<EOF
$MARK
[Unit]
Description=$desc
EOF
  unit_lines "$tie"
  [ "$tie" = target ] && echo "After=substrate-vmetrics.service"
  cat <<EOF
After=network.target
[Service]
Slice=substrate-probes.slice
ExecStart=$exec
Restart=on-failure
RestartSec=10
LogRateLimitIntervalSec=30s
LogRateLimitBurst=500
Environment=GOMAXPROCS=2
Environment=GOMEMLIMIT=$gml
EOF
  # The heavy, replaceable half dies first when memory runs out; a 20 MB prober
  # is worth most exactly then, so it takes the default score.
  [ "$tie" = target ] && echo "OOMScoreAdjust=900"
  local e; for e in "$@"; do echo "Environment=$e"; done
  install_lines "$tie"
}
render_oneshot() { # target|always desc execstart
  cat <<EOF
$MARK
[Unit]
Description=$2
EOF
  unit_lines "$1"
  cat <<EOF
[Service]
Type=oneshot
Slice=substrate-probes.slice
ExecStart=$3
TimeoutStartSec=10min
EOF
}
render_timer() { # target|always desc oncalendar-or-empty onunitactive
  cat <<EOF
$MARK
[Unit]
Description=$2
EOF
  unit_lines "$1"
  cat <<EOF
[Timer]
OnActiveSec=1min
EOF
  [ -n "$3" ] && printf 'OnCalendar=%s\nPersistent=true\n' "$3"
  [ -n "$4" ] && printf 'OnUnitActiveSec=%s\n' "$4"
  echo "AccuracySec=30s"
  install_lines "$1"
}
with_mark() { echo "$MARK"; cat "$1"; }

TMPD=""
RENDERED=()   # "<rendered>|<dest>|<mode>"
render_all() { # needs ROOT, COORD_REPO, COORD_SHA
  TMPD="$(mktemp -d)"; trap 'rm -rf "$TMPD"' EXIT
  local E="$ROOT/etc/probes" L="$ROOT/libexec/probes" f b
  render_slice >"$TMPD/substrate-probes.slice"
  render_service target "vmalert $(pin vmalert version) (rack probes; delivery absent)" \
    "$ROOT/bin/vmalert-prod -rule=$E/rules/*.yml -datasource.url=http://127.0.0.1:8428 -remoteWrite.url=http://127.0.0.1:8428 -remoteRead.url=http://127.0.0.1:8428 -notifier.blackhole -httpListenAddr=127.0.0.1:8880 -evaluationInterval=1m" \
    96MiB >"$TMPD/substrate-vmalert.service"
  render_service always "Gatus $(pin gatus version) (rack prober; loopback)" "$ROOT/bin/gatus" 96MiB \
    "GATUS_CONFIG_PATH=$E/gatus.yaml" "GATUS_LOG_LEVEL=WARN" \
    "GATUS_STORAGE_PATH=$ROOT/state/probes/gatus.db" >"$TMPD/substrate-gatus.service"
  render_oneshot target "Qontinui expiry probe (RDAP + TLS for every public name)" \
    "/usr/bin/python3 -I $L/expiry_probe.py --names $E/public-names.txt --state $ROOT/state/probes/expiry.json --vm http://127.0.0.1:8428" \
    >"$TMPD/substrate-probe-expiry.service"
  render_timer target "Qontinui expiry probe, every 6 hours" '*-*-* 00/6:07:00' '' >"$TMPD/substrate-probe-expiry.timer"
  render_oneshot always "Rack Gatus outbound heartbeat to the off-rack dead-man (D17)" \
    "/usr/bin/python3 -I $L/probes_status.py heartbeat" >"$TMPD/substrate-probe-heartbeat.service"
  render_timer always "Rack Gatus heartbeat, every 5 minutes" '' 5min >"$TMPD/substrate-probe-heartbeat.timer"
  local u; for u in $UNITS; do RENDERED+=("$TMPD/$u|$UNIT_DIR/$u|0644"); done

  with_mark "$HERE/gatus/config.yaml" >"$TMPD/gatus.yaml"
  with_mark "$HERE/public-names.txt" >"$TMPD/public-names.txt"
  with_mark "$HERE/expiry/expiry_probe.py" >"$TMPD/expiry_probe.py"
  with_mark "$HERE/probes_status.py" >"$TMPD/probes_status.py"
  printf '%s\nCOORD_RULES_REF=%s\n' "$MARK" "$COORD_SHA" >"$TMPD/probes.env"
  RENDERED+=("$TMPD/gatus.yaml|$E/gatus.yaml|0644" "$TMPD/public-names.txt|$E/public-names.txt|0644"
             "$TMPD/probes.env|$E/probes.env|0644"
             "$TMPD/expiry_probe.py|$L/expiry_probe.py|0644" "$TMPD/probes_status.py|$L/probes_status.py|0644")
  mkdir -p "$TMPD/rules"
  { echo "$MARK"; echo "# source: qontinui-stack local/probes/vmalert/expiry.rules.yml"; cat "$HERE/vmalert/expiry.rules.yml"; } >"$TMPD/rules/qontinui-expiry.rules.yml"
  RENDERED+=("$TMPD/rules/qontinui-expiry.rules.yml|$E/rules/qontinui-expiry.rules.yml|0644")
  RULE_NAMES=(qontinui-expiry.rules.yml)
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    b="$(basename "$f")"
    { echo "$MARK"; echo "# source: qontinui-coord@$COORD_SHA $f"; git -C "$COORD_REPO" show "$COORD_SHA:$f"; } >"$TMPD/rules/$b" \
      || return 1
    RENDERED+=("$TMPD/rules/$b|$E/rules/$b|0644"); RULE_NAMES+=("$b")
  done < <(git -C "$COORD_REPO" ls-tree --name-only "$COORD_SHA" deploy/prometheus/ | grep '\.rules\.yml$')
  [ "${#RULE_NAMES[@]}" -gt 1 ] || return 1
}

write_file() { # src dst mode
  local t
  regular_or_absent "$2" || { say "FAILED: $2 is not a regular file; not written through" >&2; return 1; }
  mkdir -p "$(dirname "$2")" || return 1
  t="$(mktemp "$(dirname "$2")/.probes-new.XXXXXX")" || return 1
  if cp "$1" "$t" && chmod "$3" "$t" && mv -fT "$t" "$2"; then return 0; fi
  rm -f "$t"; return 1
}

# pins_ok: each binary present and hashing to probes.pins.toml binary_sha256.
pins_ok() {
  local n bin want got
  for n in vmalert gatus; do
    bin="$(pin "$n" binary)"; want="$(pin "$n" binary_sha256)"
    [ -x "$ROOT/bin/$bin" ] || return 1
    got="$(sha256sum "$ROOT/bin/$bin" | cut -d' ' -f1)"
    [ -n "$want" ] && [ "$got" = "$want" ] || return 1
  done
}

fetch_binaries() { # into $ROOT/bin, verified
  local tmp url sha bin got img path
  mkdir -p "$ROOT/.tmp" "$ROOT/bin" || return 1
  tmp="$(mktemp -d "$ROOT/.tmp/probes.XXXXXX")" || return 1
  url="$(pin vmalert url)"; sha="$(pin vmalert sha256)"; bin="$(pin vmalert binary)"
  curl -fsSL --retry 3 -o "$tmp/vmutils.tgz" "$url" || { rm -rf "$tmp"; say "FAILED: download $url" >&2; return 1; }
  got="$(sha256sum "$tmp/vmutils.tgz" | cut -d' ' -f1)"
  [ "$got" = "$sha" ] || { rm -rf "$tmp"; say "FAILED: vmutils digest $got != pinned $sha" >&2; return 1; }
  tar -xzf "$tmp/vmutils.tgz" -C "$tmp" "$bin" || { rm -rf "$tmp"; say "FAILED: unpack $bin" >&2; return 1; }
  got="$(sha256sum "$tmp/$bin" | cut -d' ' -f1)"
  [ "$got" = "$(pin vmalert binary_sha256)" ] || { rm -rf "$tmp"; say "FAILED: $bin digest $got != pinned" >&2; return 1; }
  img="$(pin gatus image_amd64)"; path="$(pin gatus binary_path_in_image)"
  command -v docker >/dev/null || { rm -rf "$tmp"; say "FAILED: docker is needed to take the Gatus binary out of its pinned image" >&2; return 1; }
  docker pull -q --platform linux/amd64 "$img" >/dev/null || { rm -rf "$tmp"; say "FAILED: docker pull $img" >&2; return 1; }
  local cid; cid="$(docker create --platform linux/amd64 "$img")" || { rm -rf "$tmp"; return 1; }
  docker cp "$cid:$path" "$tmp/gatus" >/dev/null; docker rm "$cid" >/dev/null 2>&1 || true
  got="$(sha256sum "$tmp/gatus" 2>/dev/null | cut -d' ' -f1)"
  [ "$got" = "$(pin gatus binary_sha256)" ] || { rm -rf "$tmp"; say "FAILED: gatus binary digest ${got:-none} != pinned" >&2; return 1; }
  write_file "$tmp/$bin" "$ROOT/bin/$bin" 0755 && write_file "$tmp/gatus" "$ROOT/bin/gatus" 0755 \
    || { rm -rf "$tmp"; return 1; }
  printf '%s\n%s %s\n%s %s\n' "$MARK" "$bin" "$(pin vmalert version)" gatus "$(pin gatus version)" >"$tmp/.probe-pins"
  write_file "$tmp/.probe-pins" "$ROOT/bin/.probe-pins" 0644 || { rm -rf "$tmp"; return 1; }
  rm -rf "$tmp"
}

run_base_check() {
  local rc=0
  BASE_OUT="$(bash "$CCFG/scripts/install-substrate-base.sh" --check 2>&1)" || rc=$?
  return "$rc"
}
check_placement() {
  # shellcheck source=/dev/null
  . "$CCFG/scripts/lib/substrate-placement.sh"
  substrate_placement
  case "$SP_VERDICT" in
    free) say "start rule: $SP_WHY" ;;
    zero) refuse "start rule: $SP_WHY -- no free session slot. Nothing written. The install is never forced (D16)." ;;
    *)    refuse "start rule UNKNOWN: $SP_WHY -- an unreadable placement is never read as a free slot. Nothing written." ;;
  esac
}
preconditions() {
  [ -f "$CCFG/scripts/install-substrate-base.sh" ] || refuse "no qontinui-claude-config at $CCFG (pass --ccfg). Nothing written."
  local rc=0; run_base_check || rc=$?
  [ "$rc" = 0 ] || refuse "the substrate base is not in place (install-substrate-base.sh --check exit $rc: $(printf '%s' "$BASE_OUT" | tail -n 1)). Nothing written."
  [ -n "$ROOT" ] || refuse "$BASE_ENV names no SUBSTRATE_ROOT. Nothing written."
  local c; c="$(health_code "$VM_HEALTH")"
  if [ "$c" != 200 ]; then
    # The watcher stops the target for hours of the day; that must not make this
    # host uninstallable. VictoriaMetrics installed here and stopped WITH the
    # target is still the host that runs it; a silent one beside an active
    # target is a fault.
    local ts; ts="$(target_state)"
    { [ "$ts" = stopped ] && sc cat substrate-vmetrics.service >/dev/null 2>&1; } \
      || refuse "VictoriaMetrics does not answer $VM_HEALTH (HTTP $c; substrate.target $ts): the probes go only on the host that runs it. Nothing written."
    say "note: VictoriaMetrics is stopped with substrate.target; vmalert and the expiry probe start with the target"
  fi
  local why; why="$(pins_aged)" || refuse "pin cooldown: $why. Nothing written."
  git -C "$COORD_REPO" rev-parse --git-dir >/dev/null 2>&1 || refuse "no qontinui-coord checkout at $COORD_REPO (pass --coord-repo). Nothing written."
}
check_foreign() {
  local p dst
  for p in "${RENDERED[@]}"; do
    dst="$(cut -d'|' -f2 <<<"$p")"
    regular_or_absent "$dst" || refuse "$dst is not a regular file. Nothing written."
    if [ -e "$dst" ] && ! marked "$dst"; then refuse "$dst exists without this installer's marker; not overwritten. Nothing written."; fi
  done
  for dst in "$ROOT/bin/vmalert-prod" "$ROOT/bin/gatus"; do
    regular_or_absent "$dst" || refuse "$dst is not a regular file. Nothing written."
    if [ -e "$dst" ] && ! { [ -f "$ROOT/bin/.probe-pins" ] && marked "$ROOT/bin/.probe-pins"; }; then
      refuse "$dst exists but bin/.probe-pins does not claim it; not overwritten. Nothing written."
    fi
  done
}

# target_state -> active | stopped | unknown. No answer is never read as stopped.
target_state() {
  case "$(sc is-active substrate.target 2>/dev/null | head -n 1)" in
    active) echo active ;; inactive|failed) echo stopped ;; *) echo unknown ;;
  esac
}
svc_state() {
  local o a s
  o="$(sc show -p ActiveState -p SubState "$1" 2>/dev/null)" || o=""
  a="$(sed -n 's/^ActiveState=//p' <<<"$o" | head -n 1)"; s="$(sed -n 's/^SubState=//p' <<<"$o" | head -n 1)"
  case "$a" in
    active) if [ "$s" = running ] || [ "$s" = waiting ] || [ "$s" = active ]; then echo active; else echo "not-ready:$a/$s"; fi ;;
    activating|reloading|deactivating) echo "not-ready:$a/${s:-?}" ;;
    inactive|failed|dead) echo inactive ;;
    *) echo unknown ;;
  esac
}
health_url() { case "$1" in substrate-vmalert.service) echo http://127.0.0.1:8880/health ;; substrate-gatus.service) echo http://127.0.0.1:8085/health ;; esac; }
wait_ready() { # services...
  local limit=60 start u pending code; start=$(date +%s)
  while :; do
    pending=""
    for u in "$@"; do
      [ "$(svc_state "$u")" = active ] || { pending="$pending $u($(svc_state "$u"))"; continue; }
      code="$(health_code "$(health_url "$u")")"; [ "$code" = 200 ] || pending="$pending $u(health $code)"
    done
    [ -z "$pending" ] && return 0
    [ $(( $(date +%s) - start )) -ge "$limit" ] && { say "NOT READY after ${limit}s:$pending" >&2; return 1; }
    sleep 2
  done
}

# ---- actions -----------------------------------------------------------------------
do_install() { # dry
  local dry=$1 p src dst mode changed=0
  preconditions
  git -C "$COORD_REPO" fetch -q origin 2>/dev/null || say "note: git fetch in $COORD_REPO failed; resolving $COORD_REF from what is fetched"
  COORD_SHA="$(git -C "$COORD_REPO" rev-parse --verify "$COORD_REF^{commit}" 2>/dev/null)" || refuse "cannot resolve $COORD_REF in $COORD_REPO. Nothing written."
  render_all || refuse "could not render the rules from qontinui-coord@$COORD_SHA. Nothing written."
  check_foreign
  check_placement
  say "alert rules: qontinui-coord@${COORD_SHA:0:12} (${#RULE_NAMES[@]} files incl. the expiry rules)"
  if [ "$dry" = 1 ]; then
    for p in "${RENDERED[@]}"; do IFS='|' read -r src dst mode <<<"$p"
      if [ -f "$dst" ] && cmp -s "$src" "$dst"; then say "unchanged  $dst"; else say "would write $dst"; fi; done
    pins_ok && say "unchanged  binaries" || say "would fetch vmalert and gatus into $ROOT/bin (digests verified)"
    say "dry-run: nothing written"; return 0
  fi
  if pins_ok; then say "unchanged  binaries (pins match)"
  else fetch_binaries || { say "FAILED: binaries (nothing else written)" >&2; return 3; }; say "installed binaries under $ROOT/bin (digests verified)"; changed=1; fi
  mkdir -p "$ROOT/state/probes" || return 3
  # Rules left in etc/probes/rules that this rendering no longer names (a rules
  # file removed from coord) are removed if marked, so vmalert never evaluates
  # a stale copy.
  local old keep r
  for old in "$ROOT/etc/probes/rules"/*.yml; do
    [ -e "$old" ] || continue; keep=0
    for r in "${RULE_NAMES[@]}"; do [ "$(basename "$old")" = "$r" ] && keep=1; done
    if [ "$keep" = 0 ] && marked "$old"; then rm -f "$old"; say "removed stale rule file $old"; changed=1; fi
  done
  for p in "${RENDERED[@]}"; do IFS='|' read -r src dst mode <<<"$p"
    [ -f "$dst" ] && cmp -s "$src" "$dst" && continue
    write_file "$src" "$dst" "$mode" || { say "FAILED: cannot write $dst (partially applied)" >&2; return 3; }
    say "wrote $dst"; changed=1
  done
  [ "$changed" = 0 ] || sc daemon-reload || { say "FAILED: daemon-reload" >&2; return 3; }
  # reenable, not enable: a unit whose WantedBy= changed must also lose its old
  # substrate.target.wants link, or the target keeps pulling it in.
  # shellcheck disable=SC2086
  sc reenable $SERVICES $TIMERS >/dev/null 2>&1 || { say "FAILED: reenable (partially applied)" >&2; return 3; }
  local ts verb=start svcs="$ALWAYS_SERVICES" timers="$ALWAYS_TIMERS"; ts="$(target_state)"
  [ "$changed" = 1 ] && verb=restart
  if [ "$ts" = active ]; then svcs="$SERVICES"; timers="$TIMERS"; fi
  # shellcheck disable=SC2086
  sc "$verb" $svcs $timers || { say "FAILED: could not start the probes (partially applied)" >&2; return 3; }
  # shellcheck disable=SC2086
  if ! wait_ready $svcs; then
    # The watcher may have stopped the target while this waited: then only the
    # units that outlive it are owed.
    if [ "$ts" = active ] && [ "$(target_state)" = stopped ]; then
      ts=stopped; svcs="$ALWAYS_SERVICES"; timers="$ALWAYS_TIMERS"
      wait_ready $svcs || { say "FAILED: not ready (partially applied; see --check)" >&2; return 3; }
    else say "FAILED: not ready (partially applied; see --check)" >&2; return 3; fi
  fi
  say "started and ready: $svcs; timers $timers"
  [ "$ts" = active ] || say "substrate.target reads $ts: enabled but not started, they start with it: $TARGET_SERVICES $TARGET_TIMERS"
  say "installed: rack probes under $ROOT (units in $UNIT_DIR); delivery is ABSENT (vmalert -notifier.blackhole, Gatus no alerting) until gate f087856b"
}

do_check() {
  local bad=0 unknown=0 p src dst mode u st code rc=0
  run_base_check || rc=$?
  if [ "$rc" = 0 ]; then say "base  ok"; else say "base  NOT-OK  (exit $rc)"; bad=1; fi
  [ -n "$ROOT" ] || { say "root  unknown  $BASE_ENV names no SUBSTRATE_ROOT"; say "UNKNOWN"; return 4; }
  local ts; ts="$(target_state)"
  code="$(health_code "$VM_HEALTH")"
  if [ "$code" = 200 ]; then say "vmetrics  ok  $VM_HEALTH"
  elif [ "$ts" = stopped ]; then say "vmetrics  stopped  with substrate.target"; unknown=1
  else say "vmetrics  NOT-OK  $VM_HEALTH -> $code"; bad=1; fi
  COORD_SHA="$( [ -r "$ROOT/etc/probes/probes.env" ] && sed -n 's/^COORD_RULES_REF=//p' "$ROOT/etc/probes/probes.env" | head -n 1)"
  if [ -z "$COORD_SHA" ]; then say "rules  missing  no COORD_RULES_REF in $ROOT/etc/probes/probes.env (not installed?)"; bad=1
  elif ! git -C "$COORD_REPO" cat-file -e "$COORD_SHA^{commit}" 2>/dev/null; then say "rules  unknown  qontinui-coord@$COORD_SHA is not in $COORD_REPO (fetch it)"; unknown=1
  elif ! render_all; then say "rules  unknown  could not render from qontinui-coord@$COORD_SHA"; unknown=1
  else
    for p in "${RENDERED[@]}"; do IFS='|' read -r src dst mode <<<"$p"
      if [ ! -f "$dst" ]; then say "file  missing  $dst"; bad=1
      elif ! marked "$dst"; then say "file  unmarked  $dst"; bad=1
      elif cmp -s "$src" "$dst"; then say "file  ok  $dst"
      else say "file  drifted  $dst"; bad=1; fi
    done
    local head; head="$(git -C "$COORD_REPO" rev-parse --verify -q origin/main 2>/dev/null)"
    if [ -n "$head" ] && [ "$head" != "$COORD_SHA" ] && ! git -C "$COORD_REPO" diff --quiet "$COORD_SHA" "$head" -- deploy/prometheus/; then
      say "rules  behind  coord origin/main changed deploy/prometheus since ${COORD_SHA:0:12}; re-run --install to take it"
    fi
  fi
  if pins_ok; then say "pins  ok"; else say "pins  DRIFT-or-missing"; bad=1; fi
  case "$ts" in
    active) say "target  active" ;;
    stopped) say "target  stopped  -- with it: $TARGET_SERVICES $TARGET_TIMERS (their readings are UNKNOWN); the prober is judged below"; unknown=1 ;;
    *) say "target  unknown  (systemctl gave no readable answer)"; unknown=1 ;;
  esac
  local svcs="$ALWAYS_SERVICES" timers="$ALWAYS_TIMERS" specs="substrate-probe-heartbeat.service:900"
  if [ "$ts" = active ]; then svcs="$SERVICES"; timers="$TIMERS"; specs="substrate-probe-expiry.service:25200 $specs"; fi
  for u in $svcs; do
    st="$(svc_state "$u")"
    case "$st" in
      active) code="$(health_code "$(health_url "$u")")"
              if [ "$code" = 200 ]; then say "state  active  $u (health $(health_url "$u") -> 200)"; else say "state  NOT-READY  $u (health -> $code)"; bad=1; fi ;;
      unknown) say "state  unknown  $u"; unknown=1 ;;
      *) say "state  NOT-ACTIVE  $u ($st)"; bad=1 ;;
    esac
  done
  for u in $timers; do
    st="$(svc_state "$u")"
    case "$st" in active) say "timer  active  $u" ;; unknown) say "timer  unknown  $u"; unknown=1 ;; *) say "timer  NOT-ACTIVE  $u ($st)"; bad=1 ;; esac
  done
  # A link the target still holds would start the prober with it, and a unit file
  # still PartOf= it would stop with it: read what systemd serves, not the file.
  for u in $ALWAYS_SERVICES $ALWAYS_TIMERS; do
    st="$(sc show -p PartOf -p WantedBy "$u" 2>/dev/null)" || st=""
    case "$st" in
      '') say "tie  unknown  $u"; unknown=1 ;;
      *substrate.target*) say "tie  STILL-ON-TARGET  $u stops or starts with substrate.target (re-run --install)"; bad=1 ;;
      *WantedBy=*default.target*) say "tie  ok  $u outlives substrate.target" ;;
      *) say "tie  NOT-ENABLED  $u would not start at the next boot (re-run --install)"; bad=1 ;;
    esac
  done
  # A timer that fires a oneshot which fails is still `active`: read the
  # oneshot's last run too, and how old it is. Never run, or last run older
  # than its interval allows, is UNKNOWN -- never ok. The expiry probe exits
  # 1 when some name could not be read: that is an UNKNOWN reading, not a
  # failure of the probe; any other non-zero exit is a failure.
  local spec res started age maxage
  for spec in $specs; do
    u="${spec%%:*}"; maxage="${spec#*:}"
    res="$(sc show -p Result --value "$u" 2>/dev/null)"; code="$(sc show -p ExecMainStatus --value "$u" 2>/dev/null)"
    started="$(sc show -p ExecMainStartTimestamp --value "$u" 2>/dev/null)"
    if [ -z "$started" ] || [ "$started" = n/a ]; then say "run  unknown  $u has not run yet"; unknown=1; continue; fi
    age=$(( $(date +%s) - $(date -d "$started" +%s 2>/dev/null || echo 0) ))
    if [ "$age" -gt "$maxage" ]; then say "run  unknown  $u last started ${age}s ago (more than ${maxage}s)"; unknown=1
    elif [ "$res" = success ]; then say "run  ok  $u (last start $started)"
    elif [ -z "$res" ]; then say "run  unknown  $u (no Result)"; unknown=1
    elif [ "$u" = substrate-probe-expiry.service ] && [ "$code" = 1 ]; then
      say "run  unknown  $u: some name's expiry could not be read (see $ROOT/state/probes/expiry.json)"; unknown=1
    else say "run  FAILED  $u (result $res, exit ${code:-?}, last start $started; journalctl --user -u $u)"; bad=1; fi
  done
  local mem; mem="$(sc show -p MemoryCurrent --value substrate-probes.slice 2>/dev/null)"
  case "$mem" in ''|'[not set]'|infinity) say "memory  unknown  substrate-probes.slice MemoryCurrent unreadable" ;;
    *) say "memory  substrate-probes.slice $((mem / 1048576)) MiB of 256 MiB (D16: resize on this measured value)" ;; esac
  [ "$bad" = 1 ] && { say "NOT OK"; return 1; }
  [ "$unknown" = 1 ] && { say "UNKNOWN"; return 4; }
  say "OK: rack probes under $ROOT"
}

do_uninstall() {
  local u f any=0
  for u in $UNITS; do
    if marked "$UNIT_DIR/$u"; then sc disable --now "$u" >/dev/null 2>&1 || true; rm -f "$UNIT_DIR/$u"; say "removed $UNIT_DIR/$u"; any=1
    elif [ -e "$UNIT_DIR/$u" ]; then say "kept $UNIT_DIR/$u (not marked)"; fi
  done
  if [ -n "$ROOT" ]; then
    for f in "$ROOT/etc/probes"/*.* "$ROOT/etc/probes/rules"/*.yml "$ROOT/libexec/probes"/*.py; do
      [ -e "$f" ] || continue
      if marked "$f"; then rm -f "$f"; say "removed $f"; else say "kept $f (not marked)"; fi
    done
    if marked "$ROOT/bin/.probe-pins"; then rm -f "$ROOT/bin/vmalert-prod" "$ROOT/bin/gatus" "$ROOT/bin/.probe-pins"; say "removed the probe binaries"; fi
  fi
  [ "$any" = 1 ] && sc daemon-reload 2>/dev/null || true
  say "the base and the telemetry services are not touched; $ROOT/state/probes is left in place"
}

do_reading() {
  [ -n "$ROOT" ] || { echo "probes: vmalert unknown, gatus unknown, dead-man unknown, expiry unknown"; return 0; }
  if [ -r "$ROOT/libexec/probes/probes_status.py" ]; then
    python3 -I "$ROOT/libexec/probes/probes_status.py" reading --expiry-state "$ROOT/state/probes/expiry.json"
  else
    python3 -I "$HERE/probes_status.py" reading --expiry-state "$ROOT/state/probes/expiry.json"
  fi
}

# ---- main ------------------------------------------------------------------------
[ "${BASH_SOURCE[0]}" = "$0" ] || return 0 2>/dev/null
ACTION=; CCFG=; COORD_REPO=; COORD_REF=origin/main
need() { [ $# -ge 2 ] || { echo "$1 needs a value" >&2; exit 64; }; }
while [ $# -gt 0 ]; do
  case $1 in
    --install|--check|--uninstall|--dry-run|--reading) ACTION=$1 ;;
    --ccfg) need "$@"; CCFG=$2; shift ;;
    --coord-repo) need "$@"; COORD_REPO=$2; shift ;;
    --coord-rules-ref) need "$@"; COORD_REF=$2; shift ;;
    -h|--help) sed -n -e '1d' -e '/^#/!q' -e 's/^# \{0,1\}//' -e p "$SELF"; exit 0 ;;
    *) echo "unknown argument $1 (see --help)" >&2; exit 64 ;;
  esac; shift
done
[ -n "$ACTION" ] || { echo "usage: $0 --install|--check|--dry-run|--reading|--uninstall [--ccfg D] [--coord-repo D] [--coord-rules-ref R]" >&2; exit 64; }
[ "$(uname -s)" = Linux ] || refuse "Linux only (systemd user units)"
WS="$(workspace_root)" || WS=""
CCFG="${CCFG:-$WS/qontinui-claude-config}"
COORD_REPO="${COORD_REPO:-$WS/qontinui-coord}"
CFG_HOME="${XDG_CONFIG_HOME:-${HOME:?HOME is unset}/.config}"
UNIT_DIR="$CFG_HOME/systemd/user"
BASE_ENV="$CFG_HOME/qontinui/substrate.env"
ROOT="$( [ -r "$BASE_ENV" ] && sed -n 's/^SUBSTRATE_ROOT=//p' "$BASE_ENV" | head -n 1)"; ROOT="${ROOT%/}"
case $ACTION in
  --install) do_install 0; exit $? ;;
  --dry-run) do_install 1; exit $? ;;
  --check) do_check; exit $? ;;
  --reading) do_reading; exit $? ;;
  --uninstall) do_uninstall ;;
esac
