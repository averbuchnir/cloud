# Reggie Online: static React deployment and recovery

## Scope, current state, and working directories

Project: `iucc-f4d` (project number `1000435921680`). These are PowerShell 5.1-compatible commands. Use an authenticated `gcloud` installation and Python 3.10+; the helper uses the SDK authentication normally and never reads credential files. Serialize releases: do not deploy from two terminals at once.

```powershell
# Start inside your field-4d/cloud clone.
$CloudRoot = git rev-parse --show-toplevel
if ($LASTEXITCODE -ne 0) { throw 'Open PowerShell inside the cloud clone.' }
$RepoRoot = Join-Path $CloudRoot 'Reggie_Online'
$App = Join-Path $RepoRoot 'Reggie-main'
$BrowserTests = Join-Path $RepoRoot 'playwright_reggie/reggie-main'
$BuildOutput = Join-Path $App 'dist'
Set-Location -LiteralPath $RepoRoot
$Project = 'iucc-f4d'
$Helper = Join-Path $RepoRoot 'deployment_reggie\reggie_release.py'
$LiveBucket = 'field4d-frontend-site-reggie'
$LiveUrl = 'gs://' + $LiveBucket
$BackupBucket = 'field4d-frontend-site-reggie-backup'
$BackupUrl = 'gs://' + $BackupBucket
```

Build the website from `Reggie_Online/Reggie-main` and publish only its `dist/` directory. `frontend_reggie/` contains the historical placeholder. Routine releases follow **Local review and release build**, then **2. Publish a new Reggie version**. Section 1 records one-time infrastructure setup.

| Resource | Verified setting |
|---|---|
| Backend bucket | `frontend-bucket-reggie` resolves to `gs://field4d-frontend-site-reggie` |
| Live storage | `US-CENTRAL1`, Standard, uniform bucket-level access; website index `index.html`; public website objects |
| Backup storage | `gs://field4d-frontend-site-reggie-backup`, same project/region/class; uniform access; public-access prevention **enforced**; no public IAM grants |
| Backup purpose | Labels `site=reggie-online`, `purpose=release-backups`; no website configuration |
| Backup retention | Seven-day soft delete; no retention lock or lifecycle auto-deletion configured. Soft delete is recovery after deletion, not release retention. Keep release snapshots until a separately approved cleanup policy exists. |
| Load balancer | Global IPv4 `34.149.166.145`; URL map `frontend-https`; HTTPS proxy `frontend-https-target-proxy` |
| Host routing | Exact `reggie.field4d.com` -> `reggie-paths` -> `frontend-bucket-reggie`; existing default and `*` -> `allpaths` -> `frontend-bucket` preserved |
| CDN | **Disabled** for Reggie. No CDN invalidation is required for the current deployment. |
| Certificate order at Gate 4 | `field4d-cert`, then `reggie-cert`; preserve any additional certificates on future changes |

The earlier name `gs://reggie-frontend-site-backups` was created before the naming preference changed. It is private and unused. Do not publish or back up there. Its final empty-state verification is recorded in the setup report. No bucket was deleted.

### What Gate 4 proved (historical evidence, not a public Reggie TLS claim)

Evidence directory: `deployment_reggie\gate4-20261121T141755Z`.

- `field4d.com` passed real public HTTPS checks before the change, after routing, and after certificate attachment: validated TLS 1.3, HTTP 200, expected Field4D login heading, loaded logo.
- The proposed map passed five GCP routing tests, and the applied map matched it. The old default, wildcard host rule, and `allpaths` matcher were unchanged.
- Reggie passed real load-balancer routing and content-hash checks for `/`, `/index.html`, and `/logo.png`, using **Field4D TLS/SNI with `Host: reggie.field4d.com`**. The returned files matched the approved placeholder. This does **not** prove valid TLS for `reggie.field4d.com`.
- `field4d-cert` was ACTIVE; `reggie-cert` was PROVISIONING. Public Reggie HTTPS remained pending DNS/certificate provisioning. Gate 5 was not executed.

## Local review and release build

### What goes to GitHub and what goes to the bucket

| Destination | Files and purpose |
|---|---|
| GitHub feature branch and PR | Commit the source files for the change. Include `package.json` and `package-lock.json` when dependencies change. Review `git diff --cached --name-only` before committing. |
| Local machine | `npm ci` recreates `node_modules/` from the lockfile. Keep this directory, local environment files and Playwright reports out of the commit and the upload. |
| GCS website bucket | After the PR is merged and Nir approves publication, build the approved commit with the production settings. Pass `Reggie-main/dist` to the release helper. It uploads the **contents** to the bucket root, with `dist/index.html` becoming `gs://field4d-frontend-site-reggie/index.html`. Keep generated `dist/` out of Git. |

`npm run build` creates local files. Publishing is a separate step. For example, Vite embeds the value of `VITE_FIELD4D_API_BASE` used by the frontend into the generated JavaScript. Anyone who loads the site can read that value. Keep the raw `.env` files on the build machine and private credentials in the server environment. If the production API URL changes, rebuild with the new value and publish the new output; changing a local environment file alone leaves the deployed site unchanged.

### Develop and test before opening the pull request

Use Node.js 22.12+ in the 22.x line, npm and Google Chrome. Obtain the approved local browser settings from Nir for Firebase sign-in, `VITE_FIELD4D_API_BASE` and `VITE_FIELD4D_PERMISSIONS_BASE`. A fresh clone lacks the maintainer's local environment files. Keep local configuration out of Git.

```powershell
Set-Location -LiteralPath $App
npm.cmd ci
if ($LASTEXITCODE -ne 0) { throw 'App dependency installation failed.' }
npm.cmd run dev:app
```

Keep Vite running at `http://localhost:5173`. For changes that need the local alert service, use `npm.cmd run dev` instead and set `ALERT_DELIVERY_MODE=dry_run` for notification testing. In a second PowerShell terminal, repeat the path setup at the top of this guide, then run:

```powershell
Set-Location -LiteralPath $App
npm.cmd run check
if ($LASTEXITCODE -ne 0) { throw 'App checks failed.' }
Set-Location -LiteralPath $BrowserTests
npm.cmd ci
if ($LASTEXITCODE -ne 0) { throw 'Playwright dependency installation failed.' }
npm.cmd test
if ($LASTEXITCODE -ne 0) { throw 'Browser checks failed.' }
npm.cmd run report
```

The default suite checks the sign-in screen in desktop and mobile Chrome viewports. Record passes, failures and skips separately and demonstrate the changed flow. Authenticated fixture cases need a Firebase Auth emulator. The two-site case also needs both local frontends. The legacy email test is opt-in. The interactive `npm.cmd run review:login` expects a separate Field4D frontend at the path in [review.config.mjs](../playwright_reggie/reggie-main/review.config.mjs). Check that path before using this command on a new machine.

Show Nir the local change, test results and files selected for commit. For the first contribution, push the feature branch together and open a PR against `main`. After Nir approves and the PR is merged, prepare the release from the merged commit.

### Build the approved commit for the bucket

Use a clean checkout of the approved merged revision. Confirm the commit and production browser settings before building. Vite embeds `VITE_*` values in the client bundle. Verify the intended Firebase project, API and permissions endpoints and any enabled shared-login origin. Keep developer account defaults, credentials and emulator settings out of the release. The bucket serves static files. Any alert service used in production needs its own reachable endpoint.

```powershell
Set-Location -LiteralPath $App
git rev-parse HEAD
npm.cmd ci
if ($LASTEXITCODE -ne 0) { throw 'Release dependency installation failed.' }
npm.cmd run build
if ($LASTEXITCODE -ne 0) { throw 'Release build failed.' }
npm.cmd run smoke
if ($LASTEXITCODE -ne 0) { throw 'Built asset check failed.' }
if (!(Test-Path -LiteralPath (Join-Path $BuildOutput 'index.html') -PathType Leaf)) { throw 'Build output missing index.html.' }
Set-Location -LiteralPath $RepoRoot
```

Preview the built UI with `npm.cmd run preview` from `Reggie-main` before publishing.

## 1. Deploy a new React site on a new hostname

Reggie is the worked example. Its resources and host rule already exist: **inspect and reuse matching resources, do not rerun creation blindly**. For another site choose its own storage bucket, backend bucket, exact hostname, matcher, certificate, and private backup bucket. The release helper is intentionally fixed to Reggie; adapt and review it for another site.

### Resolve names and verify ownership before copying

```powershell
$Backend = gcloud compute backend-buckets describe frontend-bucket-reggie --project=$Project --format=json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or $Backend.bucketName -ne $LiveBucket) { throw 'Backend target mismatch.' }
$Live = gcloud storage buckets describe $LiveUrl --raw --project=$Project --format=json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or $Live.projectNumber -ne '1000435921680') { throw 'Live bucket ownership mismatch.' }
gcloud storage buckets describe $BackupUrl --raw --project=$Project --format=json
if ($LASTEXITCODE -ne 0) { throw 'Private backup bucket is unavailable.' }
```

A globally unique bucket name and a `--project` argument alone do not prove ownership: check raw `projectNumber`. A 403 is an ownership/access conflict, not evidence that a name is free. Create only after a confirmed 404; stop on unclear purpose or settings.

For an authorized brand-new site, provisioning commands are:

```powershell
# Illustrative one-time operations; these Reggie resources already exist.
gcloud storage buckets create $LiveUrl --location=us-central1 --uniform-bucket-level-access --project=$Project
if ($LASTEXITCODE -ne 0) { throw 'Live bucket creation failed.' }
gcloud storage buckets update $LiveUrl --web-main-page-suffix=index.html --project=$Project
if ($LASTEXITCODE -ne 0) { throw 'Website index configuration failed.' }
gcloud storage buckets add-iam-policy-binding $LiveUrl --member=allUsers --role=roles/storage.objectViewer --project=$Project
if ($LASTEXITCODE -ne 0) { throw 'Public access blocked; stop without changing organization policy.' }
gcloud compute backend-buckets create frontend-bucket-reggie --gcs-bucket-name=field4d-frontend-site-reggie --no-enable-cdn --project=$Project
if ($LASTEXITCODE -ne 0) { throw 'Backend creation failed.' }
```

Provision a separate private backup bucket with Standard storage, uniform access, enforced public-access prevention, and purpose labels; do not copy website ACLs to it. The current bucket has already been provisioned and verified. Reuse the release helper for Reggie's existing populated site. A truly empty new site has no old release to snapshot: initial upload must be an explicitly reviewed bootstrap, assets first and entry point last; subsequent releases must use a verified backup gate. This helper intentionally refuses to snapshot a site without an index.

### Add the exact host rule without replacing existing routing

Capture **fresh** URL-map/proxy state before any routing operation. Gate 4 files explain the successful change but are not safe templates to import over later edits.

```powershell
$ChangeDir = Join-Path $RepoRoot ('deployment_reggie\routing_' + [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ'))
New-Item -ItemType Directory -Path $ChangeDir -ErrorAction Stop | Out-Null
$Before = gcloud compute url-maps describe frontend-https --global --project=$Project --format=json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw 'URL map read failed.' }
$Before | ConvertTo-Json -Depth 100 | Set-Content -LiteralPath (Join-Path $ChangeDir 'url-map-before.json') -Encoding UTF8
$Proxy = gcloud compute target-https-proxies describe frontend-https-target-proxy --global --project=$Project --format=json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw 'Proxy read failed.' }
$Proxy | ConvertTo-Json -Depth 100 | Set-Content -LiteralPath (Join-Path $ChangeDir 'https-proxy-before.json') -Encoding UTF8

# Work on a deep copy; preserve every existing routing field and existing test.
$Proposed = $Before | ConvertTo-Json -Depth 100 | ConvertFrom-Json
foreach ($Key in @('creationTimestamp','fingerprint','id','kind','selfLink','region','status')) {
    $Proposed.PSObject.Properties.Remove($Key)
}
$MainBackend = 'https://www.googleapis.com/compute/v1/projects/iucc-f4d/global/backendBuckets/frontend-bucket'
$ReggieBackend = 'https://www.googleapis.com/compute/v1/projects/iucc-f4d/global/backendBuckets/frontend-bucket-reggie'
if (@($Proposed.hostRules | Where-Object { $_.hosts -contains 'reggie.field4d.com' }).Count -gt 0 -or
    @($Proposed.pathMatchers | Where-Object { $_.name -eq 'reggie-paths' }).Count -gt 0) {
    throw 'Reggie rule/matcher already exists. Verify it and skip this additive change; stop if conflicting.'
}
$Proposed.hostRules = @($Proposed.hostRules) + [pscustomobject]@{hosts=@('reggie.field4d.com');pathMatcher='reggie-paths'}
$Proposed.pathMatchers = @($Proposed.pathMatchers) + [pscustomobject]@{name='reggie-paths';defaultService=$ReggieBackend}
$RoutingTests = @(
    [pscustomobject]@{host='field4d.com';path='/';service=$MainBackend},
    [pscustomobject]@{host='field4d.com';path='/logo.png';service=$MainBackend},
    [pscustomobject]@{host='reggie.field4d.com';path='/';service=$ReggieBackend},
    [pscustomobject]@{host='reggie.field4d.com';path='/logo.png';service=$ReggieBackend},
    [pscustomobject]@{host='unmatched.invalid';path='/';service=$MainBackend}
)
if ($Proposed.PSObject.Properties.Name -contains 'tests') { $Proposed.tests = @($Proposed.tests) + $RoutingTests }
else { $Proposed | Add-Member -NotePropertyName tests -NotePropertyValue $RoutingTests }
$ProposedPath = Join-Path $ChangeDir 'url-map-proposed.json'
$Proposed | ConvertTo-Json -Depth 100 | Set-Content -LiteralPath $ProposedPath -Encoding UTF8
$Validation = gcloud compute url-maps validate --source "$ProposedPath" --load-balancing-scheme=EXTERNAL_MANAGED --global --project=$Project --format=json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or !$Validation.result.loadSucceeded -or !$Validation.result.testPassed) { throw 'Routing validation failed. Do not apply.' }
```

Recheck the live fingerprint against `$Before.fingerprint` immediately before import; stop if it changed. Establish a healthy Field4D baseline. Only during an explicitly authorized routing change:

```powershell
$Current = gcloud compute url-maps describe frontend-https --global --project=$Project --format=json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or $Current.fingerprint -ne $Before.fingerprint) { throw 'Concurrent URL-map change; stop.' }
gcloud compute url-maps import frontend-https --source "$ProposedPath" --global --project=$Project --quiet
if ($LASTEXITCODE -ne 0) { throw 'Map import failed. Inspect actual state.' }
gcloud compute url-maps describe frontend-https --global --project=$Project --format=json
```

Compare the actual map against the validated proposal. Recheck Field4D public TLS, HTTP 200, login heading and logo using the existing Gate 4 `check-field4d.cjs`. If a change causes a confirmed regression, restore only that change from the freshly captured configuration, verify recovery, and stop. Do not overwrite unrelated concurrent edits or replay old Gate 4 snapshots blindly.

### Attach the matching managed certificate, preserving order

Read/describe `reggie-cert` first. Reuse only a MANAGED certificate in this project whose sole requested domain is `reggie.field4d.com`; create only after confirmed absence:

```powershell
# Creation is illustrative: reggie-cert already exists.
gcloud compute ssl-certificates create reggie-cert --domains=reggie.field4d.com --global --project=$Project
if ($LASTEXITCODE -ne 0) { throw 'Certificate creation failed.' }
```

Preserve **all** currently attached certificates and keep `field4d-cert` first. Reject a conflicting certificate map or unexpected first certificate. Compare fresh proxy state with the saved baseline before modifying it.

```powershell
$CurrentProxy = gcloud compute target-https-proxies describe frontend-https-target-proxy --global --project=$Project --format=json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw 'Proxy read failed.' }
$Existing = @($CurrentProxy.sslCertificates)
$MainCert = 'https://www.googleapis.com/compute/v1/projects/iucc-f4d/global/sslCertificates/field4d-cert'
$ReggieCert = 'https://www.googleapis.com/compute/v1/projects/iucc-f4d/global/sslCertificates/reggie-cert'
if ($CurrentProxy.certificateMap -or $Existing[0] -ne $MainCert) { throw 'Unexpected certificate configuration; stop.' }
if (($Existing -join ',') -ne (@($Proxy.sslCertificates) -join ',')) { throw 'Proxy certificates changed since capture; stop.' }
if ($Existing -notcontains $ReggieCert) {
    $CertificateArgument = (@($Existing) + $ReggieCert) -join ','
    gcloud compute target-https-proxies update frontend-https-target-proxy --ssl-certificates "$CertificateArgument" --global --project=$Project
    if ($LASTEXITCODE -ne 0) { throw 'Certificate attachment failed.' }
}
gcloud compute target-https-proxies describe frontend-https-target-proxy --global --project=$Project --format='json(sslCertificates,urlMap)'
gcloud compute ssl-certificates describe reggie-cert --global --project=$Project --format='json(name,managed)'
```

Recheck Field4D after attachment. A PROVISIONING Reggie certificate before DNS does not justify waiting indefinitely or changing DNS within an earlier gate. Leave the HTTP redirect configuration unchanged.

### Later cutover: DNS and real public HTTPS (Gate 5, not executed here)

After explicit authorization, verify the shared IP again and add the authoritative DNS A record `reggie.field4d.com` (host `reggie`) -> `34.149.166.145`, TTL 600. Do not add an AAAA record without an actual IPv6 frontend. Wait for correct public resolution and an ACTIVE Reggie certificate, then verify normal `https://reggie.field4d.com/` with certificate validation enabled; never use `-k` as acceptance evidence.

Verify both sites show their intended content, the Reggie logo loads, the Back to Field4D link works, and HTTP preserves each hostname when redirecting to HTTPS. DNS-independent Host-header tests do not replace this cutover verification.

## 2. Publish a new Reggie version

After Nir approves publication, use the exact `Reggie-main/dist` built and reviewed above. Run one release at a time from `$RepoRoot`:

```powershell
python -B $Helper publish --build-dir "$BuildOutput"
if ($LASTEXITCODE -ne 0) { throw 'Publication failed. Inspect the release report.' }
```

Record the commit and safety backup ID from the release evidence. Open `https://reggie.field4d.com/` and check sign-in, an authorized dashboard, the changed screen and refresh. Verify that the JS and CSS load. Use read-only interactions for production verification.

The helper performs the following fixed sequence, with no backup-bypass option:

1. Resolve `frontend-bucket-reggie`, verify the actual live bucket/project, private backup bucket purpose/IAM/PAP, and disabled CDN.
2. Back up the **currently deployed** live objects, not the local build. Copy generation-pinned objects into a unique timestamped snapshot. Source changes during the copy, missing/extra files, checksum differences or serving-header differences stop the process.
3. Commit and read back a verified manifest only after all backup checks pass. Reverify it before any publication write. Backup or verification failure raises an error before a live copy can occur.
4. Refuse different bytes at an existing hashed asset path. Upload every new asset before `index.html`; verify its MD5 and Content-Type/Cache-Control after upload. Keep all older objects: no `rsync --delete` or delete operation is used.
5. Publish `index.html` last with `Content-Type: text/html` and `Cache-Control: no-store`, using the expected existing object generation as a concurrency precondition. Verify it and its served bytes through the direct GCS HTTPS endpoint.
6. Keep release evidence locally under `deployment_reggie\backup-evidence\<backup-id>`. Perform the appropriate public/Host-header/browser checks after publication; the helper's origin checksum check alone is not an end-to-end application test.

Run a backup without publishing:

```powershell
$Snapshot = python -B $Helper backup | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or $Snapshot.result -ne 'PASS') { throw 'Backup failed: publication is forbidden.' }
$BackupId = $Snapshot.backupId
python -B $Helper verify --backup-id $BackupId
if ($LASTEXITCODE -ne 0) { throw 'Backup verification failed: publication is forbidden.' }
$Snapshot.backupPrefix
```

### Cache and asset retention policy

- `index.html`: `text/html`, `no-store`.
- Content-hashed filenames: `public,max-age=31536000,immutable`; never overwrite the same hashed key with different content.
- Mutable non-index filenames: `no-cache`; use hashed filenames for any version-dependent assets that an older open tab might need. Keeping old keys cannot preserve two different versions of a mutable filename.
- At the first backup, placeholder logo metadata had `Content-Type: image/png` and **no explicit Cache-Control metadata**. At that time, public GCS supplied its default cache header. Backups preserve that unset value, not a guessed `public,max-age=3600` override.
- Reggie Cloud CDN is disabled, so **no CDN invalidation is needed or performed**. The helper stops if CDN is later enabled, requiring a reviewed cache policy. If a future approved change needs invalidation, scope it to Reggie, for example `gcloud compute url-maps invalidate-cdn-cache frontend-https --host=reggie.field4d.com --path=/index.html --project=iucc-f4d`. Account for `/` separately when it serves the same entry point. Never invalidate `/*` across every hostname as part of a Reggie-only release.

An asset upload failure leaves the old entry point in place. A failure after entry-point publication may require an explicitly authorized rollback. There is no automatic rollback of unrelated objects. Serialize releases and investigate a generation-precondition failure before proceeding.

## 3. Roll back to a specific verified release

List snapshot/manifest names, then choose an explicit backup ID. Do not select an implicit "latest" directory or assume an incomplete snapshot is valid.

```powershell
gcloud storage ls "$BackupUrl/" --project=$Project
gcloud storage ls "$BackupUrl/_manifests/" --project=$Project
# Replace with a real ID returned by a successful backup, including its trailing Z.
$BackupId = 'REPLACE_WITH_VERIFIED_BACKUP_ID'
python -B $Helper verify --backup-id $BackupId
if ($LASTEXITCODE -ne 0) { throw 'Selected backup is not verified.' }
# Nonproduction rehearsal; only writes beneath the private backup bucket.
python -B $Helper restore-test --backup-id $BackupId
if ($LASTEXITCODE -ne 0) { throw 'Restore rehearsal failed.' }
```

Only when a production rollback has been explicitly authorized:

```powershell
python -B $Helper rollback --backup-id $BackupId
if ($LASTEXITCODE -ne 0) { throw 'Rollback failed. Inspect actual state before doing anything else.' }
```

Rollback first takes and verifies a fresh safety backup of the current live release. It restores selected backup assets from their recorded generations, restores `index.html` last, and preserves their original Content-Type/Cache-Control/other serving metadata through cloud-to-cloud copies. Additional live hashed assets remain, so tabs using the newer version can still fetch them. It verifies the selected objects as a subset of live (extra retained assets are expected) and checks the served entry-point MD5 against the selected manifest. Then verify the intended version through the load balancer and browser, including relevant app flows. No production rollback was executed during setup.

## Backup format, comparison, and restore evidence

Reggie follows the existing Field4D `backup_<timestamp>/` naming scheme, with UTC and microseconds added to avoid collision:

```text
field4d-frontend-site-reggie-backup/
  backup_YYYY-MM-DD_HH-mm-ss_microsecondsZ/
    index.html
    logo.png
    ...future deployed files...
  _manifests/backup_YYYY-MM-DD_HH-mm-ss_microsecondsZ.json
  _restore-tests/<backup-id>_<test-timestamp>/
    ...rehearsed restored files...
```

Manifest files and restore tests are outside snapshot prefixes, so they do not inflate the release's object count. Cloud-to-cloud copies preserve object metadata without copying the live bucket's public ACLs. The destination uses uniform IAM and enforced PAP. A snapshot without its verified manifest is incomplete and must not be used by the release workflow.

Verification compares relative paths, exact count, size, MD5, CRC32C, Content-Type, Cache-Control, Content-Encoding, Content-Disposition, Content-Language and custom metadata. Source generations/metagenerations must remain stable while the snapshot is taken; backup generations/metagenerations must remain unchanged after manifest commitment. Restore rehearsal copies to a unique private `_restore-tests/` prefix, compares the same fields, and additionally downloads authenticated bytes from the backup and rehearsal and compares them byte-for-byte/SHA-256. It never writes to either live bucket. Rehearsal objects are retained for inspection; their later cleanup is a separate decision.

The existing Field4D workflow was inspected read-only in `Deploy_Guide\FrontEnd-full_Deply.md`, `FrontEnd-Update_Site.md`, and `FrontEnd_Update_Short.md` under the separate Field4D website workspace. Its actual backup prefixes range from 2025-12-26 to 2026-09-01, including some `_exact` suffixes. That bucket is US-CENTRAL1/Standard with seven-day soft delete, no configured lifecycle or retention lock, legacy ACL access and no public bucket/default-object grants. Reggie retains the snapshot pattern but uses stronger bucket-wide privacy and explicit verification. The existing Field4D backup bucket was not changed.

### Testing and known limits

```powershell
python -B .\deployment_reggie\test_reggie_release.py
if ($LASTEXITCODE -ne 0) { throw 'Offline safety tests failed.' }
python -B $Helper --help
```

Offline tests cover metadata-corruption rejection, missing/extra files, source-generation drift, failed-backup publication blocking, asset-before-index publication and rollback ordering. Publication and production rollback paths are tested with mocked cloud operations, not by writing to production. Real backup and restore-rehearsal results are in `backup-evidence`; use the setup report for exact paths and acceptance results. No React build, live publication, production rollback, DNS cutover or Gate 5 was performed during the original backup setup.

The helper is fixed to the reviewed Reggie resource names, rejects ownership/purpose conflicts and a changed CDN policy, and returns a nonzero exit code on failure. It does not modify bucket policies, certificates, routing, redirects or DNS. It does not install packages or implement an application-level availability test. Run release commands only with the relevant authorization.

Official references: [GCS object metadata](https://docs.cloud.google.com/storage/docs/metadata), [gcloud storage copy](https://docs.cloud.google.com/sdk/gcloud/reference/storage/cp), [URL-map validation](https://docs.cloud.google.com/sdk/gcloud/reference/compute/url-maps/validate), [hostname-scoped invalidation](https://docs.cloud.google.com/sdk/gcloud/reference/compute/url-maps/invalidate-cdn-cache).
## First verified backup and restore rehearsal

Verified snapshot: `gs://field4d-frontend-site-reggie-backup/backup_2026-11-21_14-38-49_933991Z/`

Verified private restore rehearsal: `gs://field4d-frontend-site-reggie-backup/_restore-tests/backup_2026-11-21_14-38-49_933991Z_2026-11-21_14-43-29_092569Z/`

Both contain exactly `index.html` and `logo.png`. Sizes, MD5, CRC32C, Content-Type and Cache-Control match the deployed originals; restored bytes match the snapshot byte-for-byte. Anonymous backup access returned HTTP 403. See [BACKUP_SETUP_REPORT.md](BACKUP_SETUP_REPORT.md) for exact hashes, acceptance results, tests and open items.
