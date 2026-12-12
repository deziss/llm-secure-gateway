"""OIDC single sign-on (licence capability ``sso``).

oidc.py          discovery, JWKS, code exchange and ID-token validation (httpx + pyjwt)
state.py         stateless Fernet-sealed login state cookie + relative-only ``next``
provisioning.py  identity linking, user provisioning, role mapping, SSO-only policy
router.py        /auth/sso/* browser endpoints and /admin/sso-providers admin API
"""
