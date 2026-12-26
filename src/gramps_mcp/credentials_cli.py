"""``gramps-mcp-credentials`` — manage the encrypted per-user store.

Secrets are never accepted as command-line values and never printed.  Provide
them through a named environment variable, a file, stdin, or an interactive
prompt.  ``list``/``check``/``rotate`` output only non-secret metadata.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path
from typing import Any

from .credentials import (
    CREDENTIAL_TYPES,
    CredentialKey,
    CredentialKeyRing,
    CredentialStoreError,
    EncryptedFileCredentialStore,
    load_credential_key,
    load_key_from_file,
    write_key_file,
)
from .identity import CredentialRecord, normalize_api_instance


def _secret_argument(parser: argparse.ArgumentParser, name: str) -> None:
    parser.add_argument(
        f"--{name}-env",
        metavar="VAR",
        help=f"read the {name.replace('-', ' ')} from this environment variable",
    )
    parser.add_argument(
        f"--{name}-file",
        metavar="PATH",
        help=f"read the {name.replace('-', ' ')} from this file",
    )
    parser.add_argument(
        f"--{name}-stdin",
        action="store_true",
        help=f"read the {name.replace('-', ' ')} from stdin",
    )


def _read_secret(args: argparse.Namespace, name: str) -> str | None:
    env_name = getattr(args, f"{name.replace('-', '_')}_env")
    file_name = getattr(args, f"{name.replace('-', '_')}_file")
    stdin_flag = getattr(args, f"{name.replace('-', '_')}_stdin")
    sources = sum(bool(value) for value in (env_name, file_name, stdin_flag))
    if sources > 1:
        raise ValueError(
            f"choose only one of --{name}-env, --{name}-file, --{name}-stdin"
        )
    if env_name:
        value = os.environ.get(env_name)
        if value is None:
            raise ValueError(
                f"environment variable {env_name!r} is not set"
            )
        return value
    if file_name:
        try:
            return Path(file_name).read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as exc:
            raise ValueError(
                f"cannot read secret file {file_name!r}: "
                f"{type(exc).__name__}"
            ) from exc
    if stdin_flag:
        return sys.stdin.readline().rstrip("\r\n")
    return None


def _prompt_secret(label: str) -> str:
    if not sys.stdin.isatty():
        raise ValueError(
            f"{label} is required; use an env, file, or stdin secret option"
        )
    return getpass.getpass(f"{label}: ")


def _store_from_args(args: argparse.Namespace) -> EncryptedFileCredentialStore:
    keyring_key = load_credential_key(key_file=args.key_file)
    return EncryptedFileCredentialStore(
        args.store,
        keyring=CredentialKeyRing(keyring_key),
    )


def _print(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _cmd_set(args: argparse.Namespace) -> int:
    credential_type = args.credential_type
    if credential_type is None:
        credential_type = (
            "username_password" if args.username else "token"
        )
    if credential_type not in CREDENTIAL_TYPES:
        raise ValueError("unsupported credential type")

    password = _read_secret(args, "password")
    access_token = _read_secret(args, "access-token")
    refresh_token = _read_secret(args, "refresh-token")

    if credential_type == "username_password":
        if not args.username:
            raise ValueError("username_password credentials require --username")
        if password is None:
            password = _prompt_secret("Gramps password")
        if not password:
            raise ValueError("password must be non-empty")
    else:
        if access_token is None and refresh_token is None:
            if sys.stdin.isatty():
                access_token = _prompt_secret("Gramps access token")
            else:
                raise ValueError(
                    "token credentials require --access-token-* or "
                    "--refresh-token-*"
                )
        if not (access_token or refresh_token):
            raise ValueError("token material must be non-empty")

    record = CredentialRecord(
        issuer=args.issuer,
        subject=args.subject,
        api_instance=args.api_instance,
        username=args.username,
        password=password,
        access_token=access_token,
        refresh_token=refresh_token,
        tree_id=args.tree_id,
    )
    store = _store_from_args(args)
    version = _run(store.save(record, credential_type=credential_type))
    metadata = _run(store.list_metadata())
    normalized_api = normalize_api_instance(record.api_instance)
    selected = next(
        (
            item
            for item in metadata
            if item["issuer"] == record.issuer.strip()
            and item["subject"] == record.subject.strip()
            and item["api_instance"] == normalized_api
        ),
        None,
    )
    _print({"ok": True, "record": selected, "version": version})
    return 0


def _cmd_delete(args: argparse.Namespace) -> int:
    store = _store_from_args(args)
    deleted = _run(
        store.delete(
            issuer=args.issuer,
            subject=args.subject,
            api_instance=args.api_instance,
        )
    )
    _print({"deleted": deleted, "ok": True})
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    store = _store_from_args(args)
    records = _run(store.list_metadata())
    _print({"ok": True, "records": records})
    return 0


def _cmd_rotate(args: argparse.Namespace) -> int:
    sources = sum(
        bool(value)
        for value in (
            args.new_key_file,
            args.new_key_env,
            args.generate_key_file,
        )
    )
    if sources != 1:
        raise ValueError(
            "choose exactly one of --new-key-file, --new-key-env, "
            "--generate-key-file"
        )
    store = _store_from_args(args)
    if args.generate_key_file:
        new_key = write_key_file(
            args.generate_key_file, os.urandom(32)
        )
    elif args.new_key_file:
        new_key = load_key_from_file(args.new_key_file)
    else:
        value = os.environ.get(args.new_key_env)
        if value is None:
            raise ValueError(
                f"environment variable {args.new_key_env!r} is not set"
            )
        from .credentials import _decode_key_material

        new_key = CredentialKey.from_bytes(_decode_key_material(value))
    result = _run(store.rotate(new_key))
    result["ok"] = True
    result["activate"] = (
        "point GRAMPS_MCP_CREDENTIAL_KEY or "
        "GRAMPS_MCP_CREDENTIAL_KEY_FILE at the new key, then restart"
    )
    _print(result)
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    try:
        store = _store_from_args(args)
        status = _run(store.check())
    except CredentialStoreError as exc:
        _print(
            {
                "error": type(exc).__name__,
                "detail": str(exc),
                "ok": False,
            }
        )
        return 1
    _print(status)
    return 0 if status.get("ok") else 1


def _run(awaitable: Any) -> Any:
    import anyio

    return anyio.run(_await_value, awaitable)


async def _await_value(value: Any) -> Any:
    return await value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gramps-mcp-credentials",
        description="Manage encrypted per-user Gramps credentials",
    )
    parser.add_argument(
        "--store",
        metavar="PATH",
        help="credential store file (default: platform data directory)",
    )
    parser.add_argument(
        "--key-file",
        metavar="PATH",
        help="credential key file (overrides the environment key file)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    set_parser = subparsers.add_parser("set", help="create or replace a record")
    set_parser.add_argument("--issuer", required=True)
    set_parser.add_argument("--subject", required=True)
    set_parser.add_argument("--api-instance", required=True)
    set_parser.add_argument("--tree-id")
    set_parser.add_argument("--username")
    set_parser.add_argument(
        "--credential-type", choices=sorted(CREDENTIAL_TYPES)
    )
    _secret_argument(set_parser, "password")
    _secret_argument(set_parser, "access-token")
    _secret_argument(set_parser, "refresh-token")
    set_parser.set_defaults(handler=_cmd_set)

    delete_parser = subparsers.add_parser(
        "delete", help="delete a record"
    )
    delete_parser.add_argument("--issuer", required=True)
    delete_parser.add_argument("--subject", required=True)
    delete_parser.add_argument("--api-instance", required=True)
    delete_parser.set_defaults(handler=_cmd_delete)

    list_parser = subparsers.add_parser(
        "list", help="list non-secret record metadata"
    )
    list_parser.set_defaults(handler=_cmd_list)

    rotate_parser = subparsers.add_parser(
        "rotate", help="re-encrypt every record under a new key"
    )
    rotate_parser.add_argument("--new-key-file", metavar="PATH")
    rotate_parser.add_argument("--new-key-env", metavar="VAR")
    rotate_parser.add_argument(
        "--generate-key-file",
        metavar="PATH",
        help="generate a new 32-byte key, write it with mode 0600, and rotate",
    )
    rotate_parser.set_defaults(handler=_cmd_rotate)

    check_parser = subparsers.add_parser(
        "check", help="verify key, permissions, and record integrity"
    )
    check_parser.set_defaults(handler=_cmd_check)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except CredentialStoreError as exc:
        _print(
            {
                "error": type(exc).__name__,
                "detail": str(exc),
                "ok": False,
            }
        )
        return 1
    except ValueError as exc:
        _print({"error": "ValueError", "detail": str(exc), "ok": False})
        return 2
    except Exception as exc:
        # Never print an unexpected exception's message: it could contain
        # secret material from a lower-level library.
        _print({"error": type(exc).__name__, "ok": False})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())