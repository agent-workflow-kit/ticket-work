"""The ``browse`` terminal interface (docs/design/browse-tui.md).

Only ``app.py`` imports Textual, and only ``screen.run`` imports ``app.py``: every other module
(and every other command) works without the optional ``tui`` extra.
"""
