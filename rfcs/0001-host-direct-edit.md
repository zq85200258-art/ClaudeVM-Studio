# ClaudeVM Studio - Host Direct Edit RFC

> **Status: Draft RFC / Exploration Only (Not Implemented)**
>
> ClaudeVM Studio v1.x stays strictly air-gapped at the host filesystem boundary. Drive redirection stays disabled (`fDisableCdm=1`), shared folders remain at zero, and files cross only through explicit, staged VMBus jobs in the bridge. Guest model egress is a separate boundary. This RFC proposes no change to the v1.x deployment.

## 1. Problem Statement & Current Friction

The existing bridge runs a host MCP server over stdio. A caller selects files from a host input directory (`inputs_dir` in the conceptual flow below) using `files` and optional `target_root`, or supplies `inline_files`. The server collects bytes, runs `gate.scan_payload` on the prompt, project slug, paths and contents, then stages approved inputs and enqueues a job. The host daemon claims the job, reruns the airlock with `gate.py --check-job`, and uses PowerShell Direct over VMBus to copy the prompt and selected files into the guest. [MCP server](../bridge/mcp_server.py) · [Airlock](../bridge/gate.py) · [Host daemon](../bridge/admin/Host-VMBusDaemon.ps1)

```text
HOST                                           GUEST
inputs_dir -> select files -> gate.py scan
  -> jobs\staged\<job_id> -> queue -> daemon
  -> gate.py recheck -> PowerShell Direct ---> C:\CCWork\workspace\<project_slug>
                                               Claude Code runs in guest workspace
                                               C:\CCWork\runs\<job_id>\outputs
jobs\completed\<job_id>\outputs <------------- copy changed/new files back
  -> host inspection and manual merge
```

The guest runner uses a project workspace for inputs and a separate per-run directory for the prompt, result and output snapshot. The daemon returns artifacts to the host job directory for explicit review and merge. An interactive Claude Code or Claude Desktop session can see guest-local data available to it. The live host checkout is outside its filesystem namespace. [Guest runner](../bridge/admin/Guest-RunClaude.ps1) · [Bridge setup](../bridge/README.md)

The design tension is low-latency editing and current repository state versus VM containment, explicit data release, host identity and locale isolation, and secret filtering. A near-direct design must preserve the host's authority over what leaves, which bytes change, and whether those changes ever reach a trusted checkout. The Zero-CN airlock is a fail-closed ASCII and pattern scanner with deployment-specific rules. Content allowlisting and a deliberately narrow data boundary are also required because ASCII text can carry secrets and identifying context.

## 2. Candidate Architectures

Options are ordered from guarded live access to unrestricted exposure. Options 1-3 would add a new host service reachable over Hyper-V sockets (`AF_HYPERV`), separate from the existing PowerShell Direct job flow. The broker would use a registered service GUID and restrict access to the enrolled VM and an expiring, scoped session. Hyper-V sockets avoid a TCP/IP listener. The host still receives untrusted input across VMBus and must authorize every request. The service GUID identifies an endpoint and carries no authorization by itself.

### Option 1 - Host-Side Live Sync and Atomic Patch Broker (Least-Leaky Live Workspace)

```text
HOST                                            GUEST
Dedicated git worktree -> policy + gate.py
  -> versioned snapshots ----- AF_HYPERV ----> local NTFS shadow
                                                Claude Code / IDE / local MCP
Worktree <- atomic replace <- approval
  <- validate and stage <----- AF_HYPERV ------ versioned patch or replacement
```

**Mechanics.** The host sync agent publishes only allowlisted, airlock-approved file versions under neutral relative names to a guest-local NTFS directory. A guest sync agent observes completed saves and submits bounded patches or replacements with a base revision. Host allowlists and hard denylists apply in both directions. The host rejects reparse points, symlinks and hardlinks, stages changes, presents a diff, revalidates the approved revision and uses same-volume atomic replacement per file. The writable target is a dedicated host `git worktree` on a throwaway branch. The dirty primary checkout is outside the service account's write scope.

**What works.** Claude Code, guest terminals, IDEs and tests can use ordinary guest paths and NTFS semantics. Claude Desktop can access the shadow through a guest-local filesystem MCP server where local tools are enabled. Tests see a filtered replica and can require guest-local dependencies or approved fixtures.

**Pros.** Local reads and saves incur no cross-boundary round trips. The operator can inspect applied changes immediately with `git diff` from a trusted review context and restore the dedicated branch to a known checkpoint using `git reset`. Untracked additions and partial batches require separate cleanup or journal recovery.

**Cons and failure modes.** The shadow duplicates approved data and can retain old versions in VM snapshots. Concurrent host edits, offline saves or out-of-order messages can cause drift. Use revision preconditions, idempotent batch IDs and explicit conflict states. Debounce file events and distinguish sync-originated writes from guest saves to avoid loops. A sharing violation can leave a batch partly applied. Journal per-file progress and expose recovery state. A lost connection pauses propagation and preserves guest edits for explicit reconciliation.

### Option 2 - Sanitizing User-Mode Virtual Filesystem (True Direct Mount)

```text
GUEST                                           HOST
Claude Code / IDE / local MCP
  -> W:\workspace -> guest filesystem provider
  -> open/read/write/readdir ---- AF_HYPERV --> policy broker + gate.py
                                                -> one host git worktree
                                                -> optional CoW overlay
                                                   -> host review and commit
```

**Mechanics.** Expose one virtual root using a WinFsp-backed guest provider or a custom Windows client that speaks 9P over Hyper-V sockets. Plan for all namespace operations, including open, read, write, enumeration, rename and metadata queries, to pass through the broker. Validate the exact file version before releasing any bytes, including partial reads. Return a synthetic namespace with neutral security identifiers (SIDs), timestamps and volume metadata. Suppress real host paths and account names, publish only the unnamed NTFS data stream, hide `Zone.Identifier` and other alternate streams, and block junctions, symlinks and other reparse points. Apply content and path policy to writes and resulting files. Copy-on-write (CoW) redirects mutations to a host staging overlay until an explicit host commit. Live write-through to the worktree is a more exposed variant and would still require host authorization before publication.

**Provider constraints.** WinFsp supplies a guest filesystem driver and a user-mode provider interface. A 9P transport requires a Windows filesystem adapter. ProjFS projects into a local NTFS directory and can hydrate files into local storage. Subsequent operations can use local file state without crossing the broker. A ProjFS-backed design must prove equivalent mediation and invalidation or be evaluated as a filtered replica under Option 1. For a true mount, disable guest-side caching paths that bypass live policy or limit caching to immutable, approved versions with explicit invalidation and compatible revocation semantics.

**What works.** Claude Code and guest IDEs can open `W:\workspace` directly if the provider supports the operations they require. Claude Desktop needs a guest-local filesystem tool for the mount. Every guest process with access to the mounted root can issue filesystem requests, including background indexers and language servers.

**Pros.** A single guest pathname supports ordinary editor navigation and save workflows. The broker can control published namespace and metadata, and the CoW overlay keeps edits away from the host worktree until review.

**Cons and failure modes.** Expect substantial work on share modes, oplocks (cache and access coordination), byte-range locking, memory-mapped I/O, file identity, rename and replace semantics, and change notifications. IDE saves often create a temp file then rename it over the original. A provider must preserve atomic replacement or reject the operation. Round trips amplify IDE enumeration and watcher storms. Disconnects, stale caches and broken oplock handling can hang editors, show obsolete data or lose writes. Installing signed driver components and maintaining compatibility across supported guest Windows releases adds release and recovery cost. Reject unsupported operations explicitly.

### Option 3 - Scoped Filesystem MCP/RPC Broker (Tool-Level Direct Edit)

```text
GUEST                                           HOST
Claude Code / Claude Desktop
  -> local stdio MCP: host-fs-bridge
  -> typed list/read/patch/write/diff
  --------------------------- AF_HYPERV -----> scoped broker + gate.py
                                                -> one host git worktree
                                                -> optional approval / diff preview
Guest shell and other OS processes -> guest-local files
```

**Mechanics.** The guest MCP server forwards typed RPCs. The host grants explicit read and write capabilities to one workspace and checks the operation, normalized relative path, path policy, NTFS access control lists (ACLs), session and revision on each request. List results, file bytes and diff responses go through the airlock before export. `patch` and `write` submit bounded changes against an expected revision. The interface can expose host-side approval and diff preview. The prototype guardrails below require both before worktree mutation.

**What works.** Claude Code and Claude Desktop use the same tool contract through their respective local MCP configurations, subject to client policy. Built-in file or terminal operations still address guest storage. Guest Bash, PowerShell, IDEs and arbitrary processes receive zero host filesystem mounts. Only explicit tool RPCs cross the boundary. A guest process that can reach the endpoint or steal its session credentials can impersonate the MCP client, so the host must enforce scopes and approval independently of the client UI.

**Pros.** A small operation set is easier to review and audit than a filesystem driver. The host sees model intent as discrete requests, can require approval per batch, and can revoke further access without unmounting a drive. The guest only pulls the paths it requests.

**Cons and failure modes.** Native searches, formatters, tests and IDE tools cannot operate directly on the host worktree. The model needs scoped tool calls or an explicit filtered export to guest-local storage for execution. Many small reads add latency. Retries can duplicate mutations unless requests have idempotency keys. Stale diffs require fresh approval. Prompt injection can induce valid-looking tool calls and requires the same host-side checks as a hostile guest.

**Forbidden operation.** An arbitrary `exec` or `run_command` would give guest-controlled instructions host-process execution under the broker's account, collapsing VM containment for that account. Host commands can escape the file allowlist, reach tools, environment and network resources, and start persistent processes within that account's rights. Keep shells, child-process launch, executable callbacks, general Git tooling, and build/test execution outside the RPC surface.

### Option 4 - Scoped Internal-vSwitch SMB3 or SFTP Mount (High Risk)

```text
GUEST                                           HOST
Claude Code / IDE / local MCP
  -> mapped SMB share or SFTP client/mount
  ---------------- TCP on Internal vSwitch --> host SMB or SFTP daemon
                                                -> one workspace share/root
```

**Mechanics.** Limit the daemon's reachability to the host address on a private Hyper-V Internal vSwitch. Scope the interface and firewall rules and verify effective listener exposure. Native Windows SMB service reachability depends on interface bindings and firewall policy. Use a dedicated least-privilege account, restrictive share and NTFS ACLs, and SMB3 encryption and signing. An SFTP variant needs a restricted file service, SSH host-key verification and an SFTP client or guest filesystem adapter. The SFTP account must lack an interactive host shell.

**What works.** Claude Code, IDEs and guest tools can use an SMB mapped drive or UNC root. SFTP supports explicit transfers by default and ordinary path access with a guest adapter. Claude Desktop can use guest-local MCP tooling for either. Guest processes with the session's credentials or mount access can write within that scope without individual host approval.

**Pros.** Existing transports and clients make setup quick and provide familiar paths with low editing friction. Transport encryption protects data in transit. Network and account restrictions can narrow service exposure.

**Cons and failure modes.** This bypasses `gate.py` entirely. Accessible `.env` files, localized filenames, comments, and `.git/config` can flow straight into guest sessions. SMB can expose NTFS security descriptors, owner SIDs and alternate data streams where supported and permitted. SFTP exposes the names and metadata its server returns even when it omits NTFS-specific fields. The guest gains an IP-reachable host daemon and a credential it can misuse. An Internal vSwitch connects the host and participating VMs. It limits external reachability and still permits lateral probing of reachable interfaces and services. ACL mistakes, compromised guest credentials and unmediated saves can expose additional paths or plant content for later host execution. Network hardening supplies no content airlock.

### Option 5 - RDP Drive Redirection or Raw Shared/Passthrough VHDX (Explicit Anti-Pattern)

```text
GUEST                                           HOST
Claude Code / local MCP / other guest processes
  -> \\tsclient\<drive> ------- RDP channel ----> redirected client drive(s)
  OR
Guest NTFS mount ------------- virtual disk --> shared backing blocks
                                                <- separate host NTFS mount
```

**Mechanics.** Changing `fDisableCdm` to `0` permits redirection under the guest policy. Once the RDP client requests it, selected client drives can appear under `\\tsclient\`. Studio also disables drive redirection in its native client. A raw VHDX or passthrough approach instead presents a block device to the guest. Concurrent host and guest access would require a supported storage stack with coordinated ownership or a cluster-aware filesystem and locking. Two independent read/write NTFS mounts do not supply that coordination. [Bridge setup](../bridge/README.md) · [Native RDP host](../native/NativeRdpHost.cs)

**What works.** Claude Code and other guest processes can operate on available drives, subject to session and file permissions. Claude Desktop can use a local filesystem MCP server over those paths. RDP redirection is session-dependent. Exclusive ownership of a virtual disk can support an offline handoff. It provides no simultaneous live host editing.

**Pros.** Redirected drives expose an existing filesystem namespace with little application integration. Direct block access offers broad filesystem compatibility under exclusive ownership.

**Cons and failure modes.** A redirected host system drive can expose a wide filesystem tree including `C:\Users\...`, user-readable browser profiles, SSH and cloud credential files, and localized folder names. A prompt injection can trigger immediate reads or writes with the redirected identity's rights. A writable startup or build surface can turn those writes into host code execution. Both variants bypass the airlock and file-level approval. Concurrent raw NTFS writers can diverge in their caches and allocation state, causing lost updates, file corruption or volume damage. Hypervisor backing-file locks can also prevent the setup from functioning at all.

## 3. Comprehensive Risk & Threat Model

Assume a compromised Claude session, malicious instructions in repository content, or arbitrary code running under the guest user. Assume the guest can replay requests and retain every byte released to it. Protect the primary checkout, host credentials and identity, the host process boundary, and data the user has authority to disclose. A worktree limits write scope. Trusted host tooling can still execute content it consumes from that worktree.

### Threat Class 1 - Indirect Host RCE from File-Edit-Only Access (Critical)

Writes can cause remote code execution (RCE) when the host subsequently interprets the modified files. An innocuous extension can still contain executable instructions for a build, test or editor tool.

| Host surface | Execution trigger |
| --- | --- |
| `.git/hooks/*` and `.git/config` | Git can invoke hooks, call a `core.fsmonitor` helper during index refresh, use `core.sshCommand` for SSH operations, launch `core.pager` for paged output, or run `diff.external` during a diff. A linked worktree's `.git` pointer and shared Git metadata extend risk beyond the worktree itself. |
| `.vscode/tasks.json`, `.vscode/settings.json` and IDE/editor plugins | Opening or trusting a workspace, starting an IDE task, or resolving an extension, interpreter or helper can execute guest-influenced commands or load guest-modified modules. |
| `package.json`, `Makefile` and `CMakeLists.txt` | Installs can invoke lifecycle scripts such as `postinstall` or `prepare`. Builds and configuration runs interpret rules and scripts. |
| `pyproject.toml`, `setup.py`, `conftest.py` and `.envrc` | Build frontends can load configured backends, packaging can execute setup code, test discovery can import configuration modules, and approved environment hooks can execute when entering a directory. |
| `.lnk`, `.ps1`, `.bat`, `.cmd` and PowerShell profiles | Opening a shortcut or script, launching a shell that loads a profile, or invoking a task that consumes one of these files can execute code. |

Block execution-driving files and directories at the broker. Keep the candidate worktree out of trusted IDEs, host hooks, CI, automatic builds, sync clients and test discovery. Shared Git metadata and host profiles must be inaccessible to the service identity. Review with a host-controlled plain-text renderer and known-safe Git configuration that excludes repository-controlled helpers, external diffs, text conversion and hooks. Treat edited application source as untrusted even after it passes the path filter. Host execution of source requires a separate promotion decision.

**Filesystem escape and race conditions.** Reject `..`, absolute and UNC paths, NT device prefixes such as `\\?\` and `\\.\`, reserved device names, ambiguous case or aliases, and stream selectors such as `file.txt:evil`. Symlinks, NTFS junctions and mounted directories can redirect resolution outside the root. A hardlink can point to the same file as another name outside the workspace without appearing as a reparse point. Reject linked targets, track file identity and disallow link creation.

A time-of-check to time-of-use (TOCTOU) race occurs when a path or ancestor changes between validation and use. Anchor traversal to an opened and verified root directory. Validate each component without following reparse points, hold verified parent handles through operations, and use handle-relative create, rename and replace operations where required. Use `GetFinalPathNameByHandle` and volume/file identity checks on opened handles to verify containment and target identity. A final path string alone cannot prove hardlink safety, protect an uncreated destination, or make a later path-based open safe. Read, scan and release the same immutable bytes. Revalidate base revision, target identity and parent immediately before apply. The existing batch scanner is a content policy component. The broker needs a dedicated handle-based filesystem boundary and narrow service ACLs.

### Threat Class 2 - Privacy, Host Identity & Airlock Bypass (High)

Files and metadata can reveal real host paths, Windows usernames and computer names, localized or non-ASCII comments, filenames and Git commit messages, author emails and recorded timezone offsets in `git log` (including non-US offsets). `.env`, private keys, credential stores and project configuration can contain secrets. NTFS owner SIDs can correlate files with local accounts, and `Zone.Identifier` can retain download or referring URLs. Errors, temporary filenames, watch events, file ordering and precise timestamps can also reveal host context. A read-only mount exposes the same readable data.

Bypassing `gate.py` defeats the Zero-CN/ASCII airlock and its configured secret, locale and deployment-identifier checks. Claude can pull leaked files into prompts, session history, logs or model requests. In Options 1-3, apply the host-to-guest gate to all released content, including diffs and listings. Use neutral relative names, deny Git metadata and streams, and return stable sanitized error codes. Keep version IDs opaque and design events and synthetic timestamps to minimize fingerprinting. Scan the full approved file revision before serving any slice. Pattern checks can miss novel secrets and ASCII identifiers. Restrict eligibility at the workspace and file level and let the operator approve the export scope. Revocation stops future reads. It cannot recall prior guest caches, snapshots or model submissions.

### Threat Class 3 - Data Loss, Concurrency & Operational Instability (Medium-High)

- **Uncommitted work.** Runaway edits or destructive operations can overwrite local changes. Keep the primary checkout out of scope, use a disposable branch with a known base, block bulk or recursive deletion, and make promotion an explicit host action. Protect human edits with revision checks and visible conflicts.
- **Windows open-handle conflicts.** A host IDE, compiler or endpoint scanner such as Defender can hold a handle without sharing write or delete access. A save or replacement may fail with `ERROR_SHARING_VIOLATION`. Use bounded retries with backoff, then surface the conflict. Keep staged bytes available and leave the previous version intact on failure.
- **Loops and load.** Bidirectional watchers can reflect their own writes. Vite, the TypeScript server, `git status` and antivirus scanning can multiply reads and event traffic after bulk updates. Coalesce or debounce events, mark event origin, rate-limit bursts and reconcile from a versioned manifest when watch events are missed.
- **Encoding and paths.** CRLF/LF conversions, UTF-8 BOMs and filename case rules can produce false diffs, rejected files, lost edits or case-colliding names. Preserve approved bytes and newline style, establish one canonical path comparison for the exposed namespace, and detect ambiguous names before publication. Fail closed when the requested format cannot be represented under the airlock policy.
- **Partial application.** Per-file atomic replacement prevents torn files. A multi-file patch can still commit partially on crash or lock failure. Keep a recoverable journal, commit or compensate per batch under an explicit policy, and report the final per-file outcome. Pin approvals to the reviewed bytes and base versions so a retry cannot silently expand or change the approved mutation.

### Threat Class 4 - Network, Lateral Movement & Account / Policy Risks

An Internal vSwitch offers a guest-reachable IP path to the host. SMB and SFTP add network listeners, service credentials and protocol parsers. A compromised guest can target those listeners and any other reachable host services. `AF_HYPERV` avoids an IP endpoint and confines the proposed service to the hypervisor socket path. It still exposes a parser and an authorization surface. Authenticate the VM/session, enforce per-call capabilities, bound request size and rate, and fail closed on timeouts or unexpected peers. Keep the broker unprivileged and deny unnecessary outbound network access.

A model client can send released content over its normal egress. Accidental disclosure of restricted source, customer data or credentials is an account and data-governance incident even when the local transport is private. Unattended autonomous loops can generate repeated writes, disclosure and quota pressure. Bound sessions, tool calls and retries, require a responsible operator and explicit approval before host writes, and check the current terms for the account type, Usage Policy and repository disclosure authorization before any prototype. Local pre-flight checks are a project control. Account compliance depends on the use case and applicable terms.

The project prohibits direct external OAuth or usage endpoint polling. Keep authentication in the supported guest client and use passive local quota telemetry. The broker must never handle model-session credentials, extract or replay tokens, spoof clients, or try to bypass rate limits or account restrictions. Neither a private socket nor a worktree changes the account's permitted use. [Bridge quota and deployment notes](../bridge/README.md)

## 4. Side-by-Side Comparison Matrix

Ratings are relative to the current host-filesystem boundary. Options 1-3 assume the controls below. Any option with host writes can introduce executable content.

| Architecture | Transport | Live UX Friction | Airlock (`gate.py`) Coverage | Host RCE Blast Radius | Host Identity Leak Risk | Engineering Complexity | Verdict |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Current baseline | VMBus / PowerShell Direct | High. Stage and manually merge each job | Double preflight on staged inputs | Low relative. Returned files are inert until consumed | Low for staged inputs. Filter and scope dependent | Implemented | Keep as default |
| 1. NTFS shadow + patch broker | `AF_HYPERV` | Low for local edits. Sync and review lag | Inline on exports, including changed versions | Scoped writes. Indirect execution on host consumption | Low with filtering. Retained guest replica | High | Consider for native guest tools |
| 2. Sanitizing mount | `AF_HYPERV` | Low path friction. Broker I/O and approval latency | Per-operation policy and gated byte release | Scoped writes with CoW. Larger filesystem parser and write-through risk | Low to medium. More metadata and timing surface | Very high | Consider for full IDE-in-VM workflows |
| 3. Filesystem MCP/RPC | `AF_HYPERV` | Medium. Explicit tools and review | Per response and operation | Scoped writes. Smallest proposed RPC surface with shell forbidden | Low and bounded by released tool results | Medium | First prototype candidate |
| 4. Internal SMB3 / SFTP | Internal vSwitch TCP | Low for mapped filesystems | Bypassed | Share-wide writes and an additional host network service | High for workspace data and protocol metadata | Low setup. Ongoing network hardening | Reject |
| 5. RDP drives / raw VHDX | RDP virtual channel / block device | Low for redirection. Raw sharing unsafe | Bypassed | Redirected drive scope or shared volume. Host-session rights and volume damage | Critical. Broad drive or volume exposure | Low setup. High recovery cost | Reject |

## 5. Mandatory Minimum Guardrails & Recommendation

A future prototype is eligible only if it meets every item below.

- [ ] **Dedicated worktree.** Use an explicitly enrolled host `git worktree` on a throwaway branch with a recorded base. Place it in an isolated clone where feasible so shared metadata is separate from the primary repository. Grant a dedicated non-admin broker identity only the required rights to the approved root and staging area. Keep the primary checkout, shared Git control data, credentials and host profiles outside its mutation scope. Do not reuse the existing privileged job daemon as the broker.
- [ ] **Transport and authority.** Use `AF_HYPERV` only. Authenticate the enrolled VM and scoped session, with expiry, replay protection and per-call authorization. Start read-only until the host enables a specific write scope. Forbid arbitrary host shell, process execution, dynamic callbacks and generic network forwarding. Keep `fDisableCdm=1` permanently locked, with zero SMB/SFTP shares or guest-attached host disks for this feature.
- [ ] **Filesystem containment.** Default deny. Allow only approved text paths and explicit operations. Hard-block `.git` and `.git/**`, secrets, executable files and launchers, IDE and repository hooks, and execution-driving configuration. Reject hardlinks, all reparse points, ADS and ambiguous Windows paths. Validate and operate on verified handles within the root. Forbid bulk deletion and writes to host startup or tool state.
- [ ] **Inline airlock.** Run `gate.py` content and path checks on every host-to-guest read, including names in listings, diffs, initial snapshots and refreshes. Scan the exact, complete file version that will be exported before returning any portion. Reapply policy on cached versions before release. Bound size and reject binaries, unscannable data and policy failures. Strip host metadata and sanitize errors, names and events. Validate incoming writes and the resulting file, including new secret and execution risks, before any approval or apply.
- [ ] **Review and atomic apply.** Show a host-side plain-text diff of the exact staged bytes and base revision. Require explicit host approval of the patch batch. Revalidate before apply, use same-volume per-file atomic replacement, and keep a recovery journal for partial batches. Promotion to a trusted checkout, execution and resets are human-controlled actions. Keep the worktree out of host builds, trusted IDEs and automation until promotion.
- [ ] **Audit, limits and revocation.** Maintain a host-only protected audit log with session ID, neutral relative path, operation, approval, base and result versions, and disposition. Keep payloads and credentials out of the audit log. Bound operations, sessions, queues and retry budgets. A host kill switch revokes sessions, closes listeners and cancels unapplied batches while retaining recovery information for writes already in progress. Require local operators to own policy checks and escalation.

**Recommendation.** Keep staged VMBus jobs as the default and evaluate Option 3 first. It delivers live, scoped reads and approval-gated writes to both interactive clients with a small host API and no guest filesystem mount. Evaluate Option 1 when native guest tools, low-latency local edits or guest-side builds justify a synchronized NTFS shadow. Consider Option 2 only when a full IDE-in-VM workflow needs a live namespace often enough to justify driver maintenance, cache semantics and OS compatibility work. Reject Options 4 and 5 because they remove mandatory mediation and expand access from explicit operations to general-purpose I/O.

## 6. Open Questions for Future Implementation RFCs

- Which text types, encodings and sizes qualify? Do binary assets stay on the explicit job path, and what policy would govern an operator-approved binary exception?
- Should the broker hide Git entirely or provide a synthetic read-only status with neutral paths and no author, timestamp offset, config or remote data?
- How does the Studio cockpit present patch previews, scope grants, stale approvals, conflicts and emergency stop? Which trusted host identity owns approval?
- Which operations are supported initially, and what is the recovery contract for a partially applied batch, an offline guest shadow or a crash after approval?
- How are VM enrollment, session expiry, revocation and audit retention enforced? How does the chosen filesystem design prove handle containment and exact-byte airlock coverage?
- What are the acceptance thresholds for read latency, watcher load and sharing violations, and which client and Windows versions must meet them?
