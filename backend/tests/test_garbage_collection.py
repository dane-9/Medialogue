import gc

from app.core import garbage_collection


def test_full_collections_are_rare_and_skip_what_startup_loaded(monkeypatch) -> None:
    before = gc.get_threshold()
    monkeypatch.setattr(garbage_collection, "_configured", False)
    try:
        garbage_collection.configure_garbage_collection()
        assert gc.isenabled()
        assert gc.get_threshold() == garbage_collection.THRESHOLDS
        assert gc.get_freeze_count() > 0

        # Still collected: objects that refer to each other, made after startup.
        loop: list = []
        loop.append(loop)
        del loop
        assert gc.collect() >= 1
    finally:
        gc.unfreeze()
        gc.set_threshold(*before)
