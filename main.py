"""Entry point: tokenized-stock race bot (see strategy.py for the method).

SIMULATION ONLY: trades NVDAx and TSLAx tokenized stocks against USDC with
$1,000 of paper money on 1-minute bars. No real capital, no live trading.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import makefun_bars  # noqa: E402
from strategy import Bot  # noqa: E402


def main():
    bot = Bot()

    def on_done(state, done):
        sys.stderr.write(
            "done: equity=%d cash=%d entries=%s\n"
            % (state.equity, state.cash, bot.counts))

    makefun_bars.run(bot.on_batch, on_done=on_done)


if __name__ == "__main__":
    main()
