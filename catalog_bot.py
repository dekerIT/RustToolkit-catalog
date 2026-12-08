"""Telegram bot that publishes an item catalog to GitHub.

Copy this folder to the server. Fill in .env, then run: python catalog_bot.py
The bot accepts a JSON file from TELEGRAM_ALLOWED_USER_ID and writes items.json
and config.json to the public repository dekerIT/RustToolkit-catalog.
"""

from __future__ import annotations

import base64
import json
import os
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = "dekerIT/RustToolkit-catalog"
BRANCH = "main"
MINIMUM_ITEMS = 100
MAXIMUM_BYTES = 8 * 1024 * 1024
CATALOG_URL = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/items.json"


def load_env() -> None:
    env_path = Path(__file__).with_name(".env")
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"'))


def required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Missing {name} in .env")
    return value


def page_slug(name: str) -> str:
    normalized = unicodedata.normalize("NFD", name)
    result: list[str] = []
    pending = False
    for character in normalized:
        if unicodedata.category(character) == "Mn":
            continue
        if character.isalnum():
            if pending and result:
                result.append("-")
            result.append(character.lower())
            pending = False
        elif character != ".":
            pending = True
    slug = "".join(result)
    if not slug or len(slug) > 128:
        return ""
    if any(not (character.isascii() and (character.isalnum() or character == "-")) for character in slug):
        return ""
    return slug


def field(row: dict, *names: str):
    folded = {str(key).lower(): value for key, value in row.items()}
    for name in names:
        value = folded.get(name.lower())
        if value not in (None, ""):
            return value
    return None


def icon_url(short_name: str, raw) -> str:
    if isinstance(raw, str) and raw.startswith("https://cdn.rusthelp.com/"):
        return raw
    return "https://cdn.rusthelp.com/images/public/" + urllib.parse.quote(short_name, safe=".-_") + ".png"


def normalize(payload) -> list[dict]:
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        rows = payload.get("items") or payload.get("Items")
        if not isinstance(rows, list):
            raise ValueError("The file has no item list.")
    else:
        raise ValueError("The file has no item list.")

    items = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        short_name = str(field(row, "shortName", "shortname", "short_name") or "").strip()
        display_name = str(field(row, "displayName", "displayname", "name") or "").strip()
        if (
            not short_name
            or len(short_name) > 128
            or any(ord(character) < 32 for character in short_name)
            or not display_name
            or display_name.startswith("#")
            or len(display_name) > 256
            or any(ord(character) < 32 for character in display_name)
            or not page_slug(display_name)
        ):
            continue
        key = short_name.lower()
        if key in seen:
            continue
        seen.add(key)
        raw_id = field(row, "id", "itemid", "itemId")
        try:
            item_id = int(raw_id)
        except (TypeError, ValueError):
            item_id = 0
        items.append(
            {
                "shortName": short_name,
                "id": item_id,
                "displayName": display_name,
                "iconUrl": icon_url(short_name, field(row, "iconUrl", "icon", "icon_url")),
            }
        )

    if len(items) < MINIMUM_ITEMS:
        raise ValueError(f"{len(items)} items remained after checks. At least {MINIMUM_ITEMS} are required.")
    return items


class Telegram:
    def __init__(self, token: str):
        self.base = f"https://api.telegram.org/bot{token}"
        self.file_base = f"https://api.telegram.org/file/bot{token}"

    def call(self, method: str, payload: dict | None = None, timeout: int = 70) -> dict:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base}/{method}",
            data=data,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.load(response)
        if not body.get("ok"):
            raise RuntimeError(body.get("description") or "Telegram request failed")
        return body["result"]

    def send(self, chat_id: int, text: str) -> None:
        self.call("sendMessage", {"chat_id": chat_id, "text": text})

    def download(self, file_id: str) -> bytes:
        info = self.call("getFile", {"file_id": file_id})
        file_path = info["file_path"]
        with urllib.request.urlopen(f"{self.file_base}/{file_path}", timeout=60) as response:
            data = response.read(MAXIMUM_BYTES + 1)
        if len(data) > MAXIMUM_BYTES:
            raise ValueError("The file is larger than 8 MB.")
        return data


class GitHub:
    def __init__(self, token: str, repo: str, branch: str):
        self.token = token
        self.repo = repo
        self.branch = branch

    def request(self, method: str, path: str, payload: dict | None = None) -> dict | None:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            f"https://api.github.com/repos/{self.repo}/contents/{path}",
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "RustToolkitCatalogBot",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            if error.code == 404 and method == "GET":
                return None
            detail = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"GitHub {error.code}: {detail[:300]}") from error
        return json.loads(raw) if raw else None

    def put(self, path: str, text: str, message: str) -> None:
        current = self.request("GET", f"{path}?ref={urllib.parse.quote(self.branch)}")
        payload = {
            "message": message,
            "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
            "branch": self.branch,
        }
        if current and current.get("sha"):
            payload["sha"] = current["sha"]
        self.request("PUT", path, payload)


def publish(github: GitHub, items: list[dict]) -> None:
    catalog = json.dumps(items, ensure_ascii=False, indent=2)
    config = json.dumps({"catalogUrl": CATALOG_URL}, indent=2)
    github.put("items.json", catalog + "\n", "Update the RustToolkit item catalog")
    github.put("config.json", config + "\n", "Point RustToolkit at the item catalog")


def handle_document(telegram: Telegram, github: GitHub, allowed_user_id: int, message: dict) -> None:
    chat_id = message["chat"]["id"]
    user_id = message.get("from", {}).get("id")
    if user_id != allowed_user_id:
        telegram.send(chat_id, f"Access denied. Your id: {user_id}")
        return

    document = message.get("document")
    if not document:
        telegram.send(chat_id, "Send the catalog as a JSON file.")
        return
    file_name = document.get("file_name") or ""
    if not file_name.lower().endswith(".json"):
        telegram.send(chat_id, "The file must be .json.")
        return
    if document.get("file_size", 0) > MAXIMUM_BYTES:
        telegram.send(chat_id, "The file is larger than 8 MB.")
        return

    try:
        raw = telegram.download(document["file_id"])
        items = normalize(json.loads(raw.decode("utf-8")))
        publish(github, items)
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as error:
        telegram.send(chat_id, f"The file was rejected. {error}")
        return
    except Exception as error:
        telegram.send(chat_id, f"Could not publish the catalog. {error}")
        return

    telegram.send(chat_id, f"Catalog updated: {len(items)} items.")


def main() -> None:
    load_env()
    token = required("TELEGRAM_BOT_TOKEN")
    github_token = required("GITHUB_TOKEN")
    allowed_user_id = int(required("TELEGRAM_ALLOWED_USER_ID"))
    telegram = Telegram(token)
    github = GitHub(github_token, REPO, BRANCH)
    offset = 0
    print(f"Catalog bot is listening for user {allowed_user_id}. Repository: {REPO}")
    while True:
        updates = telegram.call("getUpdates", {"timeout": 50, "offset": offset}, timeout=70)
        for update in updates:
            offset = update["update_id"] + 1
            message = update.get("message") or {}
            if message:
                handle_document(telegram, github, allowed_user_id, message)


if __name__ == "__main__":
    main()
