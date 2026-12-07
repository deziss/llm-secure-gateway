# Supply Chain

Every published container image is traceable from source to digest.

## What ships with each image

`docker-publish.yml` builds both images
(`ghcr.io/<owner>/llm-secure-gateway` and `...-gpu-agent`) with
`docker/build-push-action` attestation enabled:

- **SLSA build provenance** (`provenance: mode=max`) — signed, non-forgeable
  metadata naming the exact source commit, workflow, and builder that produced
  the image.
- **CycloneDX SBOM** (`sbom: true`) — the full package inventory of the image,
  attached as a registry attestation.

Both attestations are multi-arch (amd64 + arm64) and travel with the image in
GHCR / Docker Hub.

## Verifying an image

The gateway GHCR package is currently **private**, so `docker login ghcr.io`
with a `read:packages` token is required before inspect or pull (see
[deploy/README.md](../deploy/README.md#authenticating-to-ghcr)). The GPU-agent
package is public and inspects anonymously.

```bash
# Provenance: which commit and workflow built this image?
docker buildx imagetools inspect ghcr.io/deziss/llm-secure-gateway:1.1.0 \
  --format '{{json .Provenance}}' | jq -r '.predicate.buildDefinition.invocationURI, .subject[0].name'

# SBOM: what is inside?
docker buildx imagetools inspect ghcr.io/deziss/llm-secure-gateway:1.1.0 \
  --format '{{json .SBOM}}'
```

Require provenance at pull time with containerd's
`--proxy-sloser`/attestation policy, or via Sigstore `cosign verify-attestation`.

## Release artifacts

`release.yml` additionally generates CycloneDX SBOMs for both images' Python
dependency trees on every version tag
(`sbom-vX.Y.Z-gateway.cdx.json`, `sbom-vX.Y.Z-gpu-agent.cdx.json`) and attaches
them to the GitHub Release, so the dependency inventory is reviewable even
without registry access. The gateway SBOM is generated from
`requirements.base.txt`, which is exactly what the image's runtime stage
installs.

## Pinning

- Runtime dependencies are pinned in `requirements.base.txt`; the agent's is
  `agent/pyproject.toml`.
- The GPU-agent compose service references an immutable digest when pinned
  (`AGENT_TAG` can be set to `sha256:...` via the image reference);
  `latest` remains the default for convenience.

## Threat model notes

- Provenance is bound to the GitHub Actions OIDC identity of this repository's
  workflow; a rehosted/retagged image will not carry matching provenance.
- SBOMs describe packages, not reachability; feed them into your own vulnerability
  scanner (Grype, Trivy) as needed.
