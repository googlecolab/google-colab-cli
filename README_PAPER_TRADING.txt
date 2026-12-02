### Local paper trading

The paper-trading commands maintain a local USD-only portfolio and never place real trades:

```bash
colab paper-trading init --balance 1000
colab paper-trading status
colab paper-trading buy --symbol SXBT --quantity 10 --price 0.55
colab paper-trading sell --symbol SXBT --quantity 4 --price 0.60
colab paper-trading recommend --symbol SXBT
```

State: `~/.config/colab-cli/paper-trading.json`. Existing state is reset only after confirmation unless `--force` is supplied.
