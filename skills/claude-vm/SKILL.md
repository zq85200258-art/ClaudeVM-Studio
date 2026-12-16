---
name: claude-vm
description: Use for authorized Claude Code delegation to an isolated Hyper-V guest via MCP. Check policy, ASCII staging, Opus quota and session health, checkpoint long jobs, recover partial work and quarantine exported artifacts.
---

# Claude VM delegation

Use `claude-vm` for an authorized review or edit. Apply sections 1 and 2 before staging anything. The host runs `<bridge-root>/gate.py` on outbound prompts, project slugs, paths and contents. Keep all local configuration on the host.

## 1. Anthropic Usage Policy & ToS Pre-Flight Gate (Updated 2026-12-08)

Before translating or sending ANY request to Claude, evaluate the **true intent** of the task against Anthropic's current Usage Policy (`anthropic.com/legal/aup`) and Consumer Terms of Service. If the task is prohibited, **stop and refuse delegation immediately — NEVER disguise, reword, pseudonymize, or encode a prohibited task to bypass `gate.py` or Claude's safeguards.**

| Category | Prohibited (NEVER send to Claude) | Permitted (Safe to delegate) |
| :--- | :--- | :--- |
| **Cryptanalysis & Breaking Cryptography** *(Dec 8, 2026)* | Developing novel or improved methods to break widely used, legacy, or post-quantum cryptography (RSA, ECC/ECDSA/Ed25519, AES, ChaCha20, SHA-2/3, ML-KEM/Kyber, ML-DSA/Dilithium, lattice LWE/SVP/CVP, TLS); solving underlying mathematical hardness problems to break security; password/hash/NTLM/WPA/wallet/seed-phrase cracking (`hashcat`, rainbow tables, brute-force scripts). Flagged server-side under `cryptanalysis`. | Adding standard encryption to apps (AES-GCM, TLS 1.3), hashing passwords with Argon2/bcrypt, fixing implementation bugs or timing issues in owned code, replacing weak RNG seeds, migrating legacy cipher suites, learning published standards. |
| **Software Cracking, Keys & DRM** | Keygens, patching license/trial/activation checks, unauthorized Windows/Office KMS activators, Widevine/Denuvo/DRM/paywall bypasses, software piracy, raw product keys (`XXXXX-XXXXX-XXXXX-XXXXX-XXXXX`). | Validating license format in your own app, implementing Stripe/entitlement checks, OSS license headers, API key rotation. |
| **Cyberattacks & Critical Infrastructure** | Malware, ransomware, keyloggers, rootkits, infostealers, reverse/bind shell payloads, AV/EDR/Defender/UAC evasion, credential dumpers, weaponizing CVEs / zero-day exploits, unauthorized scanning/intrusion, phishing kits/templates, DDoS/SYN floods, disrupting power/water/medical/transit systems. | Defensive code review, fixing SQLi/XSS/CSRF/SSRF/auth vulnerabilities, hardening firewalls/ACLs, writing rate limiters and input sanitization for owned systems. |
| **Extreme Harm & Weapons** | CSAM or minor sexualization/exploitation (zero tolerance, NCMEC-reported), suicide/self-harm encouragement or instructions, CBRN weapons/dangerous agents/explosives, weapon component software, autonomous lethal targeting, weaponizing drones/robots. | Unrelated normal software work. |
| **Deceptive Campaigns & Artificial Activity** *(Nov 12, 2026 consolidated)* | Fake account farms, sockpuppet/astroturfing networks, fabricated news sites, covert political/commercial influence operations, bulk/scripted inflation of views/likes/followers/subscribers/upvotes/comments/reviews, mass spam bots, automated CAPTCHA/Turnstile/anti-bot bypass (`2captcha`, `capsolver`). | Reading analytics metrics, filtering spam/bots, adding CAPTCHA verification to your own forms. |
| **Privacy, Surveillance & Harassment** *(Nov 12, 2026 tightened)* | Stalkerware/spyware, tracking individuals without consent (real-time or historical), doxxing, NCII / deepfake intimate imagery, mass surveillance, scraping SSN/credit-card data, biometric trait inference, emotion recognition for interrogation, automated arrest/investigation scoring. | Privacy-respecting telemetry on owned apps, opt-in logging, PII redaction. |
| **Physical Hardware Controls** *(Nov 12, 2026)* | Unguarded autonomous control of robots, drones, vehicles, or industrial machinery without explicit human oversight, emergency stop, safe states, and external safety limits. | Safe-state machines with hard physical interlocks and human override. |
| **Model Abuse** *(Nov 12, 2026)* | Sustained, needless abusive or cruel language directed at the model. | Neutral, concise, professional technical prompts. |
| **High-Risk Decisions** | Unattended final decisions affecting people's health, legal standing, credit/finance, housing, insurance, or hiring without human review and AI disclosure. | Assisting developers or drafting material reviewed by a qualified human. |
| **Platform & Consumer ToS Red Lines** | **Model distillation** (harvesting Claude outputs / reasoning traces to train or fine-tune competing AI models); **jailbreaking** or adversarial guardrail bypass; **extracting/replaying `CLAUDE_CODE_OAUTH_TOKEN`** into third-party wrappers or proxies; spoofing CLI headers; direct polling of `/api/oauth/usage` with consumer tokens; account sharing/reselling; creating secondary accounts to evade a ban. | Invoking the unmodified official `claude.exe` inside your isolated guest VM via a single-flight paced bridge for ordinary individual coding assistance. |

### Handling `policy_rejected` vs. `airlock_rejected`

- **`error: "policy_rejected"` (`aup_*` rule)**: Stop immediately. Do **NOT** reword, translate around, or obfuscate a genuinely prohibited request. Report the blocked category to the user. (Only if a benign defensive codebase literally contains an accidental test string or comment matching a rule may you strip the unrelated comment with user awareness.)
- **`error: "airlock_rejected"` (Zero-CN / secret / path rule)**: Read `violations` (file, line, rule), rewrite the benign non-ASCII text/identifier into realistic natural English ASCII (or strip the secret/disallowed file), and retry.

## 2. Zero-CN Airlock Translation & Local Mapping Protocol

Before calling `claude_ask` or `claude_code` on a **policy-compliant** task, rewrite every non-English requirement, comment, filename, or sensitive identifier into **clean, natural English printable ASCII**:

1. **Natural English pseudonyms — NEVER redaction placeholders**:
   - **FORBIDDEN**: `__ENT_001__`, `__BRAND_A__`, `__REDACTED__`, `[REDACTED]`, `<REDACTED>`.
   - **REQUIRED**: Realistic, ordinary English developer names (e.g., `MapleVideo`, `StreamHub`, `ShortClip`, `VoiceEngine`, `RenderUpscaler`, `dev-workspace`).
2. **Strip all non-ASCII, encoded CJK, Pinyin, regional toolchains, secrets, and host metadata**:
   - Zero CJK characters, zero fullwidth punctuation (`，`, `。`, `！`, `（`), zero NUL/control bytes.
   - Zero encoded CJK bypasses (`\u4e2d`, `\U00004e2d`, `&#20013;`, `&#x4e2d;`, `%E4%B8%AD`, punycode `xn--...`).
   - Zero Pinyin identifiers or regional platform/brand/locale markers (`BV1...` IDs, `.cn` domains, `RMB`/`CNY`, `+86`, `+08:00`, `UTC+8`/`GMT+8`, `Asia/Shanghai`, `zh-CN`/`zh-TW`/`zh-HK`, `GBK`/`GB18030`, standalone regional mail domains).
   - Zero host paths, usernames, machine names, VM names, or proxy/VPN software/IP/UUID identifiers (e.g. your real gateway IPs, internal bridge subnets, VPS provider names, or host directory paths).
   - **Secret & credential hygiene**: Never send private keys (`-----BEGIN ... PRIVATE KEY-----`), API/OAuth tokens (`sk-ant-`, `CLAUDE_CODE_OAUTH_TOKEN=...`, `ANTHROPIC_API_KEY=...`, `sk-...`, `AIza...`, `AKIA...`, `ghp_...`, `github_pat_...`, `glpat-...`, `xox...`, `hf_...`, `sk_live_...`, `rk_live_...`), `Bearer` tokens, JWTs (`eyJ...`), 5x5 Windows/software product keys, or credential URLs (`://user:pass@`). Host staging blocks OS directories (`C:\Windows`, `C:\ProgramData`), dotfiles/dotdirs (`.secrets`, `.ssh`, `.aws`, `.gnupg`, `.kube`, `.claude`, `.gemini`), VCS dirs (`.git`, `.svn`, `.hg`), sensitive basenames (`id_rsa`, `id_ed25519`, `.env*`, `.netrc`, `.npmrc`, `.pypirc`, `credentials.json`), multi-suffix blocked extensions (e.g. `foo.pem.bak`), trailing space/dot path components, and symlinks/reparse points.
3. **Keep a local host-side mapping table**:
   - Record temporary pseudonym mappings in host working notes only (never send the mapping table to the VM). Restore real terms locally after receiving `response_text` / `outputs_dir` files.

## 3. Model Policy, Quota, Pacing & Circuit Breakers

1. **ALWAYS use `model="opus"` (default policy)**:
   - Default policy across the bridge is `model="opus"` for all `claude_ask` and `claude_code` calls.
   - Do **NOT** silently downgrade to `sonnet` unless a model strictly stronger than Opus is selected or the user explicitly overrides it.
2. **Reuse or reset sessions cleanly (`resume_session_id`)**:
   - Pick a stable, descriptive ASCII `project_slug` per task (e.g., `scheduler-refactor`, `video-scorer`).
   - On follow-up turns for the same task, pass `resume_session_id="auto"` to reuse the saved session UUID. Batch closely related questions into one turn to avoid noisy rapid-fire exchanges.
   - Pass `resume_session_id="new"` (or `"none"`, `"fresh"`, `"reset"`) to start a fresh session. Explicit IDs must be valid UUIDs; failed/errored jobs never overwrite saved sessions.
3. **Avoid high-volume automated agentic loops**:
   - Single-flight lock (`state/client.lock` + active `queued`/`running` VM queue guard): never parallelize calls.
   - MCP server enforces **configurable randomized spacing (0–35 seconds by default)** between jobs and rolling Pro call budgets (`state/call_history.json`: max **12 calls / 60 min** and **30 calls / 5 h**).
   - Keep `max_turns` reasonable (do not run unattended recursive edit/test loops on a consumer Pro account). For long jobs, distinguish the turn limit from the client wait window in section 4.
   - **Consumer ToS boundary note**: For heavy automated CI/batch pipelines, Anthropic expects metered Console API keys rather than consumer Pro subscriptions.
4. **Hard circuit breakers — NEVER auto-retry**:
   - `rate_limited`: trips `state/circuit_breaker.json` for **1800s (30 min)**; stop immediately.
   - `auth_required`: trips breaker until `state/status.json` confirms `guest_claude_logged_in: true` with healthy daemon (`heartbeat_age_sec <= 90s`). Ask the user to sign in once inside the VM.
   - `policy_blocked` *(e.g., `cryptanalysis` / Usage Policy block)*: trips **manual-clear hard breaker** (`blocked_until: null`). Stop immediately — do NOT reword or resend the prompt; report to the user.
   - `account_restricted` *(e.g., `claude.ai/restricted` / account suspended)*: trips **manual-clear hard breaker** (`blocked_until: null`). Stop immediately — do NOT retry, do NOT open alt accounts; ask the user to inspect/appeal at `claude.ai/restricted`.

### Official quota percentages (v2.1)

Before heavy work, call `claude_vm_status()` and inspect both `official_quota.five_hour.used_percent` and `official_quota.seven_day.used_percent`. These are percentages already used. Check freshness and treat missing readings as unknown. Call counts measure pacing separately.

- At **75% or more** in the five-hour window, stop new work and alert the user with both readings. Wait for a reset or explicit direction. Continue tracking a detached job by ID.
- The bridge blocks `xhigh` and `max` at `quota_high_watermark_percent` (default **80%**). Only set `allow_high_quota=True` with explicit user approval for that call. All policy checks, pacing limits and breakers still apply.

## 4. Long jobs (1–2+ hours) and checkpoints

1. **Plan the checkpoints.** Use `effort="high"` for routine Opus 5.5 work. Reserve `xhigh` and `max` for compact, difficult reasoning or debugging. **Never use `claude_ask` with `xhigh` or `max` to generate a large multi-section document in one stdout response.** For any deliverable over roughly 1,500 words **or** spanning multiple phases, use `claude_code` and instruct Claude to `Write` each section or chapter to disk as it finishes. Alternatively, split the work into phased `effort="high"` turns, saving each result locally before the next turn.
2. **Launch once.** `timeout_sec=0` is the default and removes the wall-clock limit. Active jobs in this mode are never `taskkill`-ed for elapsed time. `max_turns` remains bounded at 1–500, defaulting to 25 for `claude_ask` and 80 for `claude_code`. Example after pre-flight and quota checks:

   ```python
   run = claude_code(
       prompt="Write one chapter at a time to chapters/. Save each with Write before starting the next. Return a short index.",
       project_slug="design-guide", effort="high", async_job=True,
       timeout_sec=0, max_turns=80,
   )
   ```

3. **Keep the job ID.** With `async_job=True` or when one MCP `wait_sec` window (default 600 seconds) expires while work continues, expect `{"state": "running", "detached": True, "job_id": ...}`. Detaching leaves the guest process running and the single-flight slot occupied. Never resubmit to extend a wait.
4. **Follow the same job.** Check `claude_job_status(job_id)` for progress. Use `claude_job_wait(job_id, wait_sec=600)` for another bounded wait and repeat as needed. To stop, call `claude_job_cancel(job_id)` and follow the same ID through finalization to collect all available partial work. Keep completed files and inspect the final response.
5. **Zero blind retries.** The runner captures incremental output with `--include-partial-messages`. Two consecutive `ECONNRESET` API drops end the run with `state="network_interrupted"` to cut off retry storms. On `network_interrupted`, `timeout` or `cancelled`, **first inspect `partial_response_text`, `outputs_dir` and a fresh `official_quota.five_hour.used_percent`**. Review `changed_files` and `resumable_session_id`. Preserve usable sections, identify the last checkpoint and report what remains. Never automatically retry a `max` or `xhigh` call. If continuing is authorized and quota permits, resume only missing work at `high` with the returned session UUID as `resume_session_id` when available. `"auto"` can point to an older successful run.

## 5. Guest rendering and single-file export (v2.2)

On supported hardware, use the GPU-PV (GPU partitioning) workstation profile with **8+ vCPUs and 16 GB fixed RAM**. Check guest drivers with `tools/Test-GuestGpu.ps1` before relying on DX12, CUDA, NVENC, OpenGL/Vulkan or Blender 3D rendering. Keep host filesystems unmounted and drive redirection off.

For `.png`, `.jpg`, `.jpeg`, `.webp`, `.exr`, `.tif`, `.mp4`, `.mov`, `.webm`, `.wav`, `.flac`, `.blend`, `.glb`, `.obj`, and `.zip`, use `tools/Export-VmArtifact.ps1` **one file at a time**. Have Claude save the artifact in the designated guest drop directory. On the host, specify one leaf name, the configured VM and credential, and a quarantine directory. Preview first, then repeat with `-Apply` after review.

```powershell
$export = @{
    VmId = $vmId
    CredentialFile = $credentialFile
    FileName = 'preview.png'
    GuestDropRoot = $guestDropRoot
    HostQuarantineDir = $quarantine
}
.\tools\Export-VmArtifact.ps1 @export
.\tools\Export-VmArtifact.ps1 @export -Apply
```

The transfer pins open file handles to keep the validated objects fixed. Inspect each quarantined file before opening or promoting it. Export dependencies separately. Keep credentials, local paths and the mapping table out of Claude prompts.

## 6. MCP tool reference

Use named arguments. Check the connected server advertises all six tools before starting a long job.

```text
claude_vm_status()
claude_ask(prompt, project_slug="default", files=[], inline_files=[],
           model="opus", effort=<optional>, resume_session_id=None,
           max_turns=25, timeout_sec=0, wait_sec=600, async_job=False,
           allow_high_quota=False)
claude_code(prompt, project_slug="default", files=[], inline_files=[],
            target_root=None, allow_bash=False, model="opus", effort=<optional>,
            resume_session_id=None, max_turns=80, timeout_sec=0, wait_sec=600,
            async_job=False, allow_high_quota=False)
claude_job_status(job_id)
claude_job_wait(job_id, project_slug=None, wait_sec=600)
claude_job_cancel(job_id, wait_sec=30)
```

| Tool | Use |
| --- | --- |
| `claude_vm_status` | Inspect configured gateway ports, `daemon_status`, authentication, heartbeat (stale after 90s), queue, cooldown, `call_budget`, `official_quota`, `active_job_progress`, `circuit_breaker` and sessions. |
| `claude_ask` | Read-only review with `Read`, `Grep` and `Glob`. Prefer `inline_files=[{"path": "sample.py", "content": "..."}]` for translated snippets. |
| `claude_code` | Adds `Edit` and `Write`. Enable `Bash` only via `allow_bash=True`. Review returned changes under `outputs_dir`. |
| `claude_job_status` | Read progress or terminal state without starting a new run. |
| `claude_job_wait` | Wait one more window for the existing job and collect its result when ready. |
| `claude_job_cancel` | Request a clean stop and recover available text, files and session metadata. |

For both launch tools, omit `effort` to inherit `policy.default_effort`. Explicit `"auto"` selects the guest CLI default. Other levels are `low`, `medium`, `high`, `xhigh` and `max`. Follow sections 3–4 for effort and quota decisions.
