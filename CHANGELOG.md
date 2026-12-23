# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

The package version is derived from the git tag via `hatch-vcs`; each release
below corresponds to a tag of the same name.

## [Unreleased]

### Changed

- **ssh:** Every `colab ssh` WebSocket now sends `X-Colab-Client-Agent: colab-cli` and the query values `colab-client-agent=colab-cli` and `colab-client-agent=ssh-mode-<mode>`, where the mode is `interactive` for plain `colab ssh`, `cmd` for `colab ssh -- CMD`, and `proxy` otherwise.
- **ssh:** When the server rejects a connection with HTTP 429 and reports its
  SSH session limit, `colab ssh` now says the limit is reached (N of N sessions
  in use on the runtime) and that the limit depends on the Colab plan. A 429
  without a usable limit keeps the previous message.
- **ssh:** `colab ssh --proxy-mode -s NAME` (unless `--no-create` or `--recreate`
  is passed, including existing `~/.ssh/config` `ProxyCommand` entries) no longer
  re-creates a session Colab ended, or starts auto-creating one more than once
  per 6 hours unless it was stopped with `colab stop` or `--rm` after a
  connection that stayed open at least a minute; `--recreate` overrides this for
  one hand-run command and must not go in a `~/.ssh/config` ProxyCommand.
- **history:** The session history log now sits beside the sessions file (next to
  a global `--config` file; default `~/.config/colab-cli/history`, created with
  mode 0700 when new; existing `--config` logs remain in
  `~/.config/colab-cli/history` and are not moved automatically), and malformed,
  non-object, or invalid UTF-8 lines are skipped.

### Added

- **ssh:** `colab ssh [-s NAME] -- CMD` runs one command on an existing runtime and exits with its status. Output is byte-exact when piped (a PTY only when stdin and stdout are terminals), and it never creates a runtime. Its handshake is tagged `ssh-mode-cmd`.
- **ssh:** `colab ssh` uses `~/.ssh/colab_cli_ecdsa` when it and its `.pub` exist, ahead of `id_ecdsa` and `id_ed25519`, for the interactive shell, `-- CMD` and `--proxy-mode`.
- **ssh:** Without `--identity` or a usable key, `colab ssh` creates a 384-bit ECDSA key at `~/.ssh/colab_cli_ecdsa` on first use and reuses it (runs started at the same time share one key), and tells users with only an RSA key why it did not use that key.
- **ssh:** `colab ssh` names the `IdentityFile` line to add to `~/.ssh/config`
  whenever it creates or, in `--proxy-mode`, picks `~/.ssh/colab_cli_ecdsa`.
- **ssh:** `colab ssh --config HOST` writes a Host block to `~/.ssh/config`, so
  `ssh HOST` and VS Code (plus untested Cursor and JetBrains Gateway; in Gateway
  set username `root` and pick the key manually) connect to an existing Colab
  runtime through the CLI. The block runs the CLI by absolute path with the new
  `--proxy-mode --no-create`, so the host never creates a runtime.

### Removed

- **console:** **BREAKING:** Remove the `colab console` subcommand. Use
  `colab ssh -s NAME` for an interactive shell on the runtime and
  `colab ssh -s NAME -- CMD` for one-shot commands; where ssh can't work, pipe
  `!`-prefixed shell commands to `colab exec -s NAME`. Each `!` line is its own
  shell and IPython expands `{expr}` and `$name` in it, so start a multi-line
  script with `%%bash` and keep untrusted text out of `!` lines. Breaking, so
  it ships in a new major version.

### Fixed

- **ssh:** `colab --config FILE ssh` and `colab --auth adc ssh` now keep those options in the ProxyCommand that `colab ssh` starts, so it uses the same sessions file and auth provider instead of the defaults.
- **ssh:** A global `--config` path, session name or `--identity` path containing `%`
  no longer breaks interactive `colab ssh` or `colab ssh -- CMD`; OpenSSH used to
  expand it (`%r` became the remote user name (`root`) and `%x` aborted ssh).
- **security:** Create the debug log (`~/.config/colab-cli/colab.log`),
  `sessions.json`, `settings.json` and session history files readable only by
  their owner, and tighten copies that older versions left readable by others
  the next time the CLI uses them.
- **security:** Stop writing access tokens, runtime proxy tokens, OAuth codes,
  client secrets, auth headers and cookies to the debug log. Logs written by
  older versions may contain credentials and can be deleted; if other users
  could read an old log, revoke the CLI's access in your Google Account and
  sign in again.
- **ssh:** `colab ssh` now checks its key before creating a runtime, and exits 2
  if `--identity` is empty or names a missing file, a directory or a path it
  can't open, if a key has no private key file and its `.pub` is blank,
  unreadable or not UTF-8 (`--identity`, `id_ecdsa` or `id_ed25519`), or if it
  can't create the default key. With a private key beside such a `.pub`, it
  derives the public key from the private key.

## [0.7.1] - 2026-09-14

### Fixed

- **build:** Pin core metadata to version 2.4 for both the wheel and the sdist.
  hatchling 1.32.0 bumped its default to 2.5, which our publishing pipeline
  rejects, so 0.7.0 was built but never reached PyPI. `colab ssh` (added in
  0.7.0) was therefore unavailable to anyone installing from PyPI.

## [0.7.0] - 2026-09-03

### Changed

- **deps:** Bump cryptography from 49.0.0 to 50.0.0 (#98), and pyasn1 from 0.6.3 to 0.6.4 (#87).
- **lockfile:** Upgrade lockfile dependencies via `uv lock --upgrade`. (#67)
- **skill:** Move the CLI help skill details into a dedicated `SKILL.md`. (#55)
- **docs:** Update `AGENTS.md` with instructions for the release tagging workflow. (#66)

### Added

- **ssh:** Add `colab ssh` command to provide secure SSH-over-WebSocket direct access to the Colab runtime VM. (#88)
- **execution:** Add `--env KEY=VALUE` flag to `colab run` and `colab exec` commands to allow injecting custom environment variables into the running kernel. (#65)
- **session:** Add `--high-mem` flag to machine shape selection when creating a new session to support high-RAM resources. (#105)

### Fixed

- **session:** Surface a friendly error message on 412 GPU/TPU allocation failure instead of printing a raw traceback. (#112)
- **runtime:** Support both `ColabKernelClient` and standard `KernelClient` in the runtime layer to improve compatibility across environments. (#95)

## [0.6.0] - 2026-06-16

### Changed

- **auth:** OAuth2 login now uses a remote copy-paste flow instead of a
  localhost callback server. The CLI prints an authorization URL with
  `redirect_uri=https://sdk.cloud.google.com/applicationdefaultauthcode.html`
  and `token_usage=remote`, then reads the pasted code from stdin. This works
  in headless/remote environments where a browser cannot reach a local
  callback port. (#54)

### Added

- **display output:** Rich rendering for `display_data` output via a shared
  `render_display_data()` helper. HTML is converted with `html2text` and
  rendered as Markdown, following a `text/markdown > text/html > text/plain`
  priority; `text/plain` is wrapped with `Text.from_ansi` to preserve embedded
  ANSI escapes. Applied consistently across `exec`, `console`/`repl`, and
  automation call sites. (#58)

### Fixed

- **keep-alive:** Replace the `RuntimeService/KeepAliveAssignment` RPC on
  `colab.pa.googleapis.com` with a Tunnel Frontend (TFE) HTTP ping
  (`GET /tun/m/<endpoint>/keep-alive/` with `X-Colab-Tunnel: Google`) on
  `colab.research.google.com`, authenticated by the user's own bearer token.
  The old RPC required `serviceusage` consumer access to Colab's internal
  project and returned HTTP 403 `USER_PROJECT_DENIED` for every external user,
  causing their sessions to be idle-pruned within minutes. The TFE ping needs
  no project entitlement; because the VM often does not answer on this path, a
  `ReadTimeout` is treated as success while genuine HTTP errors propagate.
  (#14, #61)

### Removed

- Dead grpc-web client-registry / API-key code path and the now-irrelevant
  `colaboratory`-scope / `pa.googleapis.com` pre-flight remediation messaging,
  superseded by the TFE keep-alive ping. (#61)

[0.7.0]: https://github.com/googlecolab/google-colab-cli/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/googlecolab/google-colab-cli/compare/v0.5.11...v0.6.0
