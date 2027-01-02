# SPDX-License-Identifier: GPL-3.0-or-later
# PaperPlane's development environment on Windows: tools/dev, in a WSL distro of its own with Docker inside it.
# Windows itself gets nothing but WSL. docs/development.md describes it.
#
#   dev.ps1 setup [--yes] [--branch NAME] [--repo URL] [--menu-repo URL]
#                        makes the distro and clones both repositories into it; again, it finishes what is missing
#   dev.ps1 remove       deletes the distro and everything in it
#   dev.ps1 COMMAND ...  tools/dev COMMAND ... in the distro: check, build, test, emulate, push, shell, run, clean
#
# Run it as: powershell -ExecutionPolicy Bypass -File tools\dev.ps1 setup
# Environment: PP_WSL_DISTRO, the distro's name (default PaperPlane); JOBS and tools/dev's other settings are passed on.
#
# For Windows PowerShell 5.1. No param(): arguments such as --undo and -j go to tools/dev as they are. Scripts reach the
# distro as base64, as 5.1 changes quotes and line ends on the way to a program.

$ErrorActionPreference = 'Stop'
$env:WSL_UTF8 = '1'
$Distro = if ($env:PP_WSL_DISTRO) { $env:PP_WSL_DISTRO } else { 'PaperPlane' }
$Base = 'Ubuntu-26.04'
$MinWsl = [version]'2.4.4'
$DiskGB = 30
$Marker = '/etc/paperplane-dev-distro'

function Stop-Dev([string]$Text) {
    [Console]::Error.WriteLine("dev.ps1: $Text")
    exit 1
}

function Show-Usage {
    Get-Content -LiteralPath $PSCommandPath | Select-Object -Skip 1 -First 14 | ForEach-Object { $_ -replace '^# ?', '' }
    exit 2
}

function Confirm-Step([string]$Question) {
    if ($script:Yes) { return }
    $answer = Read-Host "$Question [y/N]"
    if ($answer -notin 'y', 'Y', 'yes') { Stop-Dev 'stopped; nothing more was changed' }
}

# wsl.exe's lines, without the error records 5.1 makes of a program's stderr. Its input is empty, so that it does not
# take an answer meant for a question of this script.
function Get-Wsl([string[]]$Arguments) {
    if (-not (Get-Command wsl.exe -ErrorAction SilentlyContinue)) { $script:WslExit = 1; return }
    $ErrorActionPreference = 'Continue'
    $lines = $null | & wsl.exe @Arguments 2>$null
    $script:WslExit = $LASTEXITCODE
    $lines | ForEach-Object { "$_".Trim() } | Where-Object { $_ }
}

function Assert-Wsl {
    $null = Get-Wsl @('--version')
    if ($script:WslExit -ne 0) { Stop-Dev 'WSL 2 is not installed, or too old; run: dev.ps1 setup' }
}

function Get-Distros { @(Get-Wsl @('--list', '--quiet')) }

function Get-DefaultDistro {
    $keys = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss'
    $id = (Get-ItemProperty $keys -ErrorAction SilentlyContinue).DefaultDistribution
    if ($id) { (Get-ItemProperty "$keys\$id" -ErrorAction SilentlyContinue).DistributionName }
}

function Invoke-InDistro([string]$User, [string]$Script) {
    $bytes = [Text.Encoding]::UTF8.GetBytes($Script.Replace("`r", ''))
    $code = [Convert]::ToBase64String($bytes)
    $ErrorActionPreference = 'Continue'
    & wsl.exe -d $Distro -u $User --cd / --exec sh -c "echo $code | base64 -d > /tmp/pp-setup.sh; sh /tmp/pp-setup.sh </dev/null; r=`$?; rm -f /tmp/pp-setup.sh; exit `$r"
    if ($LASTEXITCODE -ne 0) { Stop-Dev "a step in the distro failed (exit $LASTEXITCODE); run setup again to go on" }
}

# Setup only touches a distro it made.
function Test-Ours {
    $null = Get-Wsl @('-d', $Distro, '-u', 'root', '--cd', '/', '--exec', 'test', '-e', $Marker)
    $script:WslExit -eq 0
}

function Get-FreeGB {
    [math]::Floor((Get-PSDrive -Name $env:SystemDrive.Substring(0, 1)).Free / 1GB)
}

function Install-Wsl {
    if (-not (Get-Command wsl.exe -ErrorAction SilentlyContinue)) {
        Stop-Dev 'this Windows has no wsl.exe; update Windows, or see https://learn.microsoft.com/windows/wsl/install-manual'
    }
    # With a hypervisor running, Windows may report the processor's own setting as off.
    if ($env:PROCESSOR_ARCHITECTURE -eq 'AMD64' -and
        (Get-CimInstance Win32_ComputerSystem).HypervisorPresent -eq $false -and
        @(Get-CimInstance Win32_Processor)[0].VirtualizationFirmwareEnabled -eq $false) {
        Stop-Dev 'virtualization is off, which WSL 2 needs: turn it on in the firmware (Intel VT-x, AMD SVM), then run setup again'
    }
    $text = (Get-Wsl @('--version')) -join ' '
    if ($script:WslExit -eq 0 -and $text -match '(\d+\.\d+\.\d+)') {
        if ([version]$Matches[1] -ge $MinWsl) { return }
        Write-Host "WSL $($Matches[1]) is too old: $MinWsl or later is needed."
        Confirm-Step 'Update WSL? Running distros are stopped.'
        & wsl.exe --update
        if ($LASTEXITCODE -ne 0) { Stop-Dev 'wsl --update failed' }
        return
    }
    Write-Host 'WSL 2 is not installed. It is the only thing this script adds to Windows; it needs an administrator'
    Write-Host 'and usually a restart.'
    Confirm-Step 'Install WSL 2 (wsl --install --no-distribution)?'
    $p = Start-Process wsl.exe -ArgumentList '--install', '--no-distribution' -Verb RunAs -Wait -PassThru
    if ($p.ExitCode -ne 0) { Stop-Dev "wsl --install failed (exit $($p.ExitCode)); is virtualization on in the firmware?" }
    Write-Host 'WSL is installed. Restart Windows, then run setup again.'
    exit 0
}

# As root. All distros share one network and one firewall, and a Docker daemon that starts deletes the rules of another
# distro's, whose containers then reach nothing. So this one writes no firewall rules: paperplane-net gives it a bridge
# of its own, and the three rules that bridge needs, beside whatever is there. systemd-binfmt is off: all distros share
# one kernel, and that service clears the kernel's list of emulated programs, everyone's, each time a distro starts or
# stops.
$Provision = @'
set -eu
export DEBIAN_FRONTEND=noninteractive
cat >/etc/wsl.conf <<EOF
[boot]
systemd=true
[user]
default=@USER@
[interop]
appendWindowsPath=false
EOF
mkdir -p /etc/docker /etc/systemd/system/docker.service.d
cat >/etc/docker/daemon.json <<EOF
{"bridge": "ppdev0", "iptables": false, "ip6tables": false}
EOF
cat >/usr/local/sbin/paperplane-net <<'EOF'
#!/bin/sh
# paperplane-net up|down: the bridge of this distro's Docker and its firewall rules
rule() {
    table=$1 chain=$2; shift 2
    if [ "$way" = up ]; then
        iptables -w -t "$table" -C "$chain" "$@" 2>/dev/null || iptables -w -t "$table" -I "$chain" "$@"
    else
        iptables -w -t "$table" -D "$chain" "$@" 2>/dev/null || :
    fi
}
set -e
way=$1
if [ "$way" = up ]; then
    ip link add ppdev0 type bridge 2>/dev/null || :
    ip addr replace 172.29.213.1/24 dev ppdev0
    ip link set ppdev0 up
fi
rule filter FORWARD -i ppdev0 -j ACCEPT
rule filter FORWARD -o ppdev0 -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
rule nat POSTROUTING -s 172.29.213.0/24 ! -o ppdev0 -j MASQUERADE
[ "$way" = up ] || ip link del ppdev0 2>/dev/null || :
EOF
chmod 755 /usr/local/sbin/paperplane-net
cat >/etc/systemd/system/docker.service.d/paperplane.conf <<EOF
[Service]
ExecStartPre=/usr/local/sbin/paperplane-net up
EOF
# After its settings, as the package starts Docker at once.
echo "== packages: docker, git"
apt-get update -qq
apt-get install -y -qq docker.io docker-buildx git ca-certificates iproute2 iptables >/dev/null
id -u @USER@ >/dev/null 2>&1 || useradd -m -s /bin/bash @USER@
usermod -aG docker @USER@
ln -sfn /dev/null /etc/systemd/system/systemd-binfmt.service
systemctl enable docker.service >/dev/null 2>&1
'@

$Clone = @'
set -eu
mkdir -p "$HOME/src"
cd "$HOME/src"
[ -d paperplane/.git ] || git clone @BRANCH@ '@REPO@' paperplane
[ -d paperplane-menu/.git ] || git clone '@MENU@' paperplane-menu
'@

function Invoke-Setup([string[]]$Options) {
    $branch = ''
    $repo = 'https://github.com/PaperPlaneOS/paperplane.git'
    $menu = 'https://github.com/PaperPlaneOS/paperplane-menu.git'
    for ($i = 0; $i -lt $Options.Count; $i++) {
        switch -CaseSensitive ($Options[$i]) {
            '--yes' { $script:Yes = $true }
            '--branch' { $i++; $branch = "$($Options[$i])" }
            '--repo' { $i++; $repo = "$($Options[$i])" }
            '--menu-repo' { $i++; $menu = "$($Options[$i])" }
            default { Show-Usage }
        }
    }
    foreach ($value in $branch, $repo, $menu) {
        if ($value -match "['\s]") { Stop-Dev "not a usable branch or address: $value" }
    }
    if ($Distro -notmatch '^[A-Za-z0-9._-]+$') { Stop-Dev "PP_WSL_DISTRO: letters, digits, . _ - only: $Distro" }
    Install-Wsl

    if ((Get-Distros) -contains $Distro) {
        if (-not (Test-Ours)) {
            Stop-Dev "a WSL distro named $Distro exists and is not this script's; choose another name in PP_WSL_DISTRO"
        }
        Write-Host "== the distro $Distro exists: finishing its setup"
    } else {
        $free = Get-FreeGB
        if ($free -lt $DiskGB) { Stop-Dev "$DiskGB GB of free disk are needed for a first build; $env:SystemDrive has $free GB" }
        Write-Host "This makes a WSL distro named $Distro ($Base with Docker), apart from your other distros."
        Write-Host '"dev.ps1 remove" deletes it. Its first start clears arm64 emulation in every running distro, once: let any'
        Write-Host 'arm64 build in another distro end first.'
        Confirm-Step 'Go on?'
        $default = Get-DefaultDistro
        & wsl.exe --install -d $Base --name $Distro --no-launch
        if ($LASTEXITCODE -ne 0) { Stop-Dev "wsl --install -d $Base failed" }
        if ($default -and (Get-DefaultDistro) -ne $default) { & wsl.exe --set-default $default | Out-Null }
        Invoke-InDistro 'root' "echo made by tools/dev.ps1 >$Marker"
    }

    # The user has the Windows user's name: the repository's tests look for the local name in the files.
    $user = ($env:USERNAME.ToLowerInvariant() -replace '[^a-z0-9]', '') -replace '^[0-9]+', ''
    if ($user.Length -gt 30) { $user = $user.Substring(0, 30) }
    if ($user.Length -lt 4) { $user = "wsl$user" }
    Invoke-InDistro 'root' $Provision.Replace('@USER@', $user)
    # The new settings take effect at the distro's next start.
    & wsl.exe --terminate $Distro | Out-Null
    Write-Host '== the repositories'
    $b = if ($branch) { "-b '$branch'" } else { '' }
    Invoke-InDistro $user $Clone.Replace('@BRANCH@', $b).Replace('@REPO@', $repo).Replace('@MENU@', $menu)
    Write-Host '== check'
    Invoke-Dev @('check')
    exit $script:DevExit
}

function Invoke-Remove {
    Assert-Wsl
    if ((Get-Distros) -notcontains $Distro) { Stop-Dev "there is no distro named $Distro" }
    if (-not (Test-Ours)) { Stop-Dev "$Distro was not made by this script: it is left alone" }
    Write-Host "This deletes the WSL distro $Distro with everything in it: both checkouts, built images, caches."
    if ((Read-Host "Type its name to delete it") -cne $Distro) { Stop-Dev 'nothing was deleted' }
    # Its network is the other distros' too, and would stay until WSL stops.
    $null = Get-Wsl @('-d', $Distro, '-u', 'root', '--cd', '/', '--exec', 'sh', '-c',
        'systemctl stop docker.socket docker; /usr/local/sbin/paperplane-net down')
    & wsl.exe --unregister $Distro
    exit $LASTEXITCODE
}

# Runs tools/dev in the distro; its exit status goes to DevExit. Its output is not piped, so it keeps the terminal. The
# distro stays up as long as the command runs.
function Invoke-Dev([string[]]$Arguments) {
    Assert-Wsl
    if ((Get-Distros) -notcontains $Distro) { Stop-Dev "there is no distro named $Distro; run: dev.ps1 setup" }
    $user = @(Get-Wsl @('-d', $Distro, '--cd', '/', '--exec', 'id', '-un'))[0]
    $folder = "/home/$user/src/paperplane"
    if ($Arguments[0] -in 'build', 'test') {
        $others = @(Get-Wsl @('--list', '--running', '--quiet') | Where-Object { $_ -ne $Distro })
        if ($others.Count) {
            Write-Host "note: also running: $($others -join ', '). A distro that starts or stops during a build can break it."
        }
    }
    if ($Arguments[0] -eq 'check') {
        # The distro sees its virtual disk's size, not what Windows has left for it.
        $free = Get-FreeGB
        $word = if ($free -ge $DiskGB) { 'ok     ' } else { "LOW    " }
        Write-Host "  $word  $free GB free on $env:SystemDrive in Windows ($DiskGB GB for a first build)"
    }
    foreach ($name in 'JOBS', 'PP_CROSS', 'PP_OFFLINE', 'PP_NONCOMMERCIAL', 'REPRO', 'PP_PUSH_HOST', 'PP_PUSH_PASSWORD') {
        if ([Environment]::GetEnvironmentVariable($name)) { $env:WSLENV = "$($env:WSLENV):$name/u".TrimStart(':') }
    }
    $ErrorActionPreference = 'Continue'
    # A distro that was idle has just started, and Docker with it: wait for Docker.
    $null = Get-Wsl @('-d', $Distro, '-u', 'root', '--cd', '/', '--exec', 'systemctl', 'start', 'docker')
    & wsl.exe -d $Distro --cd $folder --exec tools/dev @Arguments
    $script:DevExit = $LASTEXITCODE
    if ($script:DevExit -eq 0 -and $Arguments[0] -eq 'build' -and $Arguments -notcontains '--list') {
        Write-Host "In Windows, the built images are under \\wsl.localhost\$Distro$($folder.Replace('/', '\'))\work"
    }
}

$Yes = $false
$DevExit = 1
if ($args.Count -eq 0) { Show-Usage }
$rest = @($args | Select-Object -Skip 1 | ForEach-Object { "$_" })
switch -CaseSensitive ("$($args[0])") {
    'setup' { Invoke-Setup $rest }
    'remove' { if ($rest.Count) { Show-Usage }; Invoke-Remove }
    { $_ -in '-h', '--help', 'help' } { Show-Usage }
    default { Invoke-Dev (@("$($args[0])") + $rest); exit $DevExit }
}
