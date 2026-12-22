# Compliance Control Mapping

> **Important:** LLM Secure Gateway holds **no external compliance certification or attestation**
> (no SOC 2 report, HIPAA certification, ISO 27001 certificate, or third-party audit opinion).
> The table below maps existing gateway technical controls to common framework criteria to help
> self-hosting teams evaluate and document their own compliance posture. Compliance always depends
> on your deployment environment, operational procedures, and external controls.

| Gateway Control | What It Does | SOC 2 TSC | HIPAA Technical Safeguards | ISO 27001:2022 Annex A |
| :--- | :--- | :--- | :--- | :--- |
| **Audit logging** | Records security-relevant admin, auth, SSO, key, guardrail, and MCP events with actor, target, decision, metadata, and client IP. | CC6.1, CC7.2, CC7.3 | §164.312(b) Audit controls | A.8.15 Logging |
| **RBAC & scoped virtual keys** | Enforces `ADMIN`, `MANAGER`, `DEVELOPER`, and `VIEWER` roles plus per-key/per-project model permissions, budgets, and rotation grace windows. | CC6.1, CC6.2, CC6.3 | §164.312(a)(1) Access control, §164.312(a)(2)(i) Unique user ID | A.5.15 Access control, A.8.2 Privileged access rights, A.8.3 Information access restriction |
| **Fernet encryption at rest** | Encrypts stored upstream provider keys and secrets using Fernet symmetric encryption before persistence. | CC6.1, CC6.7 | §164.312(a)(2)(iv) Encryption and decryption | A.8.24 Use of cryptography |
| **Capture levels** | Configurable payload capture (`metadata`, `redacted`, `full`) lets operators minimize or avoid storing prompt/response bodies. | CC6.1, P4.2 (data minimization) | §164.308(a)(1) / minimum-necessary support | A.8.11 Data masking, A.5.34 Privacy and protection of PII |
| **PII masking** | Detects and redacts configured PII patterns in requests and responses on proxy paths. | CC6.1, C1.1 | §164.312(e)(1) Transmission security (supplemental) | A.8.11 Data masking, A.5.34 Privacy and protection of PII |
| **Guardrail packs** | Input/output regex injection checks and 10 opt-in bundled packs (`GUARDRAIL_PACKS`) covering secrets, PII finance/health, prompt injection, jailbreak, code/shell safety, exfiltration, toxicity, SQL/NoSQL injection, and restricted topics. | CC6.1, CC7.1, CC7.2 | §164.312(c)(1) Integrity (supplemental) | A.8.26 Application security requirements, A.8.28 Secure coding |
| **OIDC, SAML 2.0 & SCIM 2.0** | Asymmetric OIDC with PKCE, XXE/XSW-hardened pure-Python SAML 2.0 SP, group-to-role sync, domain/tenant allowlists, and SCIM 2.0 provisioning with SHA-256 hashed bearer tokens. *(Pro/Enterprise)* | CC6.1, CC6.2, CC6.3 | §164.312(d) Person or entity authentication | A.5.16 Identity management, A.5.17 Authentication information, A.5.18 Access rights |
| **SSO session revocation** | Enabling SSO-only mode selectively rejects pre-existing password and legacy session cookies (preserving SSO and break-glass sessions); `POST /admin/users/{user_id}/revoke-sessions` revokes an individual user's tokens via cached state + cross-worker `cache_bus` invalidation. | CC6.2, CC6.3, CC6.6 | §164.312(a)(2)(iii) Automatic logoff / session termination (supplemental) | A.5.18 Access rights, A.8.5 Secure authentication |
| **Port-access auditing** | Host agent counts direct and proxied connections to model-serving ports; gateway attributes them to a key/owner/model or flags direct bypass attempts. | CC6.6, CC6.7, CC7.2 | §164.312(b) Audit controls | A.8.15 Logging, A.8.16 Monitoring activities, A.8.20 Network security |
| **SSRF pinning** | Guards outbound provider, OIDC, and MCP URLs against SSRF (scheme checks, private/metadata IP blocking, DNS resolution pinning). | CC6.6, CC6.7 | §164.312(e)(1) Transmission security (supplemental) | A.8.20 Network security, A.8.21 Security of network services |

## Notes

- **Shared responsibility:** Network TLS termination, database encryption/backups, secret key
  management (`AUTH_SECRET`, Fernet keys), log retention/immutability, and host OS hardening remain
  the operator's responsibility.
- **Edition scope:** OIDC, SAML 2.0, and SCIM 2.0 require a Pro or Enterprise Licencia key
  ([LICENSING.md](LICENSING.md)); the other controls listed above are available on Community
  (subject to Community quotas).
- **Guardrails are pattern-based:** Bundled guardrail packs use deterministic pattern matching (plus
  optional exemplar gating), not certified DLP or ML classification engines.
