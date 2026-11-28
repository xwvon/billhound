"""Allow running with `python -m billhound`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
