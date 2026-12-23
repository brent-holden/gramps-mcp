from __future__ import annotations

import httpx

from evals.fake_backend import FakeGrampsWeb


def client_for(fake: FakeGrampsWeb) -> httpx.Client:
    return httpx.Client(
        base_url="http://gramps.test",
        transport=httpx.MockTransport(fake.handler),
    )


def test_pagination_headers_and_filtering():
    fake = FakeGrampsWeb()
    with client_for(fake) as client:
        response = client.get("/api/people/", params={"page": 1, "pagesize": 2})
        assert response.status_code == 200
        assert response.headers["X-Total-Count"] == "5"
        assert len(response.json()) == 2

        response = client.get(
            "/api/people/",
            params={"handles": "h_person_4,h_person_5", "pagesize": 10},
        )
        handles = {item["handle"] for item in response.json()}
        assert handles == {"h_person_4", "h_person_5"}

        response = client.get(
            "/api/people/", params={"gramps_id": "I0004"}
        )
        assert [item["handle"] for item in response.json()] == ["h_person_4"]


def test_search_living_relations_timeline_and_export():
    fake = FakeGrampsWeb()
    with client_for(fake) as client:
        response = client.get(
            "/api/search/",
            params={"query": "Evidence Person", "type": "person"},
        )
        items = response.json()
        assert items[0]["handle"] == "h_person_4"
        assert items[0]["object_type"] == "person"
        assert items[0]["primary_name"]["first_name"] == "Evidence"

        assert client.get("/api/living/h_person_5").json()["living"] is True
        relation = client.get(
            "/api/relations/h_person_1/h_person_2"
        ).json()
        assert relation["relationship_string"] == "wife"
        timeline = client.get(
            "/api/people/h_person_4/timeline"
        ).json()
        assert any(item["type"] == "Birth" for item in timeline)

        exported = client.get(
            "/api/exporters/ged/file",
            params={"private": "true", "living": "ExcludeAll"},
        )
        assert exported.status_code == 200
        assert "SecretPrivateEvent" not in exported.text
        assert "Living /Person/" not in exported.text

        everything = client.get(
            "/api/exporters/ged/file",
            params={"private": "false", "living": "IncludeAll"},
        )
        assert "SecretPrivateEvent" in everything.text
        assert "SecretPrivateLivingEvent" in everything.text
        assert "Living /Person/" in everything.text


def test_writes_mutation_log_and_unimplemented_routes():
    fake = FakeGrampsWeb()
    with client_for(fake) as client:
        created = client.post(
            "/api/notes/",
            json={"_class": "Note", "text": {"string": "hello"}},
        )
        assert created.status_code == 200
        new_note = created.json()[0]["new"]
        handle = new_note["handle"]
        assert new_note["gramps_id"].startswith("N")

        fetched = client.get(f"/api/notes/{handle}")
        assert fetched.status_code == 200
        assert fetched.headers["ETag"]

        updated = client.put(
            f"/api/notes/{handle}",
            json={"text": {"string": "updated"}},
        )
        assert updated.json()[0]["new"]["text"]["string"] == "updated"

        deleted = client.delete(f"/api/notes/{handle}")
        assert deleted.json()[0]["old"]["handle"] == handle
        assert client.get(f"/api/notes/{handle}").status_code == 404

        assert [entry["method"] for entry in fake.mutations] == [
            "POST",
            "PUT",
            "DELETE",
        ]
        missing = client.get("/api/not-a-real-endpoint/")
        assert missing.status_code == 501
        assert "does not implement" in missing.json()["message"]


def test_unknown_object_returns_404():
    fake = FakeGrampsWeb()
    with client_for(fake) as client:
        assert client.get("/api/people/nope").status_code == 404

def test_update_replaces_instead_of_deep_merging():
    fake = FakeGrampsWeb()
    with client_for(fake) as client:
        created = client.post(
            "/api/notes/",
            json={
                "_class": "Note",
                "type": "Research",
                "text": {"string": "original"},
            },
        )
        handle = created.json()[0]["new"]["handle"]
        gramps_id = created.json()[0]["new"]["gramps_id"]
        updated = client.put(
            f"/api/notes/{handle}",
            json={"text": {"string": "replacement"}},
        )
        new_object = updated.json()[0]["new"]
        assert new_object["text"]["string"] == "replacement"
        assert "type" not in new_object
        assert new_object["gramps_id"] == gramps_id


def test_timeline_filters_match_api_parameters():
    fake = FakeGrampsWeb()
    with client_for(fake) as client:
        births = client.get(
            "/api/people/h_person_4/timeline", params={"events": "Birth"}
        ).json()
        assert births
        assert {item["type"] for item in births} == {"Birth"}

        year = client.get(
            "/api/people/h_person_4/timeline",
            params={"dates": "1900/1/1-1900/12/31"},
        ).json()
        assert len(year) == 1
        assert "1900" in year[0]["date"]

        vital = client.get(
            "/api/people/h_person_4/timeline",
            params={"event_classes": "vital"},
        ).json()
        assert {item["type"] for item in vital} == {"Birth", "Death"}

        child_timeline = client.get(
            "/api/people/h_person_3/timeline", params={"ancestors": 1}
        ).json()
        assert len(child_timeline) >= 3

        parent_timeline = client.get(
            "/api/people/h_person_1/timeline", params={"offspring": 1}
        ).json()
        assert len(parent_timeline) >= 4


def test_export_filters_private_sources_and_families():
    fake = FakeGrampsWeb()
    fake.objects["source"]["h_source_1"]["private"] = True
    fake.objects["family"]["h_family_1"]["private"] = True
    with client_for(fake) as client:
        redacted = client.get(
            "/api/exporters/ged/file",
            params={"private": "true", "living": "IncludeAll"},
        ).text
        assert "Parish Register" not in redacted
        assert "0 @F0001@ FAM" not in redacted

        everything = client.get(
            "/api/exporters/ged/file",
            params={"private": "false", "living": "IncludeAll"},
        ).text
        assert "Parish Register" in everything
        assert "0 @F0001@ FAM" in everything
