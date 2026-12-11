"""CLI: `agentcanvas serve | doctor | migrate | set-key <provider> | token`."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import sys


def _loop_factory():
    # psycopg async cannot use the Proactor loop that Windows defaults to. We pass a loop
    # factory instead of the deprecated set_event_loop_policy() (deprecated since 3.14).
    return asyncio.SelectorEventLoop if sys.platform == "win32" else None


def serve() -> None:
    import uvicorn

    from .api import create_app
    from .settings import get_settings

    s = get_settings()
    config = uvicorn.Config(create_app(s), host=s.host, port=s.port, loop="none",
                            log_level="info", workers=1, timeout_graceful_shutdown=20)
    asyncio.run(uvicorn.Server(config).serve(), loop_factory=_loop_factory())


async def _doctor() -> int:
    from . import doctor
    from .settings import get_settings
    from .store import Store, make_pool

    s = get_settings()
    store = None
    pool = make_pool(s.database_url)
    try:
        await pool.open(wait=True, timeout=10)
        store = Store(pool)
        applied = await store.migrate()  # a fresh database has no schema yet
        if applied:
            print(f"[OK  ] migrations applied: {applied}")
    except Exception as exc:
        print(f"[FAIL] database: {exc}")
    checks = await doctor.run_checks(s, store)
    if store:
        await pool.close()
    bad = 0
    for c in checks:
        tag = "OK  " if c.ok else ("FAIL" if c.critical else "WARN")
        bad += (not c.ok and c.critical)
        print(f"[{tag}] {c.name}: {c.detail}")
    return 1 if bad or store is None else 0


async def _migrate() -> None:
    from .settings import get_settings
    from .store import Store, make_pool

    pool = make_pool(get_settings().database_url)
    await pool.open(wait=True, timeout=10)
    print("applied:", await Store(pool).migrate() or "nothing (up to date)")
    await pool.close()


def set_key(provider: str) -> None:
    import keyring

    from .providers import KEYRING_SERVICE, Registry
    from .settings import get_settings

    spec = Registry(get_settings().providers_file).spec(provider)
    if not spec.keyring:
        sys.exit(f"Provider '{provider}' does not use an API key.")
    secret = getpass.getpass(f"API key for {provider} (input hidden): ").strip()
    keyring.set_password(KEYRING_SERVICE, spec.keyring, secret)
    print(f"Stored in the OS keychain under {KEYRING_SERVICE}/{spec.keyring}.")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="agentcanvas")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sub.add_parser("doctor")
    sub.add_parser("migrate")
    k = sub.add_parser("set-key")
    k.add_argument("provider")
    sub.add_parser("token")
    a = p.parse_args()
    if a.cmd == "serve":
        serve()
    elif a.cmd == "doctor":
        sys.exit(asyncio.run(_doctor(), loop_factory=_loop_factory()))
    elif a.cmd == "migrate":
        asyncio.run(_migrate(), loop_factory=_loop_factory())
    elif a.cmd == "set-key":
        set_key(a.provider)
    elif a.cmd == "token":
        from .api import load_operator_token
        print(load_operator_token())


if __name__ == "__main__":
    main()
