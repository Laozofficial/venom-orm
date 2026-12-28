# Versions and security

## Supported versions

| Version | Branch | Bug fixes until | Security fixes until |
|---------|--------|-----------------|----------------------|
| 1.x     | `1.x`  | 2.0 plus 6 months | 2.0 plus 12 months |
| 0.x     | `0.x`  | June 28, 2027 | December 28, 2027 |

Venom follows Laravel's release policy. Each line lives on its own branch (`0.x`, `1.x`, then
`2.x`). Fixes land on the oldest supported branch first and are merged forward, so every
supported line gets them.

Only the first number of a version breaks things: 1.2 to 1.3 is safe, 1.x to 2.0 is an upgrade
you plan for. A Venom 1.x app depends on `venom-framework>=1.0,<2`, so upgrading never pulls in a
breaking release by surprise.

## Reporting a vulnerability

Please do not open a public issue. Use GitHub's private vulnerability reporting on this
repository (Security, then "Report a vulnerability"). You will get an answer within a week.
