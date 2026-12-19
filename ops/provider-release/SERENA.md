# Serena provider release bundle

This is a deployment path, not another runtime or development checkout. The root
Compose and Dockerfile remain usable unchanged. The bundle produces the same
engine image and resolved Compose service except for the relocated template
recipe. Runtime UID, image name, entrypoint, health checks, memory settings,
network, and both external volumes stay as before. No deployment happens from
the review branch.

Proposed Coolify **after the exact build passes and the operator authorizes a
cutover**:

- Base Directory: `/deploy/briareus`
- Docker Compose Location: `/docker-compose.coolify.yaml`
- Watch Paths, exactly:

```text
deploy/briareus/**
ops/serena/**
src/**
```

The existing app destination, variables and volume names must not change.
The Compose context resolves to the repository root, not to the bundle folder.
The nested Dockerfile uses its own deny-by-default ignore policy and copies
the package metadata into the established in-image package root. The root
Dockerfile is not copied into the runtime filesystem; no engine code uses it.

After changing a root recipe, metadata, lockfile, README or license, run
`python3 ops/provider-release/serena_bundle.py --sync`, review the generated bundle,
and commit it with the intended change. The image reads those versioned bundle
inputs, not their root developer counterparts. The check fails if the bundle
or license inventory is stale. Never advance an autodeploy branch without an
exact green bundle check: later CI cannot cancel an already-delivered webhook.
No root wildcard or filename exception is needed in Watch Paths.

The review checks resolve both Compose files with dummy volume aliases and do
not start containers or attach volumes. The image check only builds and inspects
a disposable CI image and does not publish it.
