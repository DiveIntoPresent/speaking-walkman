param([string]$WorkingDirectory)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
# The installer invokes Windows PowerShell 5.1. A parent PowerShell 7 process
# can supply incompatible module paths; use only this helper's built-in modules.
$env:PSModulePath = Join-Path $PSHOME 'Modules'

function Test-WebViewRuntime {
    foreach ($hive in @([Microsoft.Win32.RegistryHive]::CurrentUser, [Microsoft.Win32.RegistryHive]::LocalMachine)) {
        $base = [Microsoft.Win32.RegistryKey]::OpenBaseKey($hive, [Microsoft.Win32.RegistryView]::Registry64)
        $subpath = 'Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
        if ($hive -eq [Microsoft.Win32.RegistryHive]::LocalMachine) { $subpath = 'Software\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}' }
        $key = $null
        try {
            $key = $base.OpenSubKey($subpath)
            $value = if ($key) { $key.GetValue('pv') } else { $null }
            if ($value -and $value -ne '0.0.0.0') { return $true }
        } finally {
            if ($key) { $key.Dispose() }
            $base.Dispose()
        }
    }
    return $false
}

try {
    if (Test-WebViewRuntime) { exit 0 }
    $bootstrap = Join-Path $WorkingDirectory 'MicrosoftEdgeWebview2Setup.exe'
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $response = Invoke-WebRequest -UseBasicParsing -Uri 'https://go.microsoft.com/fwlink/p/?LinkId=2124703' -OutFile $bootstrap -PassThru -TimeoutSec 120
    $uri = $response.BaseResponse.ResponseUri
    if ($uri.Scheme -ne 'https' -or ($uri.DnsSafeHost -notmatch '(^|\.)microsoft\.com$' -and $uri.DnsSafeHost -notmatch '(^|\.)msedge\.net$')) { throw 'Unexpected bootstrapper origin' }
    if ((Get-Item -LiteralPath $bootstrap).Length -gt 20MB) { throw 'Unexpected bootstrapper size' }
    $signature = Get-AuthenticodeSignature -LiteralPath $bootstrap
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch '(^|,\s*)O=Microsoft Corporation(,|$)') { throw 'Microsoft signature verification failed' }
    $process = Start-Process -FilePath $bootstrap -ArgumentList '/silent', '/install' -WindowStyle Hidden -PassThru
    if (-not $process.WaitForExit(300000)) { throw 'WebView2 installation timed out' }
    if ($process.ExitCode -notin @(0, 3010) -or -not (Test-WebViewRuntime)) { throw 'WebView2 was not installed' }
    exit 0
} catch {
    Write-Output ('WebView2 component preparation failed: ' + $_.Exception.Message)
    exit 22
}
