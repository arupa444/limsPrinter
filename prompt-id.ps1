<#
    Per-print prompt: Test + Registration number
    =============================================
    Shows a small dialog asking for the TEST (shared dropdown from the central
    hub, with an "Other..." free-text option) and the REGISTRATION NUMBER for
    ONE print job, and writes them (JSON {"id": ..., "test": ...}) to -OutFile.
    It is launched automatically by upload.py INTO the interactive user's
    session (via CreateProcessAsUser) each time you print.

    Not meant to be run by hand (upload.py passes the args). "Skip" / closing
    the window writes nothing - the print still goes out and is held as
    "pending" on the hub until someone completes it there.

      -OutFile   path the answers are written to (upload.py reads + deletes it)
      -DocName   the document name, shown for context
      -TestsUrl  hub endpoint returning {"tests": [...]} (may be empty)
      -CacheFile local fallback copy of the test list (may be empty/missing)
#>
param(
    [Parameter(Mandatory = $true)][string]$OutFile,
    [string]$DocName = '',
    [string]$TestsUrl = '',
    [string]$CacheFile = ''
)

try {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing

    # ---- load the shared Test list: hub first (fast timeout), then cache ----
    # This dialog runs in the USER session, so it is what refreshes the local
    # cache on a successful fetch (upload.py runs as SYSTEM and must NOT write
    # into the user-writable ids\ folder).
    $tests = @()
    if ($TestsUrl) {
        try {
            $resp = Invoke-RestMethod -Uri $TestsUrl -TimeoutSec 2
            if ($resp.tests) { $tests = @($resp.tests) }
        } catch { }
    }
    # Cache ONLY a non-empty result (a transient empty/200 must not wipe a good
    # cache), and fall back to the cache whenever the live fetch yielded nothing.
    if ($tests.Count -gt 0 -and $CacheFile) {
        try {
            $json = (@{ tests = $tests } | ConvertTo-Json -Compress)
            [System.IO.File]::WriteAllText($CacheFile, $json, (New-Object System.Text.UTF8Encoding($false)))
        } catch { }
    }
    if ($tests.Count -eq 0 -and $CacheFile -and (Test-Path $CacheFile)) {
        try {
            $obj = Get-Content -Raw $CacheFile | ConvertFrom-Json
            if ($obj.tests) { $tests = @($obj.tests) }
        } catch { }
    }
    $OTHER = 'Other...'

    $form = New-Object System.Windows.Forms.Form
    $form.Text = 'Print details'
    $form.Size = New-Object System.Drawing.Size(470, 305)
    $form.StartPosition = 'CenterScreen'
    $form.FormBorderStyle = 'FixedDialog'
    $form.MaximizeBox = $false; $form.MinimizeBox = $false
    $form.TopMost = $true

    $lbl = New-Object System.Windows.Forms.Label
    if ($DocName) { $lbl.Text = "Details for:`n$DocName" }
    else { $lbl.Text = 'Details for this print:' }
    $lbl.Location = New-Object System.Drawing.Point(15, 12)
    $lbl.Size = New-Object System.Drawing.Size(430, 36)
    $form.Controls.Add($lbl)

    # ---- Test dropdown (+ Other... reveals a textbox) ----
    $lblTest = New-Object System.Windows.Forms.Label
    $lblTest.Text = 'Test:'
    $lblTest.Location = New-Object System.Drawing.Point(15, 56)
    $lblTest.Size = New-Object System.Drawing.Size(120, 20)
    $form.Controls.Add($lblTest)

    $cmb = New-Object System.Windows.Forms.ComboBox
    $cmb.DropDownStyle = 'DropDownList'
    $cmb.Location = New-Object System.Drawing.Point(140, 53)
    $cmb.Size = New-Object System.Drawing.Size(300, 25)
    foreach ($t in $tests) { [void]$cmb.Items.Add([string]$t) }
    [void]$cmb.Items.Add($OTHER)
    $form.Controls.Add($cmb)

    $txtOther = New-Object System.Windows.Forms.TextBox
    $txtOther.Location = New-Object System.Drawing.Point(140, 82)
    $txtOther.Size = New-Object System.Drawing.Size(300, 25)
    $txtOther.Visible = $false
    $form.Controls.Add($txtOther)
    $cmb.Add_SelectedIndexChanged({
        $txtOther.Visible = ($cmb.SelectedItem -eq $OTHER)
        if ($txtOther.Visible) { $txtOther.Focus() }
    })

    # ---- Registration number ----
    $lblReg = New-Object System.Windows.Forms.Label
    $lblReg.Text = 'Registration number:'
    $lblReg.Location = New-Object System.Drawing.Point(15, 118)
    $lblReg.Size = New-Object System.Drawing.Size(120, 20)
    $form.Controls.Add($lblReg)

    $txt = New-Object System.Windows.Forms.TextBox
    $txt.Location = New-Object System.Drawing.Point(140, 115)
    $txt.Size = New-Object System.Drawing.Size(185, 25)
    $form.Controls.Add($txt)

    $btnGen = New-Object System.Windows.Forms.Button
    $btnGen.Text = 'New UUID'
    $btnGen.Location = New-Object System.Drawing.Point(330, 114)
    $btnGen.Size = New-Object System.Drawing.Size(110, 26)
    $btnGen.Add_Click({ $txt.Text = [guid]::NewGuid().ToString() })
    $form.Controls.Add($btnGen)

    $hint = New-Object System.Windows.Forms.Label
    $hint.Text = 'Both fields are needed to reach LIMS directly; if skipped, the document waits on the hub until completed there.'
    $hint.Location = New-Object System.Drawing.Point(15, 152)
    $hint.Size = New-Object System.Drawing.Size(430, 34)
    $hint.ForeColor = [System.Drawing.Color]::DimGray
    $form.Controls.Add($hint)

    $btnOk = New-Object System.Windows.Forms.Button
    $btnOk.Text = 'Attach && print'
    $btnOk.Location = New-Object System.Drawing.Point(120, 205)
    $btnOk.Size = New-Object System.Drawing.Size(125, 30)
    $btnOk.Add_Click({
        $test = ''
        if ($cmb.SelectedItem) {
            if ($cmb.SelectedItem -eq $OTHER) { $test = $txtOther.Text.Trim() }
            else { $test = [string]$cmb.SelectedItem }
        }
        $val = $txt.Text.Trim()
        $json = (@{ id = $val; test = $test } | ConvertTo-Json -Compress)
        [System.IO.File]::WriteAllText($OutFile, $json, (New-Object System.Text.UTF8Encoding($false)))
        $form.Close()
    })
    $form.Controls.Add($btnOk)
    $form.AcceptButton = $btnOk

    $btnSkip = New-Object System.Windows.Forms.Button
    $btnSkip.Text = 'Skip'
    $btnSkip.Location = New-Object System.Drawing.Point(255, 205)
    $btnSkip.Size = New-Object System.Drawing.Size(90, 30)
    $btnSkip.Add_Click({ $form.Close() })   # writes nothing -> pending on the hub
    $form.Controls.Add($btnSkip)

    [void]$form.ShowDialog()
} catch {
    # Never let a UI error matter (upload.py treats "no file" as "no answers"),
    # but record it next to OutFile so the failure is diagnosable.
    try {
        [System.IO.File]::WriteAllText(
            "$OutFile.err",
            ("prompt-id.ps1 error: " + $_.Exception.Message + "`n" + $_.ScriptStackTrace),
            (New-Object System.Text.UTF8Encoding($false)))
    } catch { }
}
