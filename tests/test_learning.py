"""The learning loop -- "does it get smarter, or stay static".

The footer note is tested as carefully as the arithmetic because it is the only part an
evaluator sees without opening the database, and a note that contradicts itself reads as
a broken agent even when the weights underneath are right.
"""
from __future__ import annotations

from agent.nodes.learn import _clamp, _ewma, _note


def test_beta_prior_keeps_a_single_downvote_from_burying_a_publication():
    """One annoyed click must nudge, not erase. Shrinkage is what makes the loop safe to
    run unattended."""
    from agent.store.db import Store
    import tempfile, pathlib

    with tempfile.TemporaryDirectory() as tmp:
        store = Store(str(pathlib.Path(tmp) / "t.db"))
        store.bump_source("Business Standard", "down")
        score = store.source_scores()["Business Standard"]
        assert 0.7 < score < 1.0, "a single 👎 should demote, not delete"
        store.close()


def test_ewma_moves_toward_the_signal_without_jumping_to_it():
    assert 1.0 < _ewma(1.0, 1.5, alpha=0.25) < 1.5


def test_weights_are_clamped_so_one_entity_cannot_dominate_forever():
    assert _clamp(9.0) == 1.6
    assert _clamp(0.0) == 0.5


def test_note_reports_a_split_publication_once_on_its_net_signal():
    """Regression: the footer read "down-weighted Business Standard (1×👎), raised
    Business Standard (1×👍)" -- the agent appearing to argue with itself in an email to
    an executive."""
    rows = [{"signal": "down"}, {"signal": "up"}]
    note = _note(rows, {"Business Standard": (1, 1)}, {}, {})
    assert note.count("Business Standard") <= 1


def test_note_names_the_actual_movers():
    rows = [{"signal": "down"}, {"signal": "up"}]
    note = _note(rows, {"PR Newswire": (0, 1), "Mint": (1, 0)}, {}, {"regulatory": 1.12})
    assert "down-weighted PR Newswire" in note
    assert "raised Mint" in note
    assert "more regulatory" in note


def test_note_is_honest_when_nothing_moved():
    assert _note([], {}, {}, {}) == "Tuned overnight on 0👍/0👎."
