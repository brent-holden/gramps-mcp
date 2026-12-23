"""Gramps Web API endpoints covered by this server.

Used by the contract tests and documentation to keep coverage honest as the
API evolves.
"""

from __future__ import annotations

from .shared import OBJECT_PATHS


def _add(endpoints: set[tuple[str, str]], method: str, path: str) -> None:
    endpoints.add((method.upper(), path))


def covered_endpoints() -> set[tuple[str, str]]:
    endpoints: set[tuple[str, str]] = set()

    for object_type, plural in OBJECT_PATHS.items():
        _add(endpoints, "GET", f"/api/{plural}/")
        _add(endpoints, "POST", f"/api/{plural}/")
        _add(endpoints, "GET", f"/api/{plural}/{{handle}}")
        _add(endpoints, "PUT", f"/api/{plural}/{{handle}}")
        _add(endpoints, "DELETE", f"/api/{plural}/{{handle}}")
        _add(endpoints, "POST", f"/api/{plural}/query/")
        if object_type != "tag":
            _add(
                endpoints,
                "POST",
                f"/api/{plural}/{{phoenix_handle}}/merge/{{titanic_handle}}",
            )

    for method, path in [
        ("GET", "/api/search/"),
        ("POST", "/api/search/index/"),
        ("POST", "/api/objects/"),
        ("POST", "/api/objects/delete-by-handle/"),
        ("POST", "/api/objects/edit-by-handle/"),
        ("GET", "/api/people/{handle}/timeline"),
        ("GET", "/api/people/{handle}/dna/matches"),
        ("GET", "/api/people/{handle}/ydna"),
        ("GET", "/api/families/{handle}/timeline"),
        ("GET", "/api/events/{handle1}/span/{handle2}"),
        ("GET", "/api/timelines/people/"),
        ("GET", "/api/timelines/families/"),
        ("GET", "/api/places/coordinates/"),
        ("GET", "/api/relations/{handle1}/{handle2}"),
        ("GET", "/api/relations/{handle1}/{handle2}/all"),
        ("GET", "/api/relations/{handle1}/{handle2}/paths"),
        ("GET", "/api/living/{handle}"),
        ("GET", "/api/living/{handle}/dates"),
        ("GET", "/api/facts/"),
        ("GET", "/api/types/"),
        ("GET", "/api/types/default/"),
        ("GET", "/api/types/default/{datatype}"),
        ("GET", "/api/types/default/{datatype}/map"),
        ("GET", "/api/types/custom/"),
        ("GET", "/api/types/custom/{datatype}"),
        ("GET", "/api/name-formats/"),
        ("GET", "/api/name-groups/"),
        ("GET", "/api/name-groups/{surname}"),
        ("GET", "/api/name-groups/{surname}/{group}"),
        ("POST", "/api/name-groups/{surname}/{group}"),
        ("GET", "/api/bookmarks/"),
        ("GET", "/api/bookmarks/{namespace}"),
        ("PUT", "/api/bookmarks/{namespace}/{handle}"),
        ("DELETE", "/api/bookmarks/{namespace}/{handle}"),
        ("GET", "/api/filters/"),
        ("GET", "/api/filters/{namespace}"),
        ("POST", "/api/filters/{namespace}"),
        ("PUT", "/api/filters/{namespace}"),
        ("GET", "/api/filters/{namespace}/{name}"),
        ("DELETE", "/api/filters/{namespace}/{name}"),
        ("GET", "/api/translations/"),
        ("GET", "/api/translations/{language}"),
        ("POST", "/api/translations/{language}"),
        ("POST", "/api/parsers/dna-match"),
        ("GET", "/api/reports/"),
        ("GET", "/api/reports/{report_id}"),
        ("GET", "/api/reports/{report_id}/file"),
        ("POST", "/api/reports/{report_id}/file"),
        ("GET", "/api/reports/{report_id}/file/processed/{filename}"),
        ("GET", "/api/exporters/"),
        ("GET", "/api/exporters/{extension}"),
        ("GET", "/api/exporters/{extension}/file"),
        ("POST", "/api/exporters/{extension}/file"),
        ("GET", "/api/exporters/{extension}/file/processed/{filename}"),
        ("GET", "/api/importers/"),
        ("GET", "/api/importers/{extension}"),
        ("POST", "/api/importers/{extension}/file"),
        ("POST", "/api/importers/{extension}/file/restore"),
        ("GET", "/api/backups/"),
        ("POST", "/api/backups/"),
        ("POST", "/api/backups/restore"),
        ("GET", "/api/backups/{backup_id}"),
        ("DELETE", "/api/backups/{backup_id}"),
        ("POST", "/api/backups/{backup_id}/restore"),
        ("GET", "/api/holidays/"),
        ("GET", "/api/holidays/{country}/{year}/{month}/{day}"),
        ("GET", "/api/metadata/"),
        ("GET", "/api/metadata/researcher/"),
        ("PUT", "/api/metadata/researcher/"),
        ("GET", "/api/metadata/server/"),
        ("GET", "/api/date-formats/"),
        ("GET", "/api/trees/"),
        ("POST", "/api/trees/"),
        ("GET", "/api/trees/{tree_id}"),
        ("PUT", "/api/trees/{tree_id}"),
        ("POST", "/api/trees/{tree_id}/disable"),
        ("POST", "/api/trees/{tree_id}/enable"),
        ("POST", "/api/trees/{tree_id}/repair"),
        ("POST", "/api/trees/{tree_id}/migrate"),
        ("GET", "/api/trees/{tree_id}/config"),
        ("PUT", "/api/trees/{tree_id}/config"),
        ("POST", "/api/trees/{tree_id}/verify"),
        ("GET", "/api/tasks/"),
        ("GET", "/api/tasks/{task_id}"),
        ("GET", "/api/transactions/history/"),
        ("GET", "/api/transactions/history/users/"),
        ("GET", "/api/transactions/history/{transaction_id}"),
        ("GET", "/api/transactions/history/{transaction_id}/undo"),
        ("POST", "/api/transactions/history/{transaction_id}/undo"),
        (
            "GET",
            "/api/transactions/history/objects/{obj_class}/{obj_handle}",
        ),
        ("GET", "/api/media/{handle}/file"),
        ("PUT", "/api/media/{handle}/file"),
        ("GET", "/api/media/{handle}/face_detection"),
        ("POST", "/api/media/{handle}/ocr"),
        ("POST", "/api/media/archive/"),
        ("GET", "/api/media/archive/{filename}"),
        ("POST", "/api/media/archive/upload/zip"),
        ("GET", "/api/media/{handle}/tile/{z}/{x}/{y}"),
        ("GET", "/api/media/{handle}/thumbnail/{size}"),
        ("GET", "/api/media/{handle}/cropped/{x1}/{y1}/{x2}/{y2}"),
        (
            "GET",
            "/api/media/{handle}/cropped/{x1}/{y1}/{x2}/{y2}/thumbnail/{size}",
        ),
    ]:
        _add(endpoints, method, path)
    return endpoints


EXCLUDED_ENDPOINTS = {
    "/api/name-groups/": "POST requires surname and group path parameters; use /api/name-groups/{surname}/{group}.",
    "/api/name-groups/{surname}": "POST requires the group path parameter; use /api/name-groups/{surname}/{group}.",
    "/api/objects/delete/": "Namespace-wide deletion is too destructive.",
    "/api/transactions/": "Raw transaction replay can corrupt a tree.",
    "/api/token/": "Authentication is handled by the server itself.",
    "/api/token/refresh/": "Authentication is handled by the server itself.",
    "/api/token/sync/": "Authentication is handled by the server itself.",
    "/api/token/create_owner/": "Owner administration is out of scope.",
    "/api/oidc/login/": "OIDC administration is out of scope.",
    "/api/oidc/callback/": "OIDC administration is out of scope.",
    "/api/oidc/callback/{provider_id}": "OIDC administration is out of scope.",
    "/api/oidc/config/": "OIDC administration is out of scope.",
    "/api/oidc/tokens/": "OIDC administration is out of scope.",
    "/api/oidc/logout/": "OIDC administration is out of scope.",
    "/api/oidc/link/": "OIDC administration is out of scope.",
    "/api/oidc/link/complete/": "OIDC administration is out of scope.",
    "/api/users/": "User administration is out of scope.",
    "/api/users/{user_name}/": "User administration is out of scope.",
    "/api/users/-/push-subscriptions/": "User administration is out of scope.",
    "/api/users/-/access-tokens/{scope}/": "Token administration is out of scope.",
    "/api/users/-/access-tokens/{scope}/tokens/": "Token administration is out of scope.",
    "/api/users/-/access-tokens/{scope}/tokens/{token_id}/": "Token administration is out of scope.",
    "/api/users/{user_name}/merge/": "User administration is out of scope.",
    "/api/users/{user_name}/register/": "User administration is out of scope.",
    "/api/register/config/": "User administration is out of scope.",
    "/api/users/{user_name}/create_owner/": "User administration is out of scope.",
    "/api/users/-/email/confirm/": "User administration is out of scope.",
    "/api/users/{user_name}/password/change": "User administration is out of scope.",
    "/api/users/-/password/reset/": "User administration is out of scope.",
    "/api/users/{user_name}/password/reset/trigger/": "User administration is out of scope.",
    "/api/users/{user_name}/welcome/": "User administration is out of scope.",
    "/api/users/-/oidc-accounts/": "User administration is out of scope.",
    "/api/users/-/oidc-accounts/{account_id}/": "User administration is out of scope.",
    "/api/config/": "Server configuration may contain sensitive settings.",
    "/api/config/{key}/": "Server configuration may contain sensitive settings.",
    "/api/chat/": "The MCP client already provides the AI interaction.",
    "/api/anniversaries.ics": "Requires a separately scoped access token.",
}