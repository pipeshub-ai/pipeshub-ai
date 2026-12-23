"""The log readability codemod drops emoji and blank exception text from log calls, and nothing else.

Run: python3 -m unittest discover -s scripts -p 'test_*.py'
"""

import sys
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import log_readable  # noqa: E402

BEFORE = textwrap.dedent('''\
    """Doc."""
    import logging

    logger = logging.getLogger(__name__)


    def sync(n):
        logger.info(f"\u2705 Synced {n} items")
        logger.warning("\u26a0\ufe0f  Slow: %s", n)
        logger.info("Done \u2705")
        try:
            pass
        except Exception as e:
            logger.error(f"\u274c Failed {n}: {e}")
            logger.error("Failed: %s", e, exc_info=e)
            logger.error("Failed: " + str(e))
            logger.error(f"Failed {type(e).__name__}: {e}")
            logger.error("Failed: %r", e)
            logger.error("Failed with a ValueError: %s", e)
            raise ValueError(f"\u2705 bad {e}")
''')

AFTER = textwrap.dedent('''\
    """Doc."""
    import logging
    from app.utils.error_class import error_text

    logger = logging.getLogger(__name__)


    def sync(n):
        logger.info(f"Synced {n} items")
        logger.warning("Slow: %s", n)
        logger.info("Done")
        try:
            pass
        except Exception as e:
            logger.error(f"Failed {n}: {error_text(e)}")
            logger.error("Failed: %s", error_text(e), exc_info=e)
            logger.error("Failed: " + error_text(e))
            logger.error(f"Failed {type(e).__name__}: {e}")
            logger.error("Failed: %r", e)
            logger.error("Failed with a ValueError: %s", e)
            raise ValueError(f"\u2705 bad {e}")
''')


class TestRewrite(unittest.TestCase):
    def test_emoji_and_exception_text(self) -> None:
        new, emoji, errors = log_readable.rewrite(BEFORE)
        self.assertEqual(new, AFTER)
        self.assertEqual((emoji, errors), (4, 3))

    def test_a_second_run_changes_nothing(self) -> None:
        self.assertEqual(log_readable.rewrite(AFTER), (AFTER, 0, 0))

    def test_emoji_inside_a_sentence_keeps_one_space(self) -> None:
        new, _, _ = log_readable.rewrite('log.info("a \u2705 b \u2705{n}")\n')
        self.assertEqual(new, 'log.info("a b {n}")\n')

    def test_a_nested_call_is_not_log_text(self) -> None:
        source = 'logger.info("%s", s.split("\u2705"))\n'
        self.assertEqual(log_readable.rewrite(source)[0], source)

    def test_a_file_with_its_own_error_text_keeps_its_exception_text(self) -> None:
        source = "def error_text(x):\n    return x\ntry:\n    pass\nexcept Exception as e:\n    log.error(f'x {e}')\n"
        self.assertEqual(log_readable.rewrite(source)[0], source)

    def test_only_the_conversion_that_prints_the_exception_decides(self) -> None:
        source = ("import logging\ntry:\n    pass\nexcept Exception as e:\n"
                  "    log.warning('member %r of %s at 5%%: %s', m, t, e)\n    log.warning('%s failed: %r', m, e)\n")
        new, _, errors = log_readable.rewrite(source)
        self.assertEqual(errors, 1)
        self.assertIn("m, t, error_text(e))", new)
        self.assertIn("'%s failed: %r', m, e)", new)

    def test_a_module_that_assigns_error_text_imports_the_helper_under_another_name(self) -> None:
        source = 'import logging\nerror_text = "body"\ntry:\n    pass\nexcept Exception as e:\n    logger.warning("Failed: %s", e)\n'
        new, _, errors = log_readable.rewrite(source)
        self.assertEqual(errors, 1)
        self.assertIn("from app.utils.error_class import error_text as _error_text\n", new)
        self.assertIn('logger.warning("Failed: %s", _error_text(e))', new)
        self.assertEqual(log_readable.rewrite(new), (new, 0, 0))

    def test_a_parameter_named_error_text_never_turns_into_a_call_on_it(self) -> None:
        source = "import logging\n\n\ndef f(error_text):\n    try:\n        pass\n    except Exception as e:\n        logger.error(f'x {e}')\n"
        new, _, errors = log_readable.rewrite(source)
        self.assertEqual(errors, 1)
        self.assertIn("logger.error(f'x {_error_text(e)}')", new)
        self.assertNotIn("{error_text(e)}", new)

    def test_an_import_below_code_is_marked_for_e402(self) -> None:
        source = "import os\nx = 1\nimport sys\ntry:\n    pass\nexcept Exception as e:\n    log.error(f'x {e}')\n"
        new, _, _ = log_readable.rewrite(source)
        self.assertIn("import sys\nfrom app.utils.error_class import error_text  # noqa: E402\n", new)

    def test_a_rewrite_that_changes_code_is_refused(self) -> None:
        self.assertFalse(log_readable._same_shape("f(a)\n", "f(b)\n"))


if __name__ == "__main__":
    unittest.main()
