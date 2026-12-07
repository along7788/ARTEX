# Fork builds and published images

Forking the repository gives you source code. It does not create container images
in the fork's GHCR namespace. Until your fork has published a complete release,
build from its checkout with `install.sh` or the source-build instructions in
[`INSTALL.md`](../INSTALL.md). This runs the code in that checkout without
depending on a fork image already existing.

## One prefix for all four release images

The release workflow derives a lowercase prefix from the repository running it:
`ghcr.io/<owner>/<repository>`. The panel and the three sandbox components use
that prefix and the same release tag:

| Component | Image reference |
| --- | --- |
| Panel | `<prefix>:<tag>` |
| Runner | `<prefix>-runner:<tag>` |
| Worker | `<prefix>-worker:<tag>` |
| Egress proxy | `<prefix>-egress-proxy:<tag>` |

For example, a release from `ExampleOrg/ARTEX` uses `ghcr.io/exampleorg/artex`
and its `-runner`, `-worker` and `-egress-proxy` siblings. This naming is based on
`github.repository`; it does not require editing the workflow for each fork.

Tag pushes build and push the images. Manual `workflow_dispatch` runs build
without publishing images or creating a GitHub Release. The final Release waits
for the binary build and all four image jobs to succeed. This is not an atomic
registry transaction: a failed job may leave other images already pushed, so do
not deploy a tag until the complete workflow succeeds.

The release workflow checks each GHCR image with an empty Docker configuration
to verify anonymous access. A new GHCR package can be private even after a
successful push. All four packages must have the intended public visibility for
this check to pass; the workflow does not change package visibility itself.
Private image distribution would need an explicitly chosen authentication and
release-check policy.

## Select published images explicitly

[`docker-compose.ghcr.yml`](../docker-compose.ghcr.yml) keeps the existing upstream
defaults: prefix `ghcr.io/baarai/artex` and tag `0.7.1`. These defaults do not select
fork code. `ARTEX_IMAGE_PREFIX` changes the full image repository **without a
component suffix, tag, digest or trailing slash**; `ARTEX_IMAGE_TAG` selects a
version shared by all four components. Use a lowercase prefix.

After your fork has successfully published all four images, edit the existing
`.env` and set both variables. For example, replace the following illustrative
values with your repository and a tag that actually exists:

```dotenv
ARTEX_IMAGE_PREFIX=ghcr.io/exampleorg/artex
ARTEX_IMAGE_TAG=v0.7.1-fork.1
```

Check the image names, fetch the complete set, and recreate the services:

```bash
docker compose -f docker-compose.ghcr.yml --profile build-only config --images
docker compose -f docker-compose.ghcr.yml --profile build-only pull
docker compose -f docker-compose.ghcr.yml up -d
```

The `build-only` profile includes the worker and egress proxy in the pull. The
runner starts those images per task; they are not long-running Compose services.
Keep the prefix and version explicit when updating. Setting a prefix does not
publish images, and selecting a nonexistent fork tag will fail to pull.

## Custom worker and proxy images

Existing full-image overrides remain supported:

- `ARTEX_WORKER_IMAGE` overrides the entire worker image reference.
- `ARTEX_EGRESS_PROXY_IMAGE` overrides the entire egress proxy image reference.

In the GHCR Compose file, each override is shared by the corresponding
`build-only` service and the runner environment. The image pulled by Compose is
therefore the image the runner asks the container engine to start. A full
reference may include its own tag or digest. When unset or empty, it falls back
to `ARTEX_IMAGE_PREFIX` plus the component suffix and `ARTEX_IMAGE_TAG`.

Full-image overrides take precedence even when the common prefix or tag changes.
Review them when switching repositories or versions; clear an override only
when you intend that component to follow the common release again. Custom
images must still implement the worker or proxy contract described in
[`SANDBOX.md`](SANDBOX.md).

## Installation, updates and existing configuration

`install.sh` and `update.sh` are source-build workflows. They build the panel,
runner, worker and proxy from the checkout; they do not select the GHCR Compose
file merely because an image prefix is present in `.env`. Use the explicit
Compose commands above for a published-image deployment.

The installer creates `.env` only when it is absent. For an existing file, the
scripts retain image prefix, image tag and full worker/proxy overrides. They
update build identity (`ARTEX_VERSION` / `ARTEX_REVISION`), fill a missing runner
token and record a detected nondefault container-engine socket. Image selection
variables are not rewritten. The source-build Compose file still has its own
local-image defaults, so a full worker/proxy override can intentionally select an
image other than the one just built locally.

Before using custom `COMPOSE_FILE` or override files, inspect the effective image
names for that configuration. Back up the database, data and key directories
before upgrading; database rollback follows the procedure in
[`OPS.md`](OPS.md), independently of which image prefix you select.
