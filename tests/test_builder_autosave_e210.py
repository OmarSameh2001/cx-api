"""E2.10, T2.10.11: the builder saves its draft by itself, so two tabs (or
two people) can overwrite each other. Every form read carries a fingerprint
of its draft; a save sent with an older one is refused."""

from modules.forms import service as forms_service
from tests.test_form_versions import CREATOR, edit, live, versions  # noqa: F401  (fixtures)


def save(client, form, etag, question):
    fields = [{
        "id": f.id, "question": question if i == 0 else f.question, "type": f.type, "options": f.options,
        "right_answer": f.right_answer, "order": f.order, "is_required": f.is_required,
        "score_weight": f.score_weight, "section_id": f.section_id,
    } for i, f in enumerate(form.fields)]
    headers = {**CREATOR, **({"If-Match": etag} if etag is not None else {})}
    return client.patch(f"/forms/{form.id}", headers=headers, json={"fields": fields, "sections": form.sections})


def test_every_read_carries_the_drafts_fingerprint(client, live):
    body = client.get(f"/forms/{live.id}", headers=CREATOR).json()
    assert body["draft_etag"] == forms_service.draft_etag(live)
    assert len(body["draft_etag"]) == 24


def test_a_save_over_the_draft_it_read_goes_through_and_gets_a_new_fingerprint(client, live):
    first = client.get(f"/forms/{live.id}", headers=CREATOR).json()["draft_etag"]
    res = save(client, live, first, "Reworded once")
    assert res.status_code == 200, res.text
    assert res.json()["draft_etag"] != first


def test_a_save_over_a_newer_draft_is_refused(client, live):
    stale = client.get(f"/forms/{live.id}", headers=CREATOR).json()["draft_etag"]
    assert save(client, live, stale, "Saved in tab one").status_code == 200
    res = save(client, live, stale, "Saved in tab two")
    assert res.status_code == 409
    assert res.json()["error"] == "forms.draft_changed"
    assert live.fields[0].question == "Saved in tab one"


def test_without_if_match_a_save_overwrites_as_before(client, live):
    assert save(client, live, None, "No fingerprint sent").status_code == 200
    assert save(client, live, "*", "Any draft").status_code == 200


def test_the_fingerprint_follows_what_the_builder_edits():
    from tests.conftest import make_form

    form = make_form(published=False)
    before = forms_service.draft_etag(form)
    form.name = form.name + " (renamed)"
    assert forms_service.draft_etag(form) != before
    form.name = form.name.replace(" (renamed)", "")
    assert forms_service.draft_etag(form) == before
    form.settings = {**(form.settings or {}), "show_progress": True}
    assert forms_service.draft_etag(form) != before


def test_a_save_locks_the_form_before_comparing(client, live, monkeypatch):
    """Two tabs saving at the same moment take turns, so the second one is
    compared with what the first saved (E2.10 review)."""
    from modules.forms import repository as forms_repo

    steps = []
    loaded = forms_repo.get_form
    monkeypatch.setattr(forms_repo, "lock_form", lambda db, fid: steps.append(("lock", fid)))
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: steps.append(("load", fid)) or loaded(db, fid))
    etag = forms_service.draft_etag(live)
    assert save(client, live, etag, "Locked first").status_code == 200
    assert steps[:2] == [("lock", live.id), ("load", live.id)]
