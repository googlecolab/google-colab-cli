# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


import typer
from typing_extensions import Annotated

from colab_cli.secrets import SecretStore

secretApp = typer.Typer(
    name="secret",
    help="Manage local secrets for userdata.get() in CLI scripts.",
    no_args_is_help=True,
)

_store = SecretStore()


@secretApp.command(name="set")
def secret_set(
    key: Annotated[str, typer.Argument(help="Secret name.")],
    value: Annotated[
        str,
        typer.Option(
            "--value", "-v",
            prompt="Secret value",
            hide_input=True,
            help="Secret value. Prompted securely if omitted.",
        ),
    ] = ...,
):
    """Store a secret in the OS keyring."""
    _store.set(key, value)
    typer.echo(f"Secret '{key}' saved.")


@secretApp.command(name="get")
def secret_get(
    key: Annotated[str, typer.Argument(help="Secret name to retrieve.")],
):
    """Print a stored secret value."""
    val = _store.get(key)
    if val is None:
        typer.echo(f"Secret '{key}' not found.", err=True)
        raise typer.Exit(1)
    typer.echo(val)


@secretApp.command(name="list")
def secret_list():
    """List stored secret names."""
    keys = _store.list_keys()
    if not keys:
        typer.echo("No secrets stored.")
        return
    for k in sorted(keys):
        typer.echo(k)


@secretApp.command(name="delete")
def secret_delete(
    key: Annotated[str, typer.Argument(help="Secret name to delete.")],
):
    """Remove a secret from the OS keyring."""
    if _store.delete(key):
        typer.echo(f"Secret '{key}' deleted.")
    else:
        typer.echo(f"Secret '{key}' not found.", err=True)
        raise typer.Exit(1)


def register(app: typer.Typer):
    app.add_typer(secretApp)
