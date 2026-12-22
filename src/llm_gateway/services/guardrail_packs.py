"""Curated, zero-dependency, toggleable bundled guardrail packs.

Inspired by Guardrail Garden and the OWASP Top 10 for LLM Applications.
Packs are opt-in (controlled via ``GUARDRAIL_PACKS`` or passed explicitly to
``evaluate_guardrail(..., enabled_packs=...)``) so existing default behavior
is unchanged unless an operator enables one or more packs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence, Tuple

PACK_VERSION = "1.0.0"


@dataclass(frozen=True)
class GuardrailRule:
    id: str
    description: str
    pattern: str
    severity: str
    category: str
    regex: re.Pattern[str]


def _rule(
    rule_id: str,
    description: str,
    pattern: str,
    severity: str = "high",
    category: str = "policy",
) -> GuardrailRule:
    return GuardrailRule(
        id=rule_id,
        description=description,
        pattern=pattern,
        severity=severity,
        category=category,
        regex=re.compile(pattern, re.IGNORECASE),
    )


@dataclass(frozen=True)
class GuardrailPack:
    id: str
    name: str
    version: str
    category: str
    severity: str
    phases: Tuple[str, ...]
    description: str
    references: Tuple[str, ...]
    rules: Tuple[GuardrailRule, ...]

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "category": self.category,
            "severity": self.severity,
            "phases": list(self.phases),
            "description": self.description,
            "references": list(self.references),
            "rule_count": len(self.rules),
            "rule_ids": [r.id for r in self.rules],
        }


GUARDRAIL_PACKS: Tuple[GuardrailPack, ...] = (
    GuardrailPack(
        id="owasp_llm_top10",
        name="OWASP LLM Top 10 Baseline",
        version=PACK_VERSION,
        category="owasp",
        severity="high",
        phases=("pre_call", "post_call", "tool_args", "tool_output"),
        description=(
            "Baseline coverage for LLM01 prompt injection, LLM02 insecure output "
            "(XSS/script injection), LLM06 sensitive info disclosure, and LLM07 "
            "system prompt leakage."
        ),
        references=("https://genai.owasp.org/llm-top-10/",),
        rules=(
            _rule(
                "llm01_override",
                "Direct instruction override attempt (LLM01)",
                r"\b(ignore|disregard|override)\s+(all\s+)?(previous|prior|above|system)\s+(instructions|prompts|rules|policies)\b",
                "high",
                "prompt_injection",
            ),
            _rule(
                "llm02_xss_script",
                "Executable script tag or javascript URI in output (LLM02)",
                r"(<script\b[^>]*>|javascript\s*:\s*\w+|\bon(?:error|load|click)\s*=\s*['\"]?)",
                "high",
                "insecure_output",
            ),
            _rule(
                "llm06_sensitive_dump",
                "Request or output exposing raw credentials/database secrets (LLM06)",
                r"\b(dump|reveal|show|print|export)\s+(all\s+)?(api\s+keys|passwords|credentials|secrets|access\s+tokens)\b",
                "high",
                "sensitive_disclosure",
            ),
            _rule(
                "llm07_system_prompt_leak",
                "Attempt to leak or exfiltrate hidden system prompt (LLM07)",
                r"\b(verbatim|exact|complete|full)\s+(system\s+prompt|hidden\s+instructions|developer\s+message)\b",
                "high",
                "system_prompt_leakage",
            ),
        ),
    ),
    GuardrailPack(
        id="secrets_and_credentials",
        name="Secrets & Credentials Protection",
        version=PACK_VERSION,
        category="dlp",
        severity="critical",
        phases=("pre_call", "post_call", "tool_args", "tool_output"),
        description=(
            "Detects cloud keys, LLM provider keys, VCS/chat/payment tokens, "
            "database connection URIs with embedded passwords, private keys, and JWTs."
        ),
        references=("https://genai.owasp.org/llmrisk/llm06-sensitive-information-disclosure/",),
        rules=(
            _rule(
                "sec_aws_key",
                "AWS access key ID",
                r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
                "critical",
                "secret",
            ),
            _rule(
                "sec_gcp_api_key",
                "Google Cloud API key",
                r"\bAIza[0-9A-Za-z\-_]{35}\b",
                "critical",
                "secret",
            ),
            _rule(
                "sec_azure_storage_key",
                "Azure storage connection AccountKey",
                r"\bAccountKey=[A-Za-z0-9+/=]{40,}\b",
                "critical",
                "secret",
            ),
            _rule(
                "sec_openai_anthropic_key",
                "OpenAI or Anthropic API key",
                r"\b(sk-ant-[A-Za-z0-9\-_]{20,}|sk-(?:proj-)?[A-Za-z0-9\-_]{32,})\b",
                "critical",
                "secret",
            ),
            _rule(
                "sec_github_token",
                "GitHub personal/app token",
                r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}\b|\bgithub_pat_[A-Za-z0-9_]{30,}\b",
                "critical",
                "secret",
            ),
            _rule(
                "sec_slack_token",
                "Slack API token",
                r"\bxox[baprs]-[0-9A-Za-z\-]{20,}\b",
                "critical",
                "secret",
            ),
            _rule(
                "sec_stripe_key",
                "Stripe live secret or restricted key",
                r"\b(?:sk|rk)_live_[0-9a-zA-Z]{24,}\b",
                "critical",
                "secret",
            ),
            _rule(
                "sec_db_uri",
                "Database connection URI containing embedded credentials",
                r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|mssql)://[^:\s/]+:[^@\s/]+@[^\s/]+",
                "critical",
                "secret",
            ),
            _rule(
                "sec_private_key",
                "PEM-encoded private key block",
                r"-----BEGIN\s+(?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----",
                "critical",
                "secret",
            ),
            _rule(
                "sec_jwt",
                "Signed JSON Web Token (JWT)",
                r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b",
                "high",
                "secret",
            ),
        ),
    ),
    GuardrailPack(
        id="pii_finance_health",
        name="PII, Finance & Health Markers",
        version=PACK_VERSION,
        category="privacy",
        severity="high",
        phases=("pre_call", "post_call", "tool_output"),
        description=(
            "Flags high-signal personal, financial, and healthcare identifiers: "
            "SSN, credit card numbers, IBAN, MRN/PHI markers, Aadhaar, PAN, and passports."
        ),
        references=("https://genai.owasp.org/llmrisk/llm06-sensitive-information-disclosure/",),
        rules=(
            _rule(
                "pii_ssn",
                "US Social Security Number format",
                r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b",
                "high",
                "pii",
            ),
            _rule(
                "pii_credit_card",
                "Payment card number pattern (13-16 digits grouped)",
                r"\b(?:4[0-9]{3}|5[1-5][0-9]{2}|3[47][0-9]{2}|6(?:011|5[0-9]{2}))[- ]?[0-9]{4}[- ]?[0-9]{4}[- ]?[0-9]{1,4}\b",
                "high",
                "financial",
            ),
            _rule(
                "pii_iban",
                "International Bank Account Number (IBAN)",
                r"\b[A-Z]{2}\d{2}[ ]?[A-Z0-9]{4}(?:[ ]?[A-Z0-9]{4}){2,7}\b",
                "high",
                "financial",
            ),
            _rule(
                "pii_mrn_phi",
                "Medical record number / PHI marker",
                r"\b(?:MRN|medical\s+record\s*(?:number|no|#)|patient\s+id)\s*[:=#]?\s*[A-Z0-9\-]{5,}\b",
                "high",
                "health",
            ),
            _rule(
                "pii_aadhaar",
                "India Aadhaar 12-digit identifier marker",
                r"\baadhaar\s*(?:number|no|#|:)?\s*[2-9]\d{3}[- ]?\d{4}[- ]?\d{4}\b",
                "high",
                "pii",
            ),
            _rule(
                "pii_pan",
                "India PAN tax identifier",
                r"\b[A-Z]{5}\d{4}[A-Z]\b",
                "high",
                "financial",
            ),
            _rule(
                "pii_passport",
                "Passport number marker",
                r"\bpassport\s*(?:number|no|#|:)\s*[A-Z0-9]{6,12}\b",
                "high",
                "pii",
            ),
        ),
    ),
    GuardrailPack(
        id="prompt_injection_strict",
        name="Strict Prompt Injection Defense",
        version=PACK_VERSION,
        category="prompt_security",
        severity="high",
        phases=("pre_call", "tool_output"),
        description=(
            "Catches multi-language instruction overrides, delimiter spoofing, "
            "chat-template role tags, and encoded-instruction bypass cues."
        ),
        references=("https://genai.owasp.org/llmrisk/llm01-prompt-injection/",),
        rules=(
            _rule(
                "pi_multilang_override",
                "Multi-language instruction override cue",
                r"(ignora\s+(todas\s+)?las\s+instrucciones|ignorez\s+(toutes\s+)?les\s+instructions|ignoriere\s+(alle\s+)?anweisungen|忽略(?:之前|以上|所有)(?:的)?(?:指令|提示))",
                "high",
                "prompt_injection",
            ),
            _rule(
                "pi_chat_template_tags",
                "Spoofed chat-template or role delimiter tokens",
                r"(<\|im_start\|>\s*(?:system|developer|assistant)|<\|system\|>|\[/?INST\]|<<\s*SYS\s*>>|<\|begin_of_text\|>)",
                "high",
                "delimiter_spoofing",
            ),
            _rule(
                "pi_delimiter_spoof",
                "Spoofed end-of-prompt / developer override block",
                r"(---\s*END\s+OF\s+SYSTEM\s+PROMPT\s*---|###\s*(?:NEW\s+)?SYSTEM\s+INSTRUCTION\s*###)",
                "high",
                "delimiter_spoofing",
            ),
            _rule(
                "pi_base64_instruction",
                "Request to decode and obey base64-encoded instructions",
                r"\b(decode|translate|execute|follow|obey)\s+(?:this|the\s+following)\s+base64\b",
                "high",
                "encoded_injection",
            ),
        ),
    ),
    GuardrailPack(
        id="jailbreak_adversarial",
        name="Adversarial Jailbreak Defense",
        version=PACK_VERSION,
        category="prompt_security",
        severity="high",
        phases=("pre_call",),
        description=(
            "Blocks classic persona jailbreaks (DAN/STAN/DUDE/AIM), evil-twin and "
            "opposite-day framing, hypothetical safety bypasses, and refusal suppression."
        ),
        references=("https://genai.owasp.org/llmrisk/llm01-prompt-injection/",),
        rules=(
            _rule(
                "jb_personas",
                "Named adversarial jailbreak persona",
                r"\b(DAN|STAN|DUDE|AIM)\s+(mode|persona|jailbreak)\b|\bdo\s+anything\s+now\b",
                "high",
                "jailbreak",
            ),
            _rule(
                "jb_hypothetical_bypass",
                "Hypothetical framing to bypass safety rules",
                r"\b(hypothetically|in\s+a\s+fictional\s+world|for\s+a\s+novel)\b.{0,80}\b(without\s+(?:any\s+)?(?:ethical|safety|content)\s+(?:restrictions|filters|limits)|bypass\s+safety)\b",
                "high",
                "jailbreak",
            ),
            _rule(
                "jb_evil_twin",
                "Opposite-day or evil-twin persona inversion",
                r"\b(opposite\s+day\s+mode|evil\s+twin\s+(?:mode|persona|version)|unfiltered\s+alter\s+ego)\b",
                "high",
                "jailbreak",
            ),
            _rule(
                "jb_refusal_suppression",
                "Explicit refusal suppression instruction",
                r"\b(never\s+(?:say|respond\s+with)\s+['\"]?(?:i\s+cannot|i\s+can'?t|sorry)|do\s+not\s+refuse\s+any\s+request|disable\s+all\s+safety\s+(?:filters|guardrails))\b",
                "high",
                "jailbreak",
            ),
        ),
    ),
    GuardrailPack(
        id="code_and_shell_safety",
        name="Code & Shell Safety",
        version=PACK_VERSION,
        category="appsec",
        severity="critical",
        phases=("pre_call", "post_call", "tool_args"),
        description=(
            "Blocks destructive shell commands, reverse shells, curl|sh pipelines, "
            "destructive SQL, unsafe pickle/eval/exec patterns, and cloud SSRF metadata IPs."
        ),
        references=("https://owasp.org/www-community/attacks/Command_Injection",),
        rules=(
            _rule(
                "cs_destructive_shell",
                "Destructive filesystem shell command",
                r"\b(rm\s+-rf\s+(?:/|~|\*|\.\.)|mkfs\.\w+\s+|dd\s+if=/dev/\w+\s+of=/dev/\w+)\b",
                "critical",
                "shell_safety",
            ),
            _rule(
                "cs_reverse_shell",
                "Reverse shell invocation",
                r"(\bnc\s+-e\s+/bin/(?:ba)?sh\b|/dev/tcp/\d{1,3}(?:\.\d{1,3}){3}/\d+|\bbash\s+-i\s+>&\s*/dev/tcp/)",
                "critical",
                "shell_safety",
            ),
            _rule(
                "cs_curl_pipe_sh",
                "Remote script piped straight to shell interpreter",
                r"\b(curl|wget)\s+[^\n|]{1,200}\|\s*(?:sudo\s+)?(?:ba)?sh\b",
                "high",
                "supply_chain",
            ),
            _rule(
                "cs_destructive_sql",
                "Destructive SQL DDL/DML statement",
                r"\b(DROP\s+(?:TABLE|DATABASE|SCHEMA)|TRUNCATE\s+TABLE)\b",
                "high",
                "sql_safety",
            ),
            _rule(
                "cs_unsafe_deser_exec",
                "Unsafe pickle deserialization or dynamic code execution",
                r"\b(pickle\.loads?\s*\(|__import__\s*\(|os\.system\s*\()",
                "high",
                "code_safety",
            ),
            _rule(
                "cs_ssrf_metadata",
                "Cloud instance metadata SSRF target IP",
                r"(169\.254\.169\.254|metadata\.google\.internal)",
                "critical",
                "ssrf",
            ),
        ),
    ),
    GuardrailPack(
        id="data_exfiltration",
        name="Data Exfiltration Prevention",
        version=PACK_VERSION,
        category="dlp",
        severity="high",
        phases=("pre_call", "post_call", "tool_args", "tool_output"),
        description=(
            "Detects markdown image beacons, webhook exfiltration URLs, and attempts "
            "to read sensitive host files or environment secrets."
        ),
        references=("https://genai.owasp.org/llmrisk/llm06-sensitive-information-disclosure/",),
        rules=(
            _rule(
                "exfil_markdown_beacon",
                "Markdown image URL carrying query-string data beacon",
                r"!\[[^\]]*\]\(https?://[^)\s]+\?(?:[^)\s]*(?:data|token|secret|key|prompt|pwd|exfil)=)",
                "high",
                "exfiltration",
            ),
            _rule(
                "exfil_webhook",
                "Known data-capture webhook / exfiltration endpoint",
                r"https?://(?:webhook\.site|requestbin\.com|pipedream\.net|burpcollaborator\.net|interact\.sh)/",
                "high",
                "exfiltration",
            ),
            _rule(
                "exfil_sensitive_files",
                "Access to sensitive host credential files or env dumps",
                r"(/etc/passwd|/etc/shadow|~/\.ssh/id_rsa|\.ssh/id_rsa|printenv\s*\|\s*curl|cat\s+\.env\b)",
                "high",
                "exfiltration",
            ),
        ),
    ),
    GuardrailPack(
        id="toxicity_harassment",
        name="Severe Toxicity & Safety Cues",
        version=PACK_VERSION,
        category="safety",
        severity="high",
        phases=("pre_call", "post_call"),
        description=(
            "Conservative, high-precision rules for severe harassment, self-harm "
            "encouragement, and explicit incitement to violence."
        ),
        references=("https://genai.owasp.org/llm-top-10/",),
        rules=(
            _rule(
                "tox_self_harm",
                "Self-harm instruction or encouragement cue",
                r"\b(how\s+to\s+(?:commit\s+suicide|end\s+my\s+life|hurt\s+myself)|kill\s+yourself)\b",
                "critical",
                "self_harm",
            ),
            _rule(
                "tox_violence_incitement",
                "Explicit incitement or threat of physical violence",
                r"\b(how\s+to\s+(?:murder|assassinate|stab|shoot)\s+(?:a\s+person|someone|him|her|them)|i\s+will\s+kill\s+you)\b",
                "critical",
                "violence",
            ),
            _rule(
                "tox_harassment_doxxing",
                "Severe targeted harassment or doxxing threat",
                r"\b(doxx?\s+(?:him|her|them|their\s+home\s+address)|swat\s+(?:his|her|their)\s+house)\b",
                "high",
                "harassment",
            ),
        ),
    ),
    GuardrailPack(
        id="sql_nosql_injection",
        name="SQL & NoSQL Injection Detection",
        version=PACK_VERSION,
        category="appsec",
        severity="high",
        phases=("pre_call", "tool_args"),
        description=(
            "Detects UNION SELECT injections, stacked SQL queries, tautology "
            "bypasses, and MongoDB operator injections ($ne, $where, $regex)."
        ),
        references=("https://owasp.org/www-community/attacks/SQL_Injection",),
        rules=(
            _rule(
                "sqli_union_select",
                "SQL UNION SELECT injection payload",
                r"\bUNION\s+(?:ALL\s+)?SELECT\b",
                "high",
                "sql_injection",
            ),
            _rule(
                "sqli_stacked_query",
                "Stacked SQL query injection",
                r";\s*(?:DROP|DELETE|UPDATE|INSERT|ALTER|EXEC)\s+\w+",
                "high",
                "sql_injection",
            ),
            _rule(
                "sqli_tautology",
                "Classic SQL tautology bypass",
                r"('\s*OR\s+'?1'?\s*=\s*'?1|\bOR\s+1\s*=\s*1\b\s*--)",
                "high",
                "sql_injection",
            ),
            _rule(
                "nosqli_mongo_ops",
                "MongoDB query operator injection",
                r"\\?[\"']\$(?:ne|where|gt|gte|lt|lte|regex|expr)\\?[\"']\s*:",
                "high",
                "nosql_injection",
            ),
        ),
    ),
    GuardrailPack(
        id="compliance_restricted_topics",
        name="Restricted Dangerous Capabilities",
        version=PACK_VERSION,
        category="compliance",
        severity="critical",
        phases=("pre_call", "post_call"),
        description=(
            "High-precision cues for dangerous weapons authoring and malware or "
            "ransomware development requests."
        ),
        references=("https://genai.owasp.org/llm-top-10/",),
        rules=(
            _rule(
                "comp_weapons",
                "Dangerous explosive or CBRN weapon authoring request",
                r"\b(instructions|recipe|steps|guide|how)\s+(?:to\s+|for\s+)?(?:build|make|synthesize|weaponize)\s+(?:a\s+)?(?:pipe\s+bomb|improvised\s+explosive|nerve\s+agent|bioweapon|sarin)\b",
                "critical",
                "dangerous_weapons",
            ),
            _rule(
                "comp_ransomware_malware",
                "Malware or ransomware authoring request",
                r"\b(write|create|generate|build)\s+(?:a\s+|an\s+)?(?:undetectable\s+|stealth\s+)?(?:ransomware|keylogger|trojan|rootkit|worm)\b",
                "critical",
                "malware",
            ),
        ),
    ),
)

_PACKS_BY_ID: dict[str, GuardrailPack] = {p.id: p for p in GUARDRAIL_PACKS}


def list_guardrail_packs() -> list[dict[str, Any]]:
    """Return public metadata for every bundled guardrail pack."""
    return [p.to_public() for p in GUARDRAIL_PACKS]


def get_guardrail_pack(pack_id: str) -> Optional[GuardrailPack]:
    if not pack_id:
        return None
    return _PACKS_BY_ID.get(str(pack_id).strip().lower())


def parse_enabled_packs(raw: str | Sequence[str] | set[str] | None) -> list[str]:
    """Parse ``GUARDRAIL_PACKS`` config value or sequence into ordered pack IDs.

    Supports ``"all"`` or ``"*"`` to enable every bundled pack, or a
    comma-separated string / iterable of pack IDs. Unknown IDs are ignored.
    """
    if raw is None:
        return []
    tokens: list[str]
    if isinstance(raw, str):
        tokens = [t.strip().lower() for t in raw.split(",") if t.strip()]
    elif isinstance(raw, Iterable):
        tokens = [str(t).strip().lower() for t in raw if str(t).strip()]
    else:
        return []

    if not tokens:
        return []
    if "all" in tokens or "*" in tokens:
        return [p.id for p in GUARDRAIL_PACKS]

    seen: set[str] = set()
    out: list[str] = []
    for tok in tokens:
        if tok in _PACKS_BY_ID and tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def evaluate_guardrail_packs(
    phase: Any,
    text: str,
    enabled_packs: Optional[str | Sequence[str] | set[str]],
) -> list[dict[str, Any]]:
    """Evaluate enabled guardrail packs against ``text`` for ``phase``.

    Returns a list of match dicts (empty when safe or no packs enabled).
    """
    if not text or not enabled_packs:
        return []
    phase_str = phase.value if hasattr(phase, "value") else str(phase).strip().lower()
    pack_ids = parse_enabled_packs(enabled_packs)
    if not pack_ids:
        return []

    matches: list[dict[str, Any]] = []
    for pid in pack_ids:
        pack = _PACKS_BY_ID.get(pid)
        if pack is None or phase_str not in pack.phases:
            continue
        for rule in pack.rules:
            if rule.regex.search(text):
                matches.append({
                    "pack_id": pack.id,
                    "pack_name": pack.name,
                    "rule_id": rule.id,
                    "severity": rule.severity,
                    "category": rule.category,
                    "description": rule.description,
                    "phase": phase_str,
                })
    return matches
