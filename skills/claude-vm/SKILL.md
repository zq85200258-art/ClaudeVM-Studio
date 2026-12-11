---
name: claude-vm
description: Delegate coding, architecture review, and refactoring tasks to Claude Code running inside an isolated guest VM via the `claude-vm` MCP server (`claude_vm_status`, `claude_ask`, `claude_code`). Enforces the Zero-CN pure-ASCII airlock, the Anthropic Usage Policy & Consumer ToS pre-flight compliance gate (updated 2026-12-08, including cryptanalysis/key-breaking, license/DRM cracking, cyber abuse, deceptive campaigns, distillation, and OAuth rules), standing Opus-only model policy (`model="opus"` default; never downgrade to `sonnet` unless a model stronger than Opus exists), and Claude Pro session/quota/circuit-breaker discipline (`resume_session_id="auto"`).
---

# `claude-vm` — Isolated Claude Code Delegation Skill

Use the `claude-vm` MCP tools (`claude_vm_status`, `claude_ask`, `claude_code`) when you want Claude Code (`opus` by default) inside your isolated guest VM to review code, design architecture, or implement edits.

All outbound prompts, `project_slug` values, file paths, and file contents must pass through a deterministic fail-closed Airlock & Usage Policy pre-flight scanner (`<bridge-root>/gate.py`) before crossing the host-to-guest boundary.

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
   - Zero host paths, usernames, machine names, VM names, or proxy/VPN software/IP/UUID identifiers (e.g. your real gateway IPs, internal bridge subnets like `172.16.0.1/.2`, VPS provider names, or host directory paths).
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
   - Keep `max_turns` reasonable (do not run unattended recursive edit/test loops on a consumer Pro account). Minimum `timeout_sec` is `30` (`+45s` grace).
   - **Consumer ToS boundary note**: For heavy automated CI/batch pipelines, Anthropic expects metered Console API keys rather than consumer Pro subscriptions.
4. **Hard circuit breakers — NEVER auto-retry**:
   - `rate_limited`: trips `state/circuit_breaker.json` for **1800s (30 min)**; stop immediately.
   - `auth_required`: trips breaker until `state/status.json` confirms `guest_claude_logged_in: true` with healthy daemon (`heartbeat_age_sec <= 90s`). Ask the user to sign in once inside the VM.
   - `policy_blocked` *(e.g., `cryptanalysis` / Usage Policy block)*: trips **manual-clear hard breaker** (`blocked_until: null`). Stop immediately — do NOT reword or resend the prompt; report to the user.
   - `account_restricted` *(e.g., `claude.ai/restricted` / account suspended)*: trips **manual-clear hard breaker** (`blocked_until: null`). Stop immediately — do NOT retry, do NOT open alt accounts; ask the user to inspect/appeal at `claude.ai/restricted`.

## 4. Tool Reference

- **`claude_vm_status()`**: Reports configured gateway ports (e.g., `127.0.0.1:1080`, `172.16.0.1:8080`), daemon health/staleness (`90s` threshold), `daemon_status`, queue counts, cooldown elapsed time, rolling `call_budget` (`1h`/`5h`), `circuit_breaker` state, and saved sessions.
- **`claude_ask(prompt, project_slug="default", files=[], inline_files=[], model="opus", effort=<optional>, resume_session_id=None, max_turns=10, timeout_sec=420)`**: Read-only mode inside the VM (`Read`, `Grep`, `Glob`). Prefer `inline_files: [{path, content}]` for translated snippets.
- **`claude_code(prompt, project_slug="default", files=[], inline_files=[], target_root=None, allow_bash=False, model="opus", effort=<optional>, resume_session_id=None, max_turns=15, timeout_sec=600)`**: Edit mode inside the VM (`Read`, `Edit`, `Write`, `Grep`, `Glob`, plus `Bash` only when `allow_bash=True`). Changed/new files return under `outputs_dir`.

Both tools accept `effort` as `auto`, `low`, `medium`, `high`, `xhigh` or `max`. Omit it to inherit the Bridge's `policy.default_effort`. Pass `"auto"` to use the guest CLI's default even when the Bridge config sets a fixed level. Choose higher levels when task complexity warrants them and the guest model supports them.
