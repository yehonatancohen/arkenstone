# Weekly GEO site update (owner decision 2026-12-19: fully automatic, no approval step).
# Wednesday 11:00 (after the 10:00 daily round): build the fan-out report, then Claude (subscription, claude -p)
# applies at most 3 small changes to tachles-mashkanta.co.il, pushes (push to master deploys), and records each
# change in page_map.yaml manual_changes so the daily monitor measures it over 8 days.
# Registered as the Windows task "Arkenstone weekly site". Run by hand: powershell -File scripts\weekly_site.ps1
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
$site = 'C:\Users\User\Documents\Bots\tachles-mashkanta\mortgage-website'
$content = 'C:\Users\User\Documents\Bots\tachles-mashkanta\content-admin\tachles-content'
Set-Location $root
$env:PYTHONIOENCODING = 'utf-8'
Remove-Item Env:ANTHROPIC_API_KEY -ErrorAction SilentlyContinue   # subscription only, never an API key
New-Item -ItemType Directory -Force "$root\data\logs" | Out-Null
$stamp = Get-Date -Format yyyy-MM-dd
$log = "$root\data\logs\weekly-site-$stamp.log"
function Log($m) { "$(Get-Date -Format 'HH:mm:ss') $m" | Out-File -Append -Encoding utf8 $log }

# Unattended Claude login and Telegram, both from the content repo's .env (never printed).
$envFile = Get-Content "$content\.env"
$cc = $envFile | Where-Object { $_ -like 'CLAUDE_CODE_OAUTH_TOKEN=*' } | Select-Object -First 1
if ($cc) { $env:CLAUDE_CODE_OAUTH_TOKEN = $cc.Substring('CLAUDE_CODE_OAUTH_TOKEN='.Length).Trim() }
$tok = $envFile | Where-Object { $_ -like 'TACHLES_INTAKE_TOKEN=*' } | Select-Object -First 1
if ($tok) { $env:TACHLES_INTAKE_TOKEN = $tok.Substring('TACHLES_INTAKE_TOKEN='.Length).Trim() }
$env:TACHLES_SERVER_URL = 'https://social.tachles-mashkanta.co.il'
function Notify($text) { Push-Location $content; & node server/client.mjs notify $text 2>&1 | Out-Null; Pop-Location }

Log 'weekly site start'
$report = (& "$root\.venv\Scripts\python.exe" "$root\scripts\fanout_report.py" --project tachles-mashkanta 2>&1 | Select-Object -Last 1)
Log "report: $report"
if (-not (Test-Path $report)) { Log 'no report, stopping'; Notify '❌ עדכון האתר השבועי לא רץ: דוח החיפושים לא נוצר.'; exit 1 }

$summary = "$root\projects\tachles-mashkanta\findings\site-changes-$stamp.md"
$prompt = @"
You are running the weekly GEO update for tachles-mashkanta.co.il, unattended. The owner approved shipping without asking.
Read, in this order: $site\..\CLAUDE.md, $site\..\BRAND-VOICE.md, the fan-out report $report, and $root\projects\tachles-mashkanta\page_map.yaml.
The report shows what ChatGPT searches for each question, which recurring words our page lacks, and our Google position for similar searches.

Choose at most 3 changes, highest page_map value first, each on a different page. Never touch a page listed as LOCKED or changed in page_map.yaml manual_changes in the last 8 days.
Allowed changes: title, meta description, H1, the first paragraph, an FAQ entry, an internal link, or one new /questions/ page when an intent has no page. Work the recurring search words in naturally, in natural Hebrew per BRAND-VOICE.md (English only on /en/ pages). Do not stuff keywords, do not change calculators or the engine, and do not invent numbers: any number comes from the data files or the engine. No personal advice, no promised savings, never name or attack a bank.
If no change is clearly worth making, make none and say why.

In $site: run npx vitest run, npm run build and npm run seo-check; all must pass. Commit with a clear message ending with the line 'Co-Authored-By: Claude <noreply@anthropic.com>' and git push origin master (this deploys).
Then append one entry per change to manual_changes in $root\projects\tachles-mashkanta\page_map.yaml (id manual-$stamp-<slug>, page, shippedAt with the push time, description in Hebrew) and commit it in $root.
Finally write $summary in Hebrew: what changed, on which page, which searches it targets, and what was skipped and why.
"@
$out = "$root\data\logs\weekly-site-$stamp.claude.log"
$claude = "$env:USERPROFILE\.local\bin\claude.exe"
if (-not (Test-Path $claude)) { $claude = 'claude' }
$tools = 'Bash(npm:*) Bash(npx:*) Bash(git:*) Bash(node:*) Read Write Edit Glob Grep'
$promptFile = "$root\data\logs\weekly-site-$stamp.prompt.txt"
[IO.File]::WriteAllText($promptFile, $prompt, (New-Object Text.UTF8Encoding $false))   # claude -p reads the prompt from stdin
Set-Location $site
$argList = @('-p', '--permission-mode', 'acceptEdits', '--allowedTools', "`"$tools`"", '--add-dir', "`"$root`"", '--add-dir', "`"$site\..`"")
Log 'claude started'
$p = Start-Process -FilePath $claude -ArgumentList $argList -RedirectStandardInput $promptFile -RedirectStandardOutput $out -RedirectStandardError "$out.err" -NoNewWindow -PassThru
$null = $p.Handle
if (-not $p.WaitForExit(75 * 60 * 1000)) {
    & taskkill /PID $p.Id /T /F 2>&1 | Out-Null
    Log 'timeout after 75 minutes'
    Notify '⏱️ עדכון האתר השבועי נעצר אחרי 75 דקות. בדקו את הלוג ב-Arkenstone.'
    exit 1
}
Log "claude exit $($p.ExitCode)"
if (Test-Path $summary) {
    $text = (Get-Content $summary -Raw -Encoding utf8)
    if ($text.Length -gt 3500) { $text = $text.Substring(0, 3500) + '…' }
    Notify "🌐 עדכון האתר השבועי (GEO):`n$text"
} else {
    Notify "❌ עדכון האתר השבועי הסתיים בלי סיכום (קוד $($p.ExitCode)). הלוג: $out"
}
Log 'weekly site end'
