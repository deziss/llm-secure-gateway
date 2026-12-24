# Commercial Licensing Overview

> [!IMPORTANT]
> **Draft for Legal Review — Not Legal Advice.**
> This document describes the intended dual-licensing structure for
> **LLM Secure Gateway**. Have qualified software-licensing counsel review this
> document, [LICENSE](LICENSE), [CLA.md](CLA.md), and any executed order form
> or master agreement before relying on commercial licensing terms or making
> binding commercial claims.

## Overview

**LLM Secure Gateway** uses a **dual-licensing model**:

1. **Community Edition (`AGPL-3.0-or-later`)** — Free and open source under
   the GNU Affero General Public License v3.0 or later. Full text in
   [LICENSE](LICENSE).
2. **Commercial License (`Pro` / `Enterprise` / Custom Agreement)** — Separate
   commercial terms for organizations that want Pro/Enterprise capabilities or
   that cannot meet AGPL-3.0-or-later copyleft/network source-disclosure
   obligations.

*(Technical feature gating via Licencia is documented separately in
[docs/LICENSING.md](docs/LICENSING.md). A Licencia key controls runtime
entitlements; legal copyright rights come from [LICENSE](LICENSE) or your
executed commercial agreement.)*

## Comparison

| Topic | Community (`AGPL-3.0-or-later`) | Commercial (`Pro` / `Enterprise` / Custom) |
| :--- | :--- | :--- |
| **License** | GNU AGPL v3.0 or later ([LICENSE](LICENSE)) | Separate written commercial license agreement |
| **Price** | Free | Subscription / negotiated contract |
| **Internal use without modification** | Permitted under AGPL-3.0-or-later | Permitted under agreement |
| **Modified network / SaaS deployment** | Generally requires disclosing modified corresponding source under AGPL-3.0-or-later | Governed by the commercial agreement (closed-source modifications permitted where agreed) |
| **Feature tier** | Community gates & quotas (see [docs/LICENSING.md](docs/LICENSING.md)) | Pro / Enterprise capabilities & quotas |
| **Warranty & indemnity** | As-is, no warranty (AGPL §§ 15–16) | As specified in the signed agreement |
| **Support & SLAs** | Community issues / best effort | Per signed support schedule |

## Compliance Posture

Security capabilities shipped in the gateway (RBAC, audit logs, Fernet
encryption, capture-level controls, guardrails) are designed to support
enterprise compliance workflows, but **do not** constitute SOC 2, HIPAA, or ISO
27001 certification or attestation. See
[docs/COMPLIANCE_MAPPING.md](docs/COMPLIANCE_MAPPING.md).

## Contributor Rights Requirement

Dual licensing requires that every line shipped under a commercial license is
either owned by the copyright holder or covered by a contributor grant permitting
commercial relicensing. External contributors should review [CLA.md](CLA.md)
and [CONTRIBUTING.md](CONTRIBUTING.md) before submitting pull requests.

## Third-Party Components

Bundled Python, JavaScript, and Rust crates (`pyo3`, `blake2`, `regex`, `tokio`,
`axum`, `reqwest`, `redis`, etc.) are licensed under permissive open-source
licenses compatible with both `AGPL-3.0-or-later` and commercial distribution.
See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and the CycloneDX SBOM
attestations documented in [docs/SUPPLY_CHAIN.md](docs/SUPPLY_CHAIN.md).

## Requesting a Commercial License

To discuss a **Pro**, **Enterprise**, or custom commercial license exception
(for example, embedding or modifying the gateway inside a proprietary product
without AGPL-3.0-or-later source-disclosure obligations):

- **Contact:** `<replace-with-verified-licensing-email>` *(configure before publishing)*
- **Repository:** https://github.com/deziss/llm-secure-gateway
- **Security disclosures:** see [.github/SECURITY.md](.github/SECURITY.md)

Include your organization name, expected deployment model (internal vs
customer-facing SaaS/OEM), approximate replica/model-server scale, and whether
you plan to modify or redistribute the gateway source.
