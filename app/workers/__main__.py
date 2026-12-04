"""Module entrypoint allowing execution via `python -m app.workers`."""

from app.workers.lifecycle import main

if __name__ == "__main__":
    main()
