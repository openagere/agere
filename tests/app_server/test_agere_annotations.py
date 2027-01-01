from __future__ import annotations

import pytest

from agere.app_server._agere_annotations import SOURCE, annotation


def test_a_missing_key_reads_as_none() -> None:
    assert annotation({}, SOURCE) is None


def test_a_key_outside_the_agere_namespace_is_refused() -> None:
    with pytest.raises(ValueError, match="Not a Agere annotation key"):
        annotation({"source": "x"}, "source")
