# Security policy

## Supported versions

| Version | Status | Security fixes |
| --- | --- | --- |
| 3.0.x | [Current stable release line on PyPI](https://pypi.org/project/agskillmanager/) | Yes |
| 2.0.x | Superseded | No; upgrade to 3.0.x |
| 1.x | Superseded | No; upgrade to 3.0.x |

## Reporting a vulnerability

Report vulnerabilities privately through
[GitHub security advisories](https://github.com/smuniharish/agskillmanager/security/advisories/new).
Include affected versions, a minimal reproduction, impact and proposed mitigations.
Do not post credentials or exploitable details in public issues.

## Deployment guidance

Treat Skills as untrusted instructions. Apply application authorization, least
privilege, appropriate review, TLS and durable storage. See [security guidance](docs/security.md).
