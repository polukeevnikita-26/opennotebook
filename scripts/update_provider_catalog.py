"""Refresh the bundled public Models.dev catalog; never reads provider credentials."""
import json
from datetime import datetime, timezone
from pathlib import Path

import requests

URL = "https://models.dev/api.json"


def main():
    with requests.Session() as session:
        session.trust_env = False
        with session.get(URL, timeout=(10, 60), stream=True) as response:
            response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_content(64 * 1024):
                body.extend(chunk)
                if len(body) > 20 * 1024**2:
                    raise ValueError("Catalog exceeds 20 MiB")
    raw = json.loads(body)
    providers = []
    for ident, provider in raw.items():
        models = [{"id": mid, "name": model.get("name", mid)} for mid, model in provider.get("models", {}).items()
                  if model.get("status") != "deprecated" and model.get("type") in (None, "chat")
                  and "text" in model.get("modalities", {}).get("output", ["text"])]
        providers.append({"id": ident, "name": provider["name"], "api": provider.get("api"),
                          "package": provider.get("npm"), "doc": provider.get("doc"),
                          "models": sorted(models, key=lambda m: m["name"].casefold())})
    if not providers:
        raise ValueError("Empty provider catalog; keeping the previous snapshot")
    catalog = {"source": URL, "documentation": "https://opencode.ai/docs/providers/",
               "updated_at": datetime.now(timezone.utc).date().isoformat(),
               "providers": sorted(providers, key=lambda p: p["name"].casefold())}
    path = Path(__file__).resolve().parents[1] / "open_notebook/services/provider_catalog.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(catalog, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    temporary.replace(path)
    print(f"Updated {len(providers)} providers. Restart the server to load the snapshot.")


if __name__ == "__main__":
    main()
