"""Compact, versioned capability discovery for shell-only consumers."""

from __future__ import annotations

from better_colab.errors import ExitCode, api_error
from better_colab.models import (
    ArgumentSpec,
    CapabilitiesResult,
    CommandCapability,
    Limits,
)
from better_colab.protocol import (
    DEFAULT_EXECUTION_LIMIT,
    DEFAULT_NOTEBOOK_CELL_LIMIT,
    DEFAULT_OUTPUT_PAGE_BYTES,
    INTERNAL_PROTOCOL_VERSION,
    MAX_COLLECTION_LIMIT,
    MAX_CONTROLLER_REQUEST_BYTES,
    MAX_OUTPUT_PAGE_BYTES,
    MAX_RESPONSE_BYTES,
    MIN_OUTPUT_PAGE_BYTES,
    SCHEMA_VERSION,
    page_items,
)


def _arg(
    name: str,
    type: str,
    *,
    required: bool = False,
    repeatable: bool = False,
    default=None,
    choices: list[str] | None = None,
    conflicts_with: list[str] | None = None,
) -> ArgumentSpec:
    return ArgumentSpec(
        name=name,
        type=type,
        required=required,
        repeatable=repeatable,
        default=default,
        choices=choices,
        conflicts_with=conflicts_with,
    )


COMMANDS: tuple[CommandCapability, ...] = (
    CommandCapability(
        name="account add",
        summary="Register an isolated named account profile.",
        arguments=[
            _arg("name", "string", required=True),
            _arg("email", "string"),
            _arg("auth_provider", "enum", default="oauth2", choices=["oauth2", "adc"]),
            _arg("oauth_config", "path"),
            _arg("activate", "boolean", default=False),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="account current",
        summary="Show the resolved active account profile.",
        arguments=[_arg("format", "enum", default="text", choices=["text", "json"])],
    ),
    CommandCapability(
        name="account list",
        summary="List all registered account profiles.",
        arguments=[_arg("format", "enum", default="text", choices=["text", "json"])],
    ),
    CommandCapability(
        name="account remove",
        summary="Remove a named account profile and its isolated local state.",
        arguments=[
            _arg("name", "string", required=True),
            _arg("force", "boolean", default=False),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="account rename",
        summary="Rename an account profile and move its isolated local directory.",
        arguments=[
            _arg("old_name", "string", required=True),
            _arg("new_name", "string", required=True),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="account use",
        summary="Set the default active account profile.",
        arguments=[
            _arg("name", "string", required=True),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="capabilities",
        summary="Discover schema versions, limits, commands, and argument shapes.",
        arguments=[
            _arg("command", "string"),
            _arg("cursor", "cursor"),
            _arg("limit", "integer", default=DEFAULT_EXECUTION_LIMIT),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="controller start",
        summary="Elect and start the persistent per-user controller.",
        arguments=[_arg("format", "enum", default="text", choices=["text", "json"])],
    ),
    CommandCapability(
        name="controller status",
        summary="Observe controller state without starting it.",
        arguments=[_arg("format", "enum", default="text", choices=["text", "json"])],
    ),
    CommandCapability(
        name="controller stop",
        summary="Stop the controller; force records active work as uncertain.",
        arguments=[
            _arg("force", "boolean", default=False),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="doctor",
        summary="Inspect local controller and configuration health.",
        arguments=[_arg("format", "enum", default="text", choices=["text", "json"])],
    ),
    CommandCapability(
        name="controller check-state",
        summary="Inspect offline state copies under verified ownership locks.",
        arguments=[_arg("format", "enum", default="text", choices=["text", "json"])],
    ),
    CommandCapability(
        name="controller recover",
        summary="Preserve evidence and export quarantined candidates; never promote or resume.",
        arguments=[_arg("output_dir", "path", required=True)],
    ),
    CommandCapability(
        name="drive-auth authorize",
        summary="Create exact Drive read-only ADC inside one durable runtime.",
        arguments=[
            _arg("session", "string", required=True),
            _arg("oauth_config", "path"),
            _arg("no_open_browser", "boolean", default=False),
            _arg("timeout", "seconds", default=600),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="drive-auth clear",
        summary="Explicitly delete the VM-local Drive credential.",
        arguments=[
            _arg("session", "string", required=True),
            _arg("confirm", "boolean", default=False),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="drive-auth revoke",
        summary="Revoke remotely, deleting locally only after proven success.",
        arguments=[
            _arg("session", "string", required=True),
            _arg("confirm", "boolean", default=False),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="drive-auth status",
        summary="Refresh-check and report non-secret credential metadata.",
        arguments=[
            _arg("session", "string", required=True),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="drive-mount clear",
        summary="Delete stored headless DriveFS credentials (separate from drive-auth).",
        arguments=[_arg("format", "enum", default="text", choices=["text", "json"])],
    ),
    CommandCapability(
        name="drive-mount consent-status",
        summary="Inspect non-secret local DriveFS credential status.",
        arguments=[_arg("format", "enum", default="text", choices=["text", "json"])],
    ),
    CommandCapability(
        name="drive-mount mount",
        summary="Mount Google Drive headlessly via DriveFS (read-only by default).",
        arguments=[
            _arg("session", "string", required=True),
            _arg("mountpoint", "string", default="/content/drive"),
            _arg("read_only", "boolean", default=True),
            _arg("confirm_full_drive", "boolean", default=False),
            _arg("timeout", "seconds", default=90),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="drive-mount status",
        summary="Check whether DriveFS is mounted on a session without listing Drive files.",
        arguments=[
            _arg("session", "string", required=True),
            _arg("mountpoint", "string", default="/content/drive"),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="drive-mount umount",
        summary="Unmount DriveFS from a session.",
        arguments=[
            _arg("session", "string", required=True),
            _arg("mountpoint", "string", default="/content/drive"),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="execution batch cancel",
        summary="Request cancellation of a durable cell batch.",
        arguments=[
            _arg("batch_id", "uuid", required=True),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="execution batch start",
        summary="Queue selected notebook cells as one ordered durable batch.",
        arguments=[
            _arg("session", "string", required=True),
            _arg("notebook", "path", required=True),
            _arg("cell_id", "string", repeatable=True, conflicts_with=["cell_index"]),
            _arg("cell_index", "integer", repeatable=True, conflicts_with=["cell_id"]),
            _arg("continue_on_error", "boolean", default=False),
            _arg("detach", "boolean", default=False),
            _arg("wait_timeout", "seconds"),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="execution batch status",
        summary="Observe batch and child execution states.",
        arguments=[
            _arg("batch_id", "uuid", required=True),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="execution batch wait",
        summary="Wait for batch progress without polling.",
        arguments=[
            _arg("batch_id", "uuid", required=True),
            _arg("timeout", "seconds"),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="execution cancel",
        summary="Cancel queued work or request a verified kernel interrupt.",
        arguments=[_arg("execution_id", "uuid", required=True)],
    ),
    CommandCapability(
        name="execution list",
        summary="List durable execution records.",
        arguments=[
            _arg("session", "string"),
            _arg("cursor", "cursor"),
            _arg("limit", "integer", default=DEFAULT_EXECUTION_LIMIT),
        ],
    ),
    CommandCapability(
        name="execution output",
        summary="Read one stable bounded output page.",
        arguments=[
            _arg("execution_id", "uuid", required=True),
            _arg("cursor", "cursor"),
            _arg("max_bytes", "integer", default=DEFAULT_OUTPUT_PAGE_BYTES),
        ],
    ),
    CommandCapability(
        name="execution prune",
        summary="Preview or confirm deletion of terminal execution data.",
        arguments=[
            _arg("before", "timestamp", required=True),
            _arg("session", "string"),
            _arg("dry_run", "boolean", default=True, conflicts_with=["confirm"]),
            _arg("confirm", "boolean", default=False, conflicts_with=["dry_run"]),
        ],
    ),
    CommandCapability(
        name="execution start",
        summary="Durably queue one exact source snapshot without allocating a VM.",
        arguments=[
            _arg("session", "string", required=True),
            _arg("file", "path", conflicts_with=["notebook", "stdin"]),
            _arg("notebook", "path", conflicts_with=["file", "stdin"]),
            _arg("cell_id", "string", conflicts_with=["cell_index"]),
            _arg("cell_index", "integer", conflicts_with=["cell_id"]),
            _arg("expected_source_sha256", "sha256"),
            _arg("idempotency_key", "string"),
            _arg("execution_timeout", "seconds"),
            _arg("detach", "boolean", default=False),
            _arg("wait_timeout", "seconds"),
            _arg("secret", "string", repeatable=True),
            _arg("secrets_file", "path"),
            _arg("dry_run", "boolean", default=False),
        ],
    ),
    CommandCapability(
        name="execution status",
        summary="Observe one execution without changing its state.",
        arguments=[
            _arg("execution_id", "uuid", required=True),
            _arg(
                "include",
                "enum",
                repeatable=True,
                choices=["provenance", "transitions", "traceback"],
            ),
        ],
    ),
    CommandCapability(
        name="execution wait",
        summary="Condition-wait and include the first bounded output page.",
        arguments=[
            _arg("execution_id", "uuid", required=True),
            _arg("timeout", "seconds"),
            _arg("cursor", "cursor"),
            _arg("max_bytes", "integer", default=DEFAULT_OUTPUT_PAGE_BYTES),
        ],
    ),
    CommandCapability(
        name="file download",
        summary="Stream-download a remote file or directory with optional SHA-256 verification.",
        arguments=[
            _arg("remote_path", "string", required=True),
            _arg("local_path", "path", required=True),
            _arg("session", "string"),
            _arg("recursive", "boolean", default=False),
            _arg("expected_sha256", "sha256", conflicts_with=["recursive"]),
            _arg("retries", "integer", default=3),
            _arg("timeout", "seconds", default=120),
            _arg("skip_existing", "boolean", default=False),
            _arg("progress", "boolean", default=False),
            _arg("min_free_mb", "integer", default=512),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="file ls",
        summary="List remote files or directory entries with cursor pagination.",
        arguments=[
            _arg("path", "string", default="content"),
            _arg("session", "string"),
            _arg("cursor", "cursor"),
            _arg("limit", "integer", default=DEFAULT_NOTEBOOK_CELL_LIMIT),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="file mkdir",
        summary="Create a remote directory (including missing parents).",
        arguments=[
            _arg("path", "string", required=True),
            _arg("session", "string"),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="file rm",
        summary="Remove a remote file or directory.",
        arguments=[
            _arg("path", "string", required=True),
            _arg("session", "string"),
            _arg("recursive", "boolean", default=False),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="file stat",
        summary="Inspect remote file or directory metadata.",
        arguments=[
            _arg("path", "string", required=True),
            _arg("session", "string"),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="file upload",
        summary="Upload a local file or directory to a durable session.",
        arguments=[
            _arg("local_path", "path", required=True),
            _arg("remote_path", "string", required=True),
            _arg("session", "string"),
            _arg("recursive", "boolean", default=False),
            _arg("retries", "integer", default=3),
            _arg("timeout", "seconds", default=120),
            _arg("chunk_mb", "integer", default=8),
            _arg("skip_existing", "boolean", default=False, conflicts_with=["compress"]),
            _arg("concurrency", "integer", default=1),
            _arg("compress", "boolean", default=False, conflicts_with=["skip_existing"]),
            _arg("progress", "boolean", default=False),
            _arg("include_ignored", "boolean", default=False),
            _arg("ignore", "string", repeatable=True),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="notebook cell",
        summary="Inspect one path-namespaced cell with source.",
        arguments=[
            _arg("path", "path", required=True),
            _arg("cell_id", "string", conflicts_with=["index"]),
            _arg("index", "integer", conflicts_with=["cell_id"]),
        ],
    ),
    CommandCapability(
        name="notebook cells",
        summary="List notebook cell metadata without source or outputs.",
        arguments=[
            _arg("path", "path", required=True),
            _arg("cursor", "cursor"),
            _arg("limit", "integer", default=DEFAULT_NOTEBOOK_CELL_LIMIT),
        ],
    ),
    CommandCapability(
        name="notebook ids assign",
        summary="Explicitly assign missing cell IDs under a notebook hash guard.",
        arguments=[
            _arg("path", "path", required=True),
            _arg("expected_notebook_sha256", "sha256", required=True),
        ],
    ),
    CommandCapability(
        name="notebook update",
        summary="Atomically replace one cell source under an optional hash guard.",
        arguments=[
            _arg("path", "path", required=True),
            _arg("cell_id", "string", conflicts_with=["index"]),
            _arg("index", "integer", conflicts_with=["cell_id"]),
            _arg("file", "path", conflicts_with=["stdin"]),
            _arg("expected_sha256", "sha256"),
        ],
    ),
    CommandCapability(
        name="notebook write-output",
        summary="Explicitly write complete guarded execution output to a notebook.",
        arguments=[_arg("execution_id", "uuid", required=True)],
    ),
    CommandCapability(
        name="session ensure",
        summary="Return an existing named session or explicitly allocate it.",
        arguments=[
            _arg("name", "string", required=True),
            _arg("gpu", "string", conflicts_with=["tpu"]),
            _arg("tpu", "string", conflicts_with=["gpu", "gpu_fallback"]),
            _arg("gpu_fallback", "string", repeatable=True, conflicts_with=["tpu"]),
            _arg("high_mem", "boolean", default=False),
            _arg("free_only", "boolean", default=False),
            _arg("max_tier", "string"),
            _arg("min_balance", "number"),
            _arg("min_vram", "number"),
            _arg("retries", "integer", default=0),
            _arg("backoff", "seconds", default=5),
            _arg("refusal_backoff", "seconds", default=120),
            _arg("max_duration", "seconds"),
            _arg("idle_timeout", "seconds"),
            _arg("dry_run", "boolean", default=False),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="session intents list",
        summary="List durable allocation intents in the active profile.",
        arguments=[
            _arg("state", "string"),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="session intents reconcile",
        summary="Verify remote assignments and clear stale ambiguous allocation intents.",
        arguments=[
            _arg("name", "string"),
            _arg("dry_run", "boolean", default=False),
            _arg("force", "boolean", default=False),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="session list",
        summary="List sessions in the active profile.",
        arguments=[
            _arg("remote", "boolean", default=False),
            _arg("all", "boolean", default=False),
        ],
    ),
    CommandCapability(
        name="session probe",
        summary="Perform a nonce-verified kernel readiness probe.",
        arguments=[
            _arg("name", "string", required=True),
            _arg("timeout", "seconds", default=10),
        ],
    ),
    CommandCapability(
        name="session status",
        summary="Observe one session without executing a readiness probe.",
        arguments=[_arg("name", "string", required=True)],
    ),
    CommandCapability(
        name="session stop",
        summary="Unassign one named session or verify remote endpoint cleanup without local state.",
        arguments=[
            _arg("name", "string", conflicts_with=["endpoint"]),
            _arg("endpoint", "string", conflicts_with=["name"]),
        ],
    ),
    CommandCapability(
        name="session watchdog cancel",
        summary="Stop a running VM-side auto-stop/idle-stop watchdog.",
        arguments=[
            _arg("name", "string", required=True),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="session watchdog extend",
        summary="Extend a running VM-side watchdog deadline.",
        arguments=[
            _arg("name", "string", required=True),
            _arg("add_seconds", "seconds", required=True),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="session watchdog set",
        summary="Install or update a VM-side auto-stop/idle-stop watchdog.",
        arguments=[
            _arg("name", "string", required=True),
            _arg("max_duration", "seconds"),
            _arg("idle_timeout", "seconds"),
            _arg("check_interval", "seconds", default=30),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="session watchdog status",
        summary="Inspect VM-side watchdog state and deadline.",
        arguments=[
            _arg("name", "string", required=True),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="ssh forward",
        summary="Forward a remote VM port to 127.0.0.1 over /colab/ssh.",
        arguments=[
            _arg("session", "string", required=True),
            _arg("remote_port", "integer", required=True),
            _arg("local_port", "integer"),
            _arg("identity", "path"),
        ],
    ),
    CommandCapability(
        name="ssh proxy",
        summary="Act as an OpenSSH ProxyCommand WebSocket-stdio bridge over /colab/ssh.",
        arguments=[
            _arg("session", "string", required=True),
            _arg("identity", "path"),
        ],
    ),
    CommandCapability(
        name="ssh run",
        summary="Run a non-interactive shell command on a session over /colab/ssh.",
        arguments=[
            _arg("session", "string", required=True),
            _arg("command", "string", required=True, repeatable=True),
            _arg("identity", "path"),
            _arg("timeout", "seconds"),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
    CommandCapability(
        name="usage",
        summary="Show Colab compute-unit balance, hourly burn rate, and active assignments.",
        arguments=[
            _arg("all", "boolean", default=False),
            _arg("format", "enum", default="text", choices=["text", "json"]),
        ],
    ),
)

COMMAND_BY_NAME = {command.name: command for command in COMMANDS}


def normalize_command_name(value: str) -> str:
    return " ".join(value.strip().lower().replace(".", " ").split())


def get_capabilities(
    *,
    command: str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_EXECUTION_LIMIT,
) -> CapabilitiesResult:
    if limit < 1 or limit > MAX_COLLECTION_LIMIT:
        raise api_error(
            "INVALID_LIMIT",
            f"limit must be between 1 and {MAX_COLLECTION_LIMIT}",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="use_a_supported_limit",
        )

    if command is not None:
        normalized = normalize_command_name(command)
        selected = COMMAND_BY_NAME.get(normalized)
        if selected is None:
            raise api_error(
                "COMMAND_NOT_FOUND",
                f"Unknown command: {command}",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
                suggested_action="run_capabilities",
            )
        page = [selected]
        next_cursor = None
    else:
        try:
            page, next_cursor = page_items(COMMANDS, cursor=cursor, limit=limit)
        except ValueError as error:
            raise api_error(
                "INVALID_CURSOR",
                str(error),
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="restart_pagination",
            ) from error

    return CapabilitiesResult(
        schema_versions=[SCHEMA_VERSION],
        internal_protocol_versions=[INTERNAL_PROTOCOL_VERSION],
        limits=Limits(
            response_bytes=MAX_RESPONSE_BYTES,
            output_page_bytes=DEFAULT_OUTPUT_PAGE_BYTES,
            output_page_min_bytes=MIN_OUTPUT_PAGE_BYTES,
            output_page_max_bytes=MAX_OUTPUT_PAGE_BYTES,
            execution_page_default=DEFAULT_EXECUTION_LIMIT,
            notebook_cell_page_default=DEFAULT_NOTEBOOK_CELL_LIMIT,
            collection_page_max=MAX_COLLECTION_LIMIT,
            controller_request_bytes=MAX_CONTROLLER_REQUEST_BYTES,
        ),
        commands=page,
        next_cursor=next_cursor,
    )
