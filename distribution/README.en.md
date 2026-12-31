# USTC Reimbursement Toolkit

[中文](README.md) | English

[![Version](https://img.shields.io/badge/version-0.7.0--beta.1-orange.svg)](docs/releases/v0.7.0-beta.1.md)
[![License: AGPL-3.0-or-later](https://img.shields.io/badge/license-AGPL--3.0--or--later-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg)](#install)

A reimbursement workbench for the University of Science and Technology of China (USTC), shared by people and AI agents. Import invoices and payment records, link itineraries, split them into cases by rule, continue the online forms, handle missing items, and export Excel checklists and A4 attachments. People work from a desktop entry; agents use MCP or the CLI on the same activities and tasks.

It is for students and staff at USTC who regularly handle reimbursements for activities, projects or research groups. This is an independent community project, not an official university service. School login, SMS verification and final confirmation stay with you, on the school's own pages.

This is **0.7.0-beta.1**, a prerelease for isolated installation, document handling and interface evaluation ([bilingual release notes](docs/releases/v0.7.0-beta.1.md)). Every payment route, live export and the five-minute batch target are not yet certified, and existing 0.4 installations do not receive these security fixes automatically. The Windows offline bundle includes a pinned Python runtime and dependencies; extract it and launch the included installer.

## Install

Published packages are under [Releases](https://github.com/Rtiming/ustc-reimbursement/releases). Choose an attached `ustc-reimbursement-*.zip`, verify `SHA256SUMS`, and extract into a writable directory. GitHub's automatically generated “Source code” ZIP is a developer snapshot, not the verified installation archive.

| System | Install in the extracted directory | Check an existing installation |
| --- | --- | --- |
| Windows | `install.cmd` (PowerShell: `./install.cmd`) | `install.cmd --check` |
| macOS | `sh install.sh` or the included `.command` launcher | `sh install.sh --check` |
| Linux | `sh install.sh` | `sh install.sh --check` |

The installer downloads a pinned, project-local Python and locked dependencies. It does not change global Python, PATH, or AI client configuration. The source package needs internet access for its first installation; the Windows full offline bundle includes these dependencies. OCR models are optional: add `--with-ocr` explicitly.

```sh
sh install.sh --data-dir "/absolute/path/reimbursement data" --profile-id project_alpha --title "Project Alpha" --mode student_activity
```

On Windows, use `install.cmd` and a Windows absolute data path. Configuration starts with empty, unconfirmed rules. See [deployment](docs/en/deployment.md), [configuration](docs/en/configuration.md), and the [user guide](docs/en/user-guide.md).

## Resume an existing claim

- For a hold, use `services(query="挂单原因")`. Match the original processing note to the claim number and date.
- For missing files on an approved claim, use `services(query="挂单补附件")` and check whether the installed version supports that action. Use `services(query="补附件")` for an unsubmitted draft.
- After an interruption, keep the original request and job IDs. Follow the [user guide](docs/en/user-guide.md) to verify the outcome before continuing.

## Connect an AI agent

Merge the generated `.local/client-configs/mcp.json` service into a compatible stdio MCP client. Preserve its other services. Clients with command execution can read [AGENTS.en.md](AGENTS.en.md) and use the same JSON contract:

```json
{"method":"capabilities","params":{"intent":"materials"}}
```

Save the request and run `sh tools/reimbursement.sh call --input /absolute/path/request.json`. On Windows use `tools\reimbursement.cmd`. Read English task guidance with:

```json
{"method":"guide","params":{"topic":"quickstart","language":"en"}}
```

`mcp/tool_catalog.json` is the executable parameter and CLI/MCP route reference. Runtime messages are currently mainly Chinese; operation names, error codes, and JSON fields are stable identifiers. English documentation does not translate or alter business data.

## Capabilities and limits

| Capability | Requirements |
| --- | --- |
| Intake, policies, offline planning, PDF | Local installation, authorized source directory, current organization rules |
| Local OCR | Explicit `--with-ocr`; recognized fields remain candidates |
| Remote OCR / ledger | A separately configured provider; the maintainer's infrastructure is not bundled |
| USTC finance browser | Local Edge setup, the user's own account, case-specific authorization and readback |
| Registered batch workflow | Shared macOS/Windows test implementation; historical field records exist; exact-device acceptance remains separate |
| Linux finance browser | Unsupported |
| Mobile capture / authored spreadsheets | Optional external adapters and runtimes |

Detail PDFs and the portal's native list export are separate actions. The owner enters the verification code. Installation checks use synthetic data and do not approve real documents. See [batch workflow](docs/en/batch-workflow.md) and [validation scope](docs/en/validation.md).

## Documentation and contributions

- [Configuration](docs/en/configuration.md) · [Interfaces](docs/en/interfaces.md)
- [Rules and planning](docs/en/rules-and-planning.md) · [Materials and OCR](docs/en/materials-and-ocr.md)
- [Contributing](CONTRIBUTING.en.md) · [Security](SECURITY.en.md) · [Release maintenance](docs/en/maintenance.md)

Only public source, blank defaults, and synthetic tests belong in this repository. Keep real cases, private policies, accounts, cookies, verification codes, and runtime logs local.

Original code and documentation are licensed under [AGPL-3.0-or-later](LICENSE). Third-party packages and models retain their own licenses; see [third-party notices](THIRD_PARTY_NOTICES.en.md). The license does not grant access to university systems or establish reimbursement policy.

## Updates and repeatable deployment

Run `sh update.sh` to check, then `sh update.sh --install` to verify and install side by side. On Windows use `update.cmd`. Keep the old directory for existing cases and recovery; activate the new MCP fragment for new work. Older versions without the updater require one manual verified download first.

`sh install.sh --config /absolute/path/deployment.local.json --plan` previews a deployment without installing. Copy `distribution/deployment.example.json` to start. See [deployment](docs/en/deployment.md) for full scope and migration limits.
