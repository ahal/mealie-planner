from __future__ import annotations

import argparse
import json
import logging
import signal
import threading
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

from .api import Mealie
from .config import load
from .model import Model
from .planner import Planner
from .scheduler import schedule_loop
from .state import State


@contextmanager
def deadline(seconds):
    def expired(signum, frame):
        raise TimeoutError("planner execution deadline exceeded")

    original = signal.signal(signal.SIGALRM, expired)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, original)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Plan meals and groceries in Mealie")
    parser.add_argument("--config", default="/config/planner.yaml")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("preview", "run"):
        child = sub.add_parser(command)
        child.add_argument(
            "--reference-date",
            type=lambda s: datetime.strptime(s, "%Y-%m-%d").date(),
            help="schedule occurrence date; week_offset is applied to this date",
        )
    sub.add_parser("schedule")
    sub.add_parser("status")
    sub.add_parser("validate-config")
    args = parser.parse_args(argv)
    state = None
    try:
        settings = load(args.config)
        logging.basicConfig(level=settings.runtime.log_level, format="%(asctime)s %(levelname)s %(message)s")
        # Third-party request logs can include URLs/headers; keep operational logs explicit.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        if args.command == "validate-config":
            print("Configuration valid")
            return 0
        state = State(settings.runtime.state_dir)
        if args.command == "status":
            print(json.dumps(state.status(), indent=2))
            return 0

        def execute(current_settings, reference, preview=False):
            mealie, model = None, None
            try:
                mealie, model = Mealie(current_settings, state), Model(current_settings)
                with deadline(current_settings.runtime.execution_timeout_seconds):
                    result = Planner(current_settings, state, mealie, model).run(reference, preview)
                print(json.dumps(result, indent=2), flush=True)
            finally:
                if mealie:
                    mealie.close()
                if model:
                    model.close()

        if args.command == "schedule":
            stop = threading.Event()
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *_: stop.set())
            schedule_loop(args.config, state, execute, stop)
        else:
            reference = args.reference_date or datetime.now(ZoneInfo(settings.schedule.timezone)).date()
            execute(settings, reference, args.command == "preview")
        return 0
    except Exception as exc:
        logging.error("%s: %s", type(exc).__name__, exc)
        return 1
    finally:
        if state:
            state.close()


if __name__ == "__main__":
    raise SystemExit(main())
