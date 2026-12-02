### Local paper trading

The paper-trading commands maintain a portfolio only on your machine. They never place real trades and never request exchange or brokerage credentials.

```bash
colab paper-trading init --balance 1000
colab paper-trading status
colab paper-trading buy --symbol SXBT --quantity 10 --price 0.55
colab paper-trading sell --symbol SXBT --quantity 4 --price 0.60
colab paper-trading recommend --symbol SXBT
```

State is stored in `~/.config/colab-cli/paper-trading.json`. Use `init --force` to reset the portfolio without a confirmation prompt; interactive `init` asks before resetting existing state. The CLI supports USD only and uses decimal arithmetic for balances and trades.
