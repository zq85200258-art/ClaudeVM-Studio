# Host-initiated artifact export

Use Windows PowerShell 5.1 on the Hyper-V host to pull one file through
PowerShell Direct. Prepare a private local NTFS quarantine directory writable
only by the operator and Administrators. Keep it outside shared, synced and
automatically processed folders. Provision a protected credential file separately.

## Run

From the repository root, replace the example values with local settings.
Use an exact VM name or supply `-VmId` with the local VM ID. Choose an
anonymous profile label of 1–32 ASCII letters, digits, underscores or hyphens.
The label is logged verbatim and defaults to `local`.

```powershell
$pull = @{
    VmName = 'test-vm'
    CredentialFile = 'F:\Private\guest.xml'
    GuestDropRoot = 'C:\Drop'
    FileName = 'render.png'
    HostQuarantineDir = 'F:\Quarantine'
    Profile = 'sample'
    MaxBytes = 1073741824
}
.\tools\Export-VmArtifact.ps1 @pull
.\tools\Export-VmArtifact.ps1 @pull -Apply
```

The first command checks selector syntax, filename, absolute paths, local
credential file presence and the existing quarantine directory. It creates no
session, artifact or audit. Guest path existence and file properties are checked
during transfer.

The second command requires elevation, `tools/VmDirect.psm1`, a running guest
and permission to compile the helper with Add-Type on both sides. It locks the
resolved VM and uses one dedicated session for the entire transfer.

## Boundary

Use one ASCII leaf name directly under the drop root. Separators, traversal,
wildcards, stream syntax and reserved device names are rejected. Allowed extensions
are `.png`, `.jpg`, `.jpeg`, `.webp`, `.exr`, `.tif`, `.mp4`, `.mov`, `.webm`,
`.wav`, `.flac`, `.blend`, `.glb`, `.obj` and `.zip`.

The helper pins each directory and verifies final paths. It rejects reparse
points, directories as files, multiple hard links and named data streams.
The guest reads from one handle without write sharing. The host checks the
declared size against MaxBytes (default 1 GiB), enforces consecutive chunks
starting at zero, and accepts up to 512 KiB per chunk.

## Quarantine and audit

The host creates a private random `.part` file exclusively. On a handled error
or abort it removes the partial file. After the end marker and exact byte count,
a same-directory rename publishes `<transfer_id><extension>` without replacement.
The extension is lowercase. Both artifact and audit disable inheritance and
grant access only to the current user and Administrators. Treat all content as
untrusted and inspect it before opening or extracting it.

After local validation, each apply attempt writes `<transfer_id>.json` with
UTC timestamps. The example uses placeholders for generated values.

```json
{
  "operation": "artifact_pull",
  "transfer_id": "<32-random-hex-digits>",
  "profile": "sample",
  "extension": ".png",
  "bytes": 524288,
  "status": "published",
  "started_at": "<UTC-start>",
  "completed_at": "<UTC-end>"
}
```

A failed transfer records `failed` with zero published bytes. Publication and
audit are separate writes. If audit writing fails, check quarantine before retrying.
