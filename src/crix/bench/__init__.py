"""CrixBench: a repeatable suite of desktop tasks with a success rate.

    crix bench                      run suites/basic.yaml with tools simulated
    crix bench --validate           list and check tasks, no model calls
    crix bench --suite my.yaml -k volume
"""

from crix.bench.runner import list_suites, load_suite, main, run_task  # noqa: F401
from crix.bench.scoring import Outcome, Record, call_matches, score, validate_task  # noqa: F401
