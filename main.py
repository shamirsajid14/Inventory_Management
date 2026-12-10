"""Command-line entry point for the inventory menu."""

from inventory_app.cli import main


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted. Exiting system.")
        raise SystemExit(130) from None
