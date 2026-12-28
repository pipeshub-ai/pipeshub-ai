"""The warning filters the ``app`` package installs when it is imported."""

import importlib
import warnings

import app

_NOTICE = "urllib3 (2.8.0) or chardet (7.7.0)/charset_normalizer (3.5.2) doesn't match a supported version!"
_BUNDLED = "snowflake.connector.vendored.requests"


def _shown(module: str, message: str = _NOTICE) -> list[warnings.WarningMessage]:
    """What reaches the log when ``module`` warns ``message`` for the first time."""
    with warnings.catch_warnings(record=True) as caught:
        importlib.reload(app)  # pytest drops the filters of a package first imported while it collects tests
        # Last in the list, so it decides only what no installed filter matched.
        warnings.simplefilter("always", append=True)
        warnings.warn_explicit(message, UserWarning, f"{module}/__init__.py", 113, module=module, registry={})
    return caught


def test_the_version_notice_of_snowflakes_bundled_requests_is_not_shown() -> None:
    assert _shown(_BUNDLED) == []


def test_the_same_notice_from_the_real_requests_package_is_still_shown() -> None:
    assert [str(w.message) for w in _shown("requests")] == [_NOTICE]


def test_another_warning_from_the_bundled_requests_is_still_shown() -> None:
    other = "Unverified HTTPS request is being made"
    assert [str(w.message) for w in _shown(_BUNDLED, other)] == [other]
