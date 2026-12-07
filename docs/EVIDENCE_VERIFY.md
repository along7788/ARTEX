# Offline evidence verification

`artex-evidence-verify` checks an ARTEX findings Markdown ZIP (`md-zip`)
without a running ARTEX server, database, credentials or network. It reads the
archive in place and does not extract its evidence files.

## Run

Unpack the verifier distribution for your operating system, then run:

```sh
./artex-evidence-verify findings.zip
./artex-evidence-verify -json -require-bindings findings.zip
./artex-evidence-verify -sha256 <digest-received-independently> findings.zip
```

On Windows, use `artex-evidence-verify.exe`. The optional SHA-256 must reach you
through an independent trusted channel to identify the sender's copy.

| Exit status | Meaning |
| --- | --- |
| 0 | Included bindings are consistent; also used for report-only exports unless strict binding checks are requested. |
| 1 | A consistency check or digest check failed, or the input was refused. |
| 2 | Command-line usage error. |
| 3 | `-require-bindings` was requested, but the export contains no bound traffic. |

The JSON/text outcome `no-bound-traffic` means no traffic was checked. A passing
result does not prove that the capture is authentic, that findings or bindings
were not omitted, that the report is current, or that a vulnerability exists.
An independently supplied digest identifies archive bytes; it does not establish
those other properties.

## Build and distribution

From a source checkout with the Go version required by `go.mod`:

```sh
go build -o artex-evidence-verify ./cmd/artex-evidence-verify
# A separate distribution with binary, license and this README; requires Python 3:
bash scripts/package-evidence-verifier.sh linux amd64
```

Supported distribution targets are Linux amd64/arm64, macOS amd64/arm64, and
Windows amd64. The release workflow packages
`artex-evidence-verify-<os>-<arch>.zip` alongside the server distributions and
includes it in the release checksums and build provenance. Workflow runs also
provide build artifacts before a release is published.

The full source documentation in `docs/vulnerability-traffic-evidence.md`
describes checked fields, default input limits and evidence export semantics.
