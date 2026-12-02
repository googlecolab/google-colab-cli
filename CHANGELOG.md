# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

The package version is derived from the git tag via `hatch-vcs`; each release
below corresponds to a tag of the same name.

## [Unreleased]

### Changed

- **ssh:** Every `colab ssh` WebSocket now sends
  `X-Colab-Client-Agent: colab-cli` and the query values
  `colab-client-agent=colab-cli` and `colab-client-agent=ssh-mode-<mode>`,
  where the mode is `interactive` for plain `colab ssh`, `cmd` for
  `colab ssh -- CMD`, and `proxy` otherwise. An attached session also sends
  `colab-client-agent=ssh-attach`.
- **ssh:** When the server rejects a connection with HTTP 429 and reports its
  SSH session limit, `colab ssh` now says the limit is reached (N of N sessions
  in use on the runtime) and that the limit depends on the Colab plan. A 429
  without a usable limit keeps the previous message.
- **sessions:** An empty `colab sessions` now says `No runtimes found for
  <account> on <site>` and that sandbox, local and custom GCE runtimes are not
  listed, instead of `No active sessions found on server.` The `--attach` error
  for an unlisted endpoint says the same for that endpoint and adds a remedy.
  Scripts that check for an empty listing should match `No runtimes found for`.

### Added

- **ssh:** `colab ssh --attach ENDPOINT` connects to a runtime opened
  elsewhere, such as a notebook (interactive shell in `/content`, `-- CMD`, or
  `--proxy-mode` bridge). The endpoint must
  be listed for the CLI's account (an unlisted endpoint is an error that names
  the CLI's account), and `--attach` never creates, stops or unassigns a
  runtime. The listed proxy URL, token, variant and machine shape
  are saved as an attached session in `sessions.json` only once a connection
  succeeds, so a failed handshake or missing key changes nothing. `-s`, `--gpu`,
  `--tpu`, `--high-mem` and `--force` are refused with `--attach`, `--force` is
  refused on attached sessions, `--rm` is ignored, an endpoint or name a CLI
  session uses is refused in favor of `colab ssh -s NAME`, and an endpoint that
  an attached session of another runtime already uses as its name is refused
  with `colab stop -s NAME`.   Handshake 401, 404,
  429 and 502 failures on attached sessions give attach-specific advice without
  suggesting `colab new`, `colab stop` or `--force`. `colab ssh` shells and
  `-- CMD` force agent, X11, and port forwarding, Kerberos credential
  delegation, tunnel devices, and connection sharing off for attached sessions
  and records sharing an attached endpoint; an `ssh` command or `Host` block of
  your own that runs `colab ssh --proxy-mode --attach` as its ProxyCommand
  keeps its own forwarding settings.
- **ssh:** `colab ssh [-s NAME] -- CMD` runs one command on an existing runtime and exits with its status. Output is byte-exact when piped (a PTY only when stdin and stdout are terminals), and it never creates a runtime. Its handshake is tagged `ssh-mode-cmd`.
- **sessions:** Track sessions attached to runtimes the CLI did not create
  in `sessions.json`, refuse unassignment for attached endpoints, make
  `colab stop`, `colab stop --all`, and `colab ssh --rm` remove attached
  sessions without stopping or unassigning their runtimes, make `colab run`
  cleanup keep its record until the runtime is released, and refuse an
  attached `NAME` in `colab new -s NAME` and `colab run -s NAME` before any
  request.
- **sessions:** Attached sessions are ssh-only: commands other than
  `colab ssh`, `colab stop`, `colab sessions` and `colab status` refuse an
  attached session before any request and point to `colab ssh -s NAME`,
  including `colab url`; commands that load an existing session, `colab url`
  and `colab ssh` also refuse a CLI session whose runtime is attached and point
  to `colab stop -s NAME`.   Shells and commands that `colab ssh` starts on an
  attached session or a record sharing an attached endpoint pass
  `-o ForwardAgent=no -o ForwardX11=no -o ControlMaster=no -o ControlPath=none
  -o ClearAllForwardings=yes -o GSSAPIDelegateCredentials=no -o Tunnel=no` to
  `ssh`, so agent, X11, and port forwarding, Kerberos credential delegation,
  tunnel devices, and connection sharing set in `~/.ssh/config` do not apply
  to them; this covers only the `ssh` that `colab ssh` starts.
- **sessions:** Without `-s`, the unique-session pick skips attached sessions,
  and when only attached sessions are stored (or remain after stale ones are
  pruned) it refuses and names `colab ssh -s NAME` and `colab stop -s NAME`, so
  bare `colab stop` never acts on an attached runtime.

### Removed

- **console:** **BREAKING:** Remove the `colab console` subcommand. Use
  `colab ssh -s NAME` for an interactive shell on the runtime and
  `colab ssh -s NAME -- CMD` for one-shot commands; where ssh can't work, pipe
  `!`-prefixed shell commands to `colab exec -s NAME`. Each `!` line is its own
  shell and IPython expands `{expr}` and `$name` in it, so start a multi-line
  script with `%%bash` and keep untrusted text out of `!` lines. Breaking, so
  it ships in a new major version.

### Fixed

- **ssh:** `colab ssh --proxy-mode -s NAME` reads the runtime listing before
  it creates a runtime named NAME. A NAME that is already one of your runtimes,
  such as a notebook's endpoint, exits 1 and points at
  `colab ssh --proxy-mode --attach NAME` instead of creating a second runtime,
  and a failed listing exits 1 without creating one. A stored session connects
  without the listing, as before.
- **run:** `colab run` cleanup forgets a CLI session whose runtime is attached
  instead of unassigning it, never unassigns an attached record, prints a
  `colab stop -s NAME` retry hint and exits non-zero when a damaged
  `sessions.json` stops cleanup, and keeps the record while exiting non-zero
  when the client refuses to unassign an attached runtime.
- **sessions:** The ProxyCommand that `colab ssh` starts for an attached session
  passes `--attach ENDPOINT`, so a record removed in between cannot make it
  create a runtime; it saves an attached record for that endpoint, named after
  the endpoint.
- **ssh:** A failed `colab ssh` handshake prints the server's response body
  with each character that cannot be printed replaced by `?`, so escape
  sequences in it never reach the terminal.

- **security:** The debug log now also masks the proxy `url` of each runtime in
  a logged runtime listing, as defense in depth: the runtime proxy token is the
  secret, and it was already masked. The runtime's host can still appear in
  urllib3's connection and request lines, such as
  `Starting new HTTPS connection (1): HOST:443`.
- **security:** On POSIX systems, a `sessions.json` file or its lock that is a
  symbolic link, is not a regular file (such as a FIFO or a directory) or
  belongs to another user is refused with a one-line error instead of being
  followed or opened, one the user owns that cannot be made private (0600) is
  refused instead of being used as it is, and a `sessions.json` file that
  cannot be read or parsed is refused instead of being read as empty.
- **ssh:** `colab --config FILE ssh` and `colab --auth adc ssh` now keep those options in the ProxyCommand that `colab ssh` starts, so it uses the same sessions file and auth provider instead of the defaults.
- **security:** Create the debug log (`~/.config/colab-cli/colab.log`),
  `sessions.json`, `settings.json` and session history files readable only by
  their owner, and tighten copies that older versions left readable by others
  the next time the CLI uses them.
- **security:** Stop writing access tokens, runtime proxy tokens, OAuth codes,
  client secrets, auth headers and cookies to the debug log. Logs written by
  older versions may contain credentials and can be deleted; if other users
  could read an old log, revoke the CLI's access in your Google Account and
  sign in again.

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
