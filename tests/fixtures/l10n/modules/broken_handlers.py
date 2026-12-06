# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Compliance handlers that fail: one raises, one answers in the wrong shape, per kind."""
from __future__ import annotations


def raising(*args, **kwargs):
    raise RuntimeError("fixture handler failure 123456789")


def misshapen(*args, **kwargs):
    return 42


class RaisingMapping:
    """A return mapping whose every answer raises."""

    @staticmethod
    def types():
        raise RuntimeError("types failed")

    @staticmethod
    def periods(return_type, today):
        raise RuntimeError("periods failed")

    @staticmethod
    def boxes(return_type):
        raise RuntimeError("boxes failed")


class BoxesRaise:
    """A return mapping that lists types and periods but fails on its boxes."""

    @staticmethod
    def types():
        return [{"type": "303", "label": "Modelo 303"}]

    @staticmethod
    def periods(return_type, today):
        return [{"period": f"{today.year - 1}-4T", "start": f"{today.year - 1}-10-01", "end": f"{today.year - 1}-12-31"}]

    @staticmethod
    def boxes(return_type):
        raise RuntimeError("boxes failed")
