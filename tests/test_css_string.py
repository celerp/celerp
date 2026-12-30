# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""css_string quotes a translation for a CSS custom property without letting it add a declaration."""
from ui.components.encode import css_string


def test_a_translation_keeps_its_letters_and_loses_what_could_end_the_declaration():
    assert css_string("Not set") == '"Not set"'
    assert css_string("ยังไม่ได้ตั้งค่า") == '"ยังไม่ได้ตั้งค่า"'
    out = css_string('x";} body{color:red')
    assert out == '"x bodycolor:red"'
