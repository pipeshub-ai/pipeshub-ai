Three unmodified files of the Chromium source tree (android_webview/java/src/org/chromium/android_webview/), BSD-licensed
(see each file's header). `JsResultHandler` overloads `confirm()` / `confirm(String)` and implements two interfaces that each
declare a `confirm`. On 100k real blocks a per-owner method list that kept every overload wrote two extra OVERRIDES edges
from these files; `test_chromium_overloads.py` is the slice that reproduces it.
