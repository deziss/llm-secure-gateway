# Contributing to LLM Secure Gateway

All contributors must follow the [Code of Conduct](CODE_OF_CONDUCT.md).

## Development Setup

**Prerequisites:** Docker & Docker Compose (recommended), Python 3.14+, Git.

```bash
git clone https://github.com/deziss/llm-secure-gateway.git
cd llm-secure-gateway
cp .env.example .env
docker compose up -d
```

- Admin Dashboard: `http://localhost:6130/admin/dashboard`
- API docs: `http://localhost:6130/docs`

## Testing

PRs must maintain or increase coverage with zero regressions:

```bash
docker run --rm \
  -e ENCRYPTION_KEY=dGVzdC1rZXktMTIzNDU2Nzg5MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTI= \
  -e AUTH_SECRET=test-auth-secret-32-chars-long-0123456789 \
  -e DATABASE_URL="sqlite+aiosqlite:///:memory:" \
  -e REDIS_URL="" \
  llm-gateway:v0.13.0-py314 pytest tests/ -v
```

## Pull Request Checklist

- Branch off `main` (e.g., `feat/new-provider`, `fix/quarantine-timeout`).
- Use [Conventional Commits](https://www.conventionalcommits.org/): `feat(...)`, `fix(...)`, `docs(...)`, `refactor(...)`, `test(...)`.
- Update [`docs/API_REFERENCE.md`](docs/API_REFERENCE.md) and [`README.md`](README.md) when changing routes or backend features.
- Do not commit keys, credentials, or personal tokens.

## Licensing & CLA

Dual-licensed under **AGPL-3.0-or-later** (Community) and commercial terms ([COMMERCIAL_LICENSE.md](COMMERCIAL_LICENSE.md)). External contributors must review and accept [CLA.md](CLA.md) *(draft pending legal review and automation)* and disclose any third-party code and its license in the PR.
