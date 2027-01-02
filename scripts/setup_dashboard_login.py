"""Create local dashboard credentials interactively."""
import getpass
import hashlib
import secrets
from pathlib import Path


def main():
    path = Path(__file__).resolve().parents[1] / ".env.auth"
    if path.exists():
        raise SystemExit(" .env.auth already exists. Edit or back it up before replacing it.")
    username = input("Dashboard email: ").strip()
    if not username or any(c in username for c in "\r\n#'\""):
        raise SystemExit("Invalid email.")
    password = getpass.getpass("Password (at least 12 characters): ")
    if len(password) < 12 or password != getpass.getpass("Confirm password: "):
        raise SystemExit("Passwords must match and contain at least 12 characters.")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600000).hex()
    with path.open("x", encoding="utf-8") as file:
        file.write(f"NEXUS_LOGIN_USER='{username}'\nNEXUS_LOGIN_PASSWORD_HASH={salt.hex()}:{digest}\nNEXUS_SESSION_SECRET={secrets.token_hex(32)}\n")
    print("Dashboard login configured in .env.auth. Restart the backend.")


if __name__ == "__main__":
    main()
