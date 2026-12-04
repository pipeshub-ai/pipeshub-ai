"""AI modes: a cloud mode and Private modes whose every model call must stay on endpoints declared local.

``contract`` loads what each mode allows, ``resolver`` decides an org's mode per request, ``locality`` checks an
endpoint declaration, ``errors`` says what a caller does when no mode can be decided.
"""
