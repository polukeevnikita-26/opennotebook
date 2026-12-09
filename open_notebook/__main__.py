import sys


def _main() -> int:
    try:
        from open_notebook.cli import main
    except ModuleNotFoundError as exc:
        if exc.name not in {"pydantic", "pydantic_core", "requests"}:
            raise
        print(
            f"Missing required Python package: {exc.name}. Install with python -m pip install -e .",
            file=sys.stderr,
        )
        return 1
    return main()


if __name__ == "__main__":
    raise SystemExit(_main())
