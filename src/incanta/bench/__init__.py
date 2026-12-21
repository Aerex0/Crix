"""IncantaBench: a repeatable suite of desktop tasks with a success rate.

    incanta bench                      run suites/basic.yaml with tools simulated
    incanta bench --validate           list and check tasks, no model calls
    incanta bench --suite my.yaml -k volume
    incanta bench speed                offline latency benchmark (see incanta.bench.speed)
"""

from incanta.bench.runner import list_suites, load_suite, run_task  # noqa: F401
from incanta.bench.runner import main as suite_main
from incanta.bench.scoring import Outcome, Record, call_matches, score, validate_task  # noqa: F401


def main(argv: list[str] | None = None) -> int:
    """``incanta bench speed ...`` runs the speed benchmark; anything else the task suites."""
    argv = list(argv or [])
    if argv and argv[0] == "speed":
        from incanta.bench.speed import main as speed_main

        return speed_main(argv[1:])
    return suite_main(argv)
