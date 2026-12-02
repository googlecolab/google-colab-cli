import json
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

import typer
from typing_extensions import Annotated


DEFAULT_BALANCE = Decimal("1000")


def _default_state_path() -> Path:
    return Path.home() / ".config" / "colab-cli" / "paper-trading.json"


def _decimal(value: str, name: str) -> Decimal:
    try:
        result = Decimal(value)
    except (InvalidOperation, ValueError):
        raise typer.BadParameter(f"{name} must be a valid number")
    if not result.is_finite():
        raise typer.BadParameter(f"{name} must be finite")
    return result


def _load(path: Path) -> dict:
    if not path.exists():
        raise typer.BadParameter("Paper-trading state is not initialized. Run 'colab paper-trading init'.")
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise typer.BadParameter(f"Could not read paper-trading state: {exc}")
    if state.get("currency") != "USD":
        raise typer.BadParameter("Unsupported persisted currency; only USD is allowed")
    return state


def _save(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def _serialize(state: dict) -> dict:
    result = dict(state)
    result["cash"] = str(state["cash"])
    result["positions"] = {
        symbol: {
            "quantity": str(position["quantity"]),
            "average_price": str(position["average_price"]),
        }
        for symbol, position in state["positions"].items()
    }
    return result


def _deserialize(raw: dict) -> dict:
    raw = dict(raw)
    raw["cash"] = Decimal(str(raw["cash"]))
    raw["positions"] = {
        str(symbol): {
            "quantity": Decimal(str(position["quantity"])),
            "average_price": Decimal(str(position["average_price"])),
        }
        for symbol, position in raw.get("positions", {}).items()
    }
    return raw


def _symbol(value: str) -> str:
    symbol = value.strip().upper()
    if not symbol or not symbol.replace("-", "").replace("_", "").isalnum():
        raise typer.BadParameter("symbol must contain letters, numbers, '-' or '_'")
    return symbol


def init(
    balance: Annotated[str, typer.Option("--balance", help="Starting USD balance")] = "1000",
    force: Annotated[bool, typer.Option("--force", help="Reset without prompting")] = False,
    state: Annotated[Optional[str], typer.Option("--state", help="State file override")] = None,
):
    """Initialize or reset the local paper-trading portfolio."""
    path = Path(state).expanduser() if state else _default_state_path()
    starting_balance = _decimal(balance, "balance")
    if starting_balance <= 0:
        raise typer.BadParameter("balance must be greater than zero")

    if path.exists() and not force:
        confirm = typer.confirm("Reset the existing paper-trading portfolio?")
        if not confirm:
            typer.echo("Initialization cancelled.")
            raise typer.Exit(0)

    portfolio = {"currency": "USD", "cash": starting_balance, "positions": {}, "trades": []}
    _save(path, _serialize(portfolio))
    typer.echo(f"Paper-trading portfolio initialized with USD {starting_balance:.2f}")


def status(state: Annotated[Optional[str], typer.Option("--state", help="State file override")] = None):
    """Show local paper-trading cash and positions."""
    path = Path(state).expanduser() if state else _default_state_path()
    portfolio = _deserialize(_load(path))
    typer.echo(f"Cash: USD {portfolio['cash']:.2f}")
    if not portfolio["positions"]:
        typer.echo("Positions: none")
        return
    typer.echo("Positions:")
    for symbol, position in sorted(portfolio["positions"].items()):
        quantity = position["quantity"]
        average = position["average_price"]
        typer.echo(f"  {symbol}: {quantity} shares @ USD {average:.4f} average")


def buy(
    symbol: Annotated[str, typer.Option("--symbol")],
    quantity: Annotated[str, typer.Option("--quantity")],
    price: Annotated[str, typer.Option("--price")],
    state: Annotated[Optional[str], typer.Option("--state", help="State file override")] = None,
):
    """Record a local paper buy; no real trade is placed."""
    path = Path(state).expanduser() if state else _default_state_path()
    portfolio = _deserialize(_load(path))
    symbol = _symbol(symbol)
    shares = _decimal(quantity, "quantity")
    cost = _decimal(price, "price")
    if shares <= 0:
        raise typer.BadParameter("quantity must be greater than zero")
    if cost <= 0:
        raise typer.BadParameter("price must be greater than zero")

    total = shares * cost
    if total > portfolio["cash"]:
        typer.echo("Insufficient funds for this paper buy.", err=True)
        raise typer.Exit(1)

    portfolio["cash"] -= total
    existing = portfolio["positions"].get(symbol)
    if existing:
        old_quantity = existing["quantity"]
        old_average = existing["average_price"]
        new_quantity = old_quantity + shares
        average = ((old_quantity * old_average) + total) / new_quantity
    else:
        new_quantity = shares
        average = cost
    portfolio["positions"][symbol] = {"quantity": new_quantity, "average_price": average}
    portfolio["trades"].append({"side": "buy", "symbol": symbol, "quantity": str(shares), "price": str(cost)})
    _save(path, _serialize(portfolio))
    typer.echo(f"Bought {shares} shares of {symbol} at USD {cost:.4f} (paper trade only)")


def sell(
    symbol: Annotated[str, typer.Option("--symbol")],
    quantity: Annotated[str, typer.Option("--quantity")],
    price: Annotated[str, typer.Option("--price")],
    state: Annotated[Optional[str], typer.Option("--state", help="State file override")] = None,
):
    """Record a local paper sell; no real trade is placed."""
    path = Path(state).expanduser() if state else _default_state_path()
    portfolio = _deserialize(_load(path))
    symbol = _symbol(symbol)
    shares = _decimal(quantity, "quantity")
    proceeds = _decimal(price, "price")
    if shares <= 0:
        raise typer.BadParameter("quantity must be greater than zero")
    if proceeds <= 0:
        raise typer.BadParameter("price must be greater than zero")

    existing = portfolio["positions"].get(symbol)
    if not existing or shares > existing["quantity"]:
        typer.echo("Insufficient shares for this paper sell.", err=True)
        raise typer.Exit(1)

    remaining = existing["quantity"] - shares
    if remaining == 0:
        del portfolio["positions"][symbol]
    else:
        existing["quantity"] = remaining
    portfolio["cash"] += shares * proceeds
    portfolio["trades"].append({"side": "sell", "symbol": symbol, "quantity": str(shares), "price": str(proceeds)})
    _save(path, _serialize(portfolio))
    typer.echo(f"Sold {shares} shares of {symbol} at USD {proceeds:.4f} (paper trade only)")


def recommend(
    symbol: Annotated[str, typer.Option("--symbol")],
    state: Annotated[Optional[str], typer.Option("--state", help="State file override")] = None,
):
    """Show a deterministic local paper-trading recommendation."""
    path = Path(state).expanduser() if state else _default_state_path()
    portfolio = _deserialize(_load(path))
    symbol = _symbol(symbol)
    position = portfolio["positions"].get(symbol)
    if position:
        action = "HOLD"
        rationale = f"position exists with {position['quantity']} shares; no external market data is used"
    else:
        action = "BUY" if portfolio["cash"] > 0 else "HOLD"
        rationale = "no current position and available USD cash; no external market data is used"
    typer.echo(f"Recommendation: {action} {symbol}")
    typer.echo(rationale)


def paper_trading(
    ctx: typer.Context,
    state: Annotated[Optional[str], typer.Option("--state", help="State file override")] = None,
):
    """Manage a local-only USD paper-trading portfolio."""
    pass


def register(app: typer.Typer):
    group = typer.Typer(help="Local-only USD paper trading (no real trades)")
    group.command()(init)
    group.command()(status)
    group.command()(buy)
    group.command()(sell)
    group.command()(recommend)
    app.add_typer(group, name="paper-trading")
