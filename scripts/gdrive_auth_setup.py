"""One-time Google OAuth 2.0 Installed-App setup for LifeTracker Google Drive & Sheets export.

Run locally on a machine with a web browser:
    python scripts/gdrive_auth_setup.py \
        --client-secret ./secrets/gdrive_client_secret.json \
        --output ./secrets/gdrive_token.json
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

GDRIVE_SCOPES = [
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/spreadsheets",
]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run one-time OAuth 2.0 consent flow for LifeTracker Google Drive & Sheets."
    )
    parser.add_argument(
        "--client-secret",
        default="./secrets/gdrive_client_secret.json",
        help="Path to downloaded Google OAuth Desktop App client secret JSON.",
    )
    parser.add_argument(
        "--output",
        default="./secrets/gdrive_token.json",
        help="Path where the resulting OAuth token JSON will be saved.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="Local HTTP callback port (0 selects a random free port).",
    )
    return parser.parse_args(argv)


def run_oauth_setup(client_secret_path: Path, output_path: Path, port: int = 0) -> Path:
    """Execute the Installed-App OAuth2 flow and persist refreshable credentials JSON."""
    if not client_secret_path.is_file():
        raise FileNotFoundError(
            f"Client secret file not found: {client_secret_path}. "
            "Download a Desktop App OAuth Client JSON from Google Cloud Console first."
        )

    flow = InstalledAppFlow.from_client_secrets_file(
        str(client_secret_path),
        scopes=GDRIVE_SCOPES,
    )
    creds = flow.run_local_server(
        port=port,
        access_type="offline",
        prompt="consent",
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(creds.to_json(), encoding="utf-8")
    try:
        output_path.chmod(0o600)
    except OSError:
        pass
    return output_path


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    client_secret_path = Path(args.client_secret)
    output_path = Path(args.output)

    try:
        saved_path = run_oauth_setup(
            client_secret_path=client_secret_path,
            output_path=output_path,
            port=args.port,
        )
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"OAuth token saved successfully to: {saved_path}")
    print("Note: Never commit client secrets or token files to Git.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
