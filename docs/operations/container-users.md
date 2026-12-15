---
type: operations
summary: Non-root identities and writable storage for OpenShip application containers.
status: current
date: 2026-12-03
---

# OpenShip application container users

Images built from `apps/api/Dockerfile` and `apps/web/Dockerfile` run their
application processes as UID/GID `1000:1000`. This covers the API, worker,
relay, migration/bootstrap commands, development web server, and production
web server. Dependency installs run as that same identity, so the application trees
are owned by `1000` from creation and neither application image re-owns a
populated tree recursively; `node:22-alpine` already provides the UID/GID 1000
identity, so the web images reuse it instead of adding a second one. The
production web server listens on container port 8080 so it does not need a
privileged port.

The standard PostgreSQL and NATS images retain their own supported runtime
users. OpenSandbox is configured separately: only its manager receives the
Docker socket. A process that can control that socket remains host-privileged
in effect, regardless of its container UID. API, worker, gateway and generated
workloads must not receive the socket.

## Connector key files

The API and worker read the connector encryption and idempotency keyrings from
`/run/secrets`. The key loader requires a regular file with no group/other
permissions and an owner matching the process UID or root. With the application
running as UID 1000, provision both host key files as owner UID 1000 with mode
`0600`; a root-owned `0600` file is not readable by the non-root process even
though root is an allowed owner. Compose mounts this directory read-only; do not
loosen permissions to make a key readable.

## Messaging credentials and TLS files

The API, worker, relay and messaging-bootstrap containers also read role-specific
NATS credential files (and, in production, the NATS CA certificate). The
`scripts/init_messaging.py` provisioner creates its directory as mode `0700`
and files as `0600`, owned by the user that runs it. Run it as UID 1000 for the
default application identity, or securely transfer ownership of the generated
directory and app-readable files to UID 1000 while preserving restrictive
modes. Do not make NATS passwords or private TLS keys group/world readable.
The NATS server's own TLS private key must remain readable by the NATS server
identity; verify that separately when provisioning or rotating messaging
material.

## Storage root when upgrading an existing installation

The unified storage root is a host directory, bind-mounted read-write into the
`api` and `worker` containers at `/var/lib/openship/workspaces`; the named
`artifactdata` volume is gone. Rootful Compose bind mounts keep numeric
ownership and the application containers run as UID/GID `1000`, so the host
directory must be owned by `1000:1000` for the application to write to it. The
initialization scripts create it as the invoking host user.

Before switching an installation with an existing artifact volume to the new
images:

1. Back up the old artifact volume and record its exact name
   (`openship-dev_artifactdata` for the default development project, or
   `openship_artifactdata` in production; a custom project name changes the
   development name). This is a clean start: old artifact
   bytes are not migrated automatically and stay in the old volume until an
   operator copies them deliberately.
2. Stop every API/worker process that can write artifacts.
3. Point `WORKSPACE_HOST_ROOT` at the storage host directory and make it owned
   by UID/GID `1000` before the first mount, for example:

   ```sh
   mkdir -p <storage-host-directory>
   chown -R 1000:1000 <storage-host-directory>
   ```

4. Verify the directory ownership and contents, then recreate the API and
   worker with the new images and run `init-artifacts`.

Do not run the example against a directory another live writer is using, or
without a recoverable backup. Changing ownership alters metadata only and does
not rewrite artifact contents. The repository change does not modify or migrate
any running container or volume automatically.
