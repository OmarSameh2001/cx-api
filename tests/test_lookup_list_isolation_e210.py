"""A list picker names one of its organisation's answer lists (found by
e2e/isolation-curl.sh, 10 Dec 2026): another organisation's list, like a
missing one, is refused when the form is saved, so a form can never point
at data it doesn't own."""

import pytest

from modules.forms import repository as forms_repo
from modules.lookup_lists import repository as lists_repo
from tests.conftest import employee_token, make_form

CREATOR = employee_token(id=1, permissions=["forms:create", "forms:update"])
# list 30 is org 10's; 31 belongs to org 99
OWNERS = {30: 10, 31: 99}


class Saved(Exception):
    """Raised by the stubbed repository: the form got as far as being saved."""


def saving(store):
    def create_form(db, **kwargs):
        store.update(kwargs)
        raise Saved
    return create_form


@pytest.fixture(autouse=True)
def lists(monkeypatch):
    asked = []

    def ids_in_organisation(db, ids, organisation_id):
        asked.append((list(ids), organisation_id))
        return {i for i in ids if OWNERS.get(i) == organisation_id}

    monkeypatch.setattr(lists_repo, "ids_in_organisation", ids_in_organisation)
    return asked


def body(*list_ids):
    return {
        "name": "Pickers", "type": "questionnaire", "submitter_type": ["customer"],
        "fields": [
            {"question": f"Pick {i}", "type": "lookup", "order": n, "config": {"source": "list", "list_id": i}}
            for n, i in enumerate(list_ids)
        ],
    }


@pytest.mark.parametrize("list_ids, missing", [((31,), 31), ((30, 31), 31), ((404,), 404)])
def test_a_form_using_another_organisations_list_is_not_created(client, monkeypatch, list_ids, missing):
    monkeypatch.setattr(forms_repo, "create_form", lambda *a, **k: pytest.fail("must not be created"))
    res = client.post("/forms", headers=CREATOR, json=body(*list_ids))
    assert res.status_code == 404, res.text
    assert res.json()["error"] == "lookup_lists.id_not_found"
    assert str(missing) in res.json()["detail"]


def test_its_own_list_is_checked_in_its_own_organisation(client, monkeypatch, lists):
    made = {}
    monkeypatch.setattr(forms_repo, "create_form", saving(made))
    with pytest.raises(Saved):
        client.post("/forms", headers=CREATOR, json=body(30, 30))
    assert lists == [([30], 10)]
    assert made["fields"][0]["config"]["list_id"] == 30


def test_an_edit_cant_switch_a_picker_to_another_organisations_list(client, monkeypatch):
    form = make_form(type="questionnaire", sections=None, published=False)
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form)
    monkeypatch.setattr(forms_repo, "lock_form", lambda db, fid: None)
    monkeypatch.setattr(forms_repo, "update_form", lambda *a, **k: pytest.fail("must not be saved"))
    res = client.patch(f"/forms/{form.id}", headers=CREATOR, json={"fields": body(31)["fields"]})
    assert res.status_code == 404, res.text
    assert res.json()["error"] == "lookup_lists.id_not_found"


def test_questions_that_arent_list_pickers_ask_nothing(client, monkeypatch, lists):
    monkeypatch.setattr(forms_repo, "create_form", saving({}))
    with pytest.raises(Saved):
        client.post("/forms", headers=CREATOR, json={
            "name": "No lists", "type": "questionnaire", "submitter_type": ["customer"],
            "fields": [{"question": "Where?", "type": "lookup", "config": {"source": "country"}}, {"question": "Q", "type": "text"}],
        })
    assert lists == [([], 10)]
