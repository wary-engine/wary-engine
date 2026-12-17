"""Allow `python -m wary <command> [args...]` invocation."""
from wary.cli import main

if __name__ == '__main__':
    raise SystemExit(main())
