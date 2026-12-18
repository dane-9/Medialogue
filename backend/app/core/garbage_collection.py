"""Python's garbage collector, set up for a server that keeps large lists in memory.

A full collection walks every object there is while nothing else can run. With
the library lists kept ready that takes most of a second, and rebuilding them
creates enough objects to start one every few seconds, each freezing every page.
Almost everything is freed without the collector, so full ones can be rare.
"""

import gc

#: New objects before a quick collection, quick ones before a medium one, and
#: medium ones before a full one (Python's own: 700 or 2000, 10, 10). The quick
#: and medium ones only look at recent objects.
THRESHOLDS = (10_000, 10, 200)

_configured = False


def configure_garbage_collection() -> None:
    """Make full collections rare, and leave what startup loaded out of them."""

    global _configured
    if _configured:
        return
    _configured = True
    gc.collect()
    # Modules, models and routes live as long as the process does.
    gc.freeze()
    gc.set_threshold(*THRESHOLDS)
