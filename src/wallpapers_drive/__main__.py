"""Allow running the package with ``python -m wallpapers_drive``."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
