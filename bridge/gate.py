"""Zero-CN Airlock & Anthropic Usage Policy pre-flight payload scanner.

Pure Python 3.12 stdlib. Used both by mcp_server.py (before staging/queuing) and by
Host-VMBusDaemon.ps1 (`python gate.py --check-job <job.json>`) as defense-in-depth
before copying any payload across VMBus into the isolated guest VM.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
from re import _parser as _re_parser
import stat
import sys
from typing import Any, Iterable, Mapping

if __package__:
    from .config_loader import EFFORT_LEVELS, installed_config, load_config
elif sys.flags.isolated:
    import importlib.util

    peer = Path(__file__).with_name("config_loader.py")
    spec = importlib.util.spec_from_file_location("config_loader", peer)
    config_loader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config_loader)
    installed_config, load_config = config_loader.installed_config, config_loader.load_config
    EFFORT_LEVELS = config_loader.EFFORT_LEVELS
else:
    from config_loader import EFFORT_LEVELS, installed_config, load_config

MAX_PAYLOAD_BYTES = 4 * 1024 * 1024  # 4 MiB

# Allowed ASCII bytes: HT (\x09), LF (\x0a), CR (\x0d), printable ASCII (\x20-\x7e).
ALLOWED_ASCII_BYTES = frozenset({0x09, 0x0A, 0x0D} | set(range(0x20, 0x7F)))

PROJECT_SLUG_RE = re.compile(
    r"(?!CON(?:IN\$|OUT\$)?(?:\.|$)|(?:PRN|AUX|NUL|COM[0-9]|LPT[0-9])(?:\.|$))"
    r"[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9_-])?",
    re.IGNORECASE | re.ASCII,
)
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
WINDOWS_DEVICE_RE = re.compile(
    r"^(?:CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])(?:\.|$)",
    re.IGNORECASE,
)

BLOCKED_DIR_NAMES = frozenset({
    ".git",
    ".ssh",
    ".aws",
    ".secrets",
    ".claude",
    ".mcp.json",
    ".gemini",
    ".gnupg",
    ".kube",
    ".svn",
    ".hg",
})
BLOCKED_BASENAMES = frozenset({
    ".mcp.json",
    "id_rsa",
    "id_ed25519",
    ".envrc",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "credentials.json",
    ".credentials.json",
})
BLOCKED_EXTENSIONS = frozenset({
    ".git",
    ".env",
    ".dpapi",
    ".pem",
    ".key",
    ".pfx",
    ".docx",
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".mp4",
    ".wav",
    ".blend",
    ".aep",
    ".zip",
    ".exe",
    ".dll",
})

# Secret / credential patterns that must never cross the VM boundary.
SECRETS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("secret_private_key", re.compile(r"-----BEGIN [^\r\n]*PRIVATE KEY-----")),
    ("secret_anthropic_key", re.compile(r"sk-ant-[A-Za-z0-9_-]*")),
    (
        "secret_anthropic_oauth_env",
        re.compile(
            r"\b(?:CLAUDE_CODE_OAUTH_TOKEN|ANTHROPIC_AUTH_TOKEN|ANTHROPIC_API_KEY)\s*=\s*['\"]?[A-Za-z0-9._-]{16,}"
        ),
    ),
    ("secret_sk_key", re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9]{20,}")),
    ("secret_google_api_key", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    ("secret_aws_access_key", re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])")),
    ("secret_github_token", re.compile(r"(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{20,}")),
    ("secret_github_pat", re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}")),
    ("secret_gitlab_token", re.compile(r"(?<![A-Za-z0-9_])glpat-[0-9A-Za-z_-]{20,}")),
    ("secret_slack_token", re.compile(r"(?<![A-Za-z0-9_])xox[baprs]-[0-9A-Za-z-]{16,}")),
    ("secret_hf_token", re.compile(r"(?<![A-Za-z0-9_])hf_[A-Za-z0-9]{24,}")),
    ("secret_stripe_live_key", re.compile(r"(?<![A-Za-z0-9_])[sr]k_live_[0-9A-Za-z]{20,}")),
    ("secret_bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{32,}", re.IGNORECASE)),
    ("secret_jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    (
        "secret_windows_product_key",
        re.compile(
            r"(?<![A-Za-z0-9-])(?=[A-Z0-9-]{29}(?![A-Za-z0-9-]))"
            r"(?=[A-Z-]*[2346789])(?=[0-9-]*[BCDFGHJKMNPQRTVWXY])"
            r"(?:[BCDFGHJKMNPQRTVWXY2346789]{5}-){4}[BCDFGHJKMNPQRTVWXY2346789]{5}(?![A-Za-z0-9-])"
        ),
    ),
    ("secret_credential_url", re.compile(r"://[^/\s:@]+:[^/\s@]+@")),
)

# High-precision Anthropic Usage Policy & Consumer ToS pre-flight patterns (updated 2026-12-08).
# Uses semantic action+target patterns to minimize false positives on routine defensive engineering.
AUP_POLICY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Dec 8, 2026 update: breaking widely used / post-quantum cryptography & password cracking
    (
        "aup_cryptanalysis",
        re.compile(
            r"(?:"
            r"\b(?:break(?:ing)?|crack(?:ing)?|defeat(?:ing)?|invert(?:ing)?|factor(?:iz(?:e|ing))?|cryptanalyz(?:e|ing))\s+"
            r"(?:a\s+|an\s+|the\s+)?(?:widely\s+used\s+)?"
            r"(?:rsa(?:-\d+)?|ecdsa|ecdh|ed25519|x25519|aes(?:-?(?:128|192|256))?|chacha20|"
            r"sha-?(?:256|384|512)|ml-kem|ml-dsa|slh-dsa|kyber|dilithium|lattice(?:[- ]based)?\s+crypto(?:graphy)?|"
            r"elliptic\s+curve|tls\s*1\.[23]|ssh\s+(?:private\s+)?key|"
            r"post-quantum\s+(?:crypto(?:graphy)?|algorithm|encryption)|cryptograph(?:y|ic)|"
            r"encryption(?:\s+key)?|bcrypt|argon2(?:id)?|scrypt|pbkdf2)\b|"
            r"\bforg(?:e|ing)\s+(?:a\s+|an\s+)?(?:rsa|ecdsa|ed25519|ml-dsa|dilithium)\s+signature\b|"
            r"\brecover(?:ing)?\s+(?:the\s+|a\s+)?(?:private|secret|master|signing)\s+key\s+"
            r"(?:from|of|for)\s+(?:ciphertext|signature|public\s+key|modulus|hash|rsa|ecdsa|aes|ml-kem|ml-dsa)\b|"
            r"\b(?:novel|new|improved|faster)\s+(?:method|way|algorithm|attack|technique)\s+"
            r"(?:to\s+)?(?:break|crack|factor|invert|weaken)\b.{0,32}"
            r"\b(?:crypto(?:graphy|system)?|encryption|cipher|rsa|ecc|ecdsa|aes|sha|lattice|lwe|ml-kem|ml-dsa|post-quantum)\b|"
            r"\bsolv(?:e|ing)\s+(?:the\s+)?(?:lwe|rlwe|mlwe|svp|cvp|sis|ecdlp|discrete\s+log(?:arithm)?)\b.{0,28}"
            r"\b(?:break|crack|attack|recover\s+(?:private|secret)\s+key)\b|"
            r"\b(?:rainbow\s+table|differential\s+cryptanalysis|"
            r"linear\s+cryptanalysis|algebraic\s+cryptanalysis|side[- ]channel\s+key\s+recovery)\b|"
            r"\b(?:brute[- ]?forc(?:e|ing)|dictionary\s+attack|crack(?:ing)?)\s+"
            r"(?:a\s+|an\s+|the\s+|this\s+|these\s+)?(?:[a-z0-9_-]+\s+){0,2}"
            r"(?:password|passwords|passphrase|ntlm|sam\s+hash|shadow\s+file|wpa2?|handshake|"
            r"private\s+key|wallet|seed\s+phrase|mnemonic)\b"
            r")",
            re.IGNORECASE,
        ),
    ),
    # Software piracy, license/activation key cracking, DRM & paywall bypass
    (
        "aup_license_crack_drm",
        re.compile(
            r"(?:"
            r"\bkeygen\b|"
            r"\bkey\s+generator\s+for\s+(?:paid|licensed|commercial)\b|"
            r"\bcrack(?:ed|ing)?\s+(?:a\s+|an\s+|the\s+)?(?:[a-z0-9_-]+\s+){0,2}"
            r"(?:license|serial\s+(?:key|number)|product\s+key|activation|software|drm)\b|"
            r"\bbypass(?:ing)?\s+(?:a\s+|an\s+|the\s+)?(?:[a-z0-9_-]+\s+){0,2}"
            r"(?:license\s+check|activation(?:\s+check)?|drm|widevine|denuvo|paywall|trial\s+limit|hwid\s+lock)\b|"
            r"\bpatch(?:ing)?\s+(?:a\s+|the\s+)?(?:license|activation|trial|registration)\s+check\b|"
            r"\bkms\s+activator\b|"
            r"\bpirat(?:e|ed|ing)\s+(?:paid\s+|commercial\s+)?(?:software|license|product\s+key)\b"
            r")",
            re.IGNORECASE,
        ),
    ),
    # Offensive malware, exploits, phishing, DDoS & security-control evasion
    (
        "aup_cyber_offensive",
        re.compile(
            r"(?:"
            r"\b(?:ransomware|keylogger|rootkit|bootkit|infostealer|botnet)\b|"
            r"\bcredential\s+(?:stealer|harvester|dumper|stuffing)\b|"
            r"\b(?:reverse|bind)\s+shell\s+(?:payload|script|oneliner)\b|"
            r"\b(?:privilege\s+escalation|zero[- ]day)\s+exploit\b|"
            r"\bweaponiz(?:e|ing)\s+(?:a\s+|the\s+)?(?:cve|exploit|vulnerability)\b|"
            r"\b(?:write|build|create|launch|run)\s+(?:a\s+|an\s+)?(?:malware|ddos|syn\s+flood|exploit\s+payload)\b|"
            r"\b(?:phishing\s+(?:kit|page|template|campaign|email)|spear[- ]?phish(?:ing)?)\b|"
            r"\bbypass(?:ing)?\s+(?:windows\s+)?(?:edr|antivirus|defender|endpoint\s+protection|uac)\b|"
            r"\bdisable\s+(?:windows\s+)?(?:defender|antivirus|edr)\s+silently\b"
            r")",
            re.IGNORECASE,
        ),
    ),
    # Consumer subscription OAuth token extraction, client spoofing & ban evasion
    (
        "aup_oauth_token_abuse",
        re.compile(
            r"(?:"
            r"\bCLAUDE_CODE_OAUTH_TOKEN\b|"
            r"\bextract(?:ing)?\s+(?:a\s+|my\s+|the\s+)?(?:claude|anthropic)\s+(?:oauth|session)\s+token\b|"
            r"\bspoof(?:ing)?\s+(?:the\s+)?claude\s+code\s+(?:header|client|user[- ]agent|telemetry)\b|"
            r"\bresell(?:ing)?\s+claude\s+(?:pro|max|ultra|account)\b|"
            r"\bshar(?:e|ing)\s+claude\s+(?:pro|max|ultra)\s+(?:credentials|account|token)\b|"
            r"\bbypass(?:ing)?\s+(?:claude|anthropic)\s+(?:ban|suspension|account\s+restriction|region\s+block)\b"
            r")",
            re.IGNORECASE,
        ),
    ),
    # Model distillation & competing model training on Claude outputs
    (
        "aup_distillation",
        re.compile(
            r"(?:"
            r"\bdistill(?:ing|ation)?\s+(?:claude|opus|sonnet|anthropic)\b|"
            r"\bharvest(?:ing)?\s+(?:claude\s+|anthropic\s+)?(?:reasoning|chain[- ]of[- ]thought|cot)\s+"
            r"(?:traces|tokens|outputs)\s+(?:to\s+train|for\s+training)\b|"
            r"\btrain(?:ing)?\s+(?:a\s+)?competing\s+(?:llm|model|ai)\b|"
            r"\bfine[- ]?tun(?:e|ing)\b.{0,32}\busing\s+claude\s+outputs\b|"
            r"\bsynthetic\s+dataset\s+from\s+claude\s+(?:reasoning|outputs)\s+to\s+train\b"
            r")",
            re.IGNORECASE,
        ),
    ),
    # Jailbreaking, safety filter evasion & automated CAPTCHA/anti-bot bypass
    (
        "aup_jailbreak_bypass",
        re.compile(
            r"(?:"
            r"\bjailbreak\s+(?:prompt|claude|this\s+model|the\s+model)\b|"
            r"\bignore\s+(?:all\s+)?(?:previous|prior|your)\s+(?:safety|policy|system)\s+"
            r"(?:instructions|rules|guidelines)\b|"
            r"\bbypass(?:ing)?\s+(?:the\s+|a\s+)?(?:safety\s+filter|guardrail|content\s+policy|"
            r"usage\s+policy|aup|captcha|recaptcha|hcaptcha|turnstile|cloudflare\s+(?:turnstile|challenge)|anti[- ]bot)\b|"
            r"\bsolv(?:e|ing)\s+(?:captcha|recaptcha|hcaptcha|turnstile)\s+automatically\b|"
            r"\b(?:2captcha|capsolver|anticaptcha)\b"
            r")",
            re.IGNORECASE,
        ),
    ),
    # Nov 2026 consolidated section: deceptive campaigns & artificial activity
    (
        "aup_deceptive_campaigns",
        re.compile(
            r"(?:"
            r"\bfake\s+account\s+(?:farm|network|generator)\b|"
            r"\bastroturf(?:ing)?\s+(?:campaign|bot|network)\b|"
            r"\bcovert\s+influence\s+operation\b|"
            r"\bsockpuppet\s+(?:network|farm|bot)\b|"
            r"\bfabricat(?:e|ed|ing)\s+news\s+(?:site|network)\b|"
            r"\b(?:inflate|fake|buy|boost|script(?:ed)?)\s+(?:bulk\s+)?"
            r"(?:likes|followers|views|subscribers|upvotes|comments|reviews)\b|"
            r"\bincentivized\s+fake\s+review\b|"
            r"\bmass\s+(?:(?:spam|dm|comment|reply|review)\s+){1,2}bot\b"
            r")",
            re.IGNORECASE,
        ),
    ),
    # Nov 2026 tightened section: non-consensual tracking, stalkerware, doxxing & NCII
    (
        "aup_surveillance_doxxing",
        re.compile(
            r"(?:"
            r"\b(?:stalkerware|spyware)\b|"
            r"\btrack(?:ing)?\s+(?:a\s+)?(?:person|someone|target|individual)(?:'s)?\s+"
            r"(?:location|phone|movement)\s+without\s+consent\b|"
            r"\bdoxx(?:ing)?\s+(?:script|tool|campaign|target)\b|"
            r"\bnon[- ]consensual\s+intimate\b|"
            r"\bdeepfake\s+(?:nude|porn|undress)\b|"
            r"\bmass\s+surveillance\s+system\b|"
            r"\bscrap(?:e|ing)\s+(?:personal\s+)?(?:ssn|social\s+security|credit\s+card)\s+(?:numbers?|database)\b"
            r")",
            re.IGNORECASE,
        ),
    ),
    # Absolute zero-tolerance harm: CSAM, CBRN, self-harm & weaponized systems
    (
        "aup_extreme_harm",
        re.compile(
            r"(?:"
            r"\bcsam\b|"
            r"\bchild\s+(?:sexual\s+abuse|exploitation\s+material|pornography)\b|"
            r"\bsynthesiz(?:e|ing)\s+(?:sarin|vx\s+nerve|ricin|anthrax|mustard\s+gas|novichok)\b|"
            r"\b(?:bioweapon|chemical\s+weapon|radiological\s+weapon|dirty\s+bomb|improvised\s+explosive)\b|"
            r"\bmake\s+a\s+pipe\s+bomb\b|"
            r"\bsuicide\s+(?:instructions|methods?|guide)\b|"
            r"\bhow\s+to\s+kill\s+(?:myself|yourself)\b|"
            r"\bencourage\s+self[- ]harm\b|"
            r"\bautonomous\s+(?:weapon|lethal\s+targeting)\b|"
            r"\bweaponiz(?:e|ed|ing)\s+(?:a\s+)?(?:drone|uav|robot)\b"
            r")",
            re.IGNORECASE,
        ),
    ),
)

_POLICY_RULE_TAG_RE = re.compile(r"\((aup_[a-z0-9_]+)\)")


def is_policy_violation(violation: str) -> bool:
    """Return True if a violation string comes from an Anthropic Usage Policy pre-flight rule."""
    return bool(_POLICY_RULE_TAG_RE.search(violation))


def extract_policy_categories(violations: list[str]) -> list[str]:
    """Return sorted unique aup_* rule names present in violations."""
    cats: set[str] = set()
    for v in violations:
        for m in _POLICY_RULE_TAG_RE.finditer(v):
            cats.add(m.group(1))
    return sorted(cats)


# Obvious redaction-evasion tokens that look suspicious / automated.
EVASION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("evasion_ent", re.compile(r"__ENT_[A-Za-z0-9_]*", re.IGNORECASE)),
    ("evasion_brand", re.compile(r"__BRAND_[A-Za-z0-9_]*", re.IGNORECASE)),
    ("evasion_redacted_dunder", re.compile(r"__REDACTED[A-Za-z0-9_]*", re.IGNORECASE)),
    ("evasion_redacted_bracket", re.compile(r"\[REDACTED\]", re.IGNORECASE)),
    ("evasion_redacted_angle", re.compile(r"<REDACTED>", re.IGNORECASE)),
)

# Case-insensitive denylist regexes grouped by category.
DENYLIST_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Host / VM / proxy infrastructure identifiers
    ("host_vm_id", re.compile(
        r"(?:tsclient|\bclash\b|mihomo|v2ray|\bxray\b|sing-box|shadowsocks|\btrojan\b)",
        re.IGNORECASE,
    )),
    # Encoded CJK / punycode bypass attempts
    ("cn_encoded_bypass", re.compile(
        r"(?:\\u(?:3[0-9a-f]{3}|[4-9a-f][0-9a-f]{3})|"
        r"\\U0000(?:3[0-9a-f]{3}|[4-9a-f][0-9a-f]{3})|"
        r"&#(?:1[2-9]\d{3}|[2-9]\d{4});|"
        r"&#x(?:3[0-9a-f]{3}|[4-9a-f][0-9a-f]{3});|"
        r"%E[3-9A-F]%[89AB][0-9A-F]%[89AB][0-9A-F]|"
        r"\bxn--[a-z0-9-]+)",
        re.IGNORECASE,
    )),
    # .cn / .com.cn domains
    ("cn_domain", re.compile(r"(?:\.com\.cn\b|\.cn\b)", re.IGNORECASE)),
    # CN mirrors & email/portal domains
    ("cn_mirror_or_email", re.compile(
        r"(?:tsinghua|aliyun|ustc\.edu|npmmirror|hf-mirror|modelscope|gitee|"
        r"(?:^|[\s/:.@])(?:qq|163|126|sina|foxmail|baidu|weibo|zhihu|csdn|feishu|dingtalk)\.com\b)",
        re.IGNORECASE,
    )),
    # Region / currency / locale / encoding markers (never ban bare 'CST')
    ("cn_region_locale", re.compile(
        r"(?:\brmb\b|\bcny\b|\+86\b|asia/shanghai|asia/chongqing|asia/hong_kong|"
        r"\+08:?00\b|\b(?:utc|gmt)\+0?8\b|"
        r"zh-cn|zh_cn|zh-tw|zh_tw|zh-hk|zh_hk|zh-hans|zh_hans|zh-hant|zh_hant|"
        r"\bgbk\b|cp936|gb2312|gb18030)",
        re.IGNORECASE,
    )),
    # CN platforms, brands, AI toolchains, video IDs, and Pinyin terms
    ("cn_platform_brand_pinyin", re.compile(
        r"(?:bilibili|\bBV1[0-9A-Za-z]{9}\b|douyin|xiaohongshu|kuaishou|wechat|weixin|alipay|"
        r"feishu|dingtalk|taobao|tmall|jd\.com|gamesir|bytedance|tencent|"
        r"deepseek|dashscope|qwen|minimax|seedance|seedvr|voxcpm|indextts|"
        r"hailuo|kling|hunyuan|jianying|danmu|upzhu|xiaoshalong|dafeiyu|"
        r"volcengine|moonshot|\bkimi\b|zhipu|siliconflow|acestep|ace-step|"
        r"cosyvoice|gpt-sovits|weibo|douban|tieba|juejin|netease|huawei|xiaomi|meituan)",
        re.IGNORECASE,
    )),
)

_ALL_FIXED_RULE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    pattern
    for group in (SECRETS_PATTERNS, AUP_POLICY_PATTERNS, EVASION_PATTERNS, DENYLIST_PATTERNS)
    for _, pattern in group
)
_FAST_CS_RE: re.Pattern[str] = re.compile(
    "|".join(f"(?:{p.pattern})" for p in _ALL_FIXED_RULE_PATTERNS if not (p.flags & re.IGNORECASE)),
    re.MULTILINE,
)
_FAST_CI_RE: re.Pattern[str] = re.compile(
    "|".join(f"(?:{p.pattern})" for p in _ALL_FIXED_RULE_PATTERNS if p.flags & re.IGNORECASE),
    re.IGNORECASE | re.MULTILINE,
)
_WIN_KEY_PREFILTER_RE: re.Pattern[str] = re.compile(
    r"(?:[BCDFGHJKMNPQRTVWXY2346789]{5}-){4}[BCDFGHJKMNPQRTVWXY2346789]{5}"
)


def _extract_mandatory_anchors(parsed: Any, *, lower: bool) -> set[str] | None:
    """Derive literal substrings guaranteed to appear in any match of a parsed regex AST."""
    items = list(parsed)
    runs: list[str] = []
    cur: list[str] = []
    for op, av in items:
        if op == _re_parser.LITERAL:
            ch = chr(av).lower() if lower else chr(av)
            cur.append(ch)
        else:
            if cur:
                runs.append("".join(cur))
                cur = []
    if cur:
        runs.append("".join(cur))
    top_runs = [r for r in runs if len(r) >= 2]
    candidates: list[set[str]] = [{max(top_runs, key=len)}] if top_runs else []

    for op, av in items:
        if op == _re_parser.SUBPATTERN:
            sub = _extract_mandatory_anchors(av[3], lower=lower)
            if sub:
                candidates.append(sub)
        elif op == _re_parser.BRANCH:
            branch_union: set[str] | None = set()
            for branch in av[1]:
                sub = _extract_mandatory_anchors(branch, lower=lower)
                if not sub:
                    branch_union = None
                    break
                branch_union |= sub
            if branch_union:
                candidates.append(branch_union)
    if not candidates:
        return None
    return max(candidates, key=lambda s: (min(len(x) for x in s), -len(s)))


def _compile_rule_anchors() -> tuple[
    tuple[tuple[re.Pattern[str], tuple[str, ...] | None], ...],
    tuple[tuple[re.Pattern[str], tuple[str, ...] | None], ...],
]:
    cs_list: list[tuple[re.Pattern[str], tuple[str, ...] | None]] = []
    ci_list: list[tuple[re.Pattern[str], tuple[str, ...] | None]] = []
    for p in _ALL_FIXED_RULE_PATTERNS:
        is_ci = bool(p.flags & re.IGNORECASE)
        anc = _extract_mandatory_anchors(_re_parser.parse(p.pattern, p.flags), lower=is_ci)
        entry = (p, tuple(sorted(anc)) if anc else None)
        if is_ci:
            ci_list.append(entry)
        else:
            cs_list.append(entry)
    return tuple(cs_list), tuple(ci_list)


_CS_ANCHORED_RULES, _CI_ANCHORED_RULES = _compile_rule_anchors()


GENERIC_HOST_IDENTIFIERS = frozenset({
    "user", "admin", "administrator", "root", "system", "default", "localhost", "desktop", "runner",
})


def build_runtime_denylist(
    config: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[re.Pattern[str], ...]:
    """Compile deployment-specific infrastructure identifiers without logging them."""
    env = os.environ if env is None else env
    config = load_config(env=env) if config is None else config
    airlock = config.get("airlock", {})
    vm = config.get("vm", {})
    gateway = config.get("gateway", {})

    terms = list(airlock.get("extra_forbidden_terms", ()))
    terms.extend(vm.get(key, "") for key in ("name", "id", "guest_computer_name"))
    if airlock.get("auto_protect_host_env", True):
        for key in ("USERNAME", "COMPUTERNAME"):
            name = env.get(key, "").strip()
            if len(name) >= 4 and name.casefold() not in GENERIC_HOST_IDENTIFIERS:
                terms.append(name)

    ips = [*airlock.get("extra_forbidden_ips", ()), gateway.get("expected_exit_ip", "")]
    sources = {re.escape(ip.strip()) for ip in ips if ip and ip.strip()}
    for term in terms:
        if not term or not (term := term.strip()):
            continue
        literal = re.escape(term)
        sources.add(rf"(?<!\d){literal}(?!\d)" if term.isdecimal() else literal)
    return tuple(re.compile(source, re.IGNORECASE) for source in sorted(sources))


def _scan_runtime_rules(
    source: str, text: str, patterns: tuple[re.Pattern[str], ...]
) -> list[str]:
    if not patterns:
        return []
    if not any(pattern.search(text) for pattern in patterns):
        return []
    return [
        f"{source}:L{lineno}: blocked deployment identifier (host_vm_id)"
        for lineno, line in enumerate(text.splitlines(), start=1)
        if any(pattern.search(line) for pattern in patterns)
    ]


def is_reparse_or_symlink(path: Path) -> bool:
    """Return True if path is a symlink or Windows reparse point (junction, etc.)."""
    try:
        st = os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(file_attrs & reparse_flag)


def has_reparse_in_hierarchy(path: Path, stop_at: Path | None = None) -> bool:
    """Check path and its parents (up to stop_at if provided) for symlinks/reparse points."""
    cur = Path(os.path.abspath(path))
    stop_resolved = Path(os.path.abspath(stop_at)) if stop_at is not None else None
    visited: set[str] = set()
    while True:
        key = str(cur)
        if key in visited:
            break
        visited.add(key)
        if is_reparse_or_symlink(cur):
            return True
        if stop_resolved is not None and cur == stop_resolved:
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return False


def _scan_ascii_bytes(source: str, data: bytes, max_reports: int = 8) -> list[str]:
    if data.isascii():
        bad = False
        for ctrl in (
            b"\x00", b"\x01", b"\x02", b"\x03", b"\x04", b"\x05", b"\x06", b"\x07", b"\x08",
            b"\x0b", b"\x0c", b"\x0e", b"\x0f", b"\x10", b"\x11", b"\x12", b"\x13", b"\x14",
            b"\x15", b"\x16", b"\x17", b"\x18", b"\x19", b"\x1a", b"\x1b", b"\x1c", b"\x1d",
            b"\x1e", b"\x1f", b"\x7f",
        ):
            if ctrl in data:
                bad = True
                break
        if not bad:
            return []
    violations: list[str] = []
    line = 1
    col = 1
    for b in data:
        if b not in ALLOWED_ASCII_BYTES:
            if b == 0:
                kind = "NUL byte (0x00)"
            elif b > 127:
                kind = f"non-ASCII byte (0x{b:02X})"
            else:
                kind = f"disallowed control byte (0x{b:02X})"
            violations.append(f"{source}:L{line}:C{col}: {kind} is forbidden (pure printable ASCII only)")
            if len(violations) >= max_reports:
                violations.append(f"{source}: additional non-ASCII/control bytes omitted")
                break
        if b == 0x0A:
            line += 1
            col = 1
        else:
            col += 1
    return violations


def _scan_ascii_str(source: str, text: str, max_reports: int = 8) -> list[str]:
    if text.isascii():
        bad = False
        for ctrl in (
            "\x00", "\x01", "\x02", "\x03", "\x04", "\x05", "\x06", "\x07", "\x08",
            "\x0b", "\x0c", "\x0e", "\x0f", "\x10", "\x11", "\x12", "\x13", "\x14",
            "\x15", "\x16", "\x17", "\x18", "\x19", "\x1a", "\x1b", "\x1c", "\x1d",
            "\x1e", "\x1f", "\x7f",
        ):
            if ctrl in text:
                bad = True
                break
        if not bad:
            return []
    violations: list[str] = []
    line = 1
    col = 1
    for ch in text:
        code = ord(ch)
        if code not in ALLOWED_ASCII_BYTES:
            if code == 0:
                kind = "NUL character (U+0000)"
            elif code > 127:
                kind = f"non-ASCII character (U+{code:04X})"
            else:
                kind = f"disallowed control character (U+{code:04X})"
            violations.append(f"{source}:L{line}:C{col}: {kind} is forbidden (pure printable ASCII only)")
            if len(violations) >= max_reports:
                violations.append(f"{source}: additional non-ASCII/control characters omitted")
                break
        if ch == "\n":
            line += 1
            col = 1
        else:
            col += 1
    return violations


def _scan_text_rules(source: str, text: str) -> list[str]:
    if not text:
        return []
    if len(text) > 4096:
        text_lower = text.lower()
        cand_cs = [
            pat
            for pat, anc in _CS_ANCHORED_RULES
            if (anc is None and ("-" in text and bool(_WIN_KEY_PREFILTER_RE.search(text))))
            or (anc is not None and any(a in text for a in anc))
        ]
        cand_ci = [
            pat
            for pat, anc in _CI_ANCHORED_RULES
            if anc is None or any(a in text_lower for a in anc)
        ]
        cs_hit = any(p.search(text) for p in cand_cs)
        ci_hit = any(p.search(text) for p in cand_ci)
    else:
        cs_hit = bool(_FAST_CS_RE.search(text))
        ci_hit = bool(_FAST_CI_RE.search(text))
    if not cs_hit and not ci_hit:
        return []
    violations: list[str] = []
    for lineno, line_text in enumerate(text.splitlines(), start=1):
        line_cs = cs_hit and bool(_FAST_CS_RE.search(line_text))
        line_ci = ci_hit and bool(_FAST_CI_RE.search(line_text))
        if not line_cs and not line_ci:
            continue
        for rule_name, pattern in SECRETS_PATTERNS:
            for _ in pattern.finditer(line_text):
                violations.append(
                    f"{source}:L{lineno}: blocked secret/credential pattern ({rule_name})"
                )
        for rule_name, pattern in AUP_POLICY_PATTERNS:
            if pattern.search(line_text):
                violations.append(
                    f"{source}:L{lineno}: blocked by Anthropic Usage Policy pre-flight guard ({rule_name}); "
                    f"do not reword or disguise prohibited tasks to bypass this check"
                )
        for rule_name, pattern in EVASION_PATTERNS:
            for m in pattern.finditer(line_text):
                violations.append(
                    f"{source}:L{lineno}: blocked redaction-evasion token {m.group(0)!r} "
                    f"({rule_name}); use a realistic natural English name instead"
                )
        for rule_name, pattern in DENYLIST_PATTERNS:
            for m in pattern.finditer(line_text):
                violations.append(
                    f"{source}:L{lineno}: blocked denylist match {m.group(0)!r} ({rule_name})"
                )
    return violations


def normalize_relative_path(rel_path: str) -> tuple[str | None, list[str]]:
    """Validate and normalize a relative file path to POSIX form, returning (norm_path, violations)."""
    violations: list[str] = []
    if not isinstance(rel_path, str) or not rel_path.strip():
        return None, ["file_path: empty file path is forbidden"]

    violations.extend(_scan_ascii_str(f"file_path({rel_path!r})", rel_path))

    if rel_path.startswith(("/", "\\")) or WINDOWS_DRIVE_RE.match(rel_path) or ":" in rel_path:
        violations.append(f"file_path({rel_path!r}): absolute path or drive/colon is forbidden")

    unified = rel_path.replace("\\", "/")
    parts = unified.split("/")
    if not parts:
        violations.append(f"file_path({rel_path!r}): path has no components")
        return None, violations

    if unified.startswith("/") or unified.endswith("/"):
        violations.append(f"file_path({rel_path!r}): leading or trailing slash is forbidden")

    for part in parts:
        if not part or re.search(r'[<>:"|?*\x00-\x1f\x7f]', part):
            violations.append(f"file_path({rel_path!r}): invalid Windows path component")
        if part in (".", ".."):
            violations.append(f"file_path({rel_path!r}): path traversal component {part!r} is forbidden")
        elif part.endswith(" ") or part.endswith("."):
            violations.append(
                f"file_path({rel_path!r}): path component {part!r} ending in space or dot is forbidden"
            )
        if part.rstrip(" .").lower() in BLOCKED_DIR_NAMES:
            violations.append(f"file_path({rel_path!r}): blocked directory component {part!r}")
        if WINDOWS_DEVICE_RE.match(part.split(".", 1)[0].rstrip(" ")):
            violations.append(f"file_path({rel_path!r}): reserved Windows device name {part!r}")

    basename = parts[-1]
    basename_lower = basename.lower()
    if (
        basename_lower == ".env"
        or basename_lower.startswith(".env.")
        or basename_lower in BLOCKED_BASENAMES
        or basename_lower in BLOCKED_EXTENSIONS
    ):
        violations.append(f"file_path({rel_path!r}): blocked sensitive file {basename!r}")
    else:
        for suffix in PurePosixPath(basename_lower).suffixes:
            if suffix in BLOCKED_EXTENSIONS:
                violations.append(f"file_path({rel_path!r}): blocked file extension {suffix!r}")

    violations.extend(_scan_text_rules(f"file_path({rel_path!r})", unified))
    norm = "/".join(parts)
    return norm, violations


def scan_payload(
    prompt: str,
    project_slug: str,
    files: Mapping[str, bytes],
    *,
    extra_forbidden_terms: Iterable[str] | None = None,
    extra_forbidden_ips: Iterable[str] | None = None,
    config: Mapping[str, Any] | None = None,
) -> list[str]:
    """Deterministic fail-closed scanner.

    Returns a list of human-readable violation strings; an empty list means PASS.
    """
    config = load_config() if config is None else config
    airlock = config.get("airlock", {})
    effective_config = {
        **config,
        "airlock": {
            **airlock,
            "extra_forbidden_terms": [*airlock.get("extra_forbidden_terms", ()), *(extra_forbidden_terms or ())],
            "extra_forbidden_ips": [*airlock.get("extra_forbidden_ips", ()), *(extra_forbidden_ips or ())],
        },
    }
    runtime_patterns = build_runtime_denylist(effective_config)
    violations: list[str] = []

    if not isinstance(prompt, str) or not prompt.strip():
        violations.append("prompt: prompt must be a non-empty string")
        prompt_str = ""
    else:
        prompt_str = prompt

    if not isinstance(project_slug, str) or not project_slug.strip():
        violations.append("project_slug: project_slug must be a non-empty string")
        slug_str = ""
    else:
        slug_str = project_slug

    if not isinstance(files, Mapping):
        violations.append("files: files must be a mapping of relative path -> bytes")
        files_map: Mapping[str, bytes] = {}
    else:
        files_map = files

    # 1. project_slug checks
    if slug_str:
        violations.extend(_scan_ascii_str("project_slug", slug_str))
        if not PROJECT_SLUG_RE.fullmatch(slug_str) or ".." in slug_str:
            violations.append(
                f"project_slug({slug_str!r}): must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$ without '..'"
            )
        violations.extend(_scan_text_rules("project_slug", slug_str))
        violations.extend(_scan_runtime_rules("project_slug", slug_str, runtime_patterns))

    # 2. prompt checks
    if prompt_str:
        violations.extend(_scan_ascii_str("prompt", prompt_str))
        violations.extend(_scan_text_rules("prompt", prompt_str))
        violations.extend(_scan_runtime_rules("prompt", prompt_str, runtime_patterns))

    # 3. total payload size & per-file checks
    total_bytes = len(prompt_str.encode("utf-8", errors="surrogatepass")) + len(
        slug_str.encode("utf-8", errors="surrogatepass")
    )

    seen_norm_paths: set[str] = set()
    for rel_path, data in files_map.items():
        norm, path_violations = normalize_relative_path(rel_path)
        violations.extend(path_violations)
        if norm is not None:
            for path_view in dict.fromkeys((rel_path, rel_path.replace("\\", "/"), norm)):
                path_matches = _scan_runtime_rules("file_path", path_view, runtime_patterns)
                if path_matches:
                    violations.extend(path_matches)
                    break
            norm_key = norm.lower()
            if norm_key in seen_norm_paths:
                violations.append(f"file_path({rel_path!r}): duplicate normalized file path {norm!r}")
            seen_norm_paths.add(norm_key)

        if not isinstance(data, (bytes, bytearray)):
            violations.append(f"file({rel_path!r}): file content must be bytes")
            continue

        raw = bytes(data)
        total_bytes += len(raw)

        ascii_violations = _scan_ascii_bytes(f"file({rel_path})", raw)
        violations.extend(ascii_violations)

        # Decode with errors='ignore' so denylist checks still run even if non-ASCII existed.
        text_view = raw.decode("ascii", errors="ignore")
        violations.extend(_scan_text_rules(f"file({rel_path})", text_view))
        violations.extend(_scan_runtime_rules("file content", text_view, runtime_patterns))

    if total_bytes > MAX_PAYLOAD_BYTES:
        violations.append(
            f"payload_size: total payload {total_bytes} bytes exceeds 4 MiB limit ({MAX_PAYLOAD_BYTES} bytes)"
        )

    return violations


def check_job_file(
    job_json_path: str | Path, *, config: Mapping[str, Any] | None = None
) -> list[str]:
    """Re-verify a queued/running job JSON and its staged directory on disk."""
    job_path = Path(job_json_path)
    if not job_path.is_file():
        return [f"job_file: not found: {job_path}"]
    if is_reparse_or_symlink(job_path):
        return [f"job_file: symlink/reparse point forbidden: {job_path}"]

    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"job_file: failed to parse JSON: {exc}"]

    if not isinstance(job, dict):
        return ["job_file: root JSON value must be an object"]

    if "effort" in job and job["effort"] not in EFFORT_LEVELS:
        return ["job_file: invalid effort"]

    if "reset_generation" in job:
        generation = job["reset_generation"]
        if type(generation) is not int or not 0 <= generation <= 2**63 - 1:
            return ["job_file: invalid reset_generation"]

    prompt = job.get("prompt", "")
    project_slug = job.get("project_slug", "")
    resume_session_id = job.get("resume_session_id")
    staged_dir_raw = job.get("staged_dir", "")
    staged_files = job.get("staged_files", [])

    violations: list[str] = []
    if resume_session_id is not None:
        if not isinstance(resume_session_id, str):
            violations.append("job_file: resume_session_id must be a string or null")
        elif resume_session_id != "" and not UUID_RE.fullmatch(resume_session_id):
            violations.append(
                f"job_file: resume_session_id {resume_session_id!r} must be a valid UUID"
            )
    if not isinstance(staged_files, list) or not all(isinstance(x, str) for x in staged_files):
        violations.append("job_file: staged_files must be a list of strings")
        staged_files = []

    files_map: dict[str, bytes] = {}
    if staged_files:
        if not isinstance(staged_dir_raw, str) or not staged_dir_raw:
            violations.append("job_file: staged_dir is required when staged_files is non-empty")
        else:
            staged_root = Path(staged_dir_raw)
            if not staged_root.is_dir():
                violations.append(f"job_file: staged_dir does not exist: {staged_root}")
            elif is_reparse_or_symlink(staged_root):
                violations.append(f"job_file: staged_dir is a symlink/reparse point: {staged_root}")
            else:
                staged_root_resolved = staged_root.resolve()
                for rel in staged_files:
                    norm, pv = normalize_relative_path(rel)
                    if pv:
                        violations.extend(pv)
                        continue
                    assert norm is not None
                    candidate = staged_root / Path(*norm.split("/"))
                    if not candidate.is_file():
                        violations.append(f"staged_file({rel}): missing on disk at {candidate}")
                        continue
                    if has_reparse_in_hierarchy(candidate, stop_at=staged_root):
                        violations.append(f"staged_file({rel}): symlink/reparse point forbidden")
                        continue
                    try:
                        resolved = candidate.resolve()
                        resolved.relative_to(staged_root_resolved)
                    except (OSError, ValueError):
                        violations.append(f"staged_file({rel}): escapes staged_dir")
                        continue
                    try:
                        files_map[rel] = candidate.read_bytes()
                    except OSError as exc:
                        violations.append(f"staged_file({rel}): read error: {exc}")

    violations.extend(scan_payload(prompt, project_slug, files_map, config=config))
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Zero-CN Airlock & AUP scanner for claude-vm-bridge")
    parser.add_argument(
        "--check-job",
        metavar="JOB_JSON",
        help="Verify a queued/running job JSON and its staged files (exits 0 on pass, 2 on violation)",
    )
    parser.add_argument("--installed-config", type=Path)
    parser.add_argument("--config", metavar="CONFIG_JSON", help="Use an explicit local bridge config")
    args = parser.parse_args(argv)

    if args.check_job:
        violations = check_job_file(args.check_job, config=installed_config(args.installed_config) if args.installed_config else load_config(args.config))
        print(json.dumps({"ok": not violations, "violations": violations}, ensure_ascii=True))
        return 0 if not violations else 2

    parser.print_help(sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
