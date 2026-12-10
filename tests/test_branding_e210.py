"""E2.10, T2.10.16: the organisation's logo, name and colours on its
respondent pages. Its admin sets the colours; respondents get the form's own
organisation's brand, never another's; a form's own theme wins in the
browser (utils: withBrand)."""

from datetime import date

import pytest

from modules.forms import service as forms_service
from modules.organisations import repository as orgs_repo
from modules.organisations import service as orgs_service
from modules.organisations.model import Organisation
from tests.conftest import REAL_BRAND_FOR, employee_token
from tests.test_form_settings_e22 import stub_public  # noqa: F401  (fixture)

ADMIN = employee_token(organisation_id=10, is_admin=True)
MEMBER = employee_token(organisation_id=10)


@pytest.fixture
def orgs(monkeypatch):
    rows = {
        10: Organisation(id=10, name="Acme", logo="https://cdn.example.com/acme.png", logo_file_id=None,
                         subscription_end=date(2027, 1, 1), subscription_plan_id=1,
                         branding={"primary_color": "#0F766E"}),
        20: Organisation(id=20, name="Rival", logo=None, logo_file_id=None, subscription_end=None,
                         subscription_plan_id=1, branding={"primary_color": "#FF0000"}),
    }
    monkeypatch.setattr(orgs_repo, "get_organisation", lambda db, oid: rows.get(oid))
    monkeypatch.setattr(orgs_repo, "get_organisation_by_external_id", lambda db, x: None)
    monkeypatch.setattr(orgs_service, "brand_for", REAL_BRAND_FOR)
    return rows


def test_the_admin_sets_the_colours(client, orgs, db):
    res = client.patch("/organisations/10", headers=ADMIN,
                       json={"branding": {"primary_color": "#1D4ED8", "background_color": None}})
    assert res.status_code == 200, res.text
    # only the colours set are kept
    assert orgs[10].branding == {"primary_color": "#1D4ED8"}
    assert res.json()["branding"] == {"primary_color": "#1D4ED8"}
    # {} goes back to the app's own
    assert client.patch("/organisations/10", headers=ADMIN, json={"branding": {}}).status_code == 200
    assert orgs[10].branding == {}


@pytest.mark.parametrize("branding", [{"primary_color": "blue"}, {"primary_color": "#12345"}, {"logo": "x"}])
def test_a_colour_is_a_hex_colour(client, orgs, branding):
    assert client.patch("/organisations/10", headers=ADMIN, json={"branding": branding}).status_code == 422


def test_only_its_admin_sets_them(client, orgs, db):
    assert client.patch("/organisations/10", headers=MEMBER, json={"branding": {}}).status_code == 403
    # another organisation's is a 404
    assert client.patch("/organisations/20", headers=ADMIN, json={"branding": {}}).status_code == 404
    assert orgs[20].branding == {"primary_color": "#FF0000"}


def test_respondents_see_the_forms_own_organisation(client, orgs, stub_public, monkeypatch):
    monkeypatch.setattr(forms_service, "media_for", lambda db, form, **kw: {})
    body = client.get("/public/forms/tok").json()
    assert body["brand"] == {
        "name": "Acme", "logo": "https://cdn.example.com/acme.png",
        "primary_color": "#0F766E", "background_color": None,
    }
    # the brand follows the form: a form of organisation 20 is in its colours
    stub_public["form"].organisation_id = 20
    assert client.get("/public/forms/tok").json()["brand"]["name"] == "Rival"


def test_a_stored_brand_that_no_longer_fits_is_left_out(orgs):
    orgs[10].branding = {"primary_color": "not a colour"}
    brand = REAL_BRAND_FOR(None, 10)
    assert brand.name == "Acme" and brand.primary_color is None
    assert REAL_BRAND_FOR(None, 404) is None
