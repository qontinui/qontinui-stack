<#
.SYNOPSIS
  Host-side consumer census for Docker-published and qontinui dev ports on a
  Windows stack box.

.DESCRIPTION
  Plan 2026-12-07-spaceship-docker-published-ports-reach-the-lan, Phase 2
  (D4). Container logs cannot serve as a census: Docker Desktop's forwarder
  rewrites a client's address to the compose gateway before the container
  sees it. The host's own connection table does see the real peer, so this
  script samples it.

  Runs unelevated.
  Written for Windows PowerShell 5.1 and pwsh 7. The tests run pwsh 7 and
  simulate 5.1's non-enumerating ConvertFrom-Json; this was not run on 5.1.
  Keep this file ASCII-only: 5.1 reads a BOM-less script in the ANSI code page.

  VERBS

    -Sample -AlignSeconds 600 [-TickSeconds <s>] -IntervalSeconds 5 -OutDir <dir> [-ExtraPorts <list>]
        -IntervalSeconds is 1..60 (each heartbeat covers one interval).
        Samples every -IntervalSeconds from the moment the run holds
        <dir>\sampler.lock until 10 s before the last scheduler tick inside
        its span: floor((start + AlignSeconds) / TickSeconds) * TickSeconds
        - 10 (no tick starts after that, and the 10 s let the last tick finish
        before the scheduler's). -TickSeconds is the period the scheduler
        fires this script at (default: AlignSeconds); it must divide 3600,
        because the end is snapped to multiples of it counted in UTC seconds,
        which is the scheduler's grid for a */N-minute cron in a time zone
        whose UTC offset is whole hours. The runner scheduler drops a tick while the
        previous run of the task is alive, so a run must end before the tick
        that starts its successor, and the unsampled gap per span is the
        successor's launch lateness. A span of several ticks (-AlignSeconds
        3600 -TickSeconds 600 under a */10 cron) pays that lateness once an
        hour instead of once a tick, while a run that dies is still replaced
        within one tick. The lock is taken with an exclusive create. A run that finds a live holder
        waits for it, polling every second for up to -LockWaitSeconds (default
        min(90, AlignSeconds / 6)); only if the holder outlasts the wait does it log an "overlap"
        line and exit 0. Lines are appended to
        <dir>\census-<yyyyMMdd>.jsonl (UTC day):

          {"event":"start","ts":..,"run":..,"pid":..,"wsl_subnets":[..],
           "align_end":..,"waited":..}   (align_end is the window end,
                                          the last tick in the span - 10; waited is
                                          the seconds spent on the lock)
          {"event":"heartbeat","ts":..,"run":..,"interval":5,"ok":true,
           "ports":[{"port":5433,"source":"compose","project":..,"service":..}, ..]}
          {"event":"conn","ts":..,"run":..,"port":..,"source":..,"owner":..,
           "remote":..,"remote_port":..,"family":"v4|v6","class":..,"client":..}
          {"event":"overlap","ts":..,"run":..,"holder_pid":..}

        ts is Unix seconds (UTC). Port sets resolved at every tick:
          compose  host ports published by the compose projects qontinui-stack,
                   qontinui-web and llama-swap (no other project's ports);
          extra    -ExtraPorts (default 1420,8000,8770,9875-9900), whatever
                   process listens there;
          process  every port a qontinui-runner / qontinui_runner /
                   qontinui-supervisor process listens on off loopback.
        A conn row is an Established inbound connection to one of those ports,
        owned by com.docker.backend or wslrelay (compose) or by the listening
        process (extra, process). class is lan, tailnet, wsl, loopback-v4,
        loopback-v6 or other. client is filled for loopback rows only: the
        process owning the client-side socket, or "UNKNOWN" when no socket
        matches (never an empty string).

    -Summarize -OutDir <dir> -WindowHours <h> [-FirewallLog <path>]
               [-To <ISO-8601>] [-TailscaleStatusJson <file>]
               [-HostAddresses <list>]
        Writes <dir>\verdict.json (shape: see Invoke-SummarizeMode; other plans
        read it, so it is a contract). -To defaults to now. Without
        -TailscaleStatusJson it runs `tailscale status --json` when tailscale
        is on PATH.

        Memory is bounded: connection rows are aggregated as they are read
        (one set of timestamps per port, remote and client) and ok heartbeat
        intervals are coalesced per port, so the working set does not grow
        with the line count. The per-line checks are compiled once per run
        (Add-Type, C# 5). stdout carries peak_working_set_bytes <n>, the
        process's peak working set (not in verdict.json).

        Per port: coverage is the union of ok heartbeat intervals naming the
        port, divided by the window, so two overlapping sampler runs are
        counted once. A port some heartbeat listed but none in the window
        still gets a row, UNKNOWN. verdict is UNKNOWN when coverage < 0.95,
        or when a requested firewall log is not 'ok'; otherwise the most
        exposed consumer class seen. With B = a quarter of the window, capped
        at one hour, the log is: empty; unreadable; not_growing (last line
        over B before the end); rotated_during_read (<path>.old changed, or
        the live file was re-created or shrank, between the start and end of
        the read, twice); partial (its earliest line, reading
        <path>.old too, is later than the window start); events_lost (an
        INFO-EVENTS-LOST record in the window); unparsed_lines (any line
        Get-FirewallLineClass classes unparsed, including a stamp within an
        hour of the window that falls in the repeated local hour of a
        daylight-saving fall-back: the log has no offset, so it is not
        guessed); allowed_not_logged
        (no inbound RECEIVE ALLOW line in the window, or the first one over B
        after its start, or the last one over B before its end, or two
        consecutive ones over B apart -- DROP lines do not fill a gap and
        outbound SEND ALLOW lines do not count); else ok.
        verdict.json reports allowed_span (first and last in-window RECEIVE
        ALLOW) beside log_span. That density counts any inbound ALLOW
        (loopback and UDP included), so it shows only that ALLOW logging is
        on somewhere; what carries NONE is each heartbeat's per-profile
        LogAllowed reading (below).
        NONE additionally needs: a -FirewallLog (5 s snapshots of established
        connections cannot see a short-lived one, so with no consumer seen
        and no log the verdict is UNKNOWN); and every heartbeat in the window
        to carry a log_allowed reading (Get-NetFirewallProfile -PolicyStore
        ActiveStore: the effective setting, Group Policy included) with
        LogAllowed True (a JSON boolean) on Domain, Private and Public, and
        every profile's LogFileName (recorded expanded) equal to the
        -FirewallLog path (full path, case-insensitive), and every profile's
        firewall on (enabled: Enabled as a JSON boolean, True on all three;
        a profile that is off enforces and logs nothing); a False, a string,
        a null, a missing reading or another file is UNKNOWN (verdict.json
        log_allowed_heartbeats counts them; firewall_enabled_unconfirmed the
        heartbeats with a profile not on). A heartbeat with no enabled key,
        or one that is not an object of booleans or nulls, is malformed.
        Coverage is compared with 0.95 unrounded. A relative -OutDir or
        -FirewallLog is resolved once against PowerShell's location. Each census line is parsed on
        its own as exactly one JSON value (ConvertFrom-CensusLines; a line
        with a comment, a single-quoted string, an unclosed string, or a bare
        word such as NaN, Infinity or an unquoted name is malformed), and a
        record holding any non-finite number is malformed too. Every
        threshold that can admit NONE (coverage, the log gap bound, the
        log's first and last lines) is written so a NaN fails it. -Summarize first replaces any earlier verdict.json with a
        census_state error document (Reset-VerdictFile), before any check
        that can exit, and writes the final one through a temp file and a
        replace; if the old file cannot be replaced it exits 2. A
        parameter-binding error stops PowerShell before the script runs. A line that does
        not parse, or that Get-CensusRecordProblem rejects (log_allowed not
        an object of booleans, log_files not an object of strings, interval
        outside 1..60, wsl_subnets not CIDRs, and the rest listed there),
        counts in malformed_lines and also keeps a port from NONE. A failed
        summary removes any earlier verdict.json and writes census_state
        error with no port rows, exit 1. Heartbeat ok counts
        only as the JSON value true. Both readers skip a record only for a
        reason on the SKIP ALLOW-LIST below ($script:SkipTags). These are the
        checks made; a log can still miss a connection the firewall did not
        log for another reason. A window with no heartbeat, or no port,
        writes census_state no_runs / no_ports and exits 3. A -LanCidrs or
        -TailnetCidrs entry without a valid /prefix is refused (exit 2).
        Summarize opens census files with FileShare ReadWrite, and the
        sampler retries a failed append 5 times 200 ms apart, then marks the
        tick ok=false rather than dying. Every
        connection row is re-classified at summarize time with the effective
        -LanCidrs / -TailnetCidrs (the sampler's recorded class is not
        trusted), so verdict.json lan_cidrs is what was applied. A
        32 MB log with allowed connections logged rarely spans the default
        168 h, even with <path>.old, so a -FirewallLog summary over that
        window usually reads UNKNOWN (partial): pass a -WindowHours the log
        covers (the covered span is printed and is in log_span). verdict.json
        reports the host addresses the filter below used, and their source,
        as host_addresses, and per port dropped_inbound: the DROP lines from
        LAN or tailnet sources (who a block breaks; not a consumer, and not
        part of the verdict). Firewall-log lines count only
        when they are inbound (path RECEIVE), TCP, and addressed to one of this
        host's own addresses: -HostAddresses (default: read from
        Get-NetIPAddress) plus every address the sampler recorded in its
        start and heartbeat events in the window. The host's own SEND lines
        and UDP or multicast to a tracked port number are not consumers. An
        inbound TCP ALLOW to a tracked port addressed to some other unicast
        address (maybe one the host held and no longer does) makes that
        port UNKNOWN unless it is already LAN. If the host's addresses cannot
        be read, a requested log reads UNKNOWN.

        The LAN class defaults to 192.168.8.0/24 and fe80::/10, the LAN the
        plan's measured evidence names for the stack box (its "How the LAN
        gets in" table);
        override with -LanCidrs. verdict.json records the CIDRs it used.

        The verdict is the most exposed class seen: LAN, then OTHER, then TAILNET,
        then WSL, else NONE. Loopback consumers are reported, and never make a
        verdict other than NONE.
#>
[CmdletBinding()]
param(
    [switch]$Sample,
    [switch]$Summarize,
    [int]$AlignSeconds = 600,
    [int]$TickSeconds = 0,
    [int]$IntervalSeconds = 5,
    [ValidateRange(-1, 3600)]
    [int]$LockWaitSeconds = -1,
    [string]$OutDir,
    [string]$ExtraPorts = '1420,8000,8770,9875-9900',
    [double]$WindowHours = 168,
    [string]$FirewallLog,
    [string]$To,
    [string]$TailscaleStatusJson,
    [string]$HostAddresses,
    [string]$LanCidrs = '192.168.8.0/24,fe80::/10',
    [string]$TailnetCidrs = '100.64.0.0/10,fd7a:115c:a1e0::/48'
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2

function Write-Fail {
    # To stderr without throwing: under ErrorActionPreference Stop a
    # Write-Error would end the script with exit 1 before the intended code.
    param([string]$Message)
    [Console]::Error.WriteLine("ERROR: $Message")
}

$script:ComposeProjects = @('qontinui-stack', 'qontinui-web', 'llama-swap')
$script:DockerPsFormat = '{{.Names}}|{{.Ports}}|{{.Label `com.docker.compose.project`}}|{{.Label `com.docker.compose.service`}}'
$script:ProcessPrefixes = @('qontinui-runner', 'qontinui_runner', 'qontinui-supervisor')
$script:ComposeOwners = @('com.docker.backend', 'wslrelay')
$script:CoverageFloor = 0.95
$script:FirewallProfiles = @('Domain', 'Private', 'Public')
# The largest heartbeat interval the summary accepts: each heartbeat covers
# [ts, ts + interval], so an unbounded interval would let one record cover a
# whole window. -Sample refuses a larger -IntervalSeconds; a census record
# with a larger one is malformed.
$script:MaxHeartbeatInterval = 60

# SKIP ALLOW-LIST. Every `continue` in the two readers (Read-FirewallLog with
# Get-FirewallLineClass, and the census-line reader in Invoke-SummarizeMode)
# carries a `# skip: <tag>` comment naming one of these tags; a test reads
# the readers' syntax tree and fails on any continue without one. A record
# the readers do not understand is never skipped silently: it is counted
# (Unparsed / malformed_lines), and either count keeps every port from NONE.
#  Benign (the record cannot be or name a consumer of a tracked port):
#   header            blank line or a '#' header of pfirewall.log
#   outside-window    a dated record outside the summarized window
#   send              pfirewall path SEND: this host's own outbound traffic
#   protocol-not-tracked  pfirewall protocol UDP, ICMP, ICMPv6 or a protocol
#                     number other than 6: the census tracks TCP only
#   not-unicast-dest  destination outside the host set that is loopback,
#                     multicast or the limited broadcast
#   drop-to-other     a DROP to a unicast destination outside the host set
#   port-not-tracked  a firewall-log line to a port no heartbeat listed
#   loopback-source   a firewall-log line from a loopback address
#   drop-reported     a DROP line (not a consumer; LAN/tailnet ones are
#                     reported as dropped_inbound)
#   batch-pending     the census reader's batch is not full yet
#   file-absent       pfirewall.log.old does not exist
#   port-has-row      a port that already has a row
#  Counted (the counter is incremented on the same line):
#   counted           Unparsed, EventsLost or malformed_lines is incremented
$script:SkipTags = @('header', 'outside-window', 'send', 'protocol-not-tracked', 'not-unicast-dest',
    'drop-to-other', 'port-not-tracked', 'loopback-source', 'drop-reported', 'batch-pending',
    'file-absent', 'port-has-row', 'counted')
$script:AppendRetryDelayMs = 200
$script:Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

# The summary's per-line work, compiled: the line syntax scan, the
# finite-number walk, a fast ACCEPT for a plain conn row and a heartbeat's
# port entries (anything else still takes the interpreted checks, which alone
# write a reason), and the connection-row aggregate. Interpreted, the checks
# were most of a 168 h summary's CPU under Windows PowerShell 5.1 (measured
# 2026-12-15 on spaceship, a synthetic 50 k-line slice: the record check took
# 71.5 s of a 120 s summary; compiled, 4.5 s of 17.4 s). The source is C# 5, so 5.1's
# compiler builds it; it is compiled once per process, on first use
# (Initialize-CensusScan), so -Sample never pays for it.
$script:Scan = $null
$script:ScanSource = @'
using System;
using System.Collections;
using System.Management.Automation;

namespace QontinuiCensus {
    public static class Scan {
        // False when, outside a double-quoted string, the line holds '/',
        // a single quote or '#', or a bare word other than true, false,
        // null, e or E (a word is a run of char.IsLetter characters), or
        // when a double-quoted string is left open. A backslash inside a
        // string escapes the next character.
        public static bool JsonLineSyntax(string line) {
            string s = (line ?? "") + " ";
            bool inStr = false;
            bool esc = false;
            int wordStart = -1;
            for (int i = 0; i < s.Length; i++) {
                char ch = s[i];
                if (inStr) {
                    if (esc) { esc = false; }
                    else if (ch == '\\') { esc = true; }
                    else if (ch == '"') { inStr = false; }
                }
                else if (char.IsLetter(ch)) {
                    if (wordStart < 0) { wordStart = i; }
                }
                else {
                    if (wordStart >= 0) {
                        string w = s.Substring(wordStart, i - wordStart);
                        if (w != "true" && w != "false" && w != "null" && w != "e" && w != "E") { return false; }
                        wordStart = -1;
                    }
                    if (ch == '"') { inStr = true; }
                    else if (ch == '/' || ch == '\'' || ch == '#') { return false; }
                }
            }
            return !inStr;
        }

        // False when value, or anything nested in it (object properties,
        // hashtable values, enumerable items), is a double or single NaN or
        // infinity, or when the nesting is deeper than 32. Unlike the
        // interpreted walk it replaced, it enumerates any IDictionary (an
        // [ordered] one too); census records are always PSCustomObject, so
        // no verdict depends on the difference.
        public static bool AllNumbersFinite(object value, int depth) {
            if (depth > 32) { return false; }
            if (value == null) { return true; }
            PSObject pso = value as PSObject;
            if (pso != null) {
                if (pso.BaseObject is PSCustomObject) {
                    foreach (PSPropertyInfo p in pso.Properties) {
                        if (!AllNumbersFinite(p.Value, depth + 1)) { return false; }
                    }
                    return true;
                }
                value = pso.BaseObject;
                if (value == null) { return true; }
            }
            if (value is string || value is bool) { return true; }
            if (value is double) { double d = (double)value; return !(double.IsNaN(d) || double.IsInfinity(d)); }
            if (value is float) { float f = (float)value; return !(float.IsNaN(f) || float.IsInfinity(f)); }
            Hashtable h = value as Hashtable;
            if (h != null) {
                ArrayList keys = new ArrayList(h.Keys);
                foreach (object k in keys) {
                    if (!AllNumbersFinite(h[k], depth + 1)) { return false; }
                }
                return true;
            }
            IEnumerable e = value as IEnumerable;
            if (e != null) {
                foreach (object x in e) {
                    if (!AllNumbersFinite(x, depth + 1)) { return false; }
                }
                return true;
            }
            return true;
        }

        // The value of a ConvertFrom-Json object's property, or null when
        // value is not such an object or has no such property.
        static object PlainProp(object value, string name, out bool found) {
            found = false;
            PSObject pso = value as PSObject;
            if (pso == null || !(pso.BaseObject is PSCustomObject)) { return null; }
            PSPropertyInfo p = pso.Properties[name];
            if (p == null) { return null; }
            found = true;
            return p.Value;
        }

        static bool IsPlainPort(object v) {
            if (v is int) { int i = (int)v; return i >= 1 && i <= 65535; }
            if (v is long) { long l = (long)v; return l >= 1 && l <= 65535; }
            return false;
        }

        // A fast ACCEPT for the commonest census record, a conn row; never a
        // rejection. True only when Get-CensusRecordProblem would return
        // $null: an object holding no non-finite number, event exactly
        // "conn", ts an int, long or double that is finite, positive and
        // (dayStart > 0) within a day of the file's day, port an int or long
        // in 1..65535, and remote a string that parses as an address (after
        // any %zone). False means only "not on the fast path": the
        // interpreted checks then decide, and write the reason.
        public static bool IsPlainConnRecord(object record, double dayStart) {
            if (dayStart < 0) { return false; }
            bool found;
            object ev = PlainProp(record, "event", out found);
            if (!found || !(ev is string) || (string)ev != "conn") { return false; }
            object tsv = PlainProp(record, "ts", out found);
            double ts;
            if (tsv is int) { ts = (int)tsv; }
            else if (tsv is long) { ts = (long)tsv; }
            else if (tsv is double) { ts = (double)tsv; }
            else { return false; }
            if (double.IsNaN(ts) || double.IsInfinity(ts) || !(ts > 0)) { return false; }
            if (dayStart > 0 && !(ts >= dayStart - 86400 && ts < dayStart + 2 * 86400)) { return false; }
            if (!IsPlainPort(PlainProp(record, "port", out found))) { return false; }
            string remote = PlainProp(record, "remote", out found) as string;
            if (remote == null) { return false; }
            // ASCII only: the interpreted Get-AddressBytes finds the zone
            // '%' with a culture-sensitive IndexOf, which a combining mark
            // after it can hide; ordinal and cultural agree on ASCII, so a
            // non-ASCII remote takes the interpreted checks instead.
            for (int i = 0; i < remote.Length; i++) { if (remote[i] > '\u007f') { return false; } }
            int pct = remote.IndexOf('%');
            if (pct >= 0) { remote = remote.Substring(0, pct); }
            System.Net.IPAddress ip;
            if (!System.Net.IPAddress.TryParse(remote, out ip)) { return false; }
            return AllNumbersFinite(record, 0);
        }

        // The index of the first entry of a heartbeat's ports (as the
        // interpreted check enumerates them) that is not a ConvertFrom-Json
        // object whose port is an int or long in 1..65535, or -1 when every
        // entry is. Entries before the index pass the interpreted check;
        // from the index on, the interpreted check runs as before.
        public static int FirstUnplainPortEntry(object[] entries) {
            if (entries == null) { return 0; }
            for (int i = 0; i < entries.Length; i++) {
                bool found;
                object v = PlainProp(entries[i], "port", out found);
                if (!found || !IsPlainPort(v)) { return i; }
            }
            return -1;
        }

        // The port of every entry of a heartbeat's ports when every entry
        // is a ConvertFrom-Json object with an int or long port in
        // 1..65535 (as Get-CensusRecordProblem has already required), else
        // null: the caller then reads them one by one.
        public static int[] PlainPortNumbers(object[] entries) {
            if (entries == null) { return null; }
            int[] numbers = new int[entries.Length];
            for (int i = 0; i < entries.Length; i++) {
                bool found;
                object v = PlainProp(entries[i], "port", out found);
                if (!found || !IsPlainPort(v)) { return null; }
                numbers[i] = (v is int) ? (int)v : (int)(long)v;
            }
            return numbers;
        }
    }

    // One (port, remote, client) the connection table showed, and every
    // timestamp it was seen at.
    public sealed class ConnSample {
        public int Port;
        public string Remote;
        public object Client;
        public System.Collections.Generic.HashSet<double> Samples;
    }

    // The connection-table rows of a summary, aggregated as they are read:
    // keyed by the string "<port>|<remote>|<client>" (ordinal), in the order
    // each key was first added. Memory grows with distinct keys and
    // timestamps, not with rows.
    public sealed class ConnAggregate {
        readonly System.Collections.Generic.Dictionary<string, ConnSample> byKey =
            new System.Collections.Generic.Dictionary<string, ConnSample>(StringComparer.Ordinal);
        readonly System.Collections.Generic.List<ConnSample> order = new System.Collections.Generic.List<ConnSample>();

        public System.Collections.Generic.List<ConnSample> Entries { get { return order; } }

        // clientText is the client as the summary prints it into the key
        // ("$client": empty for null).
        public void Add(int port, string remote, object client, string clientText, double ts) {
            string key = port.ToString(System.Globalization.CultureInfo.InvariantCulture) + "|" + remote + "|" + clientText;
            ConnSample c;
            if (!byKey.TryGetValue(key, out c)) {
                c = new ConnSample();
                c.Port = port; c.Remote = remote; c.Client = client;
                c.Samples = new System.Collections.Generic.HashSet<double>();
                byKey[key] = c;
                order.Add(c);
            }
            c.Samples.Add(ts);
        }

        // Adds a ConvertFrom-Json conn record whose remote is a string and
        // whose client is absent, null or a string; false (nothing added)
        // for any other record, which the caller adds through Add.
        public bool TryAddPlain(object record, int port, double ts) {
            PSObject pso = record as PSObject;
            if (pso == null || !(pso.BaseObject is PSCustomObject)) { return false; }
            PSPropertyInfo rp = pso.Properties["remote"];
            if (rp == null) { return false; }
            string remote = rp.Value as string;
            if (remote == null) { return false; }
            PSPropertyInfo cp = pso.Properties["client"];
            object client = (cp == null) ? null : cp.Value;
            if (client != null && !(client is string)) { return false; }
            Add(port, remote, client, (client == null) ? "" : (string)client, ts);
            return true;
        }

        // The reader's fast path. For a record Scan.IsPlainConnRecord
        // accepts (so Get-CensusRecordProblem would find no problem) whose
        // ts lies in [fromTs, toTs] and whose client is absent, null or a
        // string: adds it as TryAddPlain does and returns its port. Returns
        // 0, having added nothing, for every other record (an out-of-window
        // row included), which the interpreted reader then handles.
        public int AddPlainConnRecord(object record, double dayStart, double fromTs, double toTs) {
            if (!Scan.IsPlainConnRecord(record, dayStart)) { return 0; }
            PSObject pso = (PSObject)record;
            object tsv = pso.Properties["ts"].Value;
            double ts = (tsv is int) ? (int)tsv : (tsv is long) ? (double)(long)tsv : (double)tsv;
            if (!(ts >= fromTs && ts <= toTs)) { return 0; }
            object pv = pso.Properties["port"].Value;
            int port = (pv is int) ? (int)pv : (int)(long)pv;
            if (!TryAddPlain(record, port, ts)) { return 0; }
            return port;
        }

        public void Clear() { byKey.Clear(); order.Clear(); }
    }
}
'@

function Initialize-CensusScan {
    # Compiles QontinuiCensus.Scan once per process (a dot-sourced copy in
    # the same session reuses it).
    # The type is held in $script:Scan and called through it: a function
    # body is compiled on its first call, and a type literal it names that
    # did not exist then cannot be found later.
    if (-not ('QontinuiCensus.Scan' -as [type])) {
        Add-Type -TypeDefinition $script:ScanSource -Language CSharp
    }
    $script:Scan = 'QontinuiCensus.Scan' -as [type]
}

# --- Pure helpers ---------------------------------------------------------------

function Get-RawProp {
    # Get-Prop without pipeline unrolling: a one-element array stays an
    # array and an empty one stays empty, so a shape check sees the value
    # as it was written.
    param($Object, [string]$Name)
    if ($null -eq $Object) { return $null }
    if ($Object -is [hashtable]) {
        if ($Object.ContainsKey($Name)) { return , $Object[$Name] }
        return $null
    }
    $p = $Object.PSObject.Properties[$Name]
    if ($null -eq $p) { return $null }
    return , $p.Value
}

function Get-Prop {
    param($Object, [string]$Name)
    if ($null -eq $Object) { return $null }
    if ($Object -is [hashtable]) {
        if ($Object.ContainsKey($Name)) { return $Object[$Name] }
        return $null
    }
    $p = $Object.PSObject.Properties[$Name]
    if ($null -eq $p) { return $null }
    return $p.Value
}

function ConvertFrom-PortList {
    # "1420,8000,9875-9900" -> sorted unique ints
    param([string]$Text)
    $set = New-Object 'System.Collections.Generic.SortedSet[int]'
    foreach ($part in ($Text -split ',')) {
        $t = $part.Trim()
        if ($t -eq '') { continue }
        if ($t -match '^(\d+)-(\d+)$') {
            for ($i = [int]$Matches[1]; $i -le [int]$Matches[2]; $i++) { [void]$set.Add($i) }
        }
        elseif ($t -match '^\d+$') { [void]$set.Add([int]$t) }
        else { throw "not a port or range: '$t'" }
    }
    return , @($set)
}

function ConvertFrom-DockerPorts {
    # The Ports column of `docker ps` -> host TCP ports.
    # "0.0.0.0:5433->5432/tcp, :::5433->5432/tcp, 127.0.0.1:4317-4318->4317-4318/tcp"
    param([string]$Ports)
    $set = New-Object 'System.Collections.Generic.SortedSet[int]'
    if (-not $Ports) { return , @() }
    foreach ($item in ($Ports -split ',')) {
        $t = $item.Trim()
        if ($t -notmatch ':(\d+)(?:-(\d+))?->[^/]+/(tcp|udp)$') { continue }
        if ($Matches[3] -ne 'tcp') { continue }
        $lo = [int]$Matches[1]
        $hi = if ($Matches[2]) { [int]$Matches[2] } else { $lo }
        for ($i = $lo; $i -le $hi; $i++) { [void]$set.Add($i) }
    }
    return , @($set)
}

function Get-AddressBytes {
    param([string]$Address)
    $a = $Address
    $pct = $a.IndexOf('%')
    if ($pct -ge 0) { $a = $a.Substring(0, $pct) }
    $ip = $null
    if (-not [System.Net.IPAddress]::TryParse($a, [ref]$ip)) { return $null }
    if ($ip.IsIPv4MappedToIPv6) { $ip = $ip.MapToIPv4() }
    return , $ip.GetAddressBytes()
}

function Get-CidrProblem {
    # Pure. $null when $Cidr is <address>/<prefix> with an integer prefix in
    # range for the family, else the reason. A CIDR with no prefix would
    # otherwise read as /0 and match every address.
    param([string]$Cidr)
    $parts = "$Cidr".Trim().Split('/')
    if ($parts.Count -ne 2) { return "CIDR '$Cidr' has no /prefix" }
    $net = Get-AddressBytes $parts[0]
    if ($null -eq $net) { return "CIDR '$Cidr' has no valid address" }
    $bits = 0
    if (-not [int]::TryParse($parts[1], [ref]$bits) -or $bits -lt 0 -or $bits -gt 8 * $net.Length) {
        return "CIDR '$Cidr' prefix '$($parts[1])' is not 0..$(8 * $net.Length)"
    }
    return $null
}

function Assert-CidrList {
    # Throws naming every bad entry of a comma-separated CIDR list.
    param([string]$List, [string]$Name)
    $bad = @(foreach ($c in ("$List" -split ',')) { if ($c.Trim()) { $pr = Get-CidrProblem $c.Trim(); if ($pr) { $pr } } })
    if ($bad.Count -gt 0) { throw "$Name`: $($bad -join '; ')" }
}

function Test-InCidr {
    param([string]$Address, [string]$Cidr)
    $problem = Get-CidrProblem $Cidr
    if ($problem) { throw $problem }
    $parts = $Cidr.Trim().Split('/')
    $net = Get-AddressBytes $parts[0]
    $addr = Get-AddressBytes $Address
    if ($null -eq $addr -or $net.Length -ne $addr.Length) { return $false }
    $bits = [int]$parts[1]
    for ($i = 0; $i -lt $net.Length; $i++) {
        $take = [Math]::Min(8, [Math]::Max(0, $bits - 8 * $i))
        if ($take -eq 0) { break }
        $mask = (0xFF -shl (8 - $take)) -band 0xFF
        if (($net[$i] -band $mask) -ne ($addr[$i] -band $mask)) { return $false }
    }
    return $true
}

function Get-AddressFamily {
    param([string]$Address)
    $b = Get-AddressBytes $Address
    if ($null -eq $b) { return 'unknown' }
    if ($b.Length -eq 4) { return 'v4' }
    return 'v6'
}

function Get-AddressClass {
    param([string]$Address, [string[]]$WslSubnets)
    $b = Get-AddressBytes $Address
    if ($null -eq $b) { return 'other' }
    if ($b.Length -eq 4 -and $b[0] -eq 127) { return 'loopback-v4' }
    $clean = $Address.Split('%')[0]
    if ($b.Length -eq 16 -and $clean -eq '::1') { return 'loopback-v6' }
    foreach ($c in ($LanCidrs -split ',')) { if ($c.Trim() -and (Test-InCidr $Address $c.Trim())) { return 'lan' } }
    foreach ($c in ($TailnetCidrs -split ',')) { if ($c.Trim() -and (Test-InCidr $Address $c.Trim())) { return 'tailnet' } }
    foreach ($c in @($WslSubnets)) { if ($c -and (Test-InCidr $Address $c)) { return 'wsl' } }
    return 'other'
}

function Test-CimReadErrorsBenign {
    # Pure. True when every error a CIM read collected is the cmdletization
    # "no matching objects" result, i.e. the read succeeded and was empty.
    param([object[]]$Errors)
    foreach ($e in @($Errors)) {
        if ($null -eq $e) { continue }
        $id = "$(Get-Prop $e 'FullyQualifiedErrorId')"
        if ($id -notlike 'CmdletizationQuery_NotFound*') { return $false }
    }
    return $true
}

function ConvertTo-IsoUtc {
    param([double]$Unix)
    return ([DateTimeOffset]::FromUnixTimeSeconds([long][Math]::Floor($Unix))).UtcDateTime.ToString('yyyy-MM-ddTHH:mm:ssZ')
}

function Test-CoverageMeetsFloor {
    # Pure. True only when $Coverage is a number at or above the floor; a
    # NaN (or anything not a number) is $false, so the gate reads UNKNOWN.
    param($Coverage)
    if (-not ($Coverage -is [double] -or $Coverage -is [int] -or $Coverage -is [decimal])) { return $false }
    return ($Coverage -ge $script:CoverageFloor)
}

function Get-UnionSeconds {
    # Total length of the union of [start, end) intervals.
    param([System.Collections.Generic.List[double[]]]$Intervals)
    # A non-finite endpoint makes the total NaN, which the coverage gate
    # (written so NaN fails it) reads as UNKNOWN.
    if ($null -eq $Intervals -or $Intervals.Count -eq 0) { return 0.0 }
    foreach ($iv in $Intervals) {
        foreach ($x in $iv) { if ([double]::IsNaN($x) -or [double]::IsInfinity($x)) { return [double]::NaN } }
    }
    $sorted = @($Intervals | Sort-Object { $_[0] })
    $total = 0.0
    $curS = $sorted[0][0]; $curE = $sorted[0][1]
    for ($i = 1; $i -lt $sorted.Count; $i++) {
        $s = $sorted[$i][0]; $e = $sorted[$i][1]
        if ($s -le $curE) { if ($e -gt $curE) { $curE = $e } }
        else { $total += ($curE - $curS); $curS = $s; $curE = $e }
    }
    $total += ($curE - $curS)
    return $total
}

function Invoke-WithRetry {
    # Runs $Action up to $Tries times, $DelayMs apart, until it does not
    # throw. Returns @{ Ok; Attempts; Error } and never throws.
    param([scriptblock]$Action, [int]$Tries = 5, [int]$DelayMs = 200)
    $err = $null
    for ($i = 1; $i -le $Tries; $i++) {
        try { & $Action; return @{ Ok = $true; Attempts = $i; Error = $null } }
        catch { $err = $_.Exception.Message }
        if ($i -lt $Tries -and $DelayMs -gt 0) { Start-Sleep -Milliseconds $DelayMs }
    }
    return @{ Ok = $false; Attempts = $Tries; Error = $err }
}

function Add-CensusLine {
    # Appends one record; returns $true when it was written. A summarize run
    # may hold the file open at that moment (on Windows a sharing violation),
    # so the append is retried briefly and a final failure is returned, not
    # thrown: the caller marks the tick ok=false instead of the run dying.
    param([string]$Dir, [hashtable]$Record)
    $day = [DateTime]::UtcNow.ToString('yyyyMMdd')
    $path = [System.IO.Path]::Combine($Dir, "census-$day.jsonl")
    $json = ConvertTo-Json -InputObject $Record -Depth 6 -Compress
    $r = Invoke-WithRetry -Action { [System.IO.File]::AppendAllText($path, $json + "`n", $script:Utf8NoBom) } -DelayMs $script:AppendRetryDelayMs
    if (-not $r.Ok) { Write-Warning "census append failed after $($r.Attempts) tries: $($r.Error)" }
    return [bool]$r.Ok
}

# --- Sample (Windows) -------------------------------------------------------------

function Get-WslSubnets {
    $subnets = @()
    try {
        foreach ($a in @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction Stop | Where-Object { $_.InterfaceAlias -like 'vEthernet (WSL*' })) {
            $bytes = $a.IPAddress.Split('.') | ForEach-Object { [int]$_ }
            $len = [int]$a.PrefixLength
            $n = ([uint32]$bytes[0] -shl 24) -bor ([uint32]$bytes[1] -shl 16) -bor ([uint32]$bytes[2] -shl 8) -bor [uint32]$bytes[3]
            $mask = if ($len -eq 0) { [uint32]0 } else { [uint32]([uint64]0xFFFFFFFF -shl (32 - $len) -band 0xFFFFFFFF) }
            $net = $n -band $mask
            $subnets += ('{0}.{1}.{2}.{3}/{4}' -f (($net -shr 24) -band 255), (($net -shr 16) -band 255), (($net -shr 8) -band 255), ($net -band 255), $len)
        }
    }
    catch { }
    return , $subnets
}

function Test-ProcessPrefix {
    param([string]$Name)
    if (-not $Name) { return $false }
    $l = $Name.ToLowerInvariant()
    foreach ($p in $script:ProcessPrefixes) { if ($l.StartsWith($p)) { return $true } }
    return $false
}

function Resolve-PortSets {
    # Returns @{ Ports = ordered list of port records; Ok = bool }.
    param([int[]]$Extra, [hashtable]$ProcNames, $Listeners)
    $ok = $true
    # Keys are port numbers as STRINGS: an OrderedDictionary indexed by an int
    # is positional, not keyed.
    $byPort = [ordered]@{}

    # compose
    try {
        # The label keys are Go raw strings (backticks), never double quotes:
        # Windows PowerShell 5.1, which the scheduler task runs, strips
        # embedded double quotes from a native argument, so docker received
        # {{.Label com.docker...}}, refused the template, and every tick of
        # the census wrote ok=false with no compose port listed.
        $lines = & docker ps --format $script:DockerPsFormat 2>$null
        if ($LASTEXITCODE -ne 0) { throw "docker ps exited $LASTEXITCODE" }
        foreach ($line in @($lines)) {
            if (-not $line) { continue }
            $f = $line.Split('|')
            if ($f.Count -lt 3) { continue }
            $project = $f[2]
            if ($script:ComposeProjects -notcontains $project) { continue }
            $service = if ($f.Count -ge 4 -and $f[3]) { $f[3] } else { $f[0] }
            foreach ($p in (ConvertFrom-DockerPorts $f[1])) {
                if (-not $byPort.Contains("$p")) {
                    $byPort["$p"] = @{ port = $p; source = 'compose'; project = $project; service = $service }
                }
            }
        }
    }
    catch { $ok = $false }

    $listenOwner = @{}
    foreach ($l in @($Listeners)) {
        $name = $ProcNames[[int]$l.OwningProcess]
        if (-not $listenOwner.ContainsKey([int]$l.LocalPort)) { $listenOwner[[int]$l.LocalPort] = @() }
        $listenOwner[[int]$l.LocalPort] += , @([int]$l.OwningProcess, $name, $l.LocalAddress)
    }

    # extra
    foreach ($p in $Extra) {
        if ($byPort.Contains("$p")) { continue }
        $owner = $null
        if ($listenOwner.ContainsKey($p)) { $owner = $listenOwner[$p][0][1] }
        $byPort["$p"] = @{ port = $p; source = 'extra'; owner = $owner }
    }

    # process
    foreach ($port in @($listenOwner.Keys)) {
        foreach ($entry in $listenOwner[$port]) {
            $addr = "$($entry[2])"
            if ($addr -eq '127.0.0.1' -or $addr -eq '::1') { continue }
            if (-not (Test-ProcessPrefix $entry[1])) { continue }
            if (-not $byPort.Contains("$port")) {
                $byPort["$port"] = @{ port = [int]$port; source = 'process'; owner = $entry[1] }
            }
        }
    }
    return @{ Ports = @($byPort.Values); Ok = $ok; ListenOwner = $listenOwner }
}

function Invoke-SampleTick {
    param([string]$Run, [int[]]$Extra, [string[]]$WslSubnets)
    $ts = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    $ok = $true
    $procNames = @{}
    try { foreach ($p in @(Get-Process -ErrorAction Stop)) { $procNames[[int]$p.Id] = $p.ProcessName } } catch { $ok = $false }
    # An empty table is the CIM "no matching objects" error; any OTHER error
    # is a failed read and makes this tick's heartbeat ok=false, so it never
    # counts as coverage (a failed read must not read as "no consumers").
    $listeners = @()
    try {
        $lErr = $null
        $listeners = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue -ErrorVariable lErr)
        if (-not (Test-CimReadErrorsBenign @($lErr))) { $ok = $false }
    }
    catch { $ok = $false }
    $established = @()
    try {
        $eErr = $null
        $established = @(Get-NetTCPConnection -State Established -ErrorAction SilentlyContinue -ErrorVariable eErr)
        if (-not (Test-CimReadErrorsBenign @($eErr))) { $ok = $false }
    }
    catch { $ok = $false }

    $sets = Resolve-PortSets -Extra $Extra -ProcNames $procNames -Listeners $listeners
    if (-not $sets.Ok) { $ok = $false }

    # Index of every established socket by its local endpoint, for naming the
    # client of a loopback connection.
    $byLocal = @{}
    foreach ($c in $established) { $byLocal["$($c.LocalAddress)|$($c.LocalPort)"] = $c }

    foreach ($rec in $sets.Ports) {
        $port = [int]$rec.port
        $owners = @()
        if ($rec.source -eq 'compose') { $owners = $script:ComposeOwners }
        elseif ($sets.ListenOwner.ContainsKey($port)) { $owners = @($sets.ListenOwner[$port] | ForEach-Object { $_[1] }) }
        if ($owners.Count -eq 0) { continue }
        foreach ($c in @($established | Where-Object { [int]$_.LocalPort -eq $port })) {
            $ownerName = $procNames[[int]$c.OwningProcess]
            if ($owners -notcontains $ownerName) { continue }
            $remote = "$($c.RemoteAddress)"
            $class = Get-AddressClass $remote $WslSubnets
            $client = $null
            if ($class -eq 'loopback-v4' -or $class -eq 'loopback-v6') {
                $peer = $byLocal["$remote|$($c.RemotePort)"]
                $client = 'UNKNOWN'
                if ($null -ne $peer -and [int]$peer.RemotePort -eq $port) {
                    $n = $procNames[[int]$peer.OwningProcess]
                    if ($n) { $client = $n }
                }
            }
            $written = Add-CensusLine $OutDir @{
                event = 'conn'; ts = $ts; run = $Run; port = $port; source = $rec.source
                owner = $ownerName; remote = $remote; remote_port = [int]$c.RemotePort
                family = (Get-AddressFamily $remote); class = $class; client = $client
            }
            # A lost conn line would leave a covered tick with a consumer
            # missing: the tick is not ok.
            if (-not $written) { $ok = $false }
        }
    }
    # LogAllowed per profile and this host's addresses, read every tick: the
    # summary needs LogAllowed on throughout the window before a quiet log
    # can mean NONE, and the addresses the host held while the log was
    # written. A failed read records null (UNKNOWN), never a guess.
    # LogFileName too (environment variables expanded): a profile logging to
    # another file leaves -FirewallLog silent about that profile's traffic.
    # Enabled per profile too: a profile with the firewall off enforces
    # nothing and logs nothing for its traffic. True / False as read; any
    # other value null (UNKNOWN).
    $logAllowed = $null
    $logFiles = $null
    $enabled = $null
    try {
        $la = [ordered]@{}
        $lf = [ordered]@{}
        $en = [ordered]@{}
        foreach ($pr in @(Get-NetFirewallProfile -All -PolicyStore ActiveStore -ErrorAction Stop)) {
            $la["$($pr.Name)"] = ("$($pr.LogAllowed)" -eq 'True')
            $lf["$($pr.Name)"] = [Environment]::ExpandEnvironmentVariables("$($pr.LogFileName)")
            $ev = "$($pr.Enabled)"
            $en["$($pr.Name)"] = $(if ($ev -eq 'True') { $true } elseif ($ev -eq 'False') { $false } else { $null })
        }
        $logAllowed = $la
        $logFiles = $lf
        $enabled = $en
    }
    catch { $logAllowed = $null; $logFiles = $null; $enabled = $null }
    $hostAddrs = $null
    try { $hostAddrs = @(Get-NetIPAddress -ErrorAction Stop | ForEach-Object { "$($_.IPAddress)" }) } catch { $hostAddrs = $null }
    [void](Add-CensusLine $OutDir @{ event = 'heartbeat'; ts = $ts; run = $Run; interval = $IntervalSeconds; ok = $ok; ports = @($sets.Ports)
        log_allowed = $logAllowed; log_files = $logFiles; enabled = $enabled; host_addresses = $hostAddrs })
}

function Clear-StaleLock {
    # A lock judged stale is cleared only if it is still the lock that was
    # judged. Two runs can both judge it stale; only one may clear it. The
    # lock is moved aside (a rename: exactly one mover wins) and the moved
    # copy compared with $Judged. A different content means a live run took
    # the lock meanwhile: it is put back. $true = cleared, retry the create.
    # Known gap, accepted as low harm: if a third run creates a lock in the
    # moment before the put-back, the put-back fails and two samplers run
    # for that period; Summarize counts overlapping coverage once.
    param([string]$Lock, [string]$Judged, [string]$Run)
    $aside = "$Lock.stale-$Run"
    try { [System.IO.File]::Move($Lock, $aside) } catch { return $false }
    $moved = $null
    try { $moved = [System.IO.File]::ReadAllText($aside) } catch { }
    if ($moved -ne $Judged) {
        try { [System.IO.File]::Move($aside, $Lock) } catch { }
        return $false
    }
    Remove-Item -LiteralPath $aside -Force -ErrorAction SilentlyContinue
    return $true
}

# The sampling window ends SampleEndMargin s before the last scheduler tick inside the run's
# span. The runner scheduler drops a tick while the previous run of the task is
# still alive, so a window that ran past the next tick (an end relative to the
# start, now + AlignSeconds - 2, whenever the launch was more than 2 s late)
# lost that tick's whole period. The margin is the budget for the last sample
# tick (docker ps plus the NetTCPIP and firewall cmdlets) that may start just
# before the end, so the process is gone when the scheduler ticks. Ticks are
# multiples of TickSeconds in UTC seconds (a */N-minute cron, whole-hour zone).
#
# Ending before a tick lets the scheduler start
# the successor on time; the gap per span is then the successor's launch
# lateness, paid once per AlignSeconds rather than once per TickSeconds.
$script:SampleEndMargin = 10
function Get-SampleWindowEnd {
    param([double]$Now, [int]$AlignSeconds, [int]$TickSeconds = 0)
    $tick = if ($TickSeconds -gt 0) { $TickSeconds } else { $AlignSeconds }
    return [Math]::Floor(($Now + $AlignSeconds) / $tick) * $tick - $script:SampleEndMargin
}

function Invoke-SampleMode {
    if (-not $OutDir) { Write-Fail '-Sample needs -OutDir.'; exit 2 }
    if ($AlignSeconds -le 0 -or $IntervalSeconds -le 0) { Write-Fail 'AlignSeconds and IntervalSeconds must be positive.'; exit 2 }
    if ($TickSeconds -lt 0 -or $TickSeconds -gt $AlignSeconds) { Write-Fail 'TickSeconds must be 0 (= AlignSeconds) or 1..AlignSeconds.'; exit 2 }
    $effTick = if ($TickSeconds -gt 0) { $TickSeconds } else { $AlignSeconds }
    if ((3600 % $effTick) -ne 0) { Write-Fail "TickSeconds (or AlignSeconds when TickSeconds is 0) must divide 3600; got $effTick."; exit 2 }
    if ($IntervalSeconds -gt $script:MaxHeartbeatInterval) { Write-Fail "IntervalSeconds must be at most $($script:MaxHeartbeatInterval)."; exit 2 }
    if (-not (Test-Path -LiteralPath $OutDir)) { New-Item -ItemType Directory -Path $OutDir -Force | Out-Null }
    $run = '{0}-{1}' -f [DateTimeOffset]::UtcNow.ToUnixTimeSeconds(), $PID
    $lock = [System.IO.Path]::Combine($OutDir, 'sampler.lock')

    # The lock is taken with an exclusive create (FileMode.CreateNew), so two
    # runs racing for it cannot both win. A lock whose holder is dead, or
    # older than one alignment period (a run never outlives one, so its pid
    # may have been reused), is deleted and the create retried once.
    $taken = $false
    $waitBound = if ($LockWaitSeconds -ge 0) { $LockWaitSeconds } else { [Math]::Min(90, [int]($AlignSeconds / 6)) }
    $waitStart = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    $waited = 0
    $vanished = 0
    for ($attempt = 0; $attempt -lt 2 -and -not $taken; $attempt++) {
        # Stamped per attempt: a run that waited for the lock must not carry a
        # `started` from before the wait, or a later waiter would judge its
        # live lock stale (older than AlignSeconds + 60).
        $lockJson = ConvertTo-Json -InputObject @{ pid = $PID; run = $run; started = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() } -Compress
        try {
            $fs = New-Object System.IO.FileStream($lock, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::Read)
            try {
                $bytes = $script:Utf8NoBom.GetBytes($lockJson)
                $fs.Write($bytes, 0, $bytes.Length)
            }
            finally { $fs.Close() }
            $taken = $true
            $waited = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - $waitStart
        }
        catch [System.IO.IOException] {
            $holder = $null
            $judged = $null
            try { $judged = [System.IO.File]::ReadAllText($lock) } catch { }
            try { $holder = ConvertFrom-Json -InputObject $judged } catch { }
            # The holder released between our failed create and this read:
            # that is the handoff succeeding, so create again (a few times at
            # most) rather than judge a lock that is no longer there.
            if (-not (Test-Path -LiteralPath $lock) -and $vanished -lt 5) {
                $vanished++
                $attempt--
                continue
            }
            $hpid = Get-Prop $holder 'pid'
            $alive = $false
            if ($hpid) { $alive = ($null -ne (Get-Process -Id ([int]$hpid) -ErrorAction SilentlyContinue)) }
            $started = Get-Prop $holder 'started'
            if ($alive -and $started -and ([DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - [double]$started) -gt ($AlignSeconds + 60)) { $alive = $false }
            # A lock with no readable holder may be mid-write by a live run:
            # treated as live unless it is older than 30 s.
            if ($null -eq $holder) {
                $li = Get-Item -LiteralPath $lock -ErrorAction SilentlyContinue
                $alive = ($null -ne $li -and ([DateTime]::UtcNow - $li.LastWriteTimeUtc).TotalSeconds -lt 30)
            }
            # A live holder is waited for (handoff), without spending the
            # stale-clearing attempt: consecutive runs overlap by the start
            # jitter, and rejecting the later one would lose a whole period.
            if ($alive) {
                $waited = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - $waitStart
                if ($waited -lt $waitBound) {
                    Start-Sleep -Seconds 1
                    $attempt--
                    continue
                }
            }
            if ($alive -or $attempt -gt 0) {
                [void](Add-CensusLine $OutDir @{ event = 'overlap'; ts = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds(); run = $run; holder_pid = $(if ($hpid) { [int]$hpid } else { $null }) })
                Write-Output "overlap: a sampler (pid $hpid) holds $lock; exiting"
                exit 0
            }
            if (-not (Clear-StaleLock -Lock $lock -Judged $judged -Run $run)) {
                [void](Add-CensusLine $OutDir @{ event = 'overlap'; ts = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds(); run = $run; holder_pid = $null })
                Write-Output "overlap: $lock was taken or cleared by another run while judged stale; exiting"
                exit 0
            }
        }
    }

    try {
        # The window starts at acquisition, before the probes below. No tick
        # starts after $end; the margin before the scheduler's tick is the
        # last tick's budget, so the lock is released before the successor.
        $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
        $end = Get-SampleWindowEnd -Now $now -AlignSeconds $AlignSeconds -TickSeconds $TickSeconds
        $extra = ConvertFrom-PortList $ExtraPorts
        $wsl = Get-WslSubnets
        $startAddrs = $null
        try { $startAddrs = @(Get-NetIPAddress -ErrorAction Stop | ForEach-Object { "$($_.IPAddress)" }) } catch { $startAddrs = $null }
        [void](Add-CensusLine $OutDir @{ event = 'start'; ts = $now; run = $run; pid = $PID; wsl_subnets = @($wsl); lan_cidrs = $LanCidrs; align_end = $end; waited = $waited; host_addresses = $startAddrs })
        while ($true) {
            $tickStart = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0
            if ($tickStart -ge $end) { break }
            Invoke-SampleTick -Run $run -Extra $extra -WslSubnets $wsl
            $next = $tickStart + $IntervalSeconds
            $sleep = [Math]::Min($next, $end) - ([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0)
            if ($sleep -gt 0) { Start-Sleep -Milliseconds ([int]($sleep * 1000)) }
        }
    }
    finally {
        $cur = $null
        try { $cur = ConvertFrom-Json -InputObject (Get-Content -LiteralPath $lock -Raw) } catch { }
        if ("$(Get-Prop $cur 'run')" -eq $run) { Remove-Item -LiteralPath $lock -Force -ErrorAction SilentlyContinue }
    }
    exit 0
}

# --- Summarize (pure apart from tailscale) ------------------------------------

function Read-TailscalePeers {
    # @{ by_address = @{ addr -> HostName } ; state = read|unavailable }
    $raw = $null
    if ($TailscaleStatusJson) {
        $raw = Get-Content -LiteralPath $TailscaleStatusJson -Raw
    }
    elseif (Get-Command tailscale -ErrorAction SilentlyContinue) {
        try { $raw = (& tailscale status --json 2>$null) -join "`n" } catch { $raw = $null }
    }
    $map = @{}
    if (-not $raw) { return @{ ByAddress = $map; State = 'unavailable' } }
    $doc = ConvertFrom-Json -InputObject $raw
    $peers = Get-Prop $doc 'Peer'
    if ($null -ne $peers) {
        foreach ($prop in $peers.PSObject.Properties) {
            $peer = $prop.Value
            $name = Get-Prop $peer 'HostName'
            if (-not $name) { $name = "$(Get-Prop $peer 'DNSName')".Split('.')[0] }
            $cur = "$(Get-Prop $peer 'CurAddr')"
            if ($cur) {
                $addr = $cur
                if ($cur -match '^\[(.+)\]:\d+$') { $addr = $Matches[1] }
                elseif ($cur -match '^([^:]+):\d+$') { $addr = $Matches[1] }
                $map[$addr] = $name
            }
            foreach ($t in @(Get-Prop $peer 'TailscaleIPs')) { if ($t) { $map["$t"] = $name } }
        }
    }
    return @{ ByAddress = $map; State = 'read' }
}

function Test-IsUnicastHostAddress {
    # A destination that could be this host's own unicast address: not
    # loopback, multicast or the limited broadcast.
    param([string]$Address)
    $b = Get-AddressBytes $Address
    if ($null -eq $b) { return $false }
    if ($b.Length -eq 4) {
        if ($b[0] -eq 127 -or ($b[0] -ge 224 -and $b[0] -le 239)) { return $false }
        if ($b[0] -eq 255 -and $b[1] -eq 255 -and $b[2] -eq 255 -and $b[3] -eq 255) { return $false }
        return $true
    }
    if ($b[0] -eq 0xFF) { return $false }
    if ($Address.Split('%')[0] -eq '::1') { return $false }
    return $true
}

function Read-FirewallLog {
    # pfirewall.log fields: date time action protocol src-ip dst-ip src-port
    # dst-port size tcpflags tcpsyn tcpack tcpwin icmptype icmpcode info path
    # Lines: path RECEIVE, protocol TCP, dst-ip one of $HostSet (this host's
    # own addresses). Unmatched: in-window RECEIVE TCP ALLOW lines to a
    # unicast destination NOT in $HostSet -- maybe an address the host held
    # and no longer does; the caller reads them as UNKNOWN, never drops them.
    # Windows rotates the log to <path>.old at its size limit, so that file
    # is read too. The state is 'ok' only when the log covers the window:
    #  - partial: the earliest line is later than the window start;
    #  - not_growing: the last line is over $Bound seconds before the end;
    #  - events_lost: an INFO-EVENTS-LOST record inside the window (the
    #    firewall dropped records it could not log);
    #  - unparsed_lines: any line Get-FirewallLineClass classes 'unparsed';
    #  - allowed_not_logged: no inbound (RECEIVE) ALLOW line in the window,
    #    or the first one is more than $Bound after the window start, or the
    #    last one more than $Bound before its end, or two consecutive ones
    #    more than $Bound apart (DROP lines do not fill that gap). Outbound
    #    (SEND) ALLOW lines do not count: they do not show that inbound
    #    allowed connections are logged. These three bounds together leave
    #    no stretch over $Bound of the window without an inbound ALLOW line.
    # $Bound is a quarter of the window, capped at one hour.
    param([string]$Path, [double]$From, [double]$ToTs, [hashtable]$HostSet)
    $Bound = [Math]::Min(3600.0, ($ToTs - $From) / 4)
    $result = @{ State = 'ok'; First = $null; Last = $null; Lines = @(); Unmatched = @(); AllowedFirst = $null; AllowedLast = $null; MaxAllowedGap = $null; EventsLost = 0; Unparsed = 0; Reasons = @{} }
    if (-not (Test-Path -LiteralPath $Path)) { $result.State = 'absent'; return $result }
    # A rotation between reading <path>.old and <path> would drop the former
    # live file. The identity of both files is read before and after the
    # reads; unless the .old is unchanged and the live file only grew in
    # place, the read is retried once, and a second change leaves the state
    # 'rotated_during_read' (UNKNOWN). The live file's creation time alone
    # is not trusted (NTFS tunneling can give a re-created file the old
    # one's), so its length must not shrink and the .old must not change.
    $rotated = $false
    $all = @()
    $reads = 0
    for ($attempt = 1; $attempt -le 2; $attempt++) {
        $reads = $attempt
        $ob = Get-LogFileIdentity ($Path + '.old'); $lb = Get-LogFileIdentity $Path
        $all = @()
        foreach ($fp in @(($Path + '.old'), $Path)) {
            if (-not (Test-Path -LiteralPath $fp)) { continue } # skip: file-absent
            try { $all += @(Get-Content -LiteralPath $fp -ErrorAction Stop) } catch { $result.State = 'unreadable'; return $result }
        }
        $oa = Get-LogFileIdentity ($Path + '.old'); $la = Get-LogFileIdentity $Path
        $rotated = -not (Test-LogIdentityStable -OldBefore $ob -OldAfter $oa -LiveBefore $lb -LiveAfter $la)
        if (-not $rotated) { break }
    }
    $result.Reads = $reads
    $lines = New-Object System.Collections.Generic.List[object]
    $unmatched = New-Object System.Collections.Generic.List[object]
    $allowedStamps = New-Object System.Collections.Generic.List[double]
    foreach ($l in $all) {
        $c = Get-FirewallLineClass -Line $l -From $From -ToTs $ToTs -HostSet $HostSet
        $key = "$($c.Kind):$($c.Reason)"
        if (-not $result.Reasons.ContainsKey($key)) { $result.Reasons[$key] = 0 }
        $result.Reasons[$key]++
        if ($null -ne $c.Ts) {
            if ($null -eq $result.First -or $c.Ts -lt $result.First) { $result.First = $c.Ts }
            if ($null -eq $result.Last -or $c.Ts -gt $result.Last) { $result.Last = $c.Ts }
        }
        if ($c.InboundAllow) {
            $allowedStamps.Add([double]$c.Ts)
            if ($null -eq $result.AllowedFirst -or $c.Ts -lt $result.AllowedFirst) { $result.AllowedFirst = $c.Ts }
            if ($null -eq $result.AllowedLast -or $c.Ts -gt $result.AllowedLast) { $result.AllowedLast = $c.Ts }
        }
        switch ($c.Kind) {
            'unparsed' { $result.Unparsed++ }
            'events_lost' { $result.EventsLost++ }
            'counted' { $lines.Add(@{ ts = $c.Ts; action = $c.Action; protocol = 'TCP'; src = $c.Src; port = $c.Port }) }
            'unmatched' { $unmatched.Add(@{ ts = $c.Ts; src = $c.Src; dst = $c.Dst; port = $c.Port }) }
            'benign' { }
            default { $result.Unparsed++ }
        }
    }
    # Largest gap between consecutive inbound ALLOW lines in the window: DROP
    # lines alone keep a log dense after ALLOW logging has stopped.
    $sortedA = @($allowedStamps | Sort-Object)
    $maxAllowedGap = 0.0
    for ($i = 1; $i -lt $sortedA.Count; $i++) {
        if (($sortedA[$i] - $sortedA[$i - 1]) -gt $maxAllowedGap) { $maxAllowedGap = $sortedA[$i] - $sortedA[$i - 1] }
    }
    $result.MaxAllowedGap = $maxAllowedGap
    if ($null -eq $result.First) { $result.State = 'empty' }
    # Each gate is written so a NaN lands on the non-ok side.
    elseif (-not ($result.Last -ge ($ToTs - $Bound))) { $result.State = 'not_growing' }
    elseif (-not ($result.First -le $From)) { $result.State = 'partial' }
    elseif ($result.EventsLost -gt 0) { $result.State = 'events_lost' }
    elseif ($result.Unparsed -gt 0) { $result.State = 'unparsed_lines' }
    elseif ($null -eq $result.AllowedFirst -or -not (($result.AllowedFirst - $From) -le $Bound) -or
        -not (($ToTs - $result.AllowedLast) -le $Bound) -or -not ($maxAllowedGap -le $Bound)) { $result.State = 'allowed_not_logged' }
    # Lines read are still reported (a LAN line stays LAN); the state says
    # the read was not of one consistent log.
    if ($rotated) { $result.State = 'rotated_during_read' }
    $result.Lines = $lines.ToArray()
    $result.Unmatched = $unmatched.ToArray()
    return $result
}

function Get-LogFileIdentity {
    # @{ Exists; Length; Created; Written } (UTC ticks) of one log file.
    param([string]$Path)
    $i = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -eq $i) { return @{ Exists = $false; Length = $null; Created = $null; Written = $null } }
    return @{ Exists = $true; Length = [long]$i.Length; Created = $i.CreationTimeUtc.Ticks; Written = $i.LastWriteTimeUtc.Ticks }
}

function Test-LogIdentityStable {
    # Pure. True when <path>.old is unchanged (absent both times, or the same
    # length, creation and write time) and the live file exists both times
    # with the same creation time and a length that did not shrink.
    param($OldBefore, $OldAfter, $LiveBefore, $LiveAfter)
    if ([bool]$OldBefore.Exists -ne [bool]$OldAfter.Exists) { return $false }
    if ($OldBefore.Exists -and ($OldBefore.Length -ne $OldAfter.Length -or $OldBefore.Created -ne $OldAfter.Created -or $OldBefore.Written -ne $OldAfter.Written)) { return $false }
    if (-not $LiveBefore.Exists -or -not $LiveAfter.Exists) { return $false }
    if ($LiveBefore.Created -ne $LiveAfter.Created) { return $false }
    return ([long]$LiveAfter.Length -ge [long]$LiveBefore.Length)
}

function Get-FirewallLineClass {
    # Pure. Classes ONE pfirewall.log line. Fields: date time action protocol
    # src-ip dst-ip src-port dst-port size tcpflags tcpsyn tcpack tcpwin
    # icmptype icmpcode info path [pid] -- 17, or 18 with the pid.
    # Returns @{ Kind; Reason; Ts; InboundAllow; Action; Src; Dst; Port }:
    #   benign      Reason is a SKIP ALLOW-LIST tag (header, outside-window,
    #               send, protocol-not-tracked, not-unicast-dest, drop-to-other)
    #   events_lost an in-window INFO-EVENTS-LOST record
    #   counted     an in-window RECEIVE TCP record to one of $HostSet
    #   unmatched   an in-window RECEIVE TCP ALLOW to a unicast destination
    #               outside $HostSet (the caller reads it as UNKNOWN)
    #   unparsed    anything else; Reason says what
    # InboundAllow: an in-window RECEIVE ALLOW of any protocol, the evidence
    # that allowed connections are being logged. Ts is set once the date
    # parses, in or out of the window.
    param([string]$Line, [double]$From, [double]$ToTs, [hashtable]$HostSet)
    $r = @{ Kind = 'unparsed'; Reason = ''; Ts = $null; InboundAllow = $false; Action = $null; Src = $null; Dst = $null; Port = $null }
    if (-not $Line -or $Line.Trim() -eq '' -or $Line.StartsWith('#')) { $r.Kind = 'benign'; $r.Reason = 'header'; return $r }
    $f = $Line.Trim() -split '\s+'
    $t = [DateTime]::MinValue
    if ($f.Count -lt 3 -or -not [DateTime]::TryParseExact("$($f[0]) $($f[1])", 'yyyy-MM-dd HH:mm:ss',
            [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::AssumeLocal, [ref]$t)) { $r.Reason = 'no date'; return $r }
    $u = ([DateTimeOffset]$t).ToUnixTimeSeconds()
    $r.Ts = $u
    # pfirewall.log stamps local time with no offset: in the repeated hour of
    # a daylight-saving fall-back a stamp names two instants. Near the
    # window (within an hour of it) such a line is unparsed (UNKNOWN), never
    # placed by a guess.
    if ($u -ge $From - 3600 -and $u -le $ToTs + 3600 -and (Test-AmbiguousLocalTime $t)) { $r.Reason = 'ambiguous local time'; return $r }
    if ($u -lt $From -or $u -gt $ToTs) { $r.Kind = 'benign'; $r.Reason = 'outside-window'; return $r }
    $action = $f[2]
    if ($action -eq 'INFO-EVENTS-LOST') { $r.Kind = 'events_lost'; $r.Reason = 'events lost'; return $r }
    if ($action -ne 'ALLOW' -and $action -ne 'DROP') { $r.Reason = "action '$action'"; return $r }
    if ($f.Count -ne 17 -and $f.Count -ne 18) { $r.Reason = "$($f.Count) fields"; return $r }
    $r.Action = $action
    $path = $f[16]
    if ($path -eq 'SEND') { $r.Kind = 'benign'; $r.Reason = 'send'; return $r }
    if ($path -ne 'RECEIVE') { $r.Reason = "path '$path'"; return $r }
    if ($action -eq 'ALLOW') { $r.InboundAllow = $true }
    $proto = $f[3]
    $protoNum = 0
    # A protocol given by number: 6 is TCP itself.
    if ([int]::TryParse($proto, [ref]$protoNum) -and $protoNum -eq 6) { $proto = 'TCP' }
    if ($proto -ne 'TCP') {
        if ($proto -eq 'UDP' -or $proto -eq 'ICMP' -or $proto -eq 'ICMPv6' -or
            ([int]::TryParse($proto, [ref]$protoNum) -and $protoNum -ge 0 -and $protoNum -le 255)) {
            $r.Kind = 'benign'; $r.Reason = 'protocol-not-tracked'; return $r
        }
        $r.Reason = "protocol '$proto'"; return $r
    }
    $dport = 0
    if (-not [int]::TryParse($f[7], [ref]$dport) -or $dport -lt 0 -or $dport -gt 65535) { $r.Reason = "dst-port '$($f[7])'"; return $r }
    if ($null -eq (Get-AddressBytes $f[4])) { $r.Reason = "src-ip '$($f[4])'"; return $r }
    if ($null -eq (Get-AddressBytes $f[5])) { $r.Reason = "dst-ip '$($f[5])'"; return $r }
    $r.Src = $f[4]; $r.Dst = $f[5]; $r.Port = $dport
    if ($HostSet.ContainsKey((Get-NormalAddress $f[5]))) { $r.Kind = 'counted'; $r.Reason = 'host'; return $r }
    if (-not (Test-IsUnicastHostAddress $f[5])) { $r.Kind = 'benign'; $r.Reason = 'not-unicast-dest'; return $r }
    if ($action -eq 'DROP') { $r.Kind = 'benign'; $r.Reason = 'drop-to-other'; return $r }
    $r.Kind = 'unmatched'; $r.Reason = 'unicast not in host set'
    return $r
}

function Get-NormalAddress {
    # Canonical text of an address (scope id dropped), or the input unchanged.
    param([string]$Address)
    $b = Get-AddressBytes $Address
    if ($null -eq $b) { return $Address }
    return ([System.Net.IPAddress]::new([byte[]]$b)).ToString()
}

function Get-CensusRecordProblem {
    # Pure. $null when $Record is a census record the summary understands,
    # else why it is malformed (the caller counts it in malformed_lines, which
    # keeps every port from NONE). A record must be an object with a known
    # event and a finite positive numeric ts; a heartbeat needs a positive
    # numeric interval and a ports array of objects with a port 1..65535; a
    # conn needs a port 1..65535 and a remote address that parses. With
    # -DayStart (the UTC day a census-YYYYMMDD.jsonl file is named for), ts
    # must lie within a day of that day: a record dated far from its file
    # would otherwise be skipped as outside the window. -DayStart -1 (a file
    # name with no day) makes every record malformed; 0 skips the check.
    param($Record, [double]$DayStart = 0)
    if ($DayStart -lt 0) { return 'census file name carries no day' }
    if ($null -eq $script:Scan) { Initialize-CensusScan }
    # Fast accept for a plain conn row (most census lines): compiled, and
    # true only where every check below would pass. Anything else, every
    # rejection included, goes through the checks below.
    if (${script:Scan}::IsPlainConnRecord($Record, $DayStart)) { return $null }
    if (-not (Test-IsObject $Record)) { return 'not an object' }
    # Every number anywhere in the record must be finite: a NaN compares
    # false both ways and would slip through any threshold.
    if (-not ${script:Scan}::AllNumbersFinite($Record, 0)) { return 'a number is not finite' }
    $ev = Get-Prop $Record 'event'
    if (-not ($ev -is [string]) -or @('start', 'overlap', 'heartbeat', 'conn') -notcontains $ev) { return "unknown event '$ev'" }
    $ts = Get-Prop $Record 'ts'
    if (-not (Test-IsJsonNumber $ts) -or [double]::IsNaN([double]$ts) -or [double]::IsInfinity([double]$ts) -or [double]$ts -le 0) { return "invalid ts '$ts'" }
    if ($DayStart -gt 0 -and -not ([double]$ts -ge $DayStart - 86400 -and [double]$ts -lt $DayStart + 2 * 86400)) { return "ts '$ts' is not within a day of its file's day" }
    if ($ev -eq 'heartbeat') {
        $iv = Get-Prop $Record 'interval'
        if (-not (Test-IsJsonNumber $iv) -or -not ([double]$iv -ge 1 -and [double]$iv -le $script:MaxHeartbeatInterval)) { return "invalid interval '$iv'" }
        # log_allowed: absent or null (a failed read: UNKNOWN), or an object
        # whose profile values are JSON booleans. log_files: absent, null, or
        # an object whose profile values are strings or null.
        $la = Get-RawProp $Record 'log_allowed'
        if ($null -ne $la) {
            if (-not (Test-IsObject $la)) { return 'log_allowed is not an object' }
            foreach ($pn in $script:FirewallProfiles) {
                if ((Test-HasProp $la $pn) -and -not ((Get-RawProp $la $pn) -is [bool])) { return "log_allowed.$pn is not a boolean" }
            }
        }
        # enabled: this sampler always writes the key; null (a failed read)
        # or an object whose profile values are booleans or null.
        if (-not (Test-HasProp $Record 'enabled')) { return 'no enabled' }
        $en = Get-RawProp $Record 'enabled'
        if ($null -ne $en) {
            if (-not (Test-IsObject $en)) { return 'enabled is not an object' }
            foreach ($pn in $script:FirewallProfiles) {
                $v = Get-RawProp $en $pn
                if ($null -ne $v -and -not ($v -is [bool])) { return "enabled.$pn is not a boolean" }
            }
        }
        $lf = Get-RawProp $Record 'log_files'
        if ($null -ne $lf) {
            if (-not (Test-IsObject $lf)) { return 'log_files is not an object' }
            foreach ($pn in $script:FirewallProfiles) {
                $v = Get-RawProp $lf $pn
                if ($null -ne $v -and -not ($v -is [string])) { return "log_files.$pn is not a string" }
            }
        }
        $ports = Get-Prop $Record 'ports'
        if ($null -eq $ports -and -not (Test-HasProp $Record 'ports')) { return 'no ports' }
        # Entries the compiled check accepts (an object with an int or long
        # port in 1..65535) are skipped; from the first other one on, each
        # entry is checked here as before.
        $entries = [object[]]@($ports)
        $from = ${script:Scan}::FirstUnplainPortEntry($entries)
        if ($from -ge 0) {
            for ($i = $from; $i -lt $entries.Count; $i++) {
                $p = $entries[$i]
                if (-not (Test-IsObject $p)) { return 'a ports entry is not an object' }
                if (-not (Test-IsPortNumber (Get-Prop $p 'port'))) { return "invalid port '$(Get-Prop $p 'port')'" }
            }
        }
    }
    if ($ev -eq 'start') {
        # wsl_subnets: absent, null, or an array of CIDRs that Test-InCidr
        # accepts (a bad one would otherwise throw mid-summary).
        $ws = Get-RawProp $Record 'wsl_subnets'
        if ($null -ne $ws) {
            foreach ($c in @($ws)) {
                if (-not ($c -is [string])) { return "wsl_subnets entry '$c' is not a string" }
                $cp = Get-CidrProblem $c
                if ($cp) { return "wsl_subnets: $cp" }
            }
        }
    }
    if ($ev -eq 'conn') {
        if (-not (Test-IsPortNumber (Get-Prop $Record 'port'))) { return "invalid port '$(Get-Prop $Record 'port')'" }
        if ($null -eq (Get-AddressBytes "$(Get-Prop $Record 'remote')")) { return "invalid remote '$(Get-Prop $Record 'remote')'" }
    }
    return $null
}

function Test-AllNumbersFinite {
    # Pure. False when $Value, or anything nested in it (object properties,
    # array items), is a floating-point NaN or infinity. Compiled
    # (QontinuiCensus.Scan.AllNumbersFinite): the interpreted recursion was
    # most of the record check's cost under Windows PowerShell 5.1.
    param($Value, [int]$Depth = 0)
    if ($null -eq $script:Scan) { Initialize-CensusScan }
    return ${script:Scan}::AllNumbersFinite($Value, $Depth)
}

function Test-IsObject {
    param($Value)
    return ($null -ne $Value -and ($Value -is [System.Management.Automation.PSCustomObject] -or $Value -is [hashtable]))
}

function Test-AmbiguousLocalTime {
    # True when $Time (a local wall-clock time) occurs twice in the local
    # time zone (the repeated hour of a daylight-saving fall-back).
    param([DateTime]$Time)
    return [TimeZoneInfo]::Local.IsAmbiguousTime($Time)
}

function Test-JsonLineSyntax {
    # Pure. $false when, outside a double-quoted string, the line holds a
    # character strict JSON never has there but PowerShell 7's lenient
    # parser accepts: '/' (a comment), a single quote (a single-quoted
    # string) or '#', or when a double-quoted string is left open. Such a
    # line could otherwise hide part of itself, or a neighbour, from the
    # reader.
    # Also $false for any bare word outside a string other than true, false,
    # null or a number's exponent e/E: NaN, Infinity, undefined and
    # unquoted property names are lenient-parser extensions.
    # Compiled (QontinuiCensus.Scan.JsonLineSyntax): the same scan, one
    # character at a time, without an interpreted loop per character.
    param([string]$Line)
    if ($null -eq $script:Scan) { Initialize-CensusScan }
    return ${script:Scan}::JsonLineSyntax($Line)
}

function ConvertFrom-CensusLines {
    # Each line is parsed ON ITS OWN and becomes exactly ONE value: a lone
    # null, [] or [{...}] is one (malformed) value, never zero or several.
    # Lines are never joined, so a value split across lines, a comment
    # spanning lines, or a line holding two values cannot move a record in
    # or out of view. The line is wrapped as '[<line>,0]': the sentinel keeps
    # the array at two elements, so neither PowerShell 7 (which unrolls a
    # top-level array) nor 5.1 (which writes it as one object) changes the
    # shape, and a line that yields any count but 2 is malformed, as is one
    # Test-JsonLineSyntax rejects. Returns @{ Values; Bad }.
    param([string[]]$Lines)
    if ($null -eq $script:Scan) { Initialize-CensusScan }
    $scan = $script:Scan
    $values = New-Object System.Collections.Generic.List[object]
    $bad = 0
    foreach ($b in $Lines) {
        $one = $null
        if ($scan::JsonLineSyntax($b)) {
            # Assigned first, then wrapped: under Windows PowerShell 5.1 the
            # cmdlet writes the array as ONE object, which @(<command>) would
            # wrap into a one-element array.
            try { $parsed = ConvertFrom-Json -InputObject ('[' + $b + ',0]'); $one = [object[]]@($parsed) } catch { $one = $null }
        }
        if ($null -ne $one -and $one.Count -eq 2) { $values.Add($one[0]) } else { $bad++ }
    }
    return @{ Values = $values; Bad = $bad }
}

function Test-IsJsonNumber {
    param($Value)
    return ($Value -is [int] -or $Value -is [long] -or $Value -is [double] -or $Value -is [decimal] -or $Value -is [System.Numerics.BigInteger])
}

function Test-IsPortNumber {
    param($Value)
    if ($Value -is [int] -or $Value -is [long]) { return ($Value -ge 1 -and $Value -le 65535) }
    return $false
}

function Test-HasProp {
    param($Object, [string]$Name)
    if ($Object -is [hashtable]) { return $Object.ContainsKey($Name) }
    return ($null -ne $Object.PSObject.Properties[$Name])
}

function Get-HostAddressSet {
    # @{ Set = hashtable of normalized addresses; Known = bool; Source }
    # The addresses are read when -Summarize runs, not when the log lines
    # were written; verdict.json reports the set and its source so a reader
    # can see which addresses the destination filter used.
    $set = @{}
    if ($HostAddresses) {
        foreach ($a in ($HostAddresses -split ',')) { if ($a.Trim()) { $set[(Get-NormalAddress $a.Trim())] = $true } }
        return @{ Set = $set; Known = ($set.Count -gt 0); Source = '-HostAddresses' }
    }
    try {
        foreach ($a in @(Get-NetIPAddress -ErrorAction Stop)) { $set[(Get-NormalAddress "$($a.IPAddress)")] = $true }
        return @{ Set = $set; Known = ($set.Count -gt 0); Source = 'Get-NetIPAddress at summarize time' }
    }
    catch { return @{ Set = $set; Known = $false; Source = 'unreadable' } }
}

function Add-Consumer {
    # One observation (-Ts) or, for connection-table rows, a set of them
    # (-Samples: every timestamp one (port, remote, client) was seen at;
    # first_seen / last_seen come from its least and greatest member).
    param([hashtable]$Port, [string]$Class, [string]$Remote, $Client, [double]$Ts, [string]$Via, [hashtable]$Peers,
        [System.Collections.Generic.HashSet[double]]$Samples)
    $first = $Ts; $last = $Ts
    if ($null -ne $Samples) {
        $first = [double]::PositiveInfinity; $last = [double]::NegativeInfinity
        foreach ($t in $Samples) {
            if ($t -lt $first) { $first = $t }
            if ($t -gt $last) { $last = $t }
        }
    }
    if (-not $Port.consumers.Contains($Class)) { $Port.consumers[$Class] = [ordered]@{} }
    if ($Class -like 'loopback-*' -and ($null -eq $Client -or "$Client".Trim() -eq '')) { $Client = 'UNKNOWN' }
    $key = if ($Class -like 'loopback-*') { "$Remote|$Client" } else { $Remote }
    $bucket = $Port.consumers[$Class]
    if (-not $bucket.Contains($key)) {
        $c = [ordered]@{ remote = $Remote }
        if ($Class -like 'loopback-*') { $c['client'] = "$Client" }
        if ($Class -eq 'lan' -or $Class -eq 'tailnet') {
            $fm = $null
            if ($Peers.ContainsKey($Remote)) { $fm = $Peers[$Remote] }
            $c['fleet_machine'] = $fm
        }
        $c['first_seen'] = $first; $c['last_seen'] = $last
        $c['samples'] = New-Object 'System.Collections.Generic.HashSet[double]'
        $c['via'] = New-Object 'System.Collections.Generic.SortedSet[string]'
        $bucket[$key] = $c
    }
    $e = $bucket[$key]
    if ($first -lt $e.first_seen) { $e.first_seen = $first }
    if ($last -gt $e.last_seen) { $e.last_seen = $last }
    if ($Via -eq 'connection_table') {
        if ($null -ne $Samples) { $e.samples.UnionWith($Samples) } else { [void]$e.samples.Add($Ts) }
    }
    [void]$e.via.Add($Via)
}

function Add-ConnSampleAggregate {
    # Folds the connection-table aggregate into the port rows once every file
    # is read. $Aggregate (QontinuiCensus.ConnAggregate) is keyed by the
    # string "<port>|<remote>|<client>" and lists its keys in the order each
    # was first read; each holds the key's parts and the set of timestamps it
    # was seen at. Each key is classified once, with every WSL subnet any run
    # recorded, and folded in that order, so the per-class buckets and their
    # consumers keep the order the rows were read in: several keys can fold
    # into one consumer (the client is ignored off loopback, and consumer
    # keys compare case-insensitively), and its first appearance is the
    # earliest of them.
    param($Aggregate, [hashtable]$Ports, [string[]]$Wsl, [hashtable]$Peers)
    $classOf = @{}
    foreach ($a in $Aggregate.Entries) {
        if (-not $classOf.ContainsKey($a.Remote)) { $classOf[$a.Remote] = Get-AddressClass $a.Remote $Wsl }
        Add-Consumer -Port $Ports[$a.Port] -Class $classOf[$a.Remote] -Remote $a.Remote `
            -Client $a.Client -Samples $a.Samples -Via 'connection_table' -Peers $Peers
    }
}

function Add-HeartbeatInterval {
    # Coalesces one ok heartbeat's [S, E] into each listed port's open
    # interval ($Open[port], a double[2] of curS, curE). An [S, E] that
    # overlaps or touches it (S <= curE and E >= curS) widens it to the hull;
    # otherwise the open interval is pushed to $Intervals[port] and [S, E]
    # opens. A hull of touching intervals lies inside one component of their
    # union, so Get-UnionSeconds over the pushed intervals sums the same
    # components in the same order: the same total, to the bit. Records are
    # not time-ordered across files or overlapping runs, so an [S, E] may
    # start before curS (then curS moves back) or lie wholly before it. A
    # NaN endpoint compares false both ways, so it is pushed on its own and
    # Get-UnionSeconds still reads it.
    param([hashtable]$Open, [hashtable]$Intervals, [int[]]$PortNumbers, [double]$S, [double]$E)
    foreach ($pn in $PortNumbers) {
        $cur = $Open[$pn]
        if ($null -eq $cur) { $Open[$pn] = [double[]]@($S, $E) }
        elseif ($S -le $cur[1] -and $E -ge $cur[0]) {
            if ($S -lt $cur[0]) { $cur[0] = $S }
            if ($E -gt $cur[1]) { $cur[1] = $E }
        }
        else {
            $Intervals[$pn].Add($cur)
            $Open[$pn] = [double[]]@($S, $E)
        }
    }
}

function Close-OpenIntervals {
    # Pushes every port's open interval into $Intervals, so that
    # $Intervals[port].Count -eq 0 still means no ok heartbeat listed it.
    param([hashtable]$Open, [hashtable]$Intervals)
    foreach ($pn in @($Open.Keys)) { $Intervals[$pn].Add($Open[$pn]) }
    $Open.Clear()
}

function Write-VerdictFile {
    # Writes $Text to <dir>\verdict.json through a temp file in the same
    # directory and a replace, so a reader sees the old file or the new one,
    # never a partial one. Throws when it cannot.
    param([string]$Dir, [string]$Text)
    $out = [System.IO.Path]::Combine($Dir, 'verdict.json')
    $tmp = [System.IO.Path]::Combine($Dir, ('verdict.json.' + [Guid]::NewGuid().ToString('N') + '.tmp'))
    [System.IO.File]::WriteAllText($tmp, $Text, $script:Utf8NoBom)
    try {
        if ([System.IO.File]::Exists($out)) { [System.IO.File]::Replace($tmp, $out, [NullString]::Value) }
        else { [System.IO.File]::Move($tmp, $out) }
    }
    catch { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue; throw }
}

function Get-ErrorVerdictText {
    param([string]$Message)
    $doc = [ordered]@{ schema = 1; census_state = 'error'; error = $Message; malformed_lines = $null; ports = @() }
    return (ConvertTo-Json -InputObject $doc -Depth 4)
}

function Reset-VerdictFile {
    # Run first in -Summarize, before any check that can exit: an earlier
    # verdict.json (a NONE, say) is replaced by a census_state 'error'
    # document, so a refused or failed run never leaves it standing. When
    # the replace fails the run stops here (exit 2) and says so. RESIDUAL:
    # a parameter-binding error stops PowerShell before any of this script
    # runs, so it cannot touch the file.
    if (-not $OutDir -or -not (Test-Path -LiteralPath $OutDir -PathType Container)) { return }
    try { Write-VerdictFile $OutDir (Get-ErrorVerdictText 'summary did not complete') }
    catch { Write-Fail "cannot replace the earlier verdict.json in $OutDir ($($_.Exception.Message)); it may be stale."; exit 2 }
}

function Invoke-SummarizeMode {
    # Reset-VerdictFile runs again here (the dispatch already ran it) so a
    # caller that dot-sources the script gets the same guarantee.
    Reset-VerdictFile
    if (-not $OutDir) { Write-Fail '-Summarize needs -OutDir.'; exit 2 }
    if (-not (Test-Path -LiteralPath $OutDir)) { Write-Fail "OutDir not found: $OutDir"; exit 2 }
    if (-not ($WindowHours -gt 0) -or [double]::IsInfinity($WindowHours)) { Write-Fail '-WindowHours must be a positive finite number.'; exit 2 }
    # A failure writes a verdict with census_state 'error' and no port rows,
    # and exits 1.
    try { Invoke-SummarizeCore }
    catch {
        $msg = $_.Exception.Message
        try { Write-VerdictFile $OutDir (Get-ErrorVerdictText $msg) } catch { }
        Write-Fail "summary failed, verdict UNKNOWN: $msg"
        exit 1
    }
}

function Invoke-SummarizeCore {

    $toTs = if ($To) { [DateTimeOffset]::Parse($To, [Globalization.CultureInfo]::InvariantCulture).ToUnixTimeSeconds() }
            else { [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() }
    $windowSecs = $WindowHours * 3600.0
    $fromTs = $toTs - $windowSecs

    $peers = Read-TailscalePeers
    # A plain hashtable: an OrderedDictionary indexed by an int is positional.
    $ports = @{}
    $intervals = @{}
    $runs = New-Object 'System.Collections.Generic.HashSet[string]'
    $overlaps = New-Object System.Collections.Generic.List[object]
    $wsl = New-Object 'System.Collections.Generic.HashSet[string]'
    $malformed = 0
    # Every port any heartbeat ever listed, in the window or not: a watched
    # port with no heartbeat in the window still gets an UNKNOWN row.
    $everSeen = @{}
    $logAllowedOk = 0
    $logAllowedBad = 0
    $enabledBad = 0
    $logFileBad = 0
    $logTarget = $null
    # -FirewallLog is resolved once, against PowerShell's current location
    # (where Get-Content would look), and that path is used everywhere.
    $fwPath = $null
    if ($FirewallLog) {
        $fwPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($FirewallLog)
        $logTarget = [System.IO.Path]::GetFullPath($fwPath)
    }
    $recordedHosts = New-Object 'System.Collections.Generic.HashSet[string]'
    # Connection-table rows are not held: each in-window row adds its ts to
    # the set of its "<port>|<remote>|<client>" key (Add-ConnSampleAggregate
    # classifies and folds them once every file is read). Ok heartbeat
    # intervals are coalesced per port as they are read (Add-HeartbeatInterval).
    # Memory is bounded by distinct keys, timestamps and interval components,
    # not by the line count.
    if ($null -eq $script:Scan) { Initialize-CensusScan }
    $connAgg = New-Object QontinuiCensus.ConnAggregate
    $openIntervals = @{}

    $files = @(Get-ChildItem -LiteralPath $OutDir -Filter 'census-*.jsonl' -File | Sort-Object Name)
    foreach ($file in $files) {
        # Lines are gathered in batches of about 1 MB and each line is then
        # parsed on its own (ConvertFrom-CensusLines).
        $batch = New-Object System.Collections.Generic.List[string]
        $batchChars = 0
        # The UTC day the file is named for (census-YYYYMMDD.jsonl).
        $fileDay = -1
        $dd = [DateTime]::MinValue
        if ($file.Name -match '^census-(\d{8})\.jsonl$' -and [DateTime]::TryParseExact($Matches[1], 'yyyyMMdd',
                [Globalization.CultureInfo]::InvariantCulture,
                ([Globalization.DateTimeStyles]::AssumeUniversal -bor [Globalization.DateTimeStyles]::AdjustToUniversal), [ref]$dd)) {
            $fileDay = [double]([DateTimeOffset]::new($dd.Ticks, [TimeSpan]::Zero)).ToUnixTimeSeconds()
        }
        # FileShare ReadWrite: the sampler may be appending to this file now;
        # the default (Read) would refuse its write on Windows.
        $stream = New-Object System.IO.FileStream($file.FullName, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        $reader = New-Object System.IO.StreamReader($stream, $script:Utf8NoBom)
        try {
            while ($true) {
                $line = $reader.ReadLine()
                if ($null -ne $line -and $line.Trim() -ne '') { $batch.Add($line); $batchChars += $line.Length + 1 }
                $flush = ($null -eq $line) -or ($batchChars -ge 1000000)
                if (-not $flush) { continue } # skip: batch-pending
                if ($batch.Count -gt 0) {
                    # One value per line (ConvertFrom-CensusLines); a line
                    # that is not JSON counts as malformed.
                    $conv = ConvertFrom-CensusLines -Lines $batch.ToArray()
                    $records = $conv.Values
                    $malformed += $conv.Bad
                    $batch.Clear()
                    $batchChars = 0
                    foreach ($r in $records) {
                        # Fast path for a plain in-window conn row (most census
                        # lines): QontinuiCensus.ConnAggregate checks it exactly as
                        # Get-CensusRecordProblem would (Scan.IsPlainConnRecord),
                        # adds it to the aggregate and returns its port. Every
                        # other record, out-of-window rows included, is 0 and is
                        # read below as before.
                        $fastPort = $connAgg.AddPlainConnRecord($r, $fileDay, $fromTs, $toTs)
                        if ($fastPort -gt 0) {
                            if (-not $ports.Contains($fastPort)) {
                                $ports[$fastPort] = @{ port = $fastPort; consumers = [ordered]@{}; meta = $r; meta_ts = -1 }
                                $intervals[$fastPort] = New-Object 'System.Collections.Generic.List[double[]]'
                            }
                        }
                        else {
                            if ($null -ne (Get-CensusRecordProblem $r -DayStart $fileDay)) { $malformed++; continue } # skip: counted
                            $ev = "$(Get-Prop $r 'event')"
                            $ts = [double](Get-Prop $r 'ts')
                            switch ($ev) {
                                'start' {
                                    foreach ($s in @(Get-Prop $r 'wsl_subnets')) { if ($s) { [void]$wsl.Add("$s") } }
                                    if ($ts -ge $fromTs -and $ts -le $toTs) {
                                        foreach ($ha in @(Get-Prop $r 'host_addresses')) { if ($ha) { [void]$recordedHosts.Add((Get-NormalAddress "$ha")) } }
                                    }
                                }
                                'overlap' {
                                    if ($ts -ge $fromTs -and $ts -le $toTs) {
                                        $overlaps.Add([ordered]@{ ts = (ConvertTo-IsoUtc $ts); run = "$(Get-Prop $r 'run')"; holder_pid = (Get-Prop $r 'holder_pid') })
                                    }
                                }
                                'heartbeat' {
                                    $iv = [double](Get-Prop $r 'interval')
                                    if (-not ($iv -gt 0)) { $iv = 5 }
                                    $hbPorts = [object[]]@(Get-Prop $r 'ports')
                                    $hbPortNumbers = ${script:Scan}::PlainPortNumbers($hbPorts)
                                    if ($null -eq $hbPortNumbers) {
                                        $hbPortNumbers = New-Object 'int[]' $hbPorts.Count
                                        for ($k = 0; $k -lt $hbPorts.Count; $k++) { $hbPortNumbers[$k] = [int](Get-Prop $hbPorts[$k] 'port') }
                                    }
                                    for ($k = 0; $k -lt $hbPorts.Count; $k++) {
                                        $pn = $hbPortNumbers[$k]
                                        $seen = $everSeen[$pn]
                                        if ($null -eq $seen) { $everSeen[$pn] = @{ meta = $hbPorts[$k]; meta_ts = $ts } }
                                        elseif ($ts -ge $seen.meta_ts) { $seen.meta = $hbPorts[$k]; $seen.meta_ts = $ts }
                                    }
                                    $s = [Math]::Max($ts, $fromTs); $e = [Math]::Min($ts + $iv, $toTs)
                                    if (-not ($e -gt $s)) { continue } # skip: outside-window
                                    [void]$runs.Add("$(Get-Prop $r 'run')")
                                    # ok is read strictly: only a JSON true counts.
                                    $okRaw = Get-Prop $r 'ok'
                                    $okHb = ($okRaw -is [bool] -and $okRaw)
                                    # LogAllowed: confirmed only by a reading of
                                    # every profile, all True.
                                    # Each profile on its own: a value that is not
                                    # exactly a JSON true leaves it unconfirmed.
                                    $la = Get-Prop $r 'log_allowed'
                                    $laOk = ($null -ne $la)
                                    foreach ($pn0 in $script:FirewallProfiles) {
                                        $v0 = Get-Prop $la $pn0
                                        if (-not ($v0 -is [bool] -and $v0)) { $laOk = $false }
                                    }
                                    # Every profile must log to -FirewallLog itself
                                    # (full path, case-insensitive).
                                    $lfOk = $true
                                    if ($logTarget) {
                                        $lfs = Get-Prop $r 'log_files'
                                        $lfOk = ($null -ne $lfs)
                                        if ($lfOk) {
                                            foreach ($pn0 in $script:FirewallProfiles) {
                                                $v = Get-Prop $lfs $pn0
                                                $full = $null
                                                if ($v) { try { $full = [System.IO.Path]::GetFullPath([Environment]::ExpandEnvironmentVariables("$v")) } catch { $full = $null } }
                                                if ($null -eq $full -or -not [string]::Equals($full, $logTarget, [StringComparison]::OrdinalIgnoreCase)) { $lfOk = $false }
                                            }
                                        }
                                    }
                                    # Every profile's firewall on (JSON true).
                                    $enR = Get-Prop $r 'enabled'
                                    $enOk = ($null -ne $enR)
                                    foreach ($pn0 in $script:FirewallProfiles) {
                                        $v1 = Get-Prop $enR $pn0
                                        if (-not ($v1 -is [bool] -and $v1)) { $enOk = $false }
                                    }
                                    if (-not $enOk) { $enabledBad++ }
                                    if (-not $lfOk) { $logFileBad++ }
                                    if ($laOk -and $lfOk -and $enOk) { $logAllowedOk++ } else { $logAllowedBad++ }
                                    foreach ($ha in @(Get-Prop $r 'host_addresses')) { if ($ha) { [void]$recordedHosts.Add((Get-NormalAddress "$ha")) } }
                                    for ($k = 0; $k -lt $hbPorts.Count; $k++) {
                                        $pn = $hbPortNumbers[$k]
                                        $portRow = $ports[$pn]
                                        if ($null -eq $portRow) {
                                            $ports[$pn] = @{ port = $pn; consumers = [ordered]@{}; meta = $hbPorts[$k]; meta_ts = $ts }
                                            $intervals[$pn] = New-Object 'System.Collections.Generic.List[double[]]'
                                        }
                                        elseif ($ts -ge $portRow.meta_ts) { $portRow.meta = $hbPorts[$k]; $portRow.meta_ts = $ts }
                                    }
                                    if ($okHb) { Add-HeartbeatInterval -Open $openIntervals -Intervals $intervals -PortNumbers $hbPortNumbers -S $s -E $e }
                                }
                                'conn' {
                                    if ($ts -lt $fromTs -or $ts -gt $toTs) { continue } # skip: outside-window
                                    $pn = [int](Get-Prop $r 'port')
                                    if (-not $ports.Contains($pn)) {
                                        $ports[$pn] = @{ port = $pn; consumers = [ordered]@{}; meta = $r; meta_ts = -1 }
                                        $intervals[$pn] = New-Object 'System.Collections.Generic.List[double[]]'
                                    }
                                    # Classified after every file is read, with the
                                    # effective -LanCidrs / -TailnetCidrs and every
                                    # WSL subnet any run recorded: the class the
                                    # sampler wrote is not trusted.
                                    if (-not $connAgg.TryAddPlain($r, $pn, $ts)) {
                                        $client = Get-Prop $r 'client'
                                        $connAgg.Add($pn, "$(Get-Prop $r 'remote')", $client, "$client", $ts)
                                    }
                                }
                            }
                        }
                    }
                    # The batch's parsed records are garbage now. Collected here,
                    # once a batch (about 1 MB of lines), the peak working set
                    # stays near the live set (the aggregate, the intervals)
                    # instead of tracking how much garbage the runtime lets
                    # build up between collections.
                    $records = $null; $conv = $null
                    [GC]::Collect()
                }
                if ($null -eq $line) { break }
            }
        }
        finally { $reader.Close() }
    }

    Add-ConnSampleAggregate -Aggregate $connAgg -Ports $ports -Wsl @($wsl) -Peers $peers.ByAddress
    $connAgg.Clear()
    Close-OpenIntervals -Open $openIntervals -Intervals $intervals

    foreach ($pn in @($everSeen.Keys)) {
        if ($ports.Contains($pn)) { continue } # skip: port-has-row
        $ports[$pn] = @{ port = $pn; consumers = [ordered]@{}; meta = $everSeen[$pn].meta; meta_ts = $everSeen[$pn].meta_ts }
        $intervals[$pn] = New-Object 'System.Collections.Generic.List[double[]]'
    }

    $log = $null
    $hostReport = $null
    $dropped = @{}
    $unmatchedByPort = @{}
    if ($FirewallLog) {
        $hosts = Get-HostAddressSet
        # Filtered on the current (or named) addresses AND every address the
        # sampler recorded the host holding in the window.
        foreach ($ha in $recordedHosts) { $hosts.Set[$ha] = $true }
        if ($recordedHosts.Count -gt 0) { $hosts.Known = $true }
        $hostReport = [ordered]@{ source = $hosts.Source; recorded_in_window = $recordedHosts.Count; addresses = @($hosts.Set.Keys | Sort-Object) }
        $log = Read-FirewallLog -Path $fwPath -From $fromTs -ToTs $toTs -HostSet $hosts.Set
        foreach ($um in $log.Unmatched) {
            $pk = [int]$um.port
            if (-not $unmatchedByPort.ContainsKey($pk)) { $unmatchedByPort[$pk] = 0 }
            $unmatchedByPort[$pk]++
        }
        if (-not $hosts.Known -and $log.State -eq 'ok') { $log.State = 'host_addresses_unknown' }
        foreach ($l in $log.Lines) {
            if (-not $ports.Contains([int]$l.port)) { continue } # skip: port-not-tracked
            $class = Get-AddressClass $l.src @($wsl)
            if ($class -like 'loopback-*') { continue } # skip: loopback-source
            if ("$($l.action)" -ne 'ALLOW') {
                # A blocked inbound attempt from the LAN or the tailnet is not
                # a consumer, but it shows who a block breaks.
                if ($class -eq 'lan' -or $class -eq 'tailnet') {
                    $pk = [int]$l.port
                    if (-not $dropped.ContainsKey($pk)) { $dropped[$pk] = @{ count = 0; sources = @{} } }
                    $dropped[$pk].count++
                    $dropped[$pk].sources[$l.src] = $class
                }
                continue # skip: drop-reported
            }
            Add-Consumer -Port $ports[[int]$l.port] -Class $class -Remote $l.src -Client $null -Ts $l.ts -Via 'firewall_log' -Peers $peers.ByAddress
        }
    }

    $rank = @('lan', 'other', 'tailnet', 'wsl')
    $rows = @()
    foreach ($pn in @($ports.Keys | Sort-Object)) {
        $p = $ports[$pn]
        $meta = $p.meta
        # Compared unrounded; rounded only for the report.
        $coverageRaw = (Get-UnionSeconds $intervals[$pn]) / $windowSecs
        $coverage = [Math]::Round($coverageRaw, 4)
        $consumers = [ordered]@{}
        foreach ($cls in $p.consumers.Keys) {
            $list = @()
            foreach ($c in $p.consumers[$cls].Values) {
                $o = [ordered]@{ remote = $c.remote }
                if ($c.Contains('client')) { $o['client'] = $c.client }
                if ($c.Contains('fleet_machine')) { $o['fleet_machine'] = $c.fleet_machine }
                $o['first_seen'] = ConvertTo-IsoUtc $c.first_seen
                $o['last_seen'] = ConvertTo-IsoUtc $c.last_seen
                $o['samples'] = $c.samples.Count
                $o['via'] = @($c.via)
                $list += , ([pscustomobject]$o)
            }
            $consumers[$cls] = $list
        }
        $logLines = $null
        if ($null -ne $log -and $log.State -ne 'absent' -and $log.State -ne 'unreadable') {
            $logLines = @($log.Lines | Where-Object { [int]$_.port -eq $pn }).Count
        }
        $verdict = 'NONE'
        $reason = 'full coverage; no consumer off loopback'
        if ($intervals[$pn].Count -eq 0) {
            $verdict = 'UNKNOWN'; $reason = 'no ok heartbeat in the window listed this port'
        }
        elseif (-not (Test-CoverageMeetsFloor $coverageRaw)) {
            $verdict = 'UNKNOWN'; $reason = "coverage $coverage below $($script:CoverageFloor)"
        }
        elseif ($null -ne $log -and $log.State -ne 'ok') {
            $verdict = 'UNKNOWN'; $reason = "firewall log requested but $($log.State)"
        }
        else {
            foreach ($cls in $rank) {
                if ($consumers.Contains($cls) -and @($consumers[$cls]).Count -gt 0) {
                    $verdict = $cls.ToUpperInvariant(); $reason = "consumer(s) of class $cls seen"; break
                }
            }
            # NONE needs a covering firewall log: the 5 s snapshots of
            # established connections cannot see a short-lived one, so
            # snapshots alone never prove there is no consumer.
            if ($verdict -eq 'NONE' -and $null -eq $log) {
                $verdict = 'UNKNOWN'
                $reason = 'no consumer off loopback in the snapshots, but no firewall log was read: short-lived connections are not observed'
            }
            elseif ($verdict -eq 'NONE' -and $enabledBad -gt 0) {
                $verdict = 'UNKNOWN'
                $reason = "firewall not confirmed on (Enabled True) on every profile in every heartbeat ($enabledBad of $($logAllowedOk + $logAllowedBad) not): a profile that is off logs nothing"
            }
            elseif ($verdict -eq 'NONE' -and $logFileBad -gt 0) {
                $verdict = 'UNKNOWN'
                $reason = "firewall log file not confirmed to be -FirewallLog on every profile in every heartbeat ($logFileBad of $($logAllowedOk + $logAllowedBad) not)"
            }
            elseif ($verdict -eq 'NONE' -and ($logAllowedBad -gt 0 -or $logAllowedOk -eq 0)) {
                $verdict = 'UNKNOWN'
                $reason = "LogAllowed not confirmed True on every profile in every heartbeat ($logAllowedBad of $($logAllowedOk + $logAllowedBad) not)"
            }
            elseif ($verdict -eq 'NONE' -and $malformed -gt 0) {
                # A census line that did not parse could have been a conn row.
                $verdict = 'UNKNOWN'
                $reason = "$malformed census line(s) did not parse"
            }
            if ($verdict -ne 'LAN' -and $unmatchedByPort.ContainsKey($pn)) {
                $verdict = 'UNKNOWN'
                $reason = "$($unmatchedByPort[$pn]) inbound ALLOW line(s) to this port addressed to a unicast address not among the host's known addresses"
            }
        }
        $row = [ordered]@{ port = $pn; source = "$(Get-Prop $meta 'source')" }
        if ($row.source -eq 'compose') {
            $row['project'] = Get-Prop $meta 'project'
            $row['service'] = Get-Prop $meta 'service'
        }
        else { $row['owner'] = Get-Prop $meta 'owner' }
        $row['coverage'] = $coverage
        $row['consumers'] = $consumers
        $row['firewall_log_lines'] = $logLines
        $droppedRow = $null
        if ($null -ne $logLines) {
            $droppedRow = [ordered]@{ count = 0; sources = @() }
            if ($dropped.ContainsKey($pn)) {
                $droppedRow.count = $dropped[$pn].count
                $droppedRow.sources = @($dropped[$pn].sources.Keys | Sort-Object | ForEach-Object { [ordered]@{ remote = $_; class = $dropped[$pn].sources[$_] } })
            }
        }
        $row['dropped_inbound'] = $droppedRow
        $row['verdict'] = $verdict
        $row['reason'] = $reason
        $rows += , ([pscustomobject]$row)
    }

    $censusState = 'ok'
    if ($runs.Count -eq 0) { $censusState = 'no_runs' }
    elseif ($rows.Count -eq 0) { $censusState = 'no_ports' }
    $allowedSpan = $null
    if ($null -ne $log -and $null -ne $log.AllowedFirst) {
        $allowedSpan = [ordered]@{ first = (ConvertTo-IsoUtc $log.AllowedFirst); last = (ConvertTo-IsoUtc $log.AllowedLast) }
    }
    $logSpan = $null
    if ($null -ne $log -and $null -ne $log.First) {
        $logSpan = [ordered]@{ first = (ConvertTo-IsoUtc $log.First); last = (ConvertTo-IsoUtc $log.Last) }
    }
    $doc = [ordered]@{
        schema             = 1
        window_hours       = $WindowHours
        from               = (ConvertTo-IsoUtc $fromTs)
        to                 = (ConvertTo-IsoUtc $toTs)
        log_span           = $logSpan
        allowed_span       = $allowedSpan
        log_allowed_heartbeats = [ordered]@{ confirmed = $logAllowedOk; unconfirmed = $logAllowedBad; log_file_unconfirmed = $logFileBad; firewall_enabled_unconfirmed = $enabledBad }
        census_state       = $censusState
        firewall_log       = $(if ($null -eq $log) { 'not_requested' } else { $log.State })
        firewall_log_events_lost = $(if ($null -eq $log) { $null } else { $log.EventsLost })
        firewall_log_unparsed_lines = $(if ($null -eq $log) { $null } else { $log.Unparsed })
        host_addresses     = $hostReport
        tailscale_status   = $peers.State
        lan_cidrs          = $LanCidrs
        tailnet_cidrs      = $TailnetCidrs
        runs               = $runs.Count
        overlaps           = $overlaps.ToArray()
        malformed_lines    = $malformed
        ports              = $rows
    }
    $out = [System.IO.Path]::Combine($OutDir, 'verdict.json')
    Write-VerdictFile $OutDir (ConvertTo-Json -InputObject $doc -Depth 10)

    if ($null -ne $log) {
        if ($null -ne $logSpan) { Write-Output ("firewall log {0}: covers {1} .. {2} (window {3} .. {4})" -f $log.State, $logSpan.first, $logSpan.last, (ConvertTo-IsoUtc $fromTs), (ConvertTo-IsoUtc $toTs)) }
        else { Write-Output ("firewall log {0}: no dated line" -f $log.State) }
    }
    foreach ($o in $overlaps) { Write-Output ("overlap {0} run {1} (holder pid {2}); counted once" -f $o.ts, $o.run, $o.holder_pid) }
    foreach ($r in $rows) { Write-Output ("{0,-6} {1,-8} coverage {2,-7} {3}" -f $r.port, $r.source, $r.coverage, $r.verdict) }
    # The process's peak working set, on stdout only (verdict.json is a
    # contract other plans read): what a 168 h summary costs in memory.
    Write-Output ('peak_working_set_bytes ' + [Diagnostics.Process]::GetCurrentProcess().PeakWorkingSet64.ToString([Globalization.CultureInfo]::InvariantCulture))
    Write-Output "wrote $out"
    if ($censusState -ne 'ok') {
        # No heartbeat in the window, or no port: nothing was measured. The
        # file says so (census_state) and the exit is non-zero, never a
        # quiet success with an empty ports list.
        Write-Output "UNKNOWN: census_state $censusState"
        exit 3
    }
    exit 0
}

# --- Dispatch -------------------------------------------------------------------

if ($MyInvocation.InvocationName -eq '.') { return }

# -OutDir is resolved once, against PowerShell's location (where the
# cmdlets look), so the System.IO writes land in the same directory.
if ($OutDir) { $OutDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutDir) }

# First, before any check that can exit: no earlier verdict.json survives a
# -Summarize run that is refused or fails.
if ($Summarize) { Reset-VerdictFile }

if ([int][bool]$Sample + [int][bool]$Summarize -ne 1) {
    Write-Fail 'Name exactly one verb: -Sample or -Summarize. See the header for usage.'
    exit 2
}
try { Assert-CidrList $LanCidrs '-LanCidrs'; Assert-CidrList $TailnetCidrs '-TailnetCidrs' }
catch { Write-Fail $_.Exception.Message; exit 2 }
if ($Sample) { Invoke-SampleMode }
if ($Summarize) { Invoke-SummarizeMode }
