"""AI modes: a cloud mode and Private modes, whose policy says model calls go only to endpoints declared local.

This package answers which mode an org is in and what that mode allows; the callers that send model requests must
honour the answer.

``contract`` loads what each mode allows, ``resolver`` decides an org's mode per request, ``locality`` checks an
endpoint declaration, ``errors`` says what a caller does when no mode can be decided.
"""
