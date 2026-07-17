<#
    Set Print ID
    ============
    A tiny helper the person running it (a NORMAL user - no admin needed) uses to
    set a registration number / UUID that will be attached to their next print
    job(s). It writes ids\<user>.id under %ProgramData%\VirtualCloudPrinter, which
    the uploader (running as SYSTEM) reads and sends to your URL as its own field.

    Launched by set-id.bat. Runs in the user's own session so the dialog shows.
#>

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$Base   = Join-Path $env:ProgramData 'VirtualCloudPrinter'
$IdsDir = Join-Path $Base 'ids'
$safe   = ($env:USERNAME -replace '[^A-Za-z0-9._-]', '_')
$File   = Join-Path $IdsDir ($safe + '.id')

if (-not (Test-Path $IdsDir)) {
    [System.Windows.Forms.MessageBox]::Show(
        "Virtual Cloud Printer is not installed yet (no ids folder).`nRun install.bat first.",
        "Set Print ID", 'OK', 'Warning') | Out-Null
    return
}

# Load any current value.
$curId = ''; $curTest = ''; $curOnce = $true
if (Test-Path $File) {
    try {
        $obj = Get-Content -Raw $File | ConvertFrom-Json
        $curId = [string]$obj.id
        $curTest = [string]$obj.test
        if ($null -ne $obj.once) { $curOnce = [bool]$obj.once }
    } catch { $curId = (Get-Content -Raw $File).Trim() }
}

# Shared Test dropdown: central hub first (ids\hub.json points at it), then the
# locally cached copy. This runs in the USER session, so it also refreshes the
# cache on a successful fetch (upload.py runs as SYSTEM and must NOT write ids\).
$tests = @()
$cacheFile = Join-Path $IdsDir 'tests-cache.json'
$hubFile = Join-Path $IdsDir 'hub.json'
if (Test-Path $hubFile) {
    try {
        $hub = (Get-Content -Raw $hubFile | ConvertFrom-Json).hub_base_url
        if ($hub) {
            $resp = Invoke-RestMethod -Uri ($hub.TrimEnd('/') + '/tests') -TimeoutSec 2
            if ($resp.tests) { $tests = @($resp.tests) }
        }
    } catch { }
}
# Cache ONLY a non-empty result (a transient empty/200 must not wipe a good
# cache), and fall back to the cache whenever the live fetch yielded nothing.
if ($tests.Count -gt 0) {
    try {
        $json = (@{ tests = $tests } | ConvertTo-Json -Compress)
        [System.IO.File]::WriteAllText($cacheFile, $json, (New-Object System.Text.UTF8Encoding($false)))
    } catch { }
}
if ($tests.Count -eq 0 -and (Test-Path $cacheFile)) {
    try {
        $obj = Get-Content -Raw $cacheFile | ConvertFrom-Json
        if ($obj.tests) { $tests = @($obj.tests) }
    } catch { }
}
$OTHER = 'Other...'

# --- build the form ---
$form = New-Object System.Windows.Forms.Form
$form.Text = 'Set Print ID'
$form.Size = New-Object System.Drawing.Size(460, 330)
$form.StartPosition = 'CenterScreen'
$form.FormBorderStyle = 'FixedDialog'
$form.MaximizeBox = $false; $form.MinimizeBox = $false

$lbl = New-Object System.Windows.Forms.Label
$lbl.Text = "Test + registration number to attach to your next print(s):"
$lbl.Location = New-Object System.Drawing.Point(15, 15)
$lbl.Size = New-Object System.Drawing.Size(420, 20)
$form.Controls.Add($lbl)

$lblTest = New-Object System.Windows.Forms.Label
$lblTest.Text = 'Test:'
$lblTest.Location = New-Object System.Drawing.Point(15, 45)
$lblTest.Size = New-Object System.Drawing.Size(100, 20)
$form.Controls.Add($lblTest)

$cmb = New-Object System.Windows.Forms.ComboBox
$cmb.DropDownStyle = 'DropDownList'
$cmb.Location = New-Object System.Drawing.Point(120, 42)
$cmb.Size = New-Object System.Drawing.Size(310, 25)
foreach ($t in $tests) { [void]$cmb.Items.Add([string]$t) }
[void]$cmb.Items.Add($OTHER)
if ($curTest -and $cmb.Items.Contains($curTest)) { $cmb.SelectedItem = $curTest }
$form.Controls.Add($cmb)

$txtOther = New-Object System.Windows.Forms.TextBox
$txtOther.Location = New-Object System.Drawing.Point(120, 71)
$txtOther.Size = New-Object System.Drawing.Size(310, 25)
$txtOther.Visible = $false
$form.Controls.Add($txtOther)
$cmb.Add_SelectedIndexChanged({
    $txtOther.Visible = ($cmb.SelectedItem -eq $OTHER)
    if ($txtOther.Visible) { $txtOther.Focus() }
})

$lblReg = New-Object System.Windows.Forms.Label
$lblReg.Text = 'Reg. number:'
$lblReg.Location = New-Object System.Drawing.Point(15, 108)
$lblReg.Size = New-Object System.Drawing.Size(100, 20)
$form.Controls.Add($lblReg)

$txt = New-Object System.Windows.Forms.TextBox
$txt.Location = New-Object System.Drawing.Point(120, 105)
$txt.Size = New-Object System.Drawing.Size(195, 25)
$txt.Text = $curId
$form.Controls.Add($txt)

$btnGen = New-Object System.Windows.Forms.Button
$btnGen.Text = 'New UUID'
$btnGen.Location = New-Object System.Drawing.Point(325, 104)
$btnGen.Size = New-Object System.Drawing.Size(105, 26)
$btnGen.Add_Click({ $txt.Text = [guid]::NewGuid().ToString() })
$form.Controls.Add($btnGen)

$chk = New-Object System.Windows.Forms.CheckBox
$chk.Text = 'Apply to the next print only (otherwise keep until I change it)'
$chk.Location = New-Object System.Drawing.Point(15, 143)
$chk.Size = New-Object System.Drawing.Size(420, 22)
$chk.Checked = $curOnce
$form.Controls.Add($chk)

$status = New-Object System.Windows.Forms.Label
$status.Location = New-Object System.Drawing.Point(15, 173)
$status.Size = New-Object System.Drawing.Size(420, 20)
$status.ForeColor = [System.Drawing.Color]::DimGray
if ($curId -or $curTest) { $status.Text = "Current: $curId  $curTest" } else { $status.Text = "Nothing currently set." }
$form.Controls.Add($status)

$btnSave = New-Object System.Windows.Forms.Button
$btnSave.Text = 'Save'
$btnSave.Location = New-Object System.Drawing.Point(120, 225)
$btnSave.Size = New-Object System.Drawing.Size(90, 30)
$btnSave.Add_Click({
    $val = $txt.Text.Trim()
    $test = ''
    if ($cmb.SelectedItem) {
        if ($cmb.SelectedItem -eq $OTHER) { $test = $txtOther.Text.Trim() }
        else { $test = [string]$cmb.SelectedItem }
    }
    if (-not $val -and -not $test) {
        [System.Windows.Forms.MessageBox]::Show("Enter an ID and/or pick a Test, or click Clear.", "Set Print ID", 'OK', 'Information') | Out-Null
        return
    }
    $json = (@{ id = $val; test = $test; once = [bool]$chk.Checked } | ConvertTo-Json -Compress)
    [System.IO.File]::WriteAllText($File, $json, (New-Object System.Text.UTF8Encoding($false)))
    $mode = if ($chk.Checked) { "next print only" } else { "until you change it" }
    [System.Windows.Forms.MessageBox]::Show("Saved: $val  $test`n($mode)`n`nNow print your document.", "Set Print ID", 'OK', 'Information') | Out-Null
    $form.Close()
})
$form.Controls.Add($btnSave)

$btnClear = New-Object System.Windows.Forms.Button
$btnClear.Text = 'Clear'
$btnClear.Location = New-Object System.Drawing.Point(220, 225)
$btnClear.Size = New-Object System.Drawing.Size(90, 30)
$btnClear.Add_Click({
    if (Test-Path $File) { Remove-Item $File -Force -ErrorAction SilentlyContinue }
    [System.Windows.Forms.MessageBox]::Show("Cleared. No ID will be attached.", "Set Print ID", 'OK', 'Information') | Out-Null
    $form.Close()
})
$form.Controls.Add($btnClear)

$btnCancel = New-Object System.Windows.Forms.Button
$btnCancel.Text = 'Cancel'
$btnCancel.Location = New-Object System.Drawing.Point(320, 225)
$btnCancel.Size = New-Object System.Drawing.Size(90, 30)
$btnCancel.Add_Click({ $form.Close() })
$form.Controls.Add($btnCancel)

$form.AcceptButton = $btnSave
$form.Topmost = $true
[void]$form.ShowDialog()
