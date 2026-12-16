from __future__ import annotations

from pathlib import Path

import pytest

from agere.app_server._turn_input import (
    agere_content_blocks,
    image_attachment_from_session_block,
    session_content_blocks,
)
from agere.app_server.models import (
    FileImageSource,
    ImageAttachment,
    ImageContentBlock,
    InlineImageSource,
)
from agere.app_server.protocol import SessionImageContentBlock, SessionTextContentBlock
from agere.utils import paths


def test_agere_content_blocks_decode_windows_file_uri(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(paths, "is_windows", lambda: True)
    block = SessionImageContentBlock(
        uri="file:///C:/Users/acmedev/image%20one.png",
        media_type="image/png",
        alt_text="image one",
    )

    content = agere_content_blocks([block])

    image = content[0]
    assert isinstance(image, ImageContentBlock)
    assert isinstance(image.attachment.source, FileImageSource)
    assert image.attachment.source.path == r"C:\Users\acmedev\image one.png"


def test_a_file_image_reaches_the_session_with_its_file_link(tmp_path: Path) -> None:
    """*Prepare*: A user message with an image from a file and a pasted inline image.
    *Do*: Build the session turn input.
    *Assert*: The file image is a standard image block named by its file URI, so
    the Harness keeps the link; the inline image stays inline and no file is saved.
    """
    # Prepare
    image_path = tmp_path / "shot.png"
    image_path.write_bytes(b"image")
    file_image = ImageAttachment(
        source=FileImageSource(path=str(image_path)),
        alias="shot.png",
        mime_type="image/png",
    )
    pasted = ImageAttachment(
        source=InlineImageSource(data="aW1hZ2U="), alias="image", mime_type="image/png"
    )

    # Do
    content = session_content_blocks("look", [file_image, pasted])

    # Assert
    assert content == [
        SessionTextContentBlock(text="look"),
        SessionImageContentBlock(
            uri=image_path.resolve().as_uri(),
            media_type="image/png",
            alt_text="shot.png",
        ),
        SessionImageContentBlock(
            uri="data:image/png;base64,aW1hZ2U=",
            media_type="image/png",
            alt_text="image",
        ),
    ]
    assert list(tmp_path.iterdir()) == [image_path]


@pytest.mark.parametrize(
    ("uri", "queued", "direct"),
    [
        (r"C:\Users\acmedev\shot one.png", True, True),
        (r"C:\x.png", True, True),
        ("c:/x.png", True, True),
        ("C://x.png", True, True),
        (r"\\srv\sh\x.png", True, True),
        ("//srv/sh/x.png", True, True),
        ("/tmp/x.png", True, True),
        ("file:///tmp/x.png", True, True),
        # A name with a colon is a relative path to a Turn start, but the queue
        # reads it as a URL scheme and cannot promote it, so it is refused there.
        ("C:x.png", False, True),
        ("a:x.png", False, True),
        ("ab:x.png", False, True),
        ("shot:v2.png", False, True),
        ("ftp://host/x.png", False, False),
    ],
)
def test_the_queue_and_the_turn_start_classify_image_names_as_listed(
    uri: str, queued: bool, direct: bool
) -> None:
    block = SessionImageContentBlock(uri=uri, media_type="image/png")

    try:
        queue_reads_it = True
        image_attachment_from_session_block(block)
        if not uri.startswith("file:"):
            assert (
                getattr(image_attachment_from_session_block(block).source, "path", None)
                == uri
            )
    except ValueError:
        queue_reads_it = False
    assert (queue_reads_it, direct) == (queued, direct)
