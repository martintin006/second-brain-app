"""Script interattivo una-tantum per l'autenticazione persistente verso Garmin Connect (incluso MFA).

Salva i token di sessione in CONFIG_DIR/garmin_tokens/ (chmod 700 sulla cartella, 600 sui file).
Non salva MAI email o password su disco né nei log.
"""
import argparse
import getpass
import os
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def _load_tokens_dir() -> Path:
    from dotenv import load_dotenv

    cfg_dir = Path(os.getenv("CONFIG_DIR", str(Path.home() / "second-brain-config"))).expanduser().resolve()
    load_dotenv(cfg_dir / ".env")
    cfg_dir = Path(os.getenv("CONFIG_DIR", str(cfg_dir))).expanduser().resolve()
    return cfg_dir / "garmin_tokens"


def _apply_secure_permissions(tokens_dir: Path) -> None:
    tokens_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(tokens_dir.parent, 0o700)
        os.chmod(tokens_dir, 0o700)
        for item in tokens_dir.iterdir():
            if item.is_file():
                os.chmod(item, 0o600)


def _prompt_mfa() -> str:
    return input("Codice MFA Garmin (6 cifre): ").strip()


def run_auth_setup(tokens_dir: Path, verify_only: bool = False) -> int:
    try:
        from garminconnect import Garmin
    except ImportError:
        print(
            "ERRORE: libreria 'garminconnect' non installata.\n"
            "Installa con: pip install garminconnect\n"
            "(Su Termux Android consulta DEPLOY_HONOR90.md per la nota su curl_cffi.)"
        )
        return 1

    tokens_dir.mkdir(parents=True, exist_ok=True)
    _apply_secure_permissions(tokens_dir)
    store_str = str(tokens_dir)

    if verify_only:
        print(f"Verifica token Garmin esistenti in: {tokens_dir}")
        client = Garmin()
        client.login(store_str)
        name = client.get_full_name() or "Utente Garmin"
        print(f"OK — Sessione Garmin valida per: {name}")
        _apply_secure_permissions(tokens_dir)
        return 0

    print("=== Setup Autenticazione Garmin Connect ===")
    print(f"Cartella token (sicura, fuori da Syncthing): {tokens_dir}")
    email = input("Email Garmin Connect: ").strip()
    password = getpass.getpass("Password Garmin Connect (non visibile, non salvata): ")

    if not email or not password:
        print("ERRORE: email e password obbligatorie.")
        return 1

    try:
        client = Garmin(email=email, password=password, prompt_mfa=_prompt_mfa)
    except TypeError:
        # Compatibilità firme meno recenti di garminconnect
        client = Garmin(email=email, password=password)

    try:
        # garminconnect >= 0.3.x: salva i token direttamente nel tokenstore
        client.login(store_str)
    except TypeError:
        # Fallback compatibile per vecchie versioni 0.2.x basate su garth
        client.login()
        garth_obj = getattr(client, "garth", None)
        if garth_obj is None or not hasattr(garth_obj, "dump"):
            raise
        garth_obj.dump(store_str)

    _apply_secure_permissions(tokens_dir)

    try:
        display_name = client.get_full_name() or "Utente Garmin"
    except Exception:
        display_name = "(profilo verificato)"

    # Verifica immediata del reload dai soli token salvati
    verify_client = Garmin()
    try:
        verify_client.login(store_str)
    except Exception as exc:
        print(f"ATTENZIONE: login riuscito ma reload token fallito: {exc}")
        return 1

    _apply_secure_permissions(tokens_dir)
    print(f"\nOK — Autenticazione Garmin completata e salvata per: {display_name}")
    print(f"Token persistiti in: {tokens_dir}")
    print("Se hai eseguito questo setup su PC Windows, copia la cartella su HONOR 90 con scp -P 8022 (vedi DEPLOY_HONOR90.md).")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Setup interattivo token Garmin Connect")
    parser.add_argument(
        "--tokens-dir",
        type=Path,
        default=None,
        help="Percorso personalizzato cartella token (default: CONFIG_DIR/garmin_tokens).",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Verifica la validità dei token già salvati senza chiedere credenziali.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    tokens_dir = args.tokens_dir.expanduser().resolve() if args.tokens_dir else _load_tokens_dir()
    return run_auth_setup(tokens_dir=tokens_dir, verify_only=args.verify)


if __name__ == "__main__":
    raise SystemExit(main())
