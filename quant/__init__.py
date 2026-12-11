"""AstraTrade quant engine: checked data, screeners, trade setups ("plays"), position sizing,
realistic backtests and a multi-model scenario simulator.

Nothing in this package sends orders. Orders only go out through the approval flow in
``backend/app/routers/brokers.py`` and the Alpaca connector, which defaults to paper trading.
"""

DISCLAIMER = ("Research and paper-trading tool. Not financial advice. Backtests and simulations describe the past "
              "and a model of the future; neither guarantees any return.")
