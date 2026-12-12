# GitHub Next Projections

Install these tools in the environment that runs the Nyanpasu service. Enable the desired projections and install their trusted definitions using the [reviewer configuration guide](../packages/nyanpasu-github-reviewer/README.md#github-next-projections).

| Feature                                                                  | Runtime dependencies                                                                                                                                                                                                                                                              |
| ------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Compare CLI options, environment variables and other public declarations | [Git](git.md), Projections CLI 0.4.0, read access to the two Git revisions and the trusted definition bundle, and write access to the service state directory.                                                                                                                    |
| Run the packaged Python architecture graphs                              | `python3` 3.11+ on the service `PATH`, with syntax support for the reviewed sources. Both graphs use the standard library and the SDK supplied by the Projections CLI. They read source without installing or loading the reviewed packages.                                      |
| Run a repository-specific extractor                                      | The interpreter or executable named in its trusted definition. The Relax and Nyanpasu examples use `python3` 3.11+ and the Python SDK bundled with Projections. The built-in OpenAPI extractor runs directly in the CLI.                                                          |
| Display an architecture animation                                        | The comparison tools above, sandboxed headless Chromium or Chrome, and FFmpeg with the concat demuxer, APNG encoder/muxer and `-fps_mode` support. Text-only interface projections run with the comparison tools alone.                                                           |
| Publish to the existing PR dashboard                                     | The reviewer's [gh](github-cli.md) and [gh-slate](gh-slate.md) setup and permission to write the PR dashboard. Images need either an authenticated GitHub CLI user with push access to a suitable upload repository or Contents write access to a configured public asset branch. |

The uploader passes the image URL to gh-slate, which embeds it in the existing comment. Use `projections.assets.backend = "github-attachments"` for a native GitHub.com attachment, or `repository` and `branch` for a commit-pinned PNG in an asset repository. The native uploader uses the existing reviewer token with `gh api`. It chooses the PR repository, a writable fork, then a writable repository owned by the reviewer. The attachment URL may become readable by others only after the dashboard references it. [GitHub attachment documentation](https://docs.github.com/en/get-started/writing-on-github/working-with-advanced-formatting/attaching-files)

## Install the comparison CLI

Choose the archive for the service's OS and CPU from the [0.4.0 release](https://github.com/githubnext/projections/releases/tag/v0.4.0). For Linux x86-64, the following commands install the verified binary into an image during its build. Run them in an empty build directory with `curl`, `tar`, `xz` and `sha256sum` available.

```bash
set -e
archive=projections-cli-x86_64-unknown-linux-musl.tar.xz
release=https://github.com/githubnext/projections/releases/download/v0.4.0
curl -fsSLO "$release/$archive"
curl -fsSLO "$release/$archive.sha256"
sha256sum --check --status "$archive.sha256"
tar -xf "$archive"
install -m 0755 "${archive%.tar.xz}/projections" /usr/local/bin/projections
projections --version
```

## Architecture animations

Install Chromium with its Linux shared libraries and a compatible FFmpeg. On Debian, the `chromium` and `ffmpeg` distribution packages include their OS dependencies. A container can also mount a complete Chrome for Testing browser directory read-only. Set `PROJECTIONS_BROWSER` in the **service environment** to the in-container executable, for example `/opt/review-chromium/chrome`.

Give the service user a writable temporary directory for the browser profile. Chrome for Testing also writes its crash database under `${XDG_CONFIG_HOME:-$HOME/.config}/google-chrome-for-testing`. If the parent is managed by root, provision that browser subdirectory with the service UID and mode `0700`. A missing or unwritable crash directory can produce `chrome_crashpad_handler: --database is required` even when the browser version check succeeds. Use a container init process to reap browser children.

### Linux container sandbox

Chromium's namespace sandbox needs unprivileged user namespaces and a container policy that permits its sandbox setup. Leave `PROJECTIONS_BROWSER_NO_SANDBOX` unset. A successful `--version` check only confirms the executable loads.

In a disposable copy of the Nyanpasu deployment, the service UID was 1111, the capability set was empty, and `no-new-privileges` was enabled. The custom seccomp profile already allowed nested namespaces, but gated `chroot` on `CAP_SYS_CHROOT`. Text comparisons succeeded. Chrome stopped during startup at `sys_chroot("/proc/self/fdinfo/")`. Chrome started with the same UID, capabilities and `no-new-privileges` setting after adding one entry to the test profile's `syscalls` list.

```json
{ "names": ["chroot"], "action": "SCMP_ACT_ALLOW" }
```

This rule applies to processes using that container profile. With Chrome for Testing 145.0.7632.6, Chromium reported PID namespaces, network namespaces and Seccomp-BPF enabled. FFmpeg 6.1.1 encoded the [Relax #961 replay](../packages/nyanpasu-github-reviewer/examples/relax/replay/dashboard.md) as a looping 112-frame APNG.

### Verify as the service user

Run these checks as the service user inside the container. For a packaged Chromium on the service `PATH`, substitute `chromium` for `"$PROJECTIONS_BROWSER"`.

```bash
"$PROJECTIONS_BROWSER" --version
ffmpeg -hide_banner -encoders | grep -w apng
ffmpeg -hide_banner -muxers | grep -w apng
ffmpeg -hide_banner -demuxers | grep -w concat
ffmpeg -hide_banner -h full 2>&1 | grep -w -- -fps_mode
```

To exercise the browser and encoder together, run a review with an enabled, changed graph and `dry_run = true` using a fresh test state directory. Check that `review-inventory.projections` reports `status: changed` and an `image` path. Set `image` to that path and decode the file to check the visual frames.

```bash
ffmpeg -v error -i "$image" -f framemd5 -
```
