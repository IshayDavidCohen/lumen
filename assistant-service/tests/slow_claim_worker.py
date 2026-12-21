"""TEST ONLY: the dev Celery app with the claim delayed by TEST_CLAIM_DELAY_S
seconds, so a test can kill the worker after it received a message and before
it claimed the execution. The hook lives here, not in production code.

    celery -A tests.slow_claim_worker worker
"""

import os
import time

from assistant import bootstrap
from dev.worker import app  # noqa: F401  (configures bootstrap.container from the environment)

_claim = bootstrap.container.repository.claim


def _slow_claim(*args, **kwargs):
    time.sleep(float(os.environ.get("TEST_CLAIM_DELAY_S", "0")))
    return _claim(*args, **kwargs)


bootstrap.container.repository.claim = _slow_claim
