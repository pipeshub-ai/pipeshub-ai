"""GIF, BMP and TIFF are read by the image route, like PNG, JPEG and WebP."""
from __future__ import annotations

import pytest

from app.config import file_types
from app.config.file_types import Route
from app.utils.image_utils import get_extension_from_mimetype


@pytest.mark.parametrize(
    ("extension", "mime"),
    [("gif", "image/gif"), ("bmp", "image/bmp"), ("tif", "image/tiff"), ("tiff", "image/tiff")],
)
def test_the_raster_type_is_indexable_on_the_image_route(extension: str, mime: str) -> None:
    by_ext = file_types.by_extension(extension)
    assert by_ext is not None and by_ext.indexable and by_ext.route is Route.IMAGE
    assert file_types.by_mime(mime) is by_ext
    assert by_ext.tier == "heavy"
    decision = file_types.gate_decision(
        mime=mime, extension=extension, record_name=f"scan.{extension}", is_code_file=False, code_file_extension=None,
    )
    assert decision.supported


@pytest.mark.parametrize(("mime", "extension"), [("image/gif", "gif"), ("image/bmp", "bmp"), ("image/tiff", "tiff")])
def test_the_mime_names_the_extension_the_image_parser_is_keyed_by(mime: str, extension: str) -> None:
    assert get_extension_from_mimetype(mime) == extension


@pytest.mark.parametrize(
    ("extension", "mime"),
    [("gif", "image/gif"), ("bmp", "image/bmp"), ("tif", "image/tiff"), ("tiff", "image/tiff")],
)
def test_a_connector_s_generic_mime_gives_way_to_the_extension_s(extension: str, mime: str) -> None:
    """A source that sends application/octet-stream (a Jira attachment) stores the image's own mime."""
    from app.config.constants.arangodb import get_mime_type_for_extension

    assert get_mime_type_for_extension(extension, fallback="application/octet-stream") == mime
