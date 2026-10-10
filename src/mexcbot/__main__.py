import sys

from mexcbot.cli import main

# Guard needed on Windows: backtest worker processes re-import the main module.
if __name__ == "__main__":
    sys.exit(main())
