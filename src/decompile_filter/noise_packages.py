"""Configurable list of known-library package prefixes to strip.

This is intentionally kept in its own module, separate from the core
filtering logic, so another task (or a later contributor) can extend the
default list -- or build an entirely different one -- without touching
`core.py`.

Each entry is a forward-slash-separated *path prefix*, relative to the
`sources/` directory jadx produces, matched on whole path segments (not a
raw substring match). For example the entry "com/google" matches
"com/google/gson/Gson.java" but does NOT match
"com/google_analytics_clone/Foo.java", because matching is done
segment-by-segment.
"""

from __future__ import annotations

# Known library / framework / generated-code packages that are never the
# app's own business logic. Extend this tuple (or pass a custom collection
# to decompile_and_filter(..., noise_packages=...)) as new noisy libraries
# are discovered.
DEFAULT_NOISE_PACKAGES: tuple[str, ...] = (
    "androidx",
    "kotlin",
    "kotlinx",
    "com/google",
    "org/jetbrains",
    "_COROUTINE",
    "jspecify",
    "org/intellij",
    "org/checkerframework",
    "javax/annotation",
    "META-INF",
)
