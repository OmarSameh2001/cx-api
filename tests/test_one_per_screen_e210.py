"""E2.10, T2.10.12: one question per screen. A form setting, stored only
when it isn't the default, and handed to respondents on both their views."""

import pytest
from pydantic import ValidationError

from modules.forms.dto import FormSettings, stored_settings
from tests.test_form_versions import live, versions  # noqa: F401  (fixtures)


def test_the_layout_is_a_setting_stored_only_when_it_isnt_the_default():
    assert FormSettings().layout == "classic"
    assert "layout" not in stored_settings(FormSettings())
    assert stored_settings(FormSettings(layout="one_per_screen"))["layout"] == "one_per_screen"
    with pytest.raises(ValidationError):
        FormSettings(layout="carousel")


def test_respondents_get_the_layout(client, live):
    assert client.get("/public/forms/tok").json()["layout"] == "classic"
    live.settings = {**(live.settings or {}), "layout": "one_per_screen"}
    assert client.get("/public/forms/tok").json()["layout"] == "one_per_screen"
