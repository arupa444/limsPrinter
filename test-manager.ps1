<#
    Manage Tests
    ============
    Add / remove entries in the SHARED "Test" dropdown that every device's
    print dialog shows. The list lives on the central hub, so a change here is
    visible to all 60 devices from their next print.

    Run by a NORMAL user (no elevation) via test.bat. Adding is open to
    everyone; removing asks for the super-admin password (checked by the hub).
#>

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$Base   = Join-Path $env:ProgramData 'VirtualCloudPrinter'
$IdsDir = Join-Path $Base 'ids'

function Show-Msg($text, $icon = 'Information') {
    [System.Windows.Forms.MessageBox]::Show($text, 'Manage Tests', 'OK', $icon) | Out-Null
}

# The hub address comes from ids\hub.json (written at install).
$hub = ''
$hubFile = Join-Path $IdsDir 'hub.json'
if (Test-Path $hubFile) {
    try { $hub = (Get-Content -Raw $hubFile | ConvertFrom-Json).hub_base_url } catch { }
}
if (-not $hub) {
    Show-Msg "Hub address not found (ids\hub.json missing).`nRe-run install.bat / fix-queue.bat first." 'Warning'
    return
}
$hub = $hub.TrimEnd('/')

function Get-Tests {
    try { return @((Invoke-RestMethod -Uri "$hub/tests" -TimeoutSec 5).tests) }
    catch {
        Show-Msg ("Could not reach the hub at $hub`n(" + $_.Exception.Message + ")") 'Warning'
        return $null
    }
}

$form = New-Object System.Windows.Forms.Form
$form.Text = 'Manage Tests (shared across all devices)'
$form.Size = New-Object System.Drawing.Size(430, 420)
$form.StartPosition = 'CenterScreen'
$form.FormBorderStyle = 'FixedDialog'
$form.MaximizeBox = $false; $form.MinimizeBox = $false

$list = New-Object System.Windows.Forms.ListBox
$list.Location = New-Object System.Drawing.Point(15, 15)
$list.Size = New-Object System.Drawing.Size(385, 240)
$form.Controls.Add($list)

function Refresh-List {
    $tests = Get-Tests
    if ($null -eq $tests) { return }
    $list.Items.Clear()
    foreach ($t in $tests) { [void]$list.Items.Add([string]$t) }
}

$txtNew = New-Object System.Windows.Forms.TextBox
$txtNew.Location = New-Object System.Drawing.Point(15, 270)
$txtNew.Size = New-Object System.Drawing.Size(270, 25)
$form.Controls.Add($txtNew)

$btnAdd = New-Object System.Windows.Forms.Button
$btnAdd.Text = 'Add'
$btnAdd.Location = New-Object System.Drawing.Point(295, 269)
$btnAdd.Size = New-Object System.Drawing.Size(105, 26)
$btnAdd.Add_Click({
    $name = $txtNew.Text.Trim()
    if (-not $name) { return }
    try {
        $body = @{ name = $name } | ConvertTo-Json -Compress
        $null = Invoke-RestMethod -Method Post -Uri "$hub/tests" `
            -ContentType 'application/json' -Body $body -TimeoutSec 5
        $txtNew.Text = ''
        Refresh-List
    } catch { Show-Msg ("Add failed: " + $_.Exception.Message) 'Warning' }
})
$form.Controls.Add($btnAdd)
$form.AcceptButton = $btnAdd

$btnDel = New-Object System.Windows.Forms.Button
$btnDel.Text = 'Remove selected'
$btnDel.Location = New-Object System.Drawing.Point(15, 310)
$btnDel.Size = New-Object System.Drawing.Size(135, 28)
$btnDel.Add_Click({
    $sel = $list.SelectedItem
    if (-not $sel) { return }
    # Removal is gated by the super-admin password (verified by the hub).
    $pwForm = New-Object System.Windows.Forms.Form
    $pwForm.Text = 'Super-admin password'
    $pwForm.Size = New-Object System.Drawing.Size(360, 140)
    $pwForm.StartPosition = 'CenterParent'
    $pwForm.FormBorderStyle = 'FixedDialog'
    $pwBox = New-Object System.Windows.Forms.TextBox
    $pwBox.UseSystemPasswordChar = $true
    $pwBox.Location = New-Object System.Drawing.Point(15, 15)
    $pwBox.Size = New-Object System.Drawing.Size(310, 25)
    $pwForm.Controls.Add($pwBox)
    $pwOk = New-Object System.Windows.Forms.Button
    $pwOk.Text = 'OK'; $pwOk.DialogResult = 'OK'
    $pwOk.Location = New-Object System.Drawing.Point(135, 55)
    $pwForm.Controls.Add($pwOk)
    $pwForm.AcceptButton = $pwOk
    if ($pwForm.ShowDialog() -ne 'OK') { return }
    try {
        # name goes in the query string (not a path segment) so names with '/'
        # can be deleted - matches the hub's DELETE /tests?name= route.
        $enc = [uri]::EscapeDataString([string]$sel)
        $null = Invoke-RestMethod -Method Delete -Uri "$hub/tests?name=$enc" `
            -Headers @{ 'X-Admin-Password' = $pwBox.Text } -TimeoutSec 5
        Refresh-List
    } catch { Show-Msg 'Remove failed (wrong super-admin password?)' 'Warning' }
})
$form.Controls.Add($btnDel)

$btnRefresh = New-Object System.Windows.Forms.Button
$btnRefresh.Text = 'Refresh'
$btnRefresh.Location = New-Object System.Drawing.Point(160, 310)
$btnRefresh.Size = New-Object System.Drawing.Size(100, 28)
$btnRefresh.Add_Click({ Refresh-List })
$form.Controls.Add($btnRefresh)

$btnClose = New-Object System.Windows.Forms.Button
$btnClose.Text = 'Close'
$btnClose.Location = New-Object System.Drawing.Point(300, 310)
$btnClose.Size = New-Object System.Drawing.Size(100, 28)
$btnClose.Add_Click({ $form.Close() })
$form.Controls.Add($btnClose)

Refresh-List
$form.Topmost = $true
[void]$form.ShowDialog()
