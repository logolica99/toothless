<p align="center"><img src="images/toothless-logo.png" alt="Toothless dragon logo" width="320"></p>

<h1 align="center">Toothless</h1>

<p align="center">A private, web-first AI workspace with a Mac control plane and a protected Ubuntu execution worker.</p>

<p align="center"><strong>One conversation interface. Durable execution records. Owner-controlled authorization.</strong></p>

Toothless is a self-hosted assistant for project conversations, saved context, and computer-assisted work. The private website is the primary interface: Memory Explorer connects project context and artifacts, Console holds conversations and task activity, and System Status reports the health of the services and worker. OpenCode runs in the Ubuntu guest rather than as a general shell on the Mac host.

The Mac mini hosts the authenticated web application and trusted core runtime. A protected worker supervisor manages the Ubuntu VM through the repository's Tart and Softnet startup path. Supabase stores owner-scoped web accounts, conversations, messages, and run projections; host-owned records remain authoritative for dispatch identity, grants, and worker reconciliation.

## Product areas

### Memory Explorer

Search saved project context and inspect how projects, tasks, memories, and files connect. Select a graph node to review its source, related records, and memory history. The explorer is for discovery and provenance; it does not start tasks or dispatch worker activity.

<p align="center"><img src="images/readme/memory-explorer.png" alt="Memory Explorer showing record search, a connected-record graph, and selected memory provenance" width="960"></p>

### Console

Use the private Console for persistent conversations with stable URLs, saved messages, task progress, and results. New conversations are created when the first message is sent. Depending on the current owner-selected execution policy, a request may require an exact one-run approval or enter the durable VM-autonomous queue. Approval cards show the applicable capabilities and limits before a one-shot run is authorized.

<p align="center"><img src="images/readme/console.png" alt="Toothless Console showing a conversation, task result, sidebar, and message composer" width="960"></p>

### System Status

Review the read-only operations dashboard for application health, worker readiness, resource measurements, queue state, and recent task history. Opening the dashboard does not start the VM or dispatch work. Displayed measurements are reported only when captured; missing telemetry is not inferred from a successful task.

<p align="center"><img src="images/readme/system-status.png" alt="System Status dashboard with health, host, Ubuntu VM, policy, resource, and task cards" width="960"></p>

## Architecture

```mermaid
flowchart LR
    Owner["Owner's browser"] -->|"Tailnet HTTPS"| Serve["Tailscale Serve<br/>private routes"]
    Serve --> Web["Mac web service<br/>login · UI · authenticated APIs"]
    Web --> DB[("Supabase PostgreSQL<br/>owner-scoped web data · RLS")]
    Web -->|"fixed local wake only"| Core["Mac core runtime<br/>durable dispatcher · grants · reconciliation"]
    Core --> HostState[("Host-owned execution ledger<br/>and runtime state")]
    Core -->|"pinned-host-key SSH<br/>fixed worker protocol"| Worker["Protected Ubuntu VM<br/>Tart + Softnet"]
    Supervisor["Protected worker supervisor<br/>sole VM lifecycle owner"] -->|"ops/worker/start.sh"| Worker
    Worker --> OpenCode["OpenCode CLI<br/>task-specific profile"]
    Worker -->|"validated DNS relay"| DNS["Mac DNS relay"]
    Worker -->|"public egress is available"| Internet["Model provider and public services"]
```

The web and core services are separate user-scoped macOS services. The web service owns the private site and authenticated API; it cannot issue arbitrary commands to the core. The core validates durable run state and exact authorization before dispatching through the existing pinned-key worker interface. The protected-worker supervisor is the only service that starts or recovers the VM, and it uses `ops/worker/start.sh` so the established Softnet and DNS protections are applied and checked.

The VM-native OpenCode profile is designed for useful project work, but it is not a hard external-effects sandbox: it has rootless shell and child-process access, public outbound network access, and access to guest-local OpenCode authentication. Treat requests as potentially capable of external side effects. Do not assume that a natural-language instruction alone technically prevents publishing, remote writes, or credential use. The separate mediated-tool broker is not the active execution path and remains disabled/unattested.

## Current capabilities

- Administrator login, owner-scoped Supabase persistence, stable conversation URLs, conversation rename/delete, and paginated history.
- OpenCode-generated titles for new conversations, using a dedicated no-tools title profile.
- Durable task admission, exact one-run approval, persisted execution events, authenticated event streaming, and result/artifact display.
- An owner-enabled VM-autonomous queue policy, with one global execution slot and activity-aware runtime monitoring; long-run execution, queue continuation, cancellation, recovery, and revocation acceptance are still in progress.
- Read-only operational status and a provenance-oriented memory graph; neither page is an execution control surface.

## Authorization and current status

The Console supports owner-authenticated conversations and exact one-run approvals. The owner has also enabled the `vm-autonomous-v1` standing policy for automatic queue admission; worker availability and execution authorization are separate controls. Phase 09.1.10 is still in acceptance: a long-running activity-aware profile is deployed, but owner-operated validation of a run over the old 120-second limit, sequential queue continuation, cancellation and child-process termination, failure recovery, and policy revocation remains outstanding. Do not treat those capabilities as fully accepted until the [current status](docs/status.md) and [Phase 09.1.10 report](reports/phase-09-1-10-restricted-autonomy.md) say so.

Telegram polling is inactive in the web-first deployment. Historical Telegram records are retained, but this README does not describe Telegram as the current task interface. The private web application uses administrator login and Supabase-backed sessions; the database DSN remains host-only and is not sent to the browser or VM.

## Security and operational boundaries

- Keep the Mac web, core, and worker-supervisor services under their managed LaunchAgents; do not start unmanaged copies.
- Start or recover the Ubuntu VM only through `ops/worker/start.sh`. Direct Tart invocation bypasses the protected network setup.
- SSH uses a pinned guest host key and a dedicated identity. The Mac home directory, SSH agent, database DSN, and host credentials are not mounted into Ubuntu.
- Supabase access is mediated by the Mac host with strict TLS verification, a restricted runtime role, owner-scoped sessions, and row-level security. Supabase is not an execution authorization source.
- One-shot web grants authorize one exact run. The standing VM-autonomous policy is a separate owner-controlled setting; it does not make the guest's shell/network capabilities narrower.
- VM-autonomous runs use the configured total-runtime and step ceilings, with meaningful-activity and stall monitoring. These controls bound duration; they do not prevent every external side effect.
- Public network egress and guest-local provider credentials remain within the VM trust boundary. DNS can carry data. Do not submit secrets or sensitive material unless its processing by the selected model and guest is acceptable.
- The System Status page is read-only. Historical task records and reports can include incomplete or uncertain outcomes; a process exit or UI label alone is not proof that requested work succeeded.

## Development

Install the locked development dependencies:

```bash
uv sync --locked --extra dev
```

Run the personal-agent, worker, and security tests:

```bash
uv run --no-sync pytest tests/personal_agent
```

Run lint, type, import-boundary, and worker static checks:

```bash
uv run --no-sync ruff check nanobot/personal_agent nanobot/worker/ssh_backend.py nanobot/worker/execution_store.py ops/worker/opencode_task_runner.py tests/personal_agent
uv run --no-sync basedpyright nanobot/personal_agent nanobot/worker/ssh_backend.py nanobot/worker/execution_store.py ops/worker/opencode_task_runner.py
uv run --no-sync python -m scripts.check_import_boundaries
ops/worker/test-static.sh
```

Deterministic tests do not replace live verification of the Mac services, Supabase, SSH identity, model provider, or protected VM boundary. Current evidence and open acceptance items are recorded in [status](docs/status.md) and the [phase reports](reports/).

## Documentation

- [Architecture](docs/architecture.md)
- [Feature map](docs/features.md)
- [Current status](docs/status.md)
- [Web console setup](docs/web-console-setup.md)
- [Worker VM operations](docs/worker-vm.md)
- [File handling and security](docs/file-security.md)
- [Implementation plan](INSTRUCTIONS.md)
- [Phase reports](reports/)

## Nanobot credit

Toothless builds on the open-source [Nanobot](https://github.com/HKUDS/nanobot) project by HKUDS and its contributors. It reuses selected Python gateway and Telegram foundations; Nanobot's other features are not automatically Toothless capabilities. See [the reuse decision](docs/decisions/0001-adopt-nanobot-v0.4.1.md), [upstream map](docs/upstream-map.md), [LICENSE](LICENSE), and [third-party notices](THIRD_PARTY_NOTICES.md).
