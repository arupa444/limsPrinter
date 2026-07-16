<#
    Per-print registration prompt
    ==============================
    Shows a small dialog asking for the registration number for ONE print job and
    writes it (JSON {"id": ...}) to -OutFile. It is launched automatically by
    upload.py INTO the interactive user's session (via CreateProcessAsUser) each
    time you print, so you can tag every document as it goes out.

    Not meant to be run by hand (upload.py passes the args). "Skip" / closing the
    window writes nothing, so the print just goes out without a number.

      -OutFile  path the number is written to (upload.py reads + deletes it)
      -DocName  the document name, shown for context
#>
param(
    [Parameter(Mandatory = $true)][string]$OutFile,
    [string]$DocName = ''
)

try {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing

    $form = New-Object System.Windows.Forms.Form
    $form.Text = 'Registration number'
    $form.Size = New-Object System.Drawing.Size(470, 215)
    $form.StartPosition = 'CenterScreen'
    $form.FormBorderStyle = 'FixedDialog'
    $form.MaximizeBox = $false; $form.MinimizeBox = $false
    $form.TopMost = $true

    $lbl = New-Object System.Windows.Forms.Label
    if ($DocName) { $lbl.Text = "Registration number for:`n$DocName" }
    else { $lbl.Text = 'Registration number for this print:' }
    $lbl.Location = New-Object System.Drawing.Point(15, 12)
    $lbl.Size = New-Object System.Drawing.Size(430, 40)
    $form.Controls.Add($lbl)

    $txt = New-Object System.Windows.Forms.TextBox
    $txt.Location = New-Object System.Drawing.Point(15, 58)
    $txt.Size = New-Object System.Drawing.Size(300, 25)
    $form.Controls.Add($txt)

    $btnGen = New-Object System.Windows.Forms.Button
    $btnGen.Text = 'New UUID'
    $btnGen.Location = New-Object System.Drawing.Point(325, 57)
    $btnGen.Size = New-Object System.Drawing.Size(115, 26)
    $btnGen.Add_Click({ $txt.Text = [guid]::NewGuid().ToString() })
    $form.Controls.Add($btnGen)

    $btnOk = New-Object System.Windows.Forms.Button
    $btnOk.Text = 'Attach && print'
    $btnOk.Location = New-Object System.Drawing.Point(120, 115)
    $btnOk.Size = New-Object System.Drawing.Size(125, 30)
    $btnOk.Add_Click({
        $val = $txt.Text.Trim()
        $json = (@{ id = $val } | ConvertTo-Json -Compress)
        [System.IO.File]::WriteAllText($OutFile, $json, (New-Object System.Text.UTF8Encoding($false)))
        $form.Close()
    })
    $form.Controls.Add($btnOk)
    $form.AcceptButton = $btnOk

    $btnSkip = New-Object System.Windows.Forms.Button
    $btnSkip.Text = 'Skip'
    $btnSkip.Location = New-Object System.Drawing.Point(255, 115)
    $btnSkip.Size = New-Object System.Drawing.Size(90, 30)
    $btnSkip.Add_Click({ $form.Close() })   # writes nothing -> no number attached
    $form.Controls.Add($btnSkip)

    [void]$form.ShowDialog()
} catch {
    # Never let a UI error matter (upload.py treats "no file" as "no number"), but
    # record it next to OutFile so the failure is diagnosable.
    try {
        [System.IO.File]::WriteAllText(
            "$OutFile.err",
            ("prompt-id.ps1 error: " + $_.Exception.Message + "`n" + $_.ScriptStackTrace),
            (New-Object System.Text.UTF8Encoding($false)))
    } catch { }
}
