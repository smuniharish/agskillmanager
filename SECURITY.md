# Security policy

## Supported versions

| Version | Status | Security fixes |
| --- | --- | --- |
| 3.0.0 | In development on `master`, not yet released | Fixed on `master` before release |
| 2.0.x | Current stable release on PyPI | Yes, until 3.0.0 is released |
| 1.x | Superseded | No; upgrade to 2.0.x |

Once 3.0.0 is published it becomes the supported release line.

## Reporting a vulnerability

Report vulnerabilities privately through
[GitHub security advisories](https://github.com/smuniharish/agskillmanager/security/advisories/new).
Include affected versions, a minimal reproduction, impact and proposed mitigations.
Do not post credentials or exploitable details in public issues.

## Deployment guidance

Treat Skills as untrusted instructions. Apply application authorization, least
privilege, appropriate review, TLS and durable storage. See [security guidance](docs/security.md).
