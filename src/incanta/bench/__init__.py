"""IncantaBench: a repeatable suite of desktop tasks with a success rate.

    incanta bench                      run suites/basic.yaml with tools simulated
    incanta bench --validate           list and check tasks, no model calls
    incanta bench --suite my.yaml -k volume
"""

from incanta.bench.runner import list_suites, load_suite, main, run_task  # noqa: F401
from incanta.bench.scoring import Outcome, Record, call_matches, score, validate_task  # noqa: F401
