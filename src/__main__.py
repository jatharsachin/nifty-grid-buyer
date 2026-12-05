"""Allow ``python -m src`` to start the application."""

from .main import main

if __name__ == "__main__":
    raise SystemExit(main())
