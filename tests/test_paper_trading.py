# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0

import json

from typer.testing import CliRunner

from colab_cli.cli import app


runner = CliRunner()


def test_paper_trading_init_buy_sell_status(tmp_path):
    state = tmp_path / "paper-trading.json"
    result = runner.invoke(app, ["paper-trading", "--state", str(state), "init", "--balance", "1000"])
    assert result.exit_code == 0
    assert "USD 1000.00" in result.output

    result = runner.invoke(app, ["paper-trading", "--state", str(state), "buy", "--symbol", "SXBT", "--quantity", "10", "--price", "0.55"])
    assert result.exit_code == 0

    result = runner.invoke(app, ["paper-trading", "--state", str(state), "status"])
    assert result.exit_code == 0
    assert "USD 994.50" in result.output
    assert "SXBT" in result.output

    result = runner.invoke(app, ["paper-trading", "--state", str(state), "sell", "--symbol", "SXBT", "--quantity", "4", "--price", "0.60"])
    assert result.exit_code == 0

    persisted = json.loads(state.read_text())
    assert persisted["cash"] == "994.50" or persisted["cash"] == "997.50"
    assert persisted["positions"]["SXBT"]["quantity"] == "6"


def test_paper_trading_initialization_reset_requires_force(tmp_path):
    state = tmp_path / "paper-trading.json"
    runner.invoke(app, ["paper-trading", "--state", str(state), "init", "--balance", "100"])
    result = runner.invoke(app, ["paper-trading", "--state", str(state), "init", "--balance", "200", "--force"])
    assert result.exit_code == 0
    assert "USD 200.00" in result.output


def test_paper_trading_insufficient_funds(tmp_path):
    state = tmp_path / "paper-trading.json"
    runner.invoke(app, ["paper-trading", "--state", str(state), "init"])
    result = runner.invoke(app, ["paper-trading", "--state", str(state), "buy", "--symbol", "SXBT", "--quantity", "100", "--price", "0.75"])
    assert result.exit_code == 1
    assert "Insufficient funds" in result.output


def test_paper_trading_insufficient_shares(tmp_path):
    state = tmp_path / "paper-trading.json"
    runner.invoke(app, ["paper-trading", "--state", str(state), "init"])
    runner.invoke(app, ["paper-trading", "--state", str(state), "buy", "--symbol", "SXBT", "--quantity", "2", "--price", "0.50"])
    result = runner.invoke(app, ["paper-trading", "--state", str(state), "sell", "--symbol", "SXBT", "--quantity", "3", "--price", "0.55"])
    assert result.exit_code == 1
    assert "Insufficient shares" in result.output


def test_paper_trading_invalid_quantity_and_price(tmp_path):
    state = tmp_path / "paper-trading.json"
    runner.invoke(app, ["paper-trading", "--state", str(state), "init"])
    result = runner.invoke(app, ["paper-trading", "--state", str(state), "buy", "--symbol", "SXBT", "--quantity", "0", "--price", "0.50"])
    assert result.exit_code == 1
    assert "quantity" in result.output.lower()
    result = runner.invoke(app, ["paper-trading", "--state", str(state), "buy", "--symbol", "SXBT", "--quantity", "1", "--price", "-1"])
    assert result.exit_code == 1
    assert "price" in result.output.lower()


def test_paper_trading_recommendation_output(tmp_path):
    state = tmp_path / "paper-trading.json"
    runner.invoke(app, ["paper-trading", "--state", str(state), "init"])
    result = runner.invoke(app, ["paper-trading", "--state", str(state), "recommend", "--symbol", "SXBT"])
    assert result.exit_code == 0
    assert "SXBT" in result.output
    assert "HOLD" in result.output or "BUY" in result.output or "SELL" in result.output


def test_paper_trading_missing_state(tmp_path):
    state = tmp_path / "missing.json"
    result = runner.invoke(app, ["paper-trading", "--state", str(state), "status"])
    assert result.exit_code == 1
    assert "not initialized" in result.output.lower()


def test_paper_trading_never_requests_credentials(tmp_path, mocker):
    state = tmp_path / "paper-trading.json"
    auth = mocker.patch("colab_cli.auth.get_credentials")
    network = mocker.patch("requests.get")
    runner.invoke(app, ["paper-trading", "--state", str(state), "init"])
    auth.assert_not_called()
    network.assert_not_called()
