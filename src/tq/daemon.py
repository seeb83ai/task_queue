"""`tq serve`: run every step's tick in a loop. Agents run as `claude --bg` and survive restarts."""
import logging
import time
import traceback

from tq import store
from tq.steps import implement, plan

# ponytail: steps run one after another; long checks in implement delay the others. Thread per step if that hurts.
STEPS = [plan.tick, implement.tick]
log = logging.getLogger("tq")


def run(db_path, cfg, interval=5):
    db = store.connect(db_path)
    while True:
        for step in STEPS:
            try:
                step(db, cfg)
            except Exception:  # one failing step must not stop the others
                log.error("step %s failed:\n%s", step.__module__, traceback.format_exc())
        time.sleep(interval)
