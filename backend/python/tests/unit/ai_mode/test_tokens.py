from app.ai_mode.tokens import estimate_tokens


def test_empty_text_is_zero_tokens() -> None:
    assert estimate_tokens("") == 0


def test_ascii_rounds_up_at_four_characters_per_token() -> None:
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2


def test_other_scripts_count_one_token_per_character() -> None:
    assert estimate_tokens("नमस्ते") == len("नमस्ते")
    assert estimate_tokens("日本語 ok") == 3 + 1
