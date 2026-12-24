# Third-Party Notices

LLM Secure Gateway incorporates open-source third-party packages across its
Python control plane, React admin UI, and Rust acceleration crates. Those
components remain licensed under their respective terms.

For the exact, machine-generated list of packages and versions in every
published container image, verify the CycloneDX SBOM attestation documented in
[docs/SUPPLY_CHAIN.md](docs/SUPPLY_CHAIN.md).

## Rust Crates (`rust/llm_gateway_core` & `rust/llm_gateway_proxy`)

Selected crates are restricted to permissive licenses compatible with both
`AGPL-3.0-or-later` and commercial dual-licensing:

| Crate | Typical License | Component |
| :--- | :--- | :--- |
| `pyo3` | `MIT OR Apache-2.0` | `llm_gateway_core` |
| `blake2` | `MIT OR Apache-2.0` | `llm_gateway_core`, `llm_gateway_proxy` |
| `regex` | `MIT OR Apache-2.0` | `llm_gateway_core` |
| `tokio` | `MIT` | `llm_gateway_proxy` |
| `axum` | `MIT` | `llm_gateway_proxy` |
| `tower` | `MIT` | `llm_gateway_proxy` |
| `http` | `MIT OR Apache-2.0` | `llm_gateway_proxy` |
| `reqwest` | `MIT OR Apache-2.0` | `llm_gateway_proxy` |
| `redis` | `BSD-3-Clause` | `llm_gateway_proxy` |
| `serde` / `serde_json` | `MIT OR Apache-2.0` | `llm_gateway_proxy` |
| `sha2` | `MIT OR Apache-2.0` | `llm_gateway_proxy` |
| `hex` | `MIT OR Apache-2.0` | `llm_gateway_proxy` |
| `bytes` | `MIT` | `llm_gateway_proxy` |
| `futures-util` | `MIT OR Apache-2.0` | `llm_gateway_proxy` |
| `tracing` / `tracing-subscriber` | `MIT` | `llm_gateway_proxy` |
| `chrono` | `MIT OR Apache-2.0` | `llm_gateway_proxy` |

## Runtime ASGI Server

- **`granian`** (default ASGI server) — `BSD-3-Clause`.
- **`uvicorn`** (optional fallback via `GATEWAY_SERVER=uvicorn`) — `BSD-3-Clause`.

## Note on License Compatibility & Legal Review

Always verify exact transitive dependency licenses from the published SBOM and
`Cargo.lock` / `requirements.base.txt` / `pnpm-lock.yaml` before commercial
redistribution. This summary is informational and not legal advice; have
qualified counsel review third-party obligations for your release artifacts.
