# Briareus-compatible managed Serena runtime

This distribution is owned by `KobaProduction/serena-mcp`, not by the
`KobaProduction/Briareus` repository. The upstream Serena Python package remains
intact. `serena.managed_engine` is an additional private process manager,
not another public MCP endpoint or authentication authority.

One Docker application runs a bounded number of independent Serena `stdio`
process groups. Each registered project receives its own `SERENA_HOME`, writable
workspace view, language-server children and MCP transport. The Rust Briareus
Serena Hand continues to own the public MCP catalog, authentication, project
registry, expiry, authorization and idle eviction. Projects are selected via
`project_id` on the Hand; this process manager accepts only canonical workspace
paths and a private, same-UID Unix socket. It does not accept caller-selected
executables, extra CLI flags, secrets, or shell commands.

## Build and test

```sh
python3 -m unittest discover -s test/managed_engine -v
docker build -f Dockerfile.briareus -t koba-serena-mcp:local .
```

The image is built from this repository's pinned `uv.lock`, with build-isolation
wheels supplied by a separately SHA-256-verified bundle. It neither downloads
another Git clone of Serena nor compiles the Briareus Rust Hand. The upstream
`Dockerfile` remains available for upstream Docker development; Coolify uses
`Dockerfile.briareus` exclusively.

The private deployment entrypoint is `docker-compose.coolify.yaml`. It has no
public port or MCP identity. It reuses the already provisioned `workspace` and
`serena-state` volumes on the **same node/Destination** as the Rust Hand, UID
1000 and internal paths `/workspace` and `/var/lib/briareus/serena`. The external
volume selector `SERENA_STATE_VOLUME` must be the same verified existing value
on both applications. Workspace is writable only in this runtime; the Rust
Hand mounts it read-only.

For TypeScript, the protected Server toolchain is the authoritative dependency
installation when the operator configures a global `ls_base_cmd`. An untrusted
Git worktree does **not** need to be added to `trusted_project_path_patterns`:
Serena pins its `tsserver` to the version-matched `typescript` package adjacent
to the operator-provided `typescript-language-server`. A missing package or
version mismatch fails closed instead of loading the worktree's own
`node_modules`. The root-owned toolchain survives project-cache resets;
Serena's private language-server state is not a second toolchain inventory.

If a session's child process group cannot be confirmed terminated, the
provider keeps its session identity and rejects reuse of the affected project.
The private `wait` operation and a later independent `start` may repeat only
the owned child-process cleanup, never the interrupted tool execution.
A new process is admitted only after the previous group has been confirmed
closed; persistent cleanup failures remain fenced.

The private stdio bridge reports only fixed, safe failure categories when an
upstream child exits unexpectedly or a transport pump fails. A regular caller
close does not produce an error diagnostic. Categories distinguish SIGKILL,
other child exits, invalid MCP framing and I/O loss; SIGKILL alone is not
proof of an out-of-memory event. Raw child stderr, tool bodies, paths and
credentials are never logged. Unknown-outcome tool calls are never replayed.

The existing registry `projects.json` is written solely by the Rust Hand. Each
project's private Serena HOME is preserved in the same state volume; no data
migration, new volume, second project registry, shared secret or public
route is required. `SERENA_MAX_PROCESSES=0` permits multiple sessions with no
configured process-count limit; memory is still bounded by the Compose cgroup.

## Controlled replacement of the old runtime

1. Publish a validated `KobaProduction/serena-mcp` revision, and check its CI
   contracts and image build using **disposable** state and workspaces.
2. Verify the physical named workspace and Serena state volumes, UID, existing
   registry and backup/recovery. Drain active project tool calls.
3. Stop the old Briareus-owned `Engine / Serena` process owner before any new
   manager starts on those physical volumes. Never run two process owners on
   the same Serena state volume.
4. Reconfigure the **same** private Coolify application from
   `KobaProduction/Briareus` to `KobaProduction/serena-mcp`, branch `main`,
   base `/`, compose `/docker-compose.coolify.yaml` and organization-owned Git
   source. Preserve existing volume identifiers, app UUID, Destination and
   secrets. Configure the saved Coolify Watch Paths to include `src/**`,
   `ops/serena/**`, `Dockerfile.briareus*`, `docker-compose.coolify.yaml`,
   `pyproject.toml` and `uv.lock`; these are independent of Briareus's Hand
   watches. Inspect Coolify's actual saved paths before enabling auto-deploy.
5. Deploy, verify the Unix-socket health handshake and persisted registry,
   then verify concurrent symbolic operations and a rejected project-folder
   escape through the existing Rust Hand. Confirm independent Hand restart,
   manager restart, recovery and no replay after uncertain edits.
6. Only after independent consumer acceptance, retire `engines/serena` and its
   Python build/quality harness in Briareus. A source-only CI check is **not**
   production acceptance; keep the old image available for a drained rollback.

A running Python executable belongs to the external Serena runtime, not to
Briareus. Users' Python projects continue to be supported as before. The
private Unix socket is not an authenticated public transport; never expose or
mount the state volume into unrelated services.
