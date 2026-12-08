"""The ``better-colab`` command-line entry point."""

from better_colab import (
    account_commands,
    commands,
    controller_commands,
    drive_auth_commands,
    drive_mount_commands,
    durable_commands,
    execution_commands,
    file_commands,
    notebook_commands,
    session_commands,
    ssh_commands,
    usage_commands,
)
from colab_cli.cli import create_app


app = create_app(
    help_text="Better Colab CLI",
    include_drive=False,
    durable_wrappers=True,
)
account_commands.register(app)
commands.register(app)
drive_auth_commands.register(app)
drive_mount_commands.register(app)
durable_commands.register(app)
execution_commands.register(app)
file_commands.register(app)
controller_commands.register(app)
session_commands.register(app)
notebook_commands.register(app)
ssh_commands.register(app)
usage_commands.register(app)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
