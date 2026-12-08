<#
.SYNOPSIS
  Interface-scoped LAN guard for Docker Desktop's published ports (and,
  optionally, the qontinui dev ports) on a Windows stack box.

.DESCRIPTION
  Plan 2026-12-07-spaceship-docker-published-ports-reach-the-lan, Phase 2 (D2).

  Per the plan's measured evidence (its "How the LAN gets in" table, read
  with Get-NetTCPConnection on 2026-12-07; not re-measured by this script),
  on the stack box every port published without a host
  address was held by com.docker.backend on :: and by wslrelay on ::1, and the
  Windows "allow access" prompt had left an inbound Allow pair (TCP and UDP
  "Query User" rules) for com.docker.backend.exe on any port and any remote
  address, so such a port was reachable from the LAN. This
  script places an explicit Block rule for that program on the interface that
  holds the IPv4 default route. An explicit block outranks every allow rule
  except one with OverrideBlockRules (an authenticated bypass), so the
  prompt's pair (and any later ordinary allow) is overridden on that
  interface without being deleted; -Check reports an enabled inbound allow
  with OverrideBlockRules as drift, and one whose OverrideBlockRules was not
  read as UNKNOWN when it is for the Docker backend or any program, or its
  TCP ports meet a guarded dev port. -Check also reports a profile whose
  firewall is off (ActiveStore Enabled not True) as drift (no block holds
  there and nothing is logged), and an unread Enabled as UNKNOWN. Loopback, ::1 (wslrelay) and other interfaces are not named
  by the rule.

  It never creates an Allow rule. -Revert re-creates the rules -Apply removed
  from the definitions saved in guard-state.json, taking each rule's action
  from that saved record. Because that file decides what -Revert re-creates,
  -Revert (and a merging -Apply) refuse a state file whose owner is not
  SYSTEM or BUILTIN\Administrators, and refuse a state that lists any rule
  the -Apply removal predicates would not have removed.

  -Apply -Scope All ALSO REMOVES the Query-User allow rules for runner and
  supervisor builds under a cargo target directory (plan Phase 2 / D2). Those
  allows are not LAN-only: they apply on every interface and profile they
  name. Removing them is not limited to the LAN interface, so it can cut
  inbound reach to those build executables over the tailnet, WSL or any other
  interface, on any port the "Qontinui Dev Ports" allow (TCP 1420, 8000,
  9875-9900) does not cover. -Revert restores them. With the allow gone, the
  Windows prompt re-appears when such a build listens; a Cancel there writes
  a Query-User BLOCK rule for it on every interface (tailnet included),
  which -Check -Scope All reports as drift and -Revert does not remove.
  -Apply -Scope All prints this warning when it runs.

  The directory C:\ProgramData\qontinui\firewall gets an explicit ACL
  (inheritance off): SYSTEM, Administrators and NT SERVICE\mpssvc full
  control, BUILTIN\Users read; its parent C:\ProgramData\qontinui the same
  without mpssvc. Each directory is re-read (exists, a directory, not a
  reparse point, admin-owned) immediately before its ACL is set, and the
  parent is hardened and re-checked before the guard directory is created;
  an untrusted child that is a directory or a reparse point, and any file
  child with more than one hard link (or an unreadable link count), is
  refused, not taken over (-Revert and the after-check refuse it too); a
  directory -Apply creates is set owned by Administrators at once; and a file child is re-read just before its reset (residual:
  a swap between that re-read and Set-Acl, which acts on a path, is not
  excluded; the final re-read reports the result); every item already inside the guard directory that
  is not owned by SYSTEM, Administrators or mpssvc, or is writable by anyone
  else, is taken over and made to inherit the hardened ACL. All are re-read
  after the reset, and -Apply and -Revert refuse (changing nothing) when any
  of them grants write, delete or permission rights to another principal;
  -Apply also refuses when the guard directory or a child lacks a write
  grant for mpssvc or has a Deny entry for it. UNMEASURED: the owner mpssvc gives pfirewall.log
  and pfirewall.log.old on creation or rotation (measure with
  (Get-Acl <guard dir>\pfirewall.log).Owner); for those two names only,
  LOCAL SERVICE and NETWORK SERVICE are also accepted as owner. Those two
  files must also grant BUILTIN\Users read (the unelevated -Check and census
  read them); one that does not is reset to inherit it, and fails the
  after-check if it still lacks it. -Revert checks trust only (owner, a
  foreign writer, a hard link, a reparse point, a directory child) and
  prints these two availability problems as WARNING lines and goes on: a
  log rotation can leave them unmet, and that must not block the way out. UNMEASURED too: the ACL
  mpssvc gives them on a real host. The
  parent's DACL is inheritable: hardening C:\ProgramData\qontinui applies
  to every item under it that inherits (any other qontinui folder there
  becomes writable by SYSTEM and Administrators only). -Check reads profiles and rules from the
  ActiveStore, so a Group Policy override is what it judges. The read grant is deliberate: -Check and docker-port-census.ps1
  -Summarize run unelevated (the census as a runner scheduler task) and must
  read pfirewall.log. Users cannot write there, so they cannot plant or alter
  guard-state.json. -Apply also sets Administrators as the owner of that
  directory and of C:\ProgramData\qontinui, and refuses (changing nothing
  there) when either is a reparse point or already exists owned by anyone
  but SYSTEM or Administrators: C:\ProgramData lets any user create a
  folder, so a pre-created one could otherwise be planted.

  A guard rule counts as in force only with exactly its spec's shape:
  Enabled, Inbound, Block, its protocol, the one interface alias, the
  running backend as its program (Docker pair) or exactly the dev ports
  (dev-ports rule), Profile Any (or all three), and Any for every other
  filter: remote/local address, remote port, local port (Docker pair),
  program (dev-ports rule), package, interface type, service, users, ICMP
  type. A narrowed rule blocks less: -Check reports it as drift, -Apply
  replaces it. A replace renames the old rule to <name>-replaced (it keeps
  blocking), creates the new one, then removes the old; a <name>-replaced
  left by an interrupted replace is drift, and -Apply and -Revert remove it.

  Written for Windows PowerShell 5.1 and pwsh 7. The tests run pwsh 7 and
  simulate 5.1's non-enumerating ConvertFrom-Json; this was not run on 5.1.
  Keep this file ASCII-only: 5.1 reads a BOM-less script in the ANSI code page.

  VERBS

    -Check -Stage <Log|Block> [-Scope <Docker|All>] [-InterfaceAlias <alias>] [-LanCidrs <list>]
        Unelevated, read-only. The blocks are expected on -InterfaceAlias,
        else on the alias the last -Apply recorded in guard-state.json (used
        only when that file passes the -Revert owner check), else
        on the default-route interface. At stage Block that interface
        must exist, be Up and hold a routable address; another Up hardware
        adapter holding a routable address is drift, and so is a virtual one
        (a vEthernet external switch, a VPN) holding an address in -LanCidrs
        (default 192.168.8.0/24, the LAN the plan measured). Tailscale and a
        WSL / Default-switch NAT address are not. Exit 0 OK, 1 drift or
        missing, 2 UNKNOWN (a read failed and no drift was found).

    -Apply -LogOnly
        Elevated. Records the prior logging settings in guard-state.json,
        creates C:\ProgramData\qontinui\firewall with an explicit ACL, and
        turns firewall logging (allowed and blocked) on for all profiles.

    -Apply -Scope <Docker|All> [-InterfaceAlias <alias>]
        Elevated. Saves every rule it will remove, ensures logging (leaving
        LogAllowed as it finds it), creates the Docker block pair, and removes
        the qontinui-stack-* rules (the retired scripts/open-firewall-lan.ps1's
        name pattern). -Scope All also creates the dev-ports block and removes
        the Query-User allow rules for qontinui runner/supervisor builds under
        a cargo target directory. Idempotent; prints every action. Refuses,
        changing nothing, when the interface is not an existing Up adapter,
        or when -BackendPath is not an absolute path or its file name is not
        com.docker.backend.exe.

    -Revert
        Elevated. Refuses, changing nothing, when the guard directory or its
        parent is a reparse point or owned by anyone but SYSTEM or
        Administrators. Re-creates every rule -Apply removed from
        guard-state.json FIRST, then removes the three rules -Apply creates
        (and any <name>-replaced left over), then restores logging: a failed
        re-create stops it with the blocks still in place.

    -Plan <ApplyLog|ApplyDocker|ApplyAll|Revert> -InterfaceAlias <a>
          -BackendPath <p> -RulesJson <file>
        Pure. Prints the exact cmdlet lines the verb would run, reading the
        existing rules (and optionally the prior logging profiles) from
        -RulesJson instead of from the firewall. Calls no Windows-only cmdlet;
        the tests in scripts/tests/test_docker_lan_guard.py run it.

    -RulesJson is either a JSON array of rule records, or an object
    {"rules": [...], "profiles": [...]}. A rule record carries Name,
    DisplayName, Direction, Action, Enabled, Profile, Program, Protocol,
    LocalPort, RemotePort, LocalAddress, RemoteAddress, InterfaceAlias. A
    profile record carries Name, LogFileName, LogMaxSizeKilobytes, LogAllowed,
    LogBlocked.
#>
[CmdletBinding()]
param(
    [switch]$Check,
    [ValidateSet('Log', 'Block')][string]$Stage,
    [ValidateSet('Docker', 'All')][string]$Scope,
    [switch]$Apply,
    [switch]$LogOnly,
    [switch]$Revert,
    [ValidateSet('ApplyLog', 'ApplyDocker', 'ApplyAll', 'Revert')][string]$Plan,
    [string]$InterfaceAlias,
    [string]$BackendPath,
    [string]$RulesJson,
    # LAN-class addresses for -Check's adapter test. The default is the LAN
    # the plan measured on the stack box (plan "How the LAN gets in").
    [string]$LanCidrs = '192.168.8.0/24'
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2

function Write-Fail {
    # To stderr without throwing: under ErrorActionPreference Stop a
    # Write-Error would end the script with exit 1 before the intended code.
    param([string]$Message)
    [Console]::Error.WriteLine("ERROR: $Message")
}

# --- Constants ---------------------------------------------------------------

$script:GuardDir = 'C:\ProgramData\qontinui\firewall'
$script:LogPath = $script:GuardDir + '\pfirewall.log'
$script:StatePath = $script:GuardDir + '\guard-state.json'
$script:Profiles = @('Domain', 'Private', 'Public')

$script:DockerTcpRule = 'qontinui-docker-lan-block-tcp'
$script:DockerUdpRule = 'qontinui-docker-lan-block-udp'
$script:DevPortsRule = 'qontinui-dev-ports-lan-block'
$script:CreatedRuleNames = @($script:DockerTcpRule, $script:DockerUdpRule, $script:DevPortsRule)
$script:DevPorts = @('1420', '8000', '9875-9900')

$script:StackRulePattern = 'qontinui-stack-*'
$script:ReplacedSuffix = '-replaced'
$script:AppliedAlias = $null
$script:ScopeAllWarning = '# WARNING: -Scope All removes the Query-User allows for target-dir runner/supervisor builds on EVERY interface, not only the LAN: tailnet/WSL/other reach to those builds is cut on any port outside the "Qontinui Dev Ports" allow (TCP 1420,8000,9875-9900) until -Revert. A Cancel on the Windows prompt that then re-appears writes a Query-User BLOCK rule for that build on every interface; -Check -Scope All reports it, -Revert does not remove it.'
# The rule fields -Revert restores: every property and filter field that
# New-NetFirewallRule takes and Get-LiveRules reads. A field not saved would be
# re-created at its default, which is broader, so the list errs long.
$script:SavedRuleFields = @('Name', 'DisplayName', 'Description', 'Group', 'Direction', 'Action', 'Enabled',
    'Profile', 'Program', 'Package', 'Service', 'Protocol', 'LocalPort', 'RemotePort', 'IcmpType',
    'DynamicTarget', 'LocalAddress', 'RemoteAddress', 'InterfaceAlias', 'InterfaceType', 'LocalUser',
    'RemoteUser', 'RemoteMachine', 'Authentication', 'Encryption', 'OverrideBlockRules', 'Owner',
    'Platform', 'LocalOnlyMapping', 'LooseSourceMapping', 'EdgeTraversalPolicy')
# New-NetFirewallRule parameters of type [bool].
$script:BoolRuleFields = @('OverrideBlockRules', 'LocalOnlyMapping', 'LooseSourceMapping')
$script:TrustedOwnerSids = @('S-1-5-18', 'S-1-5-32-544')   # SYSTEM, BUILTIN\Administrators
# -Check reads the firewall as it is in effect, Group Policy included.
$script:CheckPolicyStore = 'ActiveStore'
# FileSystemRights a non-admin must not hold on the guard directory or its
# parent: WriteData 0x2, AppendData 0x4, WriteExtendedAttributes 0x10,
# DeleteSubdirectoriesAndFiles 0x40, WriteAttributes 0x100, Delete 0x10000,
# ChangePermissions 0x40000, TakeOwnership 0x80000, GENERIC_ALL 0x10000000,
# GENERIC_WRITE 0x40000000. FullControl and Modify include them.
$script:DirWriteMask = [int64](0x2 -bor 0x4 -bor 0x10 -bor 0x40 -bor 0x100 -bor 0x10000 -bor 0x40000 -bor 0x80000 -bor 0x10000000 -bor 0x40000000)
$script:BuildPrefixes = @('qontinui-runner', 'qontinui_runner', 'qontinui-supervisor')

# --- Pure helpers (no Windows cmdlets) --------------------------------------

function Get-Prop {
    # Strict-mode-safe property read: $null when the record lacks the field.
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

function Test-IsAnyValue {
    param($Value)
    if ($null -eq $Value) { return $true }
    $items = @($Value | ForEach-Object { "$_".Trim() } | Where-Object { $_ -ne '' })
    if ($items.Count -eq 0) { return $true }
    if ($items.Count -eq 1 -and $items[0] -eq 'Any') { return $true }
    return $false
}

function ConvertTo-StringList {
    # "Domain, Private" or @('Domain','Private') -> @('Domain','Private')
    param($Value)
    $out = New-Object System.Collections.Generic.List[string]
    foreach ($v in @($Value)) {
        if ($null -eq $v) { continue }
        foreach ($part in ("$v" -split ',')) {
            $t = $part.Trim()
            if ($t -ne '') { $out.Add($t) }
        }
    }
    # Not comma-wrapped: callers write @(ConvertTo-StringList $x), and a
    # wrapped array would arrive there as ONE element that is itself an array.
    return $out.ToArray()
}

function ConvertTo-NullableBool {
    # $true / $false from a bool or its text ('True' / 'False', any case);
    # $null for anything else. Saved state may hold either form.
    param($Value)
    if ($Value -is [bool]) { return $Value }
    $t = "$Value".Trim()
    if ($t -ieq 'True') { return $true }
    if ($t -ieq 'False') { return $false }
    return $null
}

function Format-PlanValue {
    param($Value)
    if ($Value -is [bool]) { if ($Value) { return '$true' } else { return '$false' } }
    $items = @($Value | ForEach-Object { "$_" })
    $rendered = foreach ($s in $items) {
        if ($s -match '^[A-Za-z0-9_.:\-]+$') { $s }
        else { "'" + ($s -replace "'", "''") + "'" }
    }
    return ($rendered -join ',')
}

function New-GuardAction {
    # One planned action. -Plan prints .Line; -Apply/-Revert execute it, so
    # what is printed is what runs.
    param(
        [string]$Kind,
        [string]$Command,
        [System.Collections.Specialized.OrderedDictionary]$Parameters,
        [string]$Note
    )
    $parts = New-Object System.Collections.Generic.List[string]
    $parts.Add($Command)
    if ($null -ne $Parameters) {
        foreach ($k in $Parameters.Keys) {
            $parts.Add("-$k")
            $parts.Add((Format-PlanValue $Parameters[$k]))
        }
    }
    $line = $parts -join ' '
    if ($Note) { $line = "$line  # $Note" }
    return [pscustomobject]@{
        Kind       = $Kind
        Command    = $Command
        Parameters = $Parameters
        Line       = $line
    }
}

function Test-IsQontinuiTargetBuild {
    # True when the program's file name starts with a qontinui runner or
    # supervisor build name and some directory on its path is a cargo target
    # directory: exactly "target" or "target-<suffix>" (target-agent,
    # target-release-checked, ...). The executable is exactly
    # <name>.exe, or a cargo deps test binary <name>-<16 hex>.exe, with <name>
    # one of qontinui-runner, qontinui_runner, qontinui-supervisor. Looser
    # matches (targetfolder, qontinui-runner-installer.exe) are not builds.
    param([string]$Program)
    if (-not $Program) { return $false }
    $segments = @($Program -split '[\\/]' | Where-Object { $_ -ne '' })
    if ($segments.Count -lt 2) { return $false }
    $leaf = $segments[$segments.Count - 1].ToLowerInvariant()
    $nameHit = $false
    foreach ($p in $script:BuildPrefixes) {
        $esc = [regex]::Escape($p)
        if ($leaf -match ('^' + $esc + '(-[0-9a-f]{16})?\.exe$')) { $nameHit = $true; break }
    }
    if (-not $nameHit) { return $false }
    for ($i = 0; $i -lt $segments.Count - 1; $i++) {
        $d = $segments[$i].ToLowerInvariant()
        if ($d -eq 'target' -or $d -like 'target-?*') { return $true }
    }
    return $false
}

function Test-IsQueryUserRule {
    param($Rule)
    $name = "$(Get-Prop $Rule 'Name')"
    return ($name -match '^(TCP|UDP) Query User\{')
}

function Test-IsStaleBuildAllow {
    # The Query-User allow rules -Apply -Scope All removes and -Check -Scope
    # All reports as drift.
    param($Rule)
    if (-not (Test-IsQueryUserRule $Rule)) { return $false }
    if ("$(Get-Prop $Rule 'Action')" -ne 'Allow') { return $false }
    if ("$(Get-Prop $Rule 'Direction')" -ne 'Inbound') { return $false }
    return (Test-IsQontinuiTargetBuild "$(Get-Prop $Rule 'Program')")
}

function Test-IsBuildQueryUserBlock {
    # A Query-User BLOCK rule for a target-dir build: what a Cancel on the
    # re-armed Windows prompt writes once -Scope All removed the allow. It
    # blocks that build on every interface, tailnet and WSL included.
    param($Rule)
    if (-not (Test-IsQueryUserRule $Rule)) { return $false }
    if ("$(Get-Prop $Rule 'Action')" -ne 'Block') { return $false }
    if ("$(Get-Prop $Rule 'Direction')" -ne 'Inbound') { return $false }
    return (Test-IsQontinuiTargetBuild "$(Get-Prop $Rule 'Program')")
}

function Test-IsStackRule {
    param($Rule)
    return ("$(Get-Prop $Rule 'Name')" -like $script:StackRulePattern)
}

function Get-BlockRuleSpec {
    # The definitions of the three rules -Apply creates.
    param([string]$Alias, [string]$Backend)
    $specs = @()
    foreach ($proto in @('TCP', 'UDP')) {
        $name = if ($proto -eq 'TCP') { $script:DockerTcpRule } else { $script:DockerUdpRule }
        $p = New-Object System.Collections.Specialized.OrderedDictionary
        $p['Name'] = $name
        $p['DisplayName'] = "qontinui Docker LAN block ($proto)"
        $p['Direction'] = 'Inbound'
        $p['Action'] = 'Block'
        $p['Program'] = $Backend
        $p['InterfaceAlias'] = $Alias
        $p['Protocol'] = $proto
        $p['Profile'] = 'Any'
        $specs += , $p
    }
    $d = New-Object System.Collections.Specialized.OrderedDictionary
    $d['Name'] = $script:DevPortsRule
    $d['DisplayName'] = 'qontinui dev ports LAN block'
    $d['Direction'] = 'Inbound'
    $d['Action'] = 'Block'
    $d['Protocol'] = 'TCP'
    $d['LocalPort'] = $script:DevPorts
    $d['InterfaceAlias'] = $Alias
    $d['Profile'] = 'Any'
    $specs += , $d
    return , $specs
}

function Get-RuleShapeProblems {
    # Pure. Every way an existing guard rule differs from its spec. A rule
    # narrowed in any filter (a port, an address, a profile, an interface
    # type, a service, a user, an ICMP type) blocks less than the spec, so it
    # is a problem: -Apply replaces it, -Check reports it as drift.
    # $Spec['InterfaceAlias'] / $Spec['Program'] empty = that read failed;
    # the comparison is skipped (the caller records the UNKNOWN).
    param($Rule, [System.Collections.Specialized.OrderedDictionary]$Spec)
    $problems = @()
    if ("$(Get-Prop $Rule 'Enabled')" -ne 'True') { $problems += 'not Enabled' }
    foreach ($k in @('Direction', 'Action', 'Protocol')) {
        if ("$(Get-Prop $Rule $k)" -ne "$($Spec[$k])") { $problems += "$k=$(Get-Prop $Rule $k)" }
    }
    $ra = @(ConvertTo-StringList (Get-Prop $Rule 'InterfaceAlias'))
    if ($Spec['InterfaceAlias'] -and -not ($ra.Count -eq 1 -and $ra[0] -eq $Spec['InterfaceAlias'])) {
        $problems += "interface '$($ra -join ',')' is not '$($Spec['InterfaceAlias'])'"
    }
    if ($Spec.Contains('Program')) {
        if ($Spec['Program'] -and "$(Get-Prop $Rule 'Program')" -ine "$($Spec['Program'])") {
            $problems += "program '$(Get-Prop $Rule 'Program')' is not '$($Spec['Program'])'"
        }
    }
    elseif (-not (Test-IsAnyValue (Get-Prop $Rule 'Program'))) {
        $problems += "Program=$(Get-Prop $Rule 'Program'), want Any"
    }
    if ($Spec.Contains('LocalPort')) {
        $have = (@(ConvertTo-StringList (Get-Prop $Rule 'LocalPort')) | Sort-Object) -join ','
        $want = (@($Spec['LocalPort']) | Sort-Object) -join ','
        if ($have -ne $want) { $problems += "LocalPort=$have, want $want" }
    }
    elseif (-not (Test-IsAnyValue (Get-Prop $Rule 'LocalPort'))) {
        $problems += "LocalPort=$(@(ConvertTo-StringList (Get-Prop $Rule 'LocalPort')) -join ','), want Any"
    }
    foreach ($k in @('RemotePort', 'LocalAddress', 'RemoteAddress', 'InterfaceType', 'Service', 'Package', 'LocalUser', 'RemoteUser', 'RemoteMachine', 'IcmpType', 'DynamicTarget', 'Owner', 'Platform')) {
        if (-not (Test-IsAnyValue (Get-Prop $Rule $k))) {
            $problems += "$k=$(@(ConvertTo-StringList (Get-Prop $Rule $k)) -join ','), want Any"
        }
    }
    $profiles = @(ConvertTo-StringList (Get-Prop $Rule 'Profile'))
    $sorted = ($profiles | Sort-Object) -join ','
    if (-not ($sorted -eq 'Any' -or $sorted -eq 'Domain,Private,Public')) { $problems += "Profile=$sorted, want Any" }
    return $problems
}

function Test-RuleMatchesSpec {
    # Idempotence: an existing rule with exactly the spec's shape is kept.
    param($Rule, [System.Collections.Specialized.OrderedDictionary]$Spec)
    if ($null -eq $Rule) { return $false }
    return (@(Get-RuleShapeProblems $Rule $Spec).Count -eq 0)
}

function ConvertTo-SavedRule {
    # The full definition -Revert needs to re-create a removed rule.
    param($Rule)
    $saved = [ordered]@{}
    foreach ($k in $script:SavedRuleFields) {
        $v = Get-Prop $Rule $k
        if ($null -ne $v) { $saved[$k] = $v }
    }
    return [pscustomobject]$saved
}

function Get-RecreateParameters {
    # New-NetFirewallRule parameters from a saved rule. The action is the
    # saved record's own: this script never chooses Allow.
    param($Saved)
    $p = New-Object System.Collections.Specialized.OrderedDictionary
    $p['Name'] = "$(Get-Prop $Saved 'Name')"
    $dn = Get-Prop $Saved 'DisplayName'
    if ($dn) { $p['DisplayName'] = "$dn" }
    $desc = Get-Prop $Saved 'Description'
    if ($desc) { $p['Description'] = "$desc" }
    $grp = Get-Prop $Saved 'Group'
    if ($grp) { $p['Group'] = "$grp" }
    $p['Direction'] = "$(Get-Prop $Saved 'Direction')"
    $p['Action'] = "$(Get-Prop $Saved 'Action')"
    $en = Get-Prop $Saved 'Enabled'
    if ($null -ne $en) { $p['Enabled'] = "$en" }
    $prof = Get-Prop $Saved 'Profile'
    if (-not (Test-IsAnyValue $prof)) { $p['Profile'] = (ConvertTo-StringList $prof) }
    $prog = Get-Prop $Saved 'Program'
    if ($prog -and "$prog" -ne 'Any') { $p['Program'] = "$prog" }
    $proto = Get-Prop $Saved 'Protocol'
    if ($proto -and "$proto" -ne 'Any') { $p['Protocol'] = "$proto" }
    foreach ($k in @('LocalPort', 'RemotePort', 'IcmpType', 'LocalAddress', 'RemoteAddress', 'InterfaceAlias', 'InterfaceType')) {
        $v = Get-Prop $Saved $k
        if (-not (Test-IsAnyValue $v)) { $p[$k] = @(ConvertTo-StringList $v) }
    }
    foreach ($k in @('Service', 'LocalUser', 'RemoteUser', 'RemoteMachine', 'DynamicTarget')) {
        $v = Get-Prop $Saved $k
        if (-not (Test-IsAnyValue $v)) { $p[$k] = "$v" }
    }
    foreach ($k in @('Package', 'Owner')) {
        $v = Get-Prop $Saved $k
        if ($v) { $p[$k] = "$v" }
    }
    $plat = @(ConvertTo-StringList (Get-Prop $Saved 'Platform'))
    if ($plat.Count -gt 0) { $p['Platform'] = $plat }
    # New-NetFirewallRule's Boolean parameters refuse a string at binding, so
    # these are passed as [bool], and only when $true (false is the default).
    foreach ($k in $script:BoolRuleFields) {
        if ((ConvertTo-NullableBool (Get-Prop $Saved $k)) -eq $true) { $p[$k] = $true }
    }
    foreach ($pair in @(@('Authentication', 'NotRequired'), @('Encryption', 'NotRequired'))) {
        $v = Get-Prop $Saved $pair[0]
        if ($null -ne $v -and "$v" -ne '' -and "$v" -ne $pair[1]) { $p[$pair[0]] = "$v" }
    }
    $edge = Get-Prop $Saved 'EdgeTraversalPolicy'
    if ($edge -and "$edge" -ne 'Block') { $p['EdgeTraversalPolicy'] = "$edge" }
    return $p
}

function Get-LoggingActions {
    param([bool]$SetLogAllowed)
    $actions = @()
    $p = New-Object System.Collections.Specialized.OrderedDictionary
    $p['Name'] = $script:Profiles
    $p['LogFileName'] = $script:LogPath
    $p['LogMaxSizeKilobytes'] = '32767'
    if ($SetLogAllowed) { $p['LogAllowed'] = 'True' }
    $p['LogBlocked'] = 'True'
    $actions += New-GuardAction -Kind 'Logging' -Command 'Set-NetFirewallProfile' -Parameters $p
    return , $actions
}

function Get-EnsureDirAction {
    # Runs FIRST: the directory is hardened before guard-state.json is written.
    $d = New-Object System.Collections.Specialized.OrderedDictionary
    $d['Path'] = $script:GuardDir
    return (New-GuardAction -Kind 'EnsureDir' -Command 'Initialize-GuardDirectory' -Parameters $d `
        -Note 'ACL: SYSTEM, Administrators, NT SERVICE\mpssvc full control; BUILTIN\Users read')
}

function Get-StateAction {
    param([string]$What)
    $d = New-Object System.Collections.Specialized.OrderedDictionary
    $d['Path'] = $script:StatePath
    return (New-GuardAction -Kind 'State' -Command 'Save-GuardState' -Parameters $d -Note $What)
}

function Get-ApplyPlan {
    # Returns @{ Actions; RemovedRules } for ApplyLog / ApplyDocker / ApplyAll
    # against the given existing rules. Pure.
    param(
        [ValidateSet('ApplyLog', 'ApplyDocker', 'ApplyAll')][string]$Verb,
        [string]$Alias,
        [string]$Backend,
        [object[]]$Rules
    )
    $actions = @()
    $removed = @()
    if ($Verb -eq 'ApplyLog') {
        $actions += Get-EnsureDirAction
        $actions += Get-StateAction 'record prior logging settings of all profiles'
        $actions += Get-LoggingActions -SetLogAllowed $true
        return @{ Actions = $actions; RemovedRules = $removed }
    }

    $toRemove = @($Rules | Where-Object { Test-IsStackRule $_ })
    if ($Verb -eq 'ApplyAll') {
        $toRemove += @($Rules | Where-Object { Test-IsStaleBuildAllow $_ })
    }
    $specs = Get-BlockRuleSpec -Alias $Alias -Backend $Backend
    if ($Verb -eq 'ApplyDocker') { $specs = @($specs | Where-Object { $_['Name'] -ne $script:DevPortsRule }) }

    # A guard rule that exists with the wrong shape is replaced. It is the
    # guard's own rule, so it is not saved for -Revert.
    $replace = @()
    $create = @()
    foreach ($s in $specs) {
        $existing = @($Rules | Where-Object { "$(Get-Prop $_ 'Name')" -eq $s['Name'] })
        if ($existing.Count -eq 0) { $create += , $s }
        elseif (-not (Test-RuleMatchesSpec $existing[0] $s)) { $replace += , $s; $create += , $s }
    }

    # A <name>-replaced left by an interrupted earlier replace: removed first
    # when this run renames <name> again, else after the creates.
    $staleBefore = @(); $staleAfter = @()
    $replaceNames = @($replace | ForEach-Object { $_['Name'] })
    foreach ($n in $script:CreatedRuleNames) {
        $stale = $n + $script:ReplacedSuffix
        if (@($Rules | Where-Object { "$(Get-Prop $_ 'Name')" -eq $stale }).Count -eq 0) { continue }
        if ($replaceNames -contains $n) { $staleBefore += $stale } else { $staleAfter += $stale }
    }

    foreach ($r in $toRemove) { $removed += ConvertTo-SavedRule $r }
    $actions += Get-EnsureDirAction
    $actions += Get-StateAction ("record prior logging and {0} rule(s) to be removed" -f $removed.Count)
    $actions += Get-LoggingActions -SetLogAllowed $false
    # A wrong-shape guard rule is renamed aside (it keeps blocking), the
    # replacement is created, and only then is the old one removed, so a
    # failure part-way never leaves the block absent.
    foreach ($n in $staleBefore) {
        $p = New-Object System.Collections.Specialized.OrderedDictionary
        $p['Name'] = $n
        $actions += New-GuardAction -Kind 'Remove' -Command 'Remove-NetFirewallRule' -Parameters $p -Note 'left by an interrupted replace'
    }
    foreach ($s in $replace) {
        $p = New-Object System.Collections.Specialized.OrderedDictionary
        $p['Name'] = $s['Name']
        $p['NewName'] = $s['Name'] + $script:ReplacedSuffix
        $actions += New-GuardAction -Kind 'Rename' -Command 'Rename-NetFirewallRule' -Parameters $p -Note 'wrong shape; replaced below'
    }
    foreach ($s in $create) {
        $actions += New-GuardAction -Kind 'New' -Command 'New-NetFirewallRule' -Parameters $s
    }
    foreach ($s in $replace) {
        $p = New-Object System.Collections.Specialized.OrderedDictionary
        $p['Name'] = $s['Name'] + $script:ReplacedSuffix
        $actions += New-GuardAction -Kind 'Remove' -Command 'Remove-NetFirewallRule' -Parameters $p -Note 'the replaced wrong-shape rule'
    }
    foreach ($n in $staleAfter) {
        $p = New-Object System.Collections.Specialized.OrderedDictionary
        $p['Name'] = $n
        $actions += New-GuardAction -Kind 'Remove' -Command 'Remove-NetFirewallRule' -Parameters $p -Note 'left by an interrupted replace'
    }
    foreach ($r in $toRemove) {
        $p = New-Object System.Collections.Specialized.OrderedDictionary
        $p['Name'] = "$(Get-Prop $r 'Name')"
        $actions += New-GuardAction -Kind 'Remove' -Command 'Remove-NetFirewallRule' -Parameters $p `
            -Note ("was: {0}" -f (Get-Prop $r 'DisplayName'))
    }
    return @{ Actions = $actions; RemovedRules = $removed }
}

function Get-GuardStateProblems {
    # Pure. What -Revert would refuse in a state document: a saved rule the
    # -Apply removal predicates would not have removed (or a guard rule name),
    # or a logging record for a profile that does not exist.
    param($State)
    $problems = @()
    foreach ($saved in @(Get-Prop $State 'removed_rules')) {
        if ($null -eq $saved) { continue }
        $n = "$(Get-Prop $saved 'Name')"
        if ($script:CreatedRuleNames -contains $n -or $n -like ('*' + $script:ReplacedSuffix)) {
            $problems += "saved rule '$n' is a guard rule name"
        }
        elseif (-not ((Test-IsStackRule $saved) -or (Test-IsStaleBuildAllow $saved))) {
            $problems += "saved rule '$n' does not match what -Apply removes (qontinui-stack-* or a target-dir build Query-User allow)"
        }
    }
    foreach ($prof in @(Get-Prop $State 'prior_logging')) {
        if ($null -eq $prof) { continue }
        $pn = "$(Get-Prop $prof 'Name')"
        if ($script:Profiles -notcontains $pn) { $problems += "prior_logging names unknown profile '$pn'" }
    }
    return $problems
}

function Test-TrustedOwnerSid {
    param([string]$Sid)
    return ($script:TrustedOwnerSids -contains $Sid)
}

function Get-RevertPlan {
    # Pure. $State carries prior_logging (array of profile records) and
    # removed_rules (array of saved rules). Throws when the state lists
    # anything Get-GuardStateProblems refuses: nothing is planned from it.
    param($State)
    $problems = Get-GuardStateProblems $State
    if (@($problems).Count -gt 0) { throw ("guard-state refused: " + ($problems -join '; ')) }
    $actions = @()
    # The saved rules are re-created FIRST: if one fails, -Revert stops with
    # the guard blocks still in place rather than with neither.
    foreach ($saved in @(Get-Prop $State 'removed_rules')) {
        if ($null -eq $saved) { continue }
        $actions += New-GuardAction -Kind 'Recreate' -Command 'New-NetFirewallRule' `
            -Parameters (Get-RecreateParameters $saved) -Note 're-created from guard-state.json'
    }
    foreach ($n in @($script:CreatedRuleNames) + @($script:CreatedRuleNames | ForEach-Object { $_ + $script:ReplacedSuffix })) {
        $p = New-Object System.Collections.Specialized.OrderedDictionary
        $p['Name'] = $n
        $actions += New-GuardAction -Kind 'Remove' -Command 'Remove-NetFirewallRule' -Parameters $p
    }
    foreach ($prof in @(Get-Prop $State 'prior_logging')) {
        if ($null -eq $prof) { continue }
        $p = New-Object System.Collections.Specialized.OrderedDictionary
        $p['Name'] = "$(Get-Prop $prof 'Name')"
        foreach ($k in @('LogFileName', 'LogMaxSizeKilobytes', 'LogAllowed', 'LogBlocked')) {
            $v = Get-Prop $prof $k
            if ($null -ne $v -and "$v" -ne '') { $p[$k] = "$v" }
        }
        $actions += New-GuardAction -Kind 'Logging' -Command 'Set-NetFirewallProfile' -Parameters $p -Note 'restore prior logging'
    }
    return , $actions
}

function Read-RulesDocument {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { throw "RulesJson not found: $Path" }
    $raw = Get-Content -LiteralPath $Path -Raw -Encoding UTF8
    $doc = ConvertFrom-Json -InputObject $raw
    # A bare array of rules. Decided from the text, and enumerated with
    # foreach: Windows PowerShell 5.1 hands a top-level array back as ONE
    # Object[], pwsh 7 enumerates it (a one-element array arrives as the
    # element itself), so neither $doc -is [array] nor @($doc) is right in both.
    if ($raw.TrimStart().StartsWith('[')) { return @{ Rules = @(foreach ($x in $doc) { if ($null -ne $x) { $x } }); Profiles = @() } }
    $rules = @(Get-Prop $doc 'rules')
    $profiles = @(Get-Prop $doc 'profiles')
    return @{ Rules = @($rules | Where-Object { $null -ne $_ }); Profiles = @($profiles | Where-Object { $null -ne $_ }) }
}

function Invoke-PlanMode {
    if (-not $InterfaceAlias -or -not $BackendPath -or -not $RulesJson) {
        Write-Fail '-Plan needs -InterfaceAlias, -BackendPath and -RulesJson.'
        exit 2
    }
    $doc = Read-RulesDocument $RulesJson
    if ($Plan -eq 'Revert') {
        # The state -Apply -Scope All would have saved from these rules.
        $applied = Get-ApplyPlan -Verb 'ApplyAll' -Alias $InterfaceAlias -Backend $BackendPath -Rules $doc.Rules
        $state = [pscustomobject]@{ prior_logging = $doc.Profiles; removed_rules = $applied.RemovedRules }
        $actions = Get-RevertPlan $state
    }
    else {
        $actions = (Get-ApplyPlan -Verb $Plan -Alias $InterfaceAlias -Backend $BackendPath -Rules $doc.Rules).Actions
    }
    Write-Output "# docker-lan-guard -Plan $Plan (interface $InterfaceAlias); nothing is changed"
    if ($Plan -eq 'ApplyAll') { Write-Output $script:ScopeAllWarning }
    foreach ($a in $actions) { Write-Output $a.Line }
    exit 0
}

# --- Windows helpers ----------------------------------------------------------

function Test-IsWindowsHost {
    return ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT)
}

function Assert-Elevated {
    param([string]$Verb)
    if (-not (Test-IsWindowsHost)) {
        Write-Fail "$Verb changes the Windows Firewall and runs on Windows only."
        exit 1
    }
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        Write-Fail "$Verb must run from an elevated (Administrator) PowerShell prompt."
        exit 1
    }
}

function Get-DefaultRouteAlias {
    $route = Get-NetRoute -DestinationPrefix '0.0.0.0/0' -AddressFamily IPv4 -ErrorAction Stop |
        Sort-Object { $_.RouteMetric + $_.InterfaceMetric } | Select-Object -First 1
    if ($null -eq $route) { throw 'no IPv4 default route' }
    return $route.InterfaceAlias
}

function Get-BackendProcessPath {
    $proc = @(Get-Process -Name 'com.docker.backend' -ErrorAction Stop)
    $paths = @($proc | ForEach-Object { $_.Path } | Where-Object { $_ } | Select-Object -Unique)
    if ($paths.Count -ne 1) { throw "com.docker.backend path not readable (found $($paths.Count))" }
    return $paths[0]
}

function Get-LiveRules {
    # Every firewall rule with its filters, in the -RulesJson record shape.
    # -PolicyStore ActiveStore (what -Check reads) is the rule set in effect,
    # Group Policy rules included; without it, the local persistent store,
    # which -Apply changes.
    param([string]$PolicyStore)
    $ps = @{}
    if ($PolicyStore) { $ps['PolicyStore'] = $PolicyStore }
    $rules = @(Get-NetFirewallRule @ps -ErrorAction Stop)
    $app = @{}; foreach ($f in @(Get-NetFirewallApplicationFilter -All @ps -ErrorAction Stop)) { $app[$f.InstanceID] = $f }
    $port = @{}; foreach ($f in @(Get-NetFirewallPortFilter -All @ps -ErrorAction Stop)) { $port[$f.InstanceID] = $f }
    $addr = @{}; foreach ($f in @(Get-NetFirewallAddressFilter -All @ps -ErrorAction Stop)) { $addr[$f.InstanceID] = $f }
    $ifc = @{}; foreach ($f in @(Get-NetFirewallInterfaceFilter -All @ps -ErrorAction Stop)) { $ifc[$f.InstanceID] = $f }
    $ift = @{}; foreach ($f in @(Get-NetFirewallInterfaceTypeFilter -All @ps -ErrorAction Stop)) { $ift[$f.InstanceID] = $f }
    $svc = @{}; foreach ($f in @(Get-NetFirewallServiceFilter -All @ps -ErrorAction Stop)) { $svc[$f.InstanceID] = $f }
    $sec = @{}; foreach ($f in @(Get-NetFirewallSecurityFilter -All @ps -ErrorAction Stop)) { $sec[$f.InstanceID] = $f }
    foreach ($r in $rules) {
        $id = $r.InstanceID
        $a = $app[$id]; $p = $port[$id]; $ad = $addr[$id]; $i = $ifc[$id]
        $it = $ift[$id]; $sv = $svc[$id]; $se = $sec[$id]
        [pscustomobject]@{
            Name                = $r.Name
            DisplayName         = $r.DisplayName
            Description         = $r.Description
            Group               = $r.Group
            Direction           = "$($r.Direction)"
            Action              = "$($r.Action)"
            Enabled             = "$($r.Enabled)"
            Profile             = (ConvertTo-StringList "$($r.Profile)")
            EdgeTraversalPolicy = "$($r.EdgeTraversalPolicy)"
            Program             = $(if ($a) { $a.Program } else { $null })
            Protocol            = $(if ($p) { "$($p.Protocol)" } else { $null })
            LocalPort           = $(if ($p) { @($p.LocalPort) } else { $null })
            RemotePort          = $(if ($p) { @($p.RemotePort) } else { $null })
            LocalAddress        = $(if ($ad) { @($ad.LocalAddress) } else { $null })
            RemoteAddress       = $(if ($ad) { @($ad.RemoteAddress) } else { $null })
            InterfaceAlias      = $(if ($i) { @($i.InterfaceAlias) } else { $null })
            InterfaceType       = $(if ($it) { "$($it.InterfaceType)" } else { $null })
            Package             = $(if ($a) { $a.Package } else { $null })
            Service             = $(if ($sv) { $sv.Service } else { $null })
            IcmpType            = $(if ($p) { @($p.IcmpType) } else { $null })
            LocalUser           = $(if ($se) { $se.LocalUser } else { $null })
            RemoteUser          = $(if ($se) { $se.RemoteUser } else { $null })
            Authentication      = $(if ($se) { "$($se.Authentication)" } else { $null })
            Encryption          = $(if ($se) { "$($se.Encryption)" } else { $null })
            OverrideBlockRules  = $(if ($se) { ConvertTo-NullableBool $se.OverrideBlockRules } else { $null })
            RemoteMachine       = $(if ($se) { $se.RemoteMachine } else { $null })
            DynamicTarget       = $(if ($p) { "$(Get-Prop $p 'DynamicTarget')" } else { $null })
            Owner               = $r.Owner
            Platform            = @($r.Platform)
            LocalOnlyMapping    = (ConvertTo-NullableBool $r.LocalOnlyMapping)
            LooseSourceMapping  = (ConvertTo-NullableBool $r.LooseSourceMapping)
        }
    }
}

function Get-LiveProfiles {
    # -PolicyStore ActiveStore: the settings in effect, a Group Policy
    # override included (what -Check reads). Without it: the local store.
    param([string]$PolicyStore)
    $ps = @{}
    if ($PolicyStore) { $ps['PolicyStore'] = $PolicyStore }
    foreach ($p in @(Get-NetFirewallProfile -All @ps -ErrorAction Stop)) {
        [pscustomobject]@{
            Name                = "$($p.Name)"
            LogFileName         = "$($p.LogFileName)"
            LogMaxSizeKilobytes = "$($p.LogMaxSizeKilobytes)"
            LogAllowed          = "$($p.LogAllowed)"
            LogBlocked          = "$($p.LogBlocked)"
            Enabled             = "$(Get-Prop $p 'Enabled')"
        }
    }
}

function Read-GuardStateFile {
    param([string]$Path)
    if (Test-Path -LiteralPath $Path) {
        return (ConvertFrom-Json -InputObject (Get-Content -LiteralPath $Path -Raw -Encoding UTF8))
    }
    return $null
}

function Merge-GuardState {
    # Pure. Prior logging is recorded once (a re-run must not record the
    # guard's own settings as "prior"), and removed rules accumulate by name,
    # the newest record of a name replacing an older one.
    # interface_alias is the alias the last -Apply -Scope blocked on, so a
    # later -Check reads the interface -Apply actually used.
    param($Old, [object[]]$PriorLogging, [object[]]$NewlyRemoved, [string]$WrittenAt, [string]$Alias)
    $prior = $null
    $savedAlias = $null
    if ($null -ne $Old) { $savedAlias = Get-Prop $Old 'interface_alias' }
    if ($Alias) { $savedAlias = $Alias }
    $rules = New-Object System.Collections.Generic.List[object]
    $names = @{}
    if ($null -ne $Old) {
        $prior = Get-Prop $Old 'prior_logging'
        foreach ($r in @(Get-Prop $Old 'removed_rules')) {
            if ($null -eq $r) { continue }
            $rules.Add($r); $names["$(Get-Prop $r 'Name')"] = $true
        }
    }
    if ($null -eq $prior -or @($prior).Count -eq 0) { $prior = @($PriorLogging) }
    foreach ($r in @($NewlyRemoved)) {
        if ($null -eq $r) { continue }
        $n = "$(Get-Prop $r 'Name')"
        # The newer record of a name wins: it is the rule as it stood when
        # this -Apply removed it.
        if ($names.ContainsKey($n)) {
            for ($i = 0; $i -lt $rules.Count; $i++) { if ("$(Get-Prop $rules[$i] 'Name')" -eq $n) { $rules[$i] = $r } }
        }
        else { $rules.Add($r); $names[$n] = $true }
    }
    return [ordered]@{
        schema        = 1
        written_at    = $WrittenAt
        prior_logging   = @($prior)
        removed_rules   = $rules.ToArray()
        interface_alias = $savedAlias
    }
}

function Set-PathOwnerAdministrators {
    # A file an elevated admin creates is owned by that admin's own SID when
    # the token's default owner is the user, and -Revert / a merging -Apply
    # refuse a state file not owned by SYSTEM or Administrators. So the owner
    # is set explicitly.
    param([string]$Path)
    $acl = Get-Acl -LiteralPath $Path
    $acl.SetOwner((New-Object System.Security.Principal.SecurityIdentifier('S-1-5-32-544')))
    Set-Acl -LiteralPath $Path -AclObject $acl
}

function Write-GuardStateFile {
    # Write, pin the owner, then re-read the owner: the guard must accept the
    # file it just wrote.
    param([string]$Path, $Document)
    # Written to a temporary file in the same directory and moved over the
    # old one, so a failure part-way never leaves a truncated state file.
    $json = ConvertTo-Json -InputObject $Document -Depth 8
    $tmp = "$Path.tmp-$PID"
    try {
        [System.IO.File]::WriteAllText($tmp, $json, (New-Object System.Text.UTF8Encoding($false)))
        # [NullString]::Value: a PowerShell $null reaches a .NET string as ''.
        if (Test-Path -LiteralPath $Path) { [System.IO.File]::Replace($tmp, $Path, [NullString]::Value) }
        else { Move-Item -LiteralPath $tmp -Destination $Path }
    }
    finally { if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force } }
    Set-PathOwnerAdministrators $Path
    Assert-StateOwnerTrusted $Path
}

function Assert-StateOwnerTrusted {
    # A state file not owned by SYSTEM or Administrators could have been
    # planted; -Revert would re-create whatever it lists.
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $owner = (Get-Acl -LiteralPath $Path).GetOwner([System.Security.Principal.SecurityIdentifier]).Value
    if (-not (Test-TrustedOwnerSid $owner)) {
        throw "$Path is owned by $owner, not SYSTEM or BUILTIN\Administrators; refusing to use it"
    }
}

function Save-GuardState {
    param([object[]]$NewlyRemoved)
    Assert-StateOwnerTrusted $script:StatePath
    $old = Read-GuardStateFile $script:StatePath
    if ($null -ne $old) {
        $problems = Get-GuardStateProblems $old
        if (@($problems).Count -gt 0) { throw ("existing guard-state refused: " + ($problems -join '; ')) }
    }
    $doc = Merge-GuardState -Old $old -PriorLogging @(Get-LiveProfiles) -NewlyRemoved $NewlyRemoved `
        -WrittenAt ([DateTimeOffset]::UtcNow.ToString('o')) -Alias $script:AppliedAlias
    Write-GuardStateFile -Path $script:StatePath -Document $doc
}

function Get-GuardDirProblems {
    # Pure. $Entries: one record per directory, parent first, each with Path,
    # Exists, IsReparsePoint and OwnerSid (of an existing one). The guard
    # refuses to write into a directory that is a reparse point (a junction
    # or symlink could redirect the state file or the log) or that exists
    # already owned by anyone but SYSTEM or Administrators (C:\ProgramData
    # lets any user create a folder, so a pre-created one could be planted).
    # -CheckAcl adds the DACL: an Allow entry that applies to the directory
    # itself (not inherit-only) and grants any $script:DirWriteMask right to
    # a SID outside $TrustedWriters is a problem, and so is a DACL that was
    # not read (Aces absent).
    # -TrustedOwners: the owners accepted (default SYSTEM and Administrators;
    # the guard directory's children also accept the firewall service).
    # -RequireWriterSid (with -CheckAcl): that SID must hold an Allow entry
    # granting write data (0x2) that applies to the item itself, and no Deny
    # entry at all; the firewall service could not write its log otherwise.
    param([object[]]$Entries, [switch]$CheckAcl, [string[]]$TrustedWriters = @('S-1-5-18', 'S-1-5-32-544'),
        [string[]]$TrustedOwners = $script:TrustedOwnerSids, [string]$RequireWriterSid = '')
    $problems = @()
    foreach ($e in $Entries) {
        if (-not (Get-Prop $e 'Exists')) { continue }
        $path = "$(Get-Prop $e 'Path')"
        if (Get-Prop $e 'IsReparsePoint') { $problems += "$path is a reparse point" }
        $sid = "$(Get-Prop $e 'OwnerSid')"
        if ($TrustedOwners -notcontains $sid) { $problems += "$path is owned by '$sid', not SYSTEM or Administrators" }
        if (-not $CheckAcl) { continue }
        $aces = Get-Prop $e 'Aces'
        if ($null -eq $aces) { $problems += "$path DACL not read"; continue }
        foreach ($a in @($aces)) {
            if (-not (Get-Prop $a 'Allow') -or (Get-Prop $a 'InheritOnly')) { continue }
            $asid = "$(Get-Prop $a 'Sid')"
            if ($TrustedWriters -contains $asid) { continue }
            $rights = [int64](Get-Prop $a 'Rights')
            if (($rights -band $script:DirWriteMask) -ne 0) {
                $problems += ("$path grants '$asid' write/delete rights (0x{0:X})" -f $rights)
            }
        }
        if ($RequireWriterSid) {
            $granted = $false
            foreach ($a in @($aces)) {
                if ("$(Get-Prop $a 'Sid')" -ne $RequireWriterSid) { continue }
                if (-not (Get-Prop $a 'Allow')) { $problems += "$path has a Deny entry for '$RequireWriterSid'"; continue }
                if (-not (Get-Prop $a 'InheritOnly') -and (([int64](Get-Prop $a 'Rights')) -band 0x2) -ne 0) { $granted = $true }
            }
            if (-not $granted) { $problems += "$path does not grant '$RequireWriterSid' write" }
        }
    }
    return $problems
}

# UNMEASURED: the owner the firewall service gives pfirewall.log and
# pfirewall.log.old when it creates or rotates them has not been read on a
# real host (measure with (Get-Acl <guard dir>\pfirewall.log).Owner). So for
# those two names only, LOCAL SERVICE and NETWORK SERVICE are also accepted
# as owner, still provided no other principal can write the file; every
# other child stays SYSTEM, Administrators or the firewall service.
$script:FirewallLogOwnerSids = @('S-1-5-19', 'S-1-5-20')

function Get-LinkProblem {
    # Pure. A file child with more than one hard link, or whose link count
    # was not read, is refused and never reset: re-owning and re-ACLing a
    # hard link changes the one file it shares with a path elsewhere.
    param($Entry)
    if (Get-Prop $Entry 'IsDirectory') { return $null }
    $n = Get-Prop $Entry 'LinkCount'
    $path = "$(Get-Prop $Entry 'Path')"
    if (-not ($n -is [int] -or $n -is [long]) -or $n -lt 1) { return "$path link count not read" }
    if ($n -gt 1) { return "$path has $n hard links" }
    return $null
}

function Get-ReadGrantProblems {
    # Pure. $Sid must hold an Allow entry applying to the item itself with
    # read data (0x1), and no Deny entry.
    param($Entry, [string]$Sid)
    $path = "$(Get-Prop $Entry 'Path')"
    $aces = Get-Prop $Entry 'Aces'
    if ($null -eq $aces) { return "$path DACL not read" }
    $granted = $false
    $out = @()
    foreach ($a in @($aces)) {
        if ("$(Get-Prop $a 'Sid')" -ne $Sid) { continue }
        if (-not (Get-Prop $a 'Allow')) { $out += "$path has a Deny entry for '$Sid'"; continue }
        if (-not (Get-Prop $a 'InheritOnly') -and (([int64](Get-Prop $a 'Rights')) -band 0x1) -ne 0) { $granted = $true }
    }
    if (-not $granted) { $out += "$path does not grant '$Sid' read" }
    return $out
}

function Get-GuardChildProblems {
    # Pure. Get-GuardDirProblems for the items in the guard directory:
    # owner as above, no write right outside $Writers, (when $Writers names
    # the firewall service, its third entry) a write grant for it, and
    # Get-LinkProblem.
    # -TrustOnly (what -Revert uses): only the trust checks (owner, a
    # foreign writer, hard links); the availability checks (BUILTIN\Users
    # read on the logs, the firewall service's write grant) are left to
    # Get-GuardChildAvailabilityProblems.
    param([object[]]$Entries, [string[]]$Writers, [switch]$TrustOnly)
    $req = ''
    if ($Writers.Count -ge 3 -and -not $TrustOnly) { $req = $Writers[2] }
    $problems = @()
    foreach ($e in $Entries) {
        $lp = Get-LinkProblem $e
        if ($lp) { $problems += $lp }
        # The log files must be readable by BUILTIN\Users: the unelevated
        # -Check and census read them (UNMEASURED: the ACL the firewall
        # service gives them; a missing grant is reset to inherit it).
        if (-not $TrustOnly -and "$(Get-Prop $e 'Path')" -match '[\\/]pfirewall\.log(\.old)?$') { $problems += @(Get-ReadGrantProblems $e 'S-1-5-32-545') }
        $owners = $Writers
        if ("$(Get-Prop $e 'Path')" -match '[\\/]pfirewall\.log(\.old)?$') { $owners = $Writers + $script:FirewallLogOwnerSids }
        $problems += @(Get-GuardDirProblems @($e) -CheckAcl -TrustedWriters $Writers -TrustedOwners $owners -RequireWriterSid $req)
    }
    # Written to the pipeline one problem at a time: callers wrap it in @().
    return $problems
}

function Get-GuardChildAvailabilityProblems {
    # Pure. The availability checks -TrustOnly leaves out: BUILTIN\Users
    # read on the logs and the firewall service's write grant (when $Writers
    # names it). -Revert prints these as warnings and goes on.
    param([object[]]$Entries, [string[]]$Writers)
    $out = @()
    foreach ($e in $Entries) {
        if ("$(Get-Prop $e 'Path')" -match '[\\/]pfirewall\.log(\.old)?$') { $out += @(Get-ReadGrantProblems $e 'S-1-5-32-545') }
        if ($Writers.Count -ge 3) {
            $out += @(Get-GuardDirProblems @($e) -CheckAcl -TrustedWriters $Writers -TrustedOwners @($Writers + $script:FirewallLogOwnerSids) -RequireWriterSid $Writers[2] |
                Where-Object { $_ -like "*does not grant '$($Writers[2])' write" -or $_ -like "*has a Deny entry for '$($Writers[2])'" })
        }
    }
    return $out
}

function Get-GuardDirWriters {
    # SYSTEM, Administrators and the firewall service (it writes the log).
    $w = @('S-1-5-18', 'S-1-5-32-544')
    try { $w += (New-Object System.Security.Principal.NTAccount('NT SERVICE', 'mpssvc')).Translate([System.Security.Principal.SecurityIdentifier]).Value } catch { }
    return , $w
}

function Get-DirEntry {
    param([string]$Path)
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -eq $item) { return [pscustomobject]@{ Path = $Path; Exists = $false; IsDirectory = $false; IsReparsePoint = $false; OwnerSid = $null; Aces = @(); LinkCount = $null } }
    $reparse = [bool]($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint)
    $acl = Get-Acl -LiteralPath $Path
    $owner = $acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value
    $aces = @(foreach ($r in $acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier])) {
        [pscustomobject]@{
            Sid         = $r.IdentityReference.Value
            Rights      = [int64][int]$r.FileSystemRights
            Allow       = ($r.AccessControlType -eq [System.Security.AccessControl.AccessControlType]::Allow)
            InheritOnly = [bool]($r.PropagationFlags -band [System.Security.AccessControl.PropagationFlags]::InheritOnly)
        }
    })
    $isDir = [bool]$item.PSIsContainer
    $links = $null
    if (-not $isDir) { $links = Get-FileLinkCount $Path }
    return [pscustomobject]@{ Path = $Path; Exists = $true; IsDirectory = $isDir; IsReparsePoint = $reparse; OwnerSid = $owner; Aces = $aces; LinkCount = $links }
}

function Get-FileLinkCount {
    # The file's hard-link count (GetFileInformationByHandle nNumberOfLinks),
    # read on a handle opened with FILE_FLAG_OPEN_REPARSE_POINT so a reparse
    # point is not followed. $null when it cannot be read.
    param([string]$Path)
    try {
        if (-not ('QontinuiGuardLinks' -as [type])) {
            Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
public static class QontinuiGuardLinks {
    [StructLayout(LayoutKind.Sequential)]
    struct Info {
        public uint Attributes;
        public uint C1, C2, A1, A2, W1, W2;
        public uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
    }
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern SafeFileHandle CreateFileW(string name, uint access, uint share, IntPtr sa, uint disposition, uint flags, IntPtr template);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetFileInformationByHandle(SafeFileHandle h, out Info info);
    public static long Count(string path) {
        // FILE_READ_ATTRIBUTES; share read|write|delete; OPEN_EXISTING;
        // FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS.
        using (SafeFileHandle h = CreateFileW(path, 0x80, 7, IntPtr.Zero, 3, 0x02200000, IntPtr.Zero)) {
            if (h.IsInvalid) { return -1; }
            Info i;
            if (!GetFileInformationByHandle(h, out i)) { return -1; }
            return i.Links;
        }
    }
}
'@
        }
        $n = [QontinuiGuardLinks]::Count($Path)
        if ($n -lt 1) { return $null }
        return [long]$n
    }
    catch { return $null }
}

function Assert-GuardDirTrusted {
    # Read-only: the TRUST checks only (owner, a foreign writer, a hard
    # link, a reparse point, a directory child), creating and changing
    # nothing. -Revert runs it before it reads guard-state.json. The
    # availability checks -Apply enforces (BUILTIN\Users read on the logs,
    # the firewall service's write grant) are printed as warnings: a log
    # rotation can leave them unmet, and that must not block the way out.
    param([string]$Path)
    $parent = Split-Path -Parent $Path
    $w = Get-GuardDirWriters
    $dirEntry = Get-DirEntry $Path
    $children = @(Get-GuardChildEntries $Path)
    $problems = @(Get-GuardDirProblems @((Get-DirEntry $parent), $dirEntry) -CheckAcl -TrustedWriters $w)
    foreach ($c in $children) {
        # (A reparse point is refused by Get-GuardChildProblems below.)
        if (Get-Prop $c 'IsDirectory') { $problems += "$(Get-Prop $c 'Path') is a directory" }
    }
    $problems += @(Get-GuardChildProblems $children $w -TrustOnly)
    if ($problems.Count -gt 0) { throw ("refusing the guard directory: " + ($problems -join '; ')) }
    $warn = @()
    if ($w.Count -ge 3) {
        $warn += @(Get-GuardDirProblems @($dirEntry) -CheckAcl -TrustedWriters $w -RequireWriterSid $w[2] |
            Where-Object { $_ -like "*does not grant '$($w[2])' write" -or $_ -like "*has a Deny entry for '$($w[2])'" })
    }
    $warn += @(Get-GuardChildAvailabilityProblems $children $w)
    foreach ($x in $warn) { [Console]::Error.WriteLine("WARNING: $x (the firewall service or an unelevated reader may not reach it; -Revert goes on)") }
}

function Get-GuardChildEntries {
    # Get-DirEntry for every item directly in the guard directory
    # (pfirewall.log, pfirewall.log.old, guard-state.json, anything else).
    param([string]$Path)
    # Written to the pipeline one entry at a time: callers wrap it in @().
    if (-not (Test-Path -LiteralPath $Path)) { return }
    foreach ($c in @(Get-ChildItem -LiteralPath $Path -Force -ErrorAction Stop)) { Get-DirEntry $c.FullName }
}

function Reset-GuardChildAcl {
    # Take ownership (Administrators) and drop every explicit entry, so the
    # item inherits the hardened directory's ACL only.
    param([string]$Path)
    $acl = Get-Acl -LiteralPath $Path
    $acl.SetOwner((New-Object System.Security.Principal.SecurityIdentifier('S-1-5-32-544')))
    $acl.SetAccessRuleProtection($false, $false)
    foreach ($r in @($acl.GetAccessRules($true, $false, [System.Security.Principal.SecurityIdentifier]))) { [void]$acl.RemoveAccessRuleSpecific($r) }
    Set-Acl -LiteralPath $Path -AclObject $acl
}

function Set-GuardDirAcl {
    # A protected DACL (inheritance off): SYSTEM and Administrators full
    # control, BUILTIN\Users read, and each -ExtraFull identity full control.
    param([string]$Path, [string[]]$ExtraFull = @())
    $admins = New-Object System.Security.Principal.SecurityIdentifier('S-1-5-32-544')
    $acl = New-Object System.Security.AccessControl.DirectorySecurity
    $acl.SetOwner($admins)
    $acl.SetAccessRuleProtection($true, $false)
    $inherit = [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
    $prop = [System.Security.AccessControl.PropagationFlags]::None
    $allow = [System.Security.AccessControl.AccessControlType]::Allow
    $full = [System.Security.AccessControl.FileSystemRights]::FullControl
    $read = [System.Security.AccessControl.FileSystemRights]::ReadAndExecute
    $pairs = @(
        @((New-Object System.Security.Principal.SecurityIdentifier('S-1-5-18')), $full),          # SYSTEM
        @($admins, $full),                                                                        # Administrators
        @((New-Object System.Security.Principal.SecurityIdentifier('S-1-5-32-545')), $read)       # BUILTIN\Users
    )
    foreach ($x in $ExtraFull) { $pairs += , @((New-Object System.Security.Principal.NTAccount($x)), $full) }
    foreach ($pair in $pairs) {
        $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($pair[0], $pair[1], $inherit, $prop, $allow)))
    }
    Set-Acl -LiteralPath $Path -AclObject $acl
}

function Assert-NewDirectory {
    # A directory this run just created, before its owner is set: it must
    # exist, be a directory and not be a reparse point (its owner is the
    # token's default and is set next).
    param([string]$Path)
    $e = Get-DirEntry $Path
    if (-not (Get-Prop $e 'Exists')) { throw "refusing the guard directory: $Path vanished after it was created" }
    if (-not (Get-Prop $e 'IsDirectory')) { throw "refusing the guard directory: $Path is not a directory" }
    if (Get-Prop $e 'IsReparsePoint') { throw "refusing the guard directory: $Path is a reparse point" }
}

function Assert-FreshDirectory {
    # Re-reads $Path immediately before its ACL is set: it must exist, be a
    # directory, not be a reparse point and be owned by SYSTEM or
    # Administrators. Throws otherwise.
    param([string]$Path)
    $e = Get-DirEntry $Path
    if (-not (Get-Prop $e 'Exists')) { throw "refusing the guard directory: $Path vanished before its ACL was set" }
    if (-not (Get-Prop $e 'IsDirectory')) { throw "refusing the guard directory: $Path is not a directory" }
    $p = @(Get-GuardDirProblems @($e))
    if ($p.Count -gt 0) { throw ("refusing the guard directory: " + ($p -join '; ')) }
}

function Initialize-GuardDirectory {
    # Order: the parent is created, re-read (Assert-FreshDirectory) and
    # hardened before the guard directory is touched; the guard directory is
    # re-read the same way immediately before its ACL is set. Then each child
    # (pfirewall.log, its .old, the state file, any other) that is not owned
    # by SYSTEM, Administrators or the firewall service, or grants another
    # principal write rights, or lacks the firewall service's write grant:
    # a reparse point or a DIRECTORY is refused, never taken over; a plain
    # file is re-read just before its reset (still there, still a plain
    # file, not a reparse point) and is then taken over and made to inherit
    # the hardened ACL. A final re-read of all of them must be clean, or
    # -Apply stops.
    # RESIDUAL RACE: Set-Acl acts on a path, so a swap between the re-read
    # and the Set-Acl (microseconds; it needs a principal that can write in
    # the directory, which the hardened parent leaves only to SYSTEM and
    # Administrators) is not excluded; the final re-read reports what the
    # filesystem then holds.
    param([string]$Path)
    $parent = Split-Path -Parent $Path
    $w = Get-GuardDirWriters
    $problems = @(Get-GuardDirProblems @((Get-DirEntry $parent), (Get-DirEntry $Path)))
    if ($problems.Count -gt 0) { throw ("refusing the guard directory: " + ($problems -join '; ')) }

    # Both get a protected DACL: an ACL inherited from C:\ProgramData lets
    # any user create in, and the creating admin's own SID fully control, a
    # new folder there. Owned by Administrators (checked), they are safe to
    # reset. The firewall service writes the log in the guard dir.
    # A directory this run creates is owned by the token's default owner,
    # which can be the elevated admin's own SID: it is set to Administrators
    # at once. One that already existed keeps the strict check.
    if (-not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
        Assert-NewDirectory $parent
        Set-PathOwnerAdministrators $parent
    }
    Assert-FreshDirectory $parent
    Set-GuardDirAcl -Path $parent
    $pp = @(Get-GuardDirProblems @((Get-DirEntry $parent)) -CheckAcl -TrustedWriters $w)
    if ($pp.Count -gt 0) { throw ("guard directory parent still unsafe after hardening: " + ($pp -join '; ')) }

    if (-not (Test-Path -LiteralPath $Path)) {
        New-Item -ItemType Directory -Path $Path -Force | Out-Null
        Assert-NewDirectory $Path
        Set-PathOwnerAdministrators $Path
    }
    Assert-FreshDirectory $Path
    Set-GuardDirAcl -Path $Path -ExtraFull @('NT SERVICE\mpssvc')

    foreach ($c in @(Get-GuardChildEntries $Path)) {
        $cpath = "$(Get-Prop $c 'Path')"
        if (Get-Prop $c 'IsReparsePoint') { throw "refusing the guard directory: $cpath is a reparse point" }
        $lp = Get-LinkProblem $c
        if ($lp) { throw "refusing the guard directory: $lp; it is not taken over" }
        $cp = @(Get-GuardChildProblems @($c) $w)
        if ($cp.Count -eq 0) { continue }
        if (Get-Prop $c 'IsDirectory') { throw ("refusing the guard directory: $cpath is a directory that is not trusted (" + ($cp -join '; ') + "); it is not taken over") }
        $fresh = Get-DirEntry $cpath
        if (-not (Get-Prop $fresh 'Exists')) { continue }
        if ((Get-Prop $fresh 'IsReparsePoint') -or (Get-Prop $fresh 'IsDirectory')) { throw "refusing the guard directory: $cpath changed into a reparse point or directory before its reset" }
        $lp = Get-LinkProblem $fresh
        if ($lp) { throw "refusing the guard directory: $lp before its reset; it is not taken over" }
        Reset-GuardChildAcl -Path $cpath
    }

    # Re-read: the decision is made on what the filesystem now says.
    $req = ''
    if ($w.Count -ge 3) { $req = $w[2] }
    $after = @(Get-GuardDirProblems @((Get-DirEntry $parent)) -CheckAcl -TrustedWriters $w)
    $after += @(Get-GuardDirProblems @((Get-DirEntry $Path)) -CheckAcl -TrustedWriters $w -RequireWriterSid $req)
    $after += @(Get-GuardChildProblems @(Get-GuardChildEntries $Path) $w)
    if ($after.Count -gt 0) { throw ("guard directory still unsafe after hardening: " + ($after -join '; ')) }
}

function Find-FirewallRule {
    # Exact-name lookup from the full listing. Get-NetFirewallRule -Name
    # treats [ ] * ? as wildcards, and a Query-User rule's name carries a path.
    param([string]$Name)
    return @(Get-NetFirewallRule -ErrorAction Stop | Where-Object { "$($_.Name)" -ceq $Name })
}

function Invoke-GuardAction {
    param($Action, [object[]]$RemovedRules)
    Write-Output $Action.Line
    $params = @{}
    foreach ($k in $Action.Parameters.Keys) { $params[$k] = $Action.Parameters[$k] }
    switch ($Action.Kind) {
        'State' { Save-GuardState -NewlyRemoved $RemovedRules }
        'EnsureDir' { Initialize-GuardDirectory -Path $params['Path'] }
        'Logging' { Set-NetFirewallProfile @params }
        'New' { New-NetFirewallRule @params | Out-Null }
        'Recreate' {
            if (@(Find-FirewallRule $params['Name']).Count -gt 0) {
                Write-Output "    (skipped: a rule named '$($params['Name'])' exists)"
            }
            else { New-NetFirewallRule @params | Out-Null }
        }
        'Rename' {
            $existing = @(Find-FirewallRule $params['Name'])
            if ($existing.Count -gt 0) { Rename-NetFirewallRule -InputObject $existing[0] -NewName $params['NewName'] }
            else { Write-Output "    (absent: nothing to rename)" }
        }
        'Remove' {
            $existing = @(Find-FirewallRule $params['Name'])
            if ($existing.Count -gt 0) { foreach ($e in $existing) { Remove-NetFirewallRule -InputObject $e } }
            else { Write-Output "    (absent: nothing to remove)" }
        }
        default { throw "unknown action kind $($Action.Kind)" }
    }
}

# --- Pure decision logic for -Apply and -Check ---------------------------------

function Resolve-GuardAlias {
    # Pure. The interface the blocks name: the explicit -InterfaceAlias, else
    # the default-route interface unless that is a tunnel or a Hyper-V/WSL
    # switch, which this refuses to guess at.
    param([string]$Explicit, [string]$DefaultRoute)
    if ($Explicit) { return $Explicit }
    if (-not $DefaultRoute) { throw 'No IPv4 default-route interface; name the LAN interface with -InterfaceAlias.' }
    if ($DefaultRoute -like 'Tailscale*' -or $DefaultRoute -like 'vEthernet*') {
        throw "The IPv4 default route is on '$DefaultRoute'. Refusing to guess; name the LAN interface with -InterfaceAlias."
    }
    return $DefaultRoute
}

function Get-ApplyAliasProblem {
    # Pure. -Apply blocks on one interface; one that does not exist or is
    # not Up would leave the LAN unblocked while reading as applied.
    # $Adapters: Get-NetAdapter objects (Name, Status). $null = usable.
    param([string]$Alias, [object[]]$Adapters)
    $a = @($Adapters | Where-Object { "$(Get-Prop $_ 'Name')" -eq $Alias })
    if ($a.Count -eq 0) { return "interface '$Alias' does not exist; name an existing LAN interface with -InterfaceAlias" }
    if ("$(Get-Prop $a[0] 'Status')" -ne 'Up') { return "interface '$Alias' is $(Get-Prop $a[0] 'Status'), not Up" }
    return $null
}

function Resolve-CheckAlias {
    # Pure. The interface -Check expects the blocks on: -InterfaceAlias, else
    # the alias the last -Apply recorded in guard-state.json, else the
    # default-route interface. Returns @{ Alias; Source }.
    param([string]$Explicit, [string]$Saved, [string]$DefaultRoute)
    if ($Explicit) { return @{ Alias = $Explicit; Source = '-InterfaceAlias' } }
    if ($Saved) { return @{ Alias = $Saved; Source = 'guard-state.json' } }
    if ($DefaultRoute) { return @{ Alias = $DefaultRoute; Source = 'default route' } }
    return @{ Alias = $null; Source = 'none' }
}

function Get-AddressBytes {
    param([string]$Address)
    $a = "$Address"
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

function Test-IsRoutableAddress {
    # Not link-local (fe80::/10, 169.254/16), not loopback, parseable.
    param([string]$Address)
    $b = Get-AddressBytes $Address
    if ($null -eq $b) { return $false }
    if ($b.Length -eq 4) { return -not ($b[0] -eq 127 -or ($b[0] -eq 169 -and $b[1] -eq 254)) }
    if ("$Address".Split('%')[0] -eq '::1') { return $false }
    return -not ($b[0] -eq 0xFE -and ($b[1] -band 0xC0) -eq 0x80)
}

function Get-AdapterRecords {
    # Pure given $ReadAddresses. $Adapters: Get-NetAdapter objects (Name,
    # Status, ifIndex, HardwareInterface). An adapter that is not Up is not
    # read at all: a disabled NIC has no IP interface, and asking for its
    # addresses fails. $ReadAddresses { param($ifIndex) } returns
    # @{ Addresses; Errors }; a CIM "no matching objects" error means no
    # addresses, any other error throws (the caller records UNKNOWN).
    param([object[]]$Adapters, [scriptblock]$ReadAddresses)
    foreach ($ad in $Adapters) {
        $name = "$(Get-Prop $ad 'Name')"
        $up = ("$(Get-Prop $ad 'Status')" -eq 'Up')
        $addrs = @()
        if ($up) {
            $r = & $ReadAddresses (Get-Prop $ad 'ifIndex')
            $bad = @(@($r.Errors) | Where-Object { $null -ne $_ -and "$(Get-Prop $_ 'FullyQualifiedErrorId')" -notlike 'CmdletizationQuery_NotFound*' })
            if ($bad.Count -gt 0) { throw "addresses of adapter '$name' not readable: $($bad[0])" }
            $addrs = @($r.Addresses | Where-Object { $_ })
        }
        [pscustomobject]@{ Name = $name; Up = $up; Hardware = [bool](Get-Prop $ad 'HardwareInterface'); Addresses = $addrs }
    }
}

function Get-AdapterFindings {
    # Pure. $Adapters: records with Name, Up, Hardware and Addresses.
    # Drift:
    #  - the guarded interface is absent, not Up, or holds no routable
    #    address: the blocks name an interface the LAN does not use;
    #  - another Up hardware adapter (Get-NetAdapter -Physical semantics:
    #    HardwareInterface) holds a routable address;
    #  - another Up virtual adapter (a vEthernet external switch, a VPN)
    #    holds an address in $LanCidrs.
    # Tailscale* is never counted (Resolve-GuardAlias never guards it), and a
    # WSL / Default-switch vEthernet with only NAT addresses is not in
    # $LanCidrs, so it is not drift.
    # Returns @{ Drift; Unknown }. With no guarded alias resolvable there is
    # nothing to compare against: UNKNOWN, not UNCOVERED drift.
    param([object[]]$Adapters, [string]$Guarded, [string]$LanCidrs)
    $drift = @()
    if (-not $Guarded) {
        return @{ Drift = @(); Unknown = @('adapters: no guarded interface resolved; coverage of the other adapters is not judged') }
    }
    $cidrs = @($LanCidrs -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    if ($Guarded) {
        $g = @($Adapters | Where-Object { "$(Get-Prop $_ 'Name')" -eq $Guarded })
        if ($g.Count -eq 0) { $drift += "drift: guarded interface '$Guarded' does not exist" }
        elseif (-not (Get-Prop $g[0] 'Up')) { $drift += "drift: guarded interface '$Guarded' is not Up" }
        elseif (@(@(Get-Prop $g[0] 'Addresses') | Where-Object { Test-IsRoutableAddress $_ }).Count -eq 0) {
            $drift += "drift: guarded interface '$Guarded' holds no routable address"
        }
    }
    foreach ($ad in $Adapters) {
        if (-not (Get-Prop $ad 'Up')) { continue }
        $name = "$(Get-Prop $ad 'Name')"
        if ($name -like 'Tailscale*') { continue }
        if ($Guarded -and $name -eq $Guarded) { continue }
        $addrs = @(@(Get-Prop $ad 'Addresses') | Where-Object { Test-IsRoutableAddress $_ })
        if (Get-Prop $ad 'Hardware') {
            if ($addrs.Count -gt 0) {
                $drift += "drift: UNCOVERED adapter '$name' is up with a routable address and no guard block names it; the LAN can reach Docker through it"
            }
        }
        else {
            $lan = @($addrs | Where-Object { $x = $_; @($cidrs | Where-Object { Test-InCidr $x $_ }).Count -gt 0 })
            if ($lan.Count -gt 0) {
                $drift += "drift: UNCOVERED virtual adapter '$name' holds LAN address(es) $($lan -join ',') and no guard block names it; the LAN can reach Docker through it"
            }
        }
    }
    return @{ Drift = $drift; Unknown = @() }
}

function Get-LoggingFindings {
    # Pure. Condition 1 minus the growth test, over profile records.
    # A profile whose firewall is off enforces no block and logs nothing for
    # its traffic: Enabled other than True is drift; a record whose Enabled
    # was not read (absent or empty) is UNKNOWN.
    param([object[]]$Profiles, [string]$Stage, [string]$LogPath)
    $drift = @(); $info = @(); $unknown = @()
    foreach ($p in $Profiles) {
        $en = "$(Get-Prop $p 'Enabled')"
        if ($en -eq '') { $unknown += "firewall: profile $(Get-Prop $p 'Name') Enabled not read" }
        elseif ($en -ne 'True') { $drift += "firewall: profile $(Get-Prop $p 'Name') Enabled=$en (the firewall is off: no block holds and nothing is logged)" }
        $expanded = [Environment]::ExpandEnvironmentVariables("$(Get-Prop $p 'LogFileName')")
        $name = Get-Prop $p 'Name'
        if ($expanded -ine $LogPath) { $drift += "logging: profile $name logs to '$expanded', not $LogPath" }
        if ("$(Get-Prop $p 'LogBlocked')" -ne 'True') { $drift += "logging: profile $name LogBlocked=$(Get-Prop $p 'LogBlocked')" }
        if ($Stage -eq 'Log' -and "$(Get-Prop $p 'LogAllowed')" -ne 'True') { $drift += "logging: profile $name LogAllowed=$(Get-Prop $p 'LogAllowed')" }
        if ($Stage -eq 'Block') { $info += "logging: profile $name LogAllowed=$(Get-Prop $p 'LogAllowed')" }
    }
    return @{ Drift = $drift; Info = $info; Unknown = $unknown }
}

function Test-BlockInForce {
    param([object[]]$Rules, [string]$Name)
    return (@($Rules | Where-Object { "$(Get-Prop $_ 'Name')" -eq $Name -and "$(Get-Prop $_ 'Action')" -eq 'Block' -and "$(Get-Prop $_ 'Enabled')" -eq 'True' }).Count -gt 0)
}

function Get-BlockFindings {
    # Pure. Conditions 2 and 3 of -Check -Stage Block over rule records.
    # $Alias / $Backend may be $null (their read failed): those comparisons
    # are skipped, and the caller has already recorded the UNKNOWN.
    param([object[]]$Rules, [string]$Alias, [string]$Backend, [string]$Scope)
    $ok = @(); $drift = @(); $info = @()
    $specs = Get-BlockRuleSpec -Alias $Alias -Backend $Backend
    $want = @($specs | Where-Object { $_['Name'] -ne $script:DevPortsRule })
    if ($Scope -eq 'All') { $want = $specs }
    foreach ($s in $want) {
        $r = @($Rules | Where-Object { "$(Get-Prop $_ 'Name')" -eq $s['Name'] })
        if ($r.Count -eq 0) { $drift += "missing: rule $($s['Name'])"; continue }
        $problems = @(Get-RuleShapeProblems $r[0] $s)
        $ra = @(ConvertTo-StringList (Get-Prop $r[0] 'InterfaceAlias'))
        if ($problems.Count -gt 0) { $drift += "drift: rule $($s['Name']): " + ($problems -join '; ') }
        else { $ok += "rule $($s['Name']) in force on '$($ra -join ',')'" }
    }
    foreach ($n in $script:CreatedRuleNames) {
        $stale = $n + $script:ReplacedSuffix
        if (@($Rules | Where-Object { "$(Get-Prop $_ 'Name')" -eq $stale }).Count -gt 0) {
            $drift += "drift: rule $stale remains from an interrupted replace"
        }
    }
    foreach ($r in @($Rules | Where-Object { Test-IsStackRule $_ })) {
        $drift += "drift: stale rule $(Get-Prop $r 'Name') remains (removal pattern $script:StackRulePattern)"
    }
    if ($Scope -eq 'All') {
        foreach ($r in @($Rules | Where-Object { Test-IsStaleBuildAllow $_ })) {
            $drift += "drift: Query-User allow rule for a target-dir build: $(Get-Prop $r 'Program')"
        }
        foreach ($r in @($Rules | Where-Object { Test-IsBuildQueryUserBlock $_ })) {
            $drift += "drift: Query-User BLOCK rule for a target-dir build blocks it on every interface (tailnet/WSL included); -Revert does not remove it. Remove it by hand if that reach is wanted: Remove-NetFirewallRule -Name '$(Get-Prop $r 'Name')'"
        }
    }

    # Allow rules the blocks override, reported rather than removed. The
    # Docker pair is overridden only when BOTH the TCP and UDP blocks hold.
    $dockerBlocked = (Test-BlockInForce $Rules $script:DockerTcpRule) -and (Test-BlockInForce $Rules $script:DockerUdpRule)
    $devBlocked = Test-BlockInForce $Rules $script:DevPortsRule
    foreach ($r in @($Rules | Where-Object { "$(Get-Prop $_ 'Action')" -eq 'Allow' -and "$(Get-Prop $_ 'Direction')" -eq 'Inbound' })) {
        $prog = "$(Get-Prop $r 'Program')"
        $dn = "$(Get-Prop $r 'DisplayName')"
        $rn = "$(Get-Prop $r 'Name')"
        $isDocker = ($Backend -and $prog -ieq $Backend) -or ($prog -like '*\com.docker.backend.exe')
        $isDev = ($dn -eq 'Qontinui Dev Ports' -or $dn -like 'Qontinui Runner*')
        if ($isDocker) {
            if ($dockerBlocked) { $info += "allow '$dn' ($rn): overridden by the block on '$Alias'" }
            else { $info += "allow '$dn' ($rn): NOT overridden (the Docker TCP and UDP blocks are not both in force)" }
        }
        elseif ($isDev) {
            if ($devBlocked) { $info += "allow '$dn' ($rn): overridden by the block on '$Alias' for TCP $($script:DevPorts -join ',')" }
            else { $info += "allow '$dn' ($rn): NOT overridden (no dev-ports block)" }
        }
    }
    # An allow rule with OverrideBlockRules (authenticated bypass) outranks
    # a block: an enabled inbound one is drift wherever it applies. Where the
    # record carries the field but its value was not read (null) on an
    # enabled inbound allow for the Docker backend, a dev port or any
    # program, that rule's precedence is UNKNOWN.
    $unknown = @()
    foreach ($r in @($Rules | Where-Object { "$(Get-Prop $_ 'Action')" -eq 'Allow' -and "$(Get-Prop $_ 'Direction')" -eq 'Inbound' -and "$(Get-Prop $_ 'Enabled')" -eq 'True' })) {
        if (-not (Test-HasProp $r 'OverrideBlockRules')) { continue }
        $obr = Get-Prop $r 'OverrideBlockRules'
        $rn = "$(Get-Prop $r 'Name')"
        if ($obr -eq $true) { $drift += "drift: allow rule $rn has OverrideBlockRules (authenticated bypass): it outranks the guard's blocks"; continue }
        if ($null -ne $obr) { continue }
        $prog = "$(Get-Prop $r 'Program')"
        $dn = "$(Get-Prop $r 'DisplayName')"
        $relevant = (-not $prog) -or ($prog -eq 'Any') -or ($Backend -and $prog -ieq $Backend) -or ($prog -like '*\com.docker.backend.exe') -or
            ($dn -eq 'Qontinui Dev Ports' -or $dn -like 'Qontinui Runner*') -or
            (Test-PortsTouchGuarded -LocalPort (Get-Prop $r 'LocalPort') -Protocol "$(Get-Prop $r 'Protocol')")
        if ($relevant) { $unknown += "rules: OverrideBlockRules of allow rule $rn not read; whether it outranks the blocks is UNKNOWN" }
    }
    return @{ Ok = $ok; Drift = $drift; Info = $info; Unknown = $unknown }
}

function Test-PortsTouchGuarded {
    # Pure. True when an allow rule's local ports could include a dev port
    # the dev-ports block guards (TCP 1420, 8000, 9875-9900): any protocol
    # that can carry TCP (TCP, Any or unread) and a LocalPort that is unread,
    # Any, a keyword, or a port or range meeting a guarded one.
    param($LocalPort, [string]$Protocol)
    if ($Protocol -and $Protocol -ne 'TCP' -and $Protocol -ne 'Any' -and $Protocol -ne '6') { return $false }
    $items = @(ConvertTo-StringList $LocalPort)
    if ($items.Count -eq 0) { return $true }
    foreach ($it in $items) {
        $t = "$it".Trim()
        if ($t -eq '' -or $t -eq 'Any') { return $true }
        $lo = 0; $hi = 0
        if ($t -match '^(\d+)-(\d+)$') { $lo = [int]$Matches[1]; $hi = [int]$Matches[2] }
        elseif ($t -match '^\d+$') { $lo = [int]$t; $hi = $lo }
        else { return $true }
        foreach ($g in $script:DevPorts) {
            $glo = 0; $ghi = 0
            if ($g -match '^(\d+)-(\d+)$') { $glo = [int]$Matches[1]; $ghi = [int]$Matches[2] } else { $glo = [int]$g; $ghi = $glo }
            if ($lo -le $ghi -and $glo -le $hi) { return $true }
        }
    }
    return $false
}

function Test-HasProp {
    param($Object, [string]$Name)
    if ($null -eq $Object) { return $false }
    if ($Object -is [hashtable]) { return $Object.ContainsKey($Name) }
    return ($null -ne $Object.PSObject.Properties[$Name])
}

function Get-CheckVerdict {
    # Pure. Drift wins over UNKNOWN: a missing or wrong rule is a fact even
    # when another read failed.
    param([int]$DriftCount, [int]$UnknownCount)
    if ($DriftCount -gt 0) { return @{ Verdict = 'DRIFT'; Exit = 1 } }
    if ($UnknownCount -gt 0) { return @{ Verdict = 'UNKNOWN'; Exit = 2 } }
    return @{ Verdict = 'OK'; Exit = 0 }
}

# --- Verbs ----------------------------------------------------------------------

function Get-BackendPathProblem {
    # Pure. The block rules are scoped to one program; a -BackendPath naming
    # any other file would install blocks that guard nothing while -Check
    # reads them back as present. The file name must be com.docker.backend.exe
    # (either separator; case-insensitive, as Windows paths are).
    # It must also be absolute (drive-qualified or UNC): a firewall rule's
    # program path is not resolved against any current directory.
    param([string]$Path)
    if (-not $Path) { return $null }
    if ($Path -notmatch '^([A-Za-z]:[\\/]|\\\\)') { return "-BackendPath '$Path' is not an absolute path" }
    $leaf = @($Path -split '[\\/]')[-1]
    if ($leaf -ine 'com.docker.backend.exe') {
        return "-BackendPath '$Path' is not com.docker.backend.exe (file name '$leaf')"
    }
    return $null
}

function Invoke-ApplyMode {
    if ($LogOnly -and $Scope) {
        Write-Fail '-Apply -LogOnly turns logging on and creates no rule; it takes no -Scope. Run -Apply -LogOnly, or -Apply -Scope <Docker|All>.'
        exit 2
    }
    $backendProblem = Get-BackendPathProblem $BackendPath
    if ($backendProblem) { Write-Fail "$backendProblem. Nothing was changed."; exit 2 }
    Assert-Elevated '-Apply'
    if ($LogOnly) {
        $result = Get-ApplyPlan -Verb 'ApplyLog' -Alias '' -Backend '' -Rules @()
        foreach ($a in $result.Actions) { Invoke-GuardAction $a @() }
        Write-Output 'OK  logging applied. Read back with: docker-lan-guard.ps1 -Check -Stage Log'
        exit 0
    }
    if (-not $Scope) { Write-Fail '-Apply needs -LogOnly or -Scope <Docker|All>.'; exit 2 }

    $route = $null
    try {
        if (-not $InterfaceAlias) {
            try { $route = Get-DefaultRouteAlias } catch { $route = $null }
        }
        $alias = Resolve-GuardAlias -Explicit $InterfaceAlias -DefaultRoute $route
    }
    catch { Write-Fail $_.Exception.Message; exit 1 }
    $aliasProblem = Get-ApplyAliasProblem -Alias $alias -Adapters @(Get-NetAdapter -ErrorAction Stop)
    if ($aliasProblem) { Write-Fail "$aliasProblem. Nothing was changed."; exit 1 }
    $script:AppliedAlias = $alias
    $backend = if ($BackendPath) { $BackendPath } else { Get-BackendProcessPath }
    $verb = if ($Scope -eq 'All') { 'ApplyAll' } else { 'ApplyDocker' }
    Write-Output "# docker-lan-guard -Apply -Scope $Scope on '$alias', program $backend"
    if ($Scope -eq 'All') { Write-Output $script:ScopeAllWarning }
    $rules = @(Get-LiveRules)
    $result = Get-ApplyPlan -Verb $verb -Alias $alias -Backend $backend -Rules $rules
    foreach ($a in $result.Actions) { Invoke-GuardAction $a $result.RemovedRules }
    if (@($result.Actions | Where-Object { $_.Kind -eq 'New' }).Count -eq 0) {
        Write-Output '# block rules already present with the right shape (unchanged)'
    }
    Write-Output "OK  applied. Read back with: docker-lan-guard.ps1 -Check -Stage Block -Scope $Scope"
    exit 0
}

function Invoke-RevertMode {
    Assert-Elevated '-Revert'
    try { Assert-GuardDirTrusted $script:GuardDir }
    catch { Write-Fail "$($_.Exception.Message). Nothing was changed."; exit 1 }
    if (-not (Test-Path -LiteralPath $script:StatePath)) {
        Write-Fail "No $script:StatePath; nothing recorded to revert."
        exit 1
    }
    try {
        Assert-StateOwnerTrusted $script:StatePath
        $state = Read-GuardStateFile $script:StatePath
        $actions = Get-RevertPlan $state
    }
    catch { Write-Fail "$($_.Exception.Message). Nothing was changed."; exit 1 }
    foreach ($a in $actions) { Invoke-GuardAction $a @() }
    $aside = $script:GuardDir + ("\guard-state.reverted-{0}.json" -f [DateTimeOffset]::UtcNow.ToUnixTimeSeconds())
    Move-Item -LiteralPath $script:StatePath -Destination $aside
    Write-Output "OK  reverted; state moved to $aside"
    exit 0
}

function Invoke-CheckMode {
    if (-not $Stage) { Write-Fail '-Check needs -Stage <Log|Block>.'; exit 2 }
    $effectiveScope = if ($Scope) { $Scope } else { 'Docker' }
    $drift = New-Object System.Collections.Generic.List[string]
    $unknown = New-Object System.Collections.Generic.List[string]
    $ok = New-Object System.Collections.Generic.List[string]
    $info = New-Object System.Collections.Generic.List[string]

    if (-not (Test-IsWindowsHost)) {
        Write-Output 'UNKNOWN  -Check reads the Windows Firewall and runs on Windows only.'
        exit 2
    }

    # 1. Logging on, at the guard path, and growing.
    try {
        $lf = Get-LoggingFindings -Profiles @(Get-LiveProfiles -PolicyStore $script:CheckPolicyStore) -Stage $Stage -LogPath $script:LogPath
        foreach ($l in $lf.Drift) { $drift.Add($l) }
        foreach ($l in $lf.Info) { $info.Add($l) }
        foreach ($l in $lf.Unknown) { $unknown.Add($l) }
    }
    catch { $unknown.Add("logging: profiles not readable ($($_.Exception.Message))") }

    if ($drift.Count -eq 0) {
        try {
            if (-not (Test-Path -LiteralPath $script:LogPath)) {
                $unknown.Add("logging: $script:LogPath absent; growth not observable")
            }
            else {
                $item = Get-Item -LiteralPath $script:LogPath
                $len0 = $item.Length; $mt0 = $item.LastWriteTimeUtc
                $grew = (([DateTime]::UtcNow - $mt0).TotalSeconds -le 120)
                $deadline = [DateTime]::UtcNow.AddSeconds(120)
                while (-not $grew -and [DateTime]::UtcNow -lt $deadline) {
                    Start-Sleep -Seconds 10
                    $item = Get-Item -LiteralPath $script:LogPath
                    if ($item.Length -ne $len0 -or $item.LastWriteTimeUtc -ne $mt0) { $grew = $true }
                }
                if ($grew) { $ok.Add("logging: on, $script:LogPath growing") }
                else { $unknown.Add("logging: $script:LogPath did not grow within 120 s (UNKNOWN, not 'logging off')") }
            }
        }
        catch { $unknown.Add("logging: log not readable ($($_.Exception.Message))") }
    }

    $alias = $null
    if ($Stage -eq 'Block') {
        $savedAlias = $null
        if (-not $InterfaceAlias) {
            # The saved alias is trusted only from a state file that passes the
            # owner check -Revert applies; otherwise the route decides.
            try {
                Assert-StateOwnerTrusted $script:StatePath
                $st = Read-GuardStateFile $script:StatePath
                if ($null -ne $st) { $savedAlias = Get-Prop $st 'interface_alias' }
            }
            catch { $info.Add("state: saved interface not used ($($_.Exception.Message)); falling back to the default route") }
        }
        $route = $null
        if (-not $InterfaceAlias -and -not $savedAlias) {
            try { $route = Get-DefaultRouteAlias } catch { $unknown.Add("route: default-route interface not readable ($($_.Exception.Message))") }
        }
        $ra = Resolve-CheckAlias -Explicit $InterfaceAlias -Saved $savedAlias -DefaultRoute $route
        $alias = $ra.Alias
        if ($alias) { $info.Add("interface: '$alias' (from $($ra.Source))") }
        $backend = $null
        try { $backend = Get-BackendProcessPath } catch { $unknown.Add("program: $($_.Exception.Message)") }
        $rules = $null
        try { $rules = @(Get-LiveRules -PolicyStore $script:CheckPolicyStore) } catch { $unknown.Add("rules: not readable ($($_.Exception.Message))") }
        if ($null -ne $rules) {
            $bf = Get-BlockFindings -Rules $rules -Alias $alias -Backend $backend -Scope $effectiveScope
            foreach ($l in $bf.Ok) { $ok.Add($l) }
            foreach ($l in $bf.Drift) { $drift.Add($l) }
            foreach ($l in $bf.Info) { $info.Add($l) }
            foreach ($l in $bf.Unknown) { $unknown.Add($l) }
        }
    }

    # Adapters the blocks do not name (stage Block only: at stage Log no
    # block is expected yet).
    if ($Stage -eq 'Block') {
        try {
            $reader = {
                param($ifIndex)
                $errs = $null
                $a = @(Get-NetIPAddress -InterfaceIndex $ifIndex -ErrorAction SilentlyContinue -ErrorVariable errs | ForEach-Object { "$($_.IPAddress)" })
                @{ Addresses = $a; Errors = @($errs) }
            }
            $records = @(Get-AdapterRecords -Adapters @(Get-NetAdapter -ErrorAction Stop) -ReadAddresses $reader)
            $af = Get-AdapterFindings -Adapters @($records) -Guarded $alias -LanCidrs $LanCidrs
            foreach ($l in @($af.Drift)) { $drift.Add($l) }
            foreach ($l in @($af.Unknown)) { $unknown.Add($l) }
        }
        catch { $unknown.Add("adapters: not readable ($($_.Exception.Message))") }
    }

    foreach ($l in $ok) { Write-Output "OK       $l" }
    foreach ($l in $info) { Write-Output "INFO     $l" }
    foreach ($l in $drift) { Write-Output "DRIFT    $l" }
    foreach ($l in $unknown) { Write-Output "UNKNOWN  $l" }
    $v = Get-CheckVerdict -DriftCount $drift.Count -UnknownCount $unknown.Count
    Write-Output "VERDICT  $($v.Verdict) (stage $Stage, scope $effectiveScope)"
    exit $v.Exit
}

# --- Dispatch -------------------------------------------------------------------

# Dot-sourced (". ./docker-lan-guard.ps1"): define the functions and stop.
if ($MyInvocation.InvocationName -eq '.') { return }

$verbCount = @($Check, $Apply, $Revert, [bool]$Plan | Where-Object { $_ }).Count
if ($verbCount -ne 1) {
    Write-Fail 'Name exactly one verb: -Check, -Apply, -Revert or -Plan. See the header for usage.'
    exit 2
}
try { Assert-CidrList $LanCidrs '-LanCidrs' }
catch { Write-Fail $_.Exception.Message; exit 2 }
if ($Plan) { Invoke-PlanMode }
if ($Check) { Invoke-CheckMode }
if ($Apply) { Invoke-ApplyMode }
if ($Revert) { Invoke-RevertMode }
