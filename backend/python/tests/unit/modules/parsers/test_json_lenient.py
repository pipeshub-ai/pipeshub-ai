"""JSON as it appears in repositories: trailing commas, an anti-hijacking prefix, comments."""
import json

import pytest

from app.modules.parsers.json.json_parser import JSONParser, _loads_allowing_comments


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"a": 1, "b": [1, 2,],}', {"a": 1, "b": [1, 2]}),
        ('{"a": {"b": "x",\n  },\n}', {"a": {"b": "x"}}),
        (")]}'\n{\"a\": 1}", {"a": 1}),
        (")]}'\n[1, 2]", [1, 2]),
        ('{\n  // why\n  "a": 1, /* inline */ "b": 2\n}', {"a": 1, "b": 2}),
        # comments and trailing commas together
        ('{\n  "a": [1, // one\n 2,],\n}', {"a": [1, 2]}),
    ],
    ids=["trailing", "nested-trailing", "xssi-object", "xssi-array", "comments", "mixed"],
)
def test_near_json_loads(text: str, expected: object) -> None:
    assert _loads_allowing_comments(text) == expected


def test_string_contents_are_never_rewritten() -> None:
    text = '{"url": "http://x//y", "t": "a,]b", "u": ")]}\'", "k": 1,}'
    assert _loads_allowing_comments(text) == {"url": "http://x//y", "t": "a,]b", "u": ")]}'", "k": 1}


def test_strict_json_is_untouched() -> None:
    assert _loads_allowing_comments('{"a": [1, 2]}') == {"a": [1, 2]}


@pytest.mark.parametrize("text", ["{not json", '{"a": 1', ")]}'\n{oops", "[1 2]"])
def test_text_that_is_still_not_json_raises(text: str) -> None:
    with pytest.raises(json.JSONDecodeError):
        _loads_allowing_comments(text)


@pytest.mark.asyncio
async def test_parser_reads_a_trailing_comma_file_as_json() -> None:
    result = await JSONParser().parse(b'{"network": "wifi", "ids": [1, 2,],}', "cfg.json")
    text = " ".join(str(b.data) for b in result.block_container.blocks)
    assert "network: wifi" in text


def test_a_raw_newline_inside_a_string_is_read() -> None:
    text = '{\n  "description": "wraps\n                  onto a second line",\n  "v": 1\n}'
    assert _loads_allowing_comments(text)["v"] == 1


def test_comments_around_a_broken_object_still_raise() -> None:
    text = '// header\n{\n  "a": {"b": 1\n  //}  make this invalid\n}\n'
    with pytest.raises(json.JSONDecodeError):
        _loads_allowing_comments(text)


@pytest.mark.asyncio
async def test_a_base64_image_inside_a_string_does_not_fail_block_validation() -> None:
    """Doodle and trace JSON carries the image itself in a field; a TEXT block with an image payload is refused."""
    import base64
    import logging

    from app.modules.transformers.block_container_validator import (
        BlockContainerValidator,
    )

    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 12).decode()
    body = json.dumps({"ddljson": {"alt_text": "Doodle for the day", "data_uri": f"data:image/png;base64,{png}", "n": 1}})
    result = await JSONParser().parse(body.encode(), "ddljson.json")
    BlockContainerValidator(logger=logging.getLogger("t"), record_id="r", virtual_record_id="v", record_name="d.json").validate(
        result.block_container
    )
    text = " ".join(str(b.data) for b in result.block_container.blocks)
    assert "Doodle for the day" in text and png[:40] not in text


def test_a_comment_between_two_tokens_does_not_join_them() -> None:
    """``[1/* c */2,]`` is two numbers with nothing between them: it stays invalid, as ``[1 2,]`` is."""
    with pytest.raises(json.JSONDecodeError):
        _loads_allowing_comments("[1/* separator */2,]")
    assert _loads_allowing_comments("[1,/* separator */2,]") == [1, 2]


@pytest.mark.asyncio
async def test_a_line_wrapped_image_inside_a_mixed_array_is_left_out_of_the_text() -> None:
    import base64
    import logging

    from app.modules.transformers.block_container_validator import (
        BlockContainerValidator,
    )

    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 12).decode()
    wrapped = "\n".join(png[i:i + 76] for i in range(0, len(png), 76))
    body = json.dumps([1, "note", f"data:image/png;base64,\n{wrapped}", {"k": "v"}])
    result = await JSONParser().parse(body.encode(), "mixed.json")
    BlockContainerValidator(logger=logging.getLogger("t"), record_id="r", virtual_record_id="v", record_name="m.json").validate(
        result.block_container
    )
    text = " ".join(str(b.data) for b in result.block_container.blocks)
    assert png[:60] not in text and wrapped[:70] not in text.replace("\\n", "\n")


@pytest.mark.asyncio
async def test_a_short_wrapped_image_without_a_data_uri_is_left_out_too() -> None:
    import base64

    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(range(56))).decode()  # 92 characters: one full line and a short one
    wrapped = png[:76] + "\n" + png[76:]
    assert len(wrapped) < 200 and "base64" not in wrapped
    result = await JSONParser().parse(json.dumps({"a": [1, {"k": "v"}, wrapped]}).encode(), "tiny.json")
    text = " ".join(str(b.data) for b in result.block_container.blocks)
    assert png[:60] not in text
