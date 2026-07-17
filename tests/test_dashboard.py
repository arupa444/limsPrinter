"""Regression guards for the admin dashboard's XSS-safety.

The dashboard renders attacker-influenceable strings (Test names added via the
UNAUTHENTICATED POST /tests, device names, docnames). It must build rows with
createElement/textContent and attach handlers as closures - never innerHTML on
data, never inline onclick with interpolated values - so those strings cannot
execute as markup/script in the admin console (which holds the super-admin token
and shows every device's PDF password).
"""

import re

from hub.app import DASHBOARD


def test_no_inline_onclick_attributes():
    # Inline onclick= is where the old code interpolated data into an attribute.
    assert "onclick=" not in DASHBOARD.lower()


def test_no_innerhtml_assignment():
    # innerHTML assignment of data is the classic stored-XSS sink.
    assert ".innerhtml" not in DASHBOARD.lower()


def test_delete_uses_query_param_not_path():
    # DELETE must target /tests?name= (query) so slashed names work, not a path
    # segment that Starlette can't route.
    assert "/tests?name=" in DASHBOARD
    assert not re.search(r"/tests/'\s*\+\s*encodeURIComponent", DASHBOARD)


def test_renders_via_dom_construction():
    # Sanity that the safe primitives are present.
    assert "createElement" in DASHBOARD
    assert "textContent" in DASHBOARD
