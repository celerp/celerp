# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test: a warning notice's text reads at WCAG AA (4.5:1) on its own tinted background,
whether the notice sits on the page or on a card."""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.browser

# The notice's translucent tint laid over a backdrop, then the text's contrast against the result.
_RATIO = """([backdrop]) => {
  const host = document.createElement('div');
  host.style.background = backdrop;
  const flash = document.createElement('div');
  flash.className = 'flash flash--warning';
  flash.textContent = 'Check this';
  host.appendChild(flash);
  document.body.appendChild(host);
  const rgba = s => s.match(/[\\d.]+/g).map(Number);
  const [r0, g0, b0] = rgba(getComputedStyle(host).backgroundColor);
  const [r1, g1, b1, a = 1] = rgba(getComputedStyle(flash).backgroundColor);
  const bg = [r1 * a + r0 * (1 - a), g1 * a + g0 * (1 - a), b1 * a + b0 * (1 - a)];
  const fg = rgba(getComputedStyle(flash).color).slice(0, 3);
  host.remove();
  const lum = c => { const [r, g, b] = c.map(v => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
  const [hi, lo] = [lum(fg), lum(bg)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}"""


@pytest.mark.parametrize("backdrop", ["var(--c-bg)", "var(--c-bg2)"])
def test_warning_flash_text_meets_aa(page, ui_server, backdrop):
    page.goto(f"{ui_server}/dashboard", wait_until="domcontentloaded")
    page.locator(".topbar").wait_for(timeout=10000)
    ratio = page.evaluate(_RATIO, [backdrop])
    assert ratio >= 4.5, f"warning text contrast {ratio:.2f}:1 on {backdrop}"
