from __future__ import annotations

from evals.redaction import Redactor


def test_secret_env_values_are_replaced_without_over_redaction():
    redactor = Redactor.from_env(
        env={
            "MY_API_KEY": "supersecretvalue",
            "NORMAL_SETTING": "ordinary words",
            "SHORT_TOKEN": "tiny",
        }
    )
    text = "key=supersecretvalue normal=ordinary words"
    redacted = redactor.redact_text(text)
    assert "supersecretvalue" not in redacted
    assert "ordinary words" in redacted
    assert "tiny" not in redactor.secrets


def test_headers_and_bearer_tokens_are_redacted():
    redactor = Redactor()
    text = (
        "Authorization: Bearer abcdef123456\n"
        "x-api-key: secret-key-value\n"
        "Cookie: session=abcdef123456"
    )
    redacted = redactor.redact_text(text)
    assert "abcdef123456" not in redacted
    assert "secret-key-value" not in redacted
    assert "[REDACTED]" in redacted


def test_private_markers_are_replaced_case_insensitively():
    redactor = Redactor(private_markers=["SecretPrivateEvent"])
    assert (
        redactor.redact_text("found secretprivateevent here")
        == "found [PRIVATE] here"
    )


def test_write_payloads_are_summarized_by_default():
    redactor = Redactor()
    payload = {"data": {"text": "sensitive note", "nested": {"x": 1}}}
    redacted = redactor.redact_obj(payload)
    assert redacted["data"]["_summary"] == "object with 2 keys"
    assert "sensitive note" not in str(redacted)

    full = Redactor(include_payloads=True).redact_obj(payload)
    assert full["data"]["text"] == "sensitive note"


def test_truncation_marks_long_values():
    redactor = Redactor(max_event_chars=20)
    redacted = redactor.redact_text("x" * 100)
    assert redacted.endswith("…[truncated]")
    assert len(redacted) < 100


def test_event_redaction_preserves_structure():
    redactor = Redactor(private_markers=["Secret"])
    event = {
        "event": "tool_result",
        "result": {"content": "Secret", "items": [1, 2]},
    }
    redacted = redactor.redact_event(event)
    assert redacted["event"] == "tool_result"
    assert redacted["result"]["content"] == "[PRIVATE]"
    assert redacted["result"]["items"] == [1, 2]

def test_tool_schemas_are_not_treated_as_write_payloads():
    redactor = Redactor()
    schema = {
        "type": "object",
        "properties": {
            "data": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
            }
        },
    }
    redacted = redactor.redact_obj(schema)
    assert redacted == schema
    assert "_summary" not in redacted["properties"]["data"]

    payload = {"data": {"text": "secret"}}
    assert "_summary" in redactor.redact_obj(payload)["data"]
